"""Account for Codex Session usage in live and archived Builder JSONL streams."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .state import read_json


TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens")
LOG_NAME = re.compile(r"codex_round_(\d+)(?:_attempt_(\d+))?\.jsonl")


def empty_token_usage() -> dict[str, Any]:
    return dict.fromkeys(TOKEN_FIELDS, 0) | {
        "available": False,
        "source": None,
        "rounds_with_usage": 0,
        "rounds_missing_usage": 0,
        "partial": False,
        "estimated_missing_tokens": 0,
        "session_high_water": {},
        "missing_attempts": {},
    }


def extract_usage(event: dict[str, Any]) -> dict[str, Any] | None:
    """Prefer a cumulative total when an event reports both total and last usage."""
    cumulative = event.get("type") == "turn.completed"
    containers = [event]
    for key in ("turn", "response", "result", "metrics", "info", "payload"):
        if isinstance(event.get(key), dict):
            containers.append(event[key])
    for key in ("total_token_usage", "usage", "last_token_usage"):
        usage = next((obj[key] for obj in containers if isinstance(obj.get(key), dict)), None)
        if usage is not None:
            cumulative = key == "total_token_usage" or (key == "usage" and cumulative)
            break
    if usage is None or all(usage.get(k) is None for k in ("input_tokens", "output_tokens", "total_tokens")):
        return None
    inp = usage.get("input_tokens")
    cached = usage.get("cached_input_tokens", usage.get("cache_read_input_tokens"))
    out = usage.get("output_tokens")
    total = usage.get("total_tokens")
    values = (inp, cached, out, total)
    if any(v is not None and (type(v) is not int or v < 0) for v in values):
        return None
    return {
        "input_tokens": inp or 0,
        "cached_input_tokens": cached or 0,
        "output_tokens": out or 0,
        "total_tokens": total if total is not None else (inp or 0) + (out or 0),
        "cumulative": cumulative,
    }


def _refresh_missing(totals: dict[str, Any]) -> None:
    missing = totals["missing_attempts"]
    totals["rounds_missing_usage"] = len(missing)
    totals["partial"] = bool(missing)
    totals["estimated_missing_tokens"] = sum(item["estimated_tokens"] for item in missing.values())


def finish_attempt(
    totals: dict[str, Any],
    attempt: int,
    thread_id: str | None,
    complete: bool,
    estimate: dict[str, Any] | None,
) -> None:
    if complete:
        totals["rounds_with_usage"] += 1
    else:
        totals["missing_attempts"][str(attempt)] = {
            "thread_id": thread_id,
            "estimated_tokens": (estimate or {}).get("total_tokens", 0),
        }
        _refresh_missing(totals)


class AttemptUsage:
    def __init__(self, totals: dict[str, Any], thread_id: str | None = None) -> None:
        self.totals = totals
        self.thread_id = thread_id
        self.exact: dict[str, Any] | None = None
        self.complete = False
        self._turn_has_usage = False
        self._turn_open = False
        self._anonymous_delta_ids: set[str] = set()

    def observe(self, event: dict[str, Any], usage: dict[str, Any] | None) -> dict[str, Any] | None:
        """Apply an event and return the delta when durable accounting changes."""
        kind = event.get("type")
        if kind == "thread.started" and event.get("thread_id"):
            self.thread_id = str(event["thread_id"]).strip() or self.thread_id
        if kind == "turn.started":
            self.complete = False
            self._turn_has_usage = False
            self._turn_open = True

        new_session = bool(self.thread_id and self.thread_id not in self.totals["session_high_water"])
        event_id = event.get("event_id")
        delta = self._apply(usage, event_id) if usage is not None else None
        changed = False
        if delta is not None:
            self._turn_has_usage = True
            if self.exact is None:
                self.exact = dict.fromkeys(TOKEN_FIELDS, 0) | {"source": "codex_jsonl"}
            for key, value in delta.items():
                self.exact[key] += value
                self.totals[key] += value
            changed = new_session or any(delta.values()) or not self.totals["available"] or (
                not usage["cumulative"] and isinstance(event_id, str)
            )
            self.totals.update(available=True, source="codex_jsonl")

        if kind == "turn.completed" and (self._turn_open or not self.complete or delta is not None):
            self._turn_open = False
            self.complete = self._turn_has_usage and (usage is None or delta is not None)
        elif delta is not None and not self._turn_open:
            # Some older streams only emit a usage event.
            self.complete = True
        return delta | {"source": "codex_jsonl"} if delta is not None and changed else None

    def _apply(self, usage: dict[str, Any], event_id: Any) -> dict[str, int] | None:
        values = {key: usage[key] for key in TOKEN_FIELDS}
        sessions = self.totals["session_high_water"]
        previous = sessions.get(self.thread_id, dict.fromkeys(TOKEN_FIELDS, 0))
        if usage["cumulative"]:
            if not self.thread_id or any(values[key] < previous[key] for key in TOKEN_FIELDS):
                # Discard a stale or regressed snapshot as a whole. A mixed
                # vector from different snapshots need not be a valid total.
                return None
            delta = {key: values[key] - previous[key] for key in TOKEN_FIELDS}
            sessions[self.thread_id] = values
            missing = self.totals["missing_attempts"]
            if missing and delta["total_tokens"] > 0:
                remaining = {
                    key: item for key, item in missing.items() if item["thread_id"] != self.thread_id
                }
                self.totals["rounds_with_usage"] += len(missing) - len(remaining)
                self.totals["missing_attempts"] = remaining
                _refresh_missing(self.totals)
            return delta

        if isinstance(event_id, str):
            if self.thread_id:
                ids = self.totals.setdefault("delta_event_ids", {}).setdefault(self.thread_id, {})
                if event_id in ids:
                    return None
                ids[event_id] = True
            else:
                if event_id in self._anonymous_delta_ids:
                    return None
                self._anonymous_delta_ids.add(event_id)
        if self.thread_id:
            # Account for a true increment in the same Session. A later
            # cumulative snapshot already includes that increment.
            sessions[self.thread_id] = {key: previous[key] + values[key] for key in TOKEN_FIELDS}
        return values


def _replay_attempt(
    totals: dict[str, Any],
    attempt: int,
    path: Path | None,
    metadata: dict[str, Any],
) -> None:
    accounting = AttemptUsage(totals, metadata.get("thread_id"))
    if path is not None and path.is_file():
        with path.open(encoding="utf-8", errors="replace") as log:
            for line in log:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    accounting.observe(event, extract_usage(event))
    finish_attempt(totals, attempt, accounting.thread_id, accounting.complete, metadata.get("estimated_token_usage"))


def replay_task_usage(task_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    """Recalculate exact totals from raw logs and use metadata only for gaps."""
    totals = empty_token_usage()
    history = [entry for entry in state.get("model_history", []) if entry.get("role") == "builder"]
    metadata = {entry.get("attempt") or n: entry for n, entry in enumerate(history, 1)}
    # The oldest format reused one filename per round, so it can only recover
    # the last attempt of that round. Missing earlier attempts remain partial.
    last_by_round = {entry.get("round"): n for n, entry in metadata.items()}
    paths = {}
    for path in sorted(task_dir.glob("codex_round_*.jsonl")):
        match = LOG_NAME.fullmatch(path.name)
        if match:
            round_num, attempt = match.groups()
            number = int(attempt) if attempt else last_by_round.get(int(round_num), int(round_num) + 1)
            paths[number] = path
    in_flight = state.get("usage_in_flight") or {}
    if in_flight:
        metadata.setdefault(in_flight["attempt"], in_flight)
    result = read_json(task_dir / "RESULT.json") or {}
    if result.get("attempt"):
        metadata[result["attempt"]] = metadata.get(result["attempt"], {}) | result
    expected = range(1, int(state.get("execution_attempts", 0)) + 1)
    for attempt in sorted(set(expected) | metadata.keys() | paths.keys()):
        _replay_attempt(totals, attempt, paths.get(attempt), metadata.get(attempt, {}))
    return totals


def recover_interrupted_usage(task_dir: Path, state: dict[str, Any]) -> None:
    """Replay a crashed attempt from its saved pre-attempt accounting state."""
    in_flight = state.pop("usage_in_flight", None)
    if in_flight is None:
        return
    attempt = in_flight["attempt"]
    path = task_dir / f"codex_round_{in_flight['round']}_attempt_{attempt}.jsonl"
    result = read_json(task_dir / "RESULT.json") or {}
    metadata = in_flight | (result if result.get("attempt") == attempt else {})
    totals = in_flight["before"]
    _replay_attempt(totals, attempt, path, metadata)
    saved = state["token_usage"]
    if any(totals[key] < saved[key] for key in TOKEN_FIELDS):
        # The raw stream is incomplete. Preserve the counters already committed
        # together, and keep the unresolved attempt visible.
        finish_attempt(saved, attempt, metadata.get("thread_id"), False, metadata.get("estimated_token_usage"))
        return
    state["token_usage"] = totals
