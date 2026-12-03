"""Dynamic Codex model discovery via isolated `codex app-server` (`model/list`) with local cache fallback."""

from __future__ import annotations

import json
import os
import select
import shlex
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .codex_runner import _terminate_process_group, prepare_isolated_codex_home
from .config import read_local_codex_hints
from .models import ALLOWED_EFFORTS, DISALLOWED_EFFORTS
from .state import atomic_write_json, read_json, utc_now

CATALOG_FILENAME = "model_catalog.json"
DEFAULT_CATALOG_TTL_SEC = 6 * 3600
DEFAULT_DISCOVERY_TIMEOUT_SEC = 15.0
DEFAULT_ERROR_BACKOFF_SEC = 60.0
MAX_STDERR_TAIL_BYTES = 4096


class ModelDiscoveryError(RuntimeError):
    """Raised when `codex app-server` `model/list` fails."""


def normalize_discovered_model(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize a model entry from `app-server` or `models_cache.json`, filtering `max`/`ultra`.

    Distinguishes three effort capability states:
      - `efforts_known=True, supported_efforts=[...]` (non-empty): explicitly supported efforts
      - `efforts_known=True, supported_efforts=[]`: source declared efforts, none allowed
      - `efforts_known=False, supported_efforts=None`: source omitted effort capability metadata
    """
    if not isinstance(raw, dict):
        return None
    model_id = str(raw.get("id") or raw.get("model") or raw.get("slug") or "").strip()
    if not model_id:
        return None
    vis = raw.get("visibility")
    if bool(raw.get("hidden", False)) or (isinstance(vis, str) and vis.strip().lower() not in {"list", "visible", "public"}):
        return None

    efforts_known = False
    raw_effs: list[str] = []
    for key, subkey in (
        ("supportedReasoningEfforts", "reasoningEffort"),
        ("supported_reasoning_levels", "effort"),
        ("supported_efforts", None),
    ):
        if key in raw and isinstance(raw.get(key), list):
            efforts_known = True
            for it in raw[key]:
                val = it.get(subkey) if (subkey and isinstance(it, dict)) else (it if isinstance(it, str) else None)
                if isinstance(val, str) and val.strip():
                    raw_effs.append(val.strip().lower())
            break

    supported: list[str] | None = [e for e in ALLOWED_EFFORTS if e in raw_effs] if efforts_known else None
    filtered_out = [e for e in dict.fromkeys(raw_effs) if e in DISALLOWED_EFFORTS]
    raw_def = str(
        raw.get("defaultReasoningEffort") or raw.get("default_reasoning_effort") or raw.get("default_reasoning_level") or ""
    ).strip().lower()
    if efforts_known:
        if supported:
            default_eff: str | None = raw_def if raw_def in supported else ("medium" if "medium" in supported else supported[0])
        else:
            default_eff = None
    else:
        default_eff = raw_def if raw_def in ALLOWED_EFFORTS else None

    return {
        "id": model_id,
        "slug": model_id,
        "display_name": str(raw.get("displayName") or raw.get("display_name") or model_id).strip() or model_id,
        "is_default": bool(raw.get("isDefault", raw.get("is_default", False))),
        "default_reasoning_effort": default_eff,
        "supported_efforts": supported,
        "efforts_known": efforts_known,
        "disallowed_efforts_filtered": filtered_out,
    }


def _drain_stderr_chunk(fd: int, stderr_tail: bytearray) -> bool:
    """Read one non-blocking chunk from stderr_fd into a bounded tail buffer. Returns False on EOF."""
    chunk = os.read(fd, 65536)
    if not chunk:
        return False
    stderr_tail.extend(chunk)
    if len(stderr_tail) > MAX_STDERR_TAIL_BYTES:
        del stderr_tail[:-MAX_STDERR_TAIL_BYTES]
    return True


def _format_stderr_suffix(stderr_tail: bytearray) -> str:
    text = stderr_tail.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    snippet = " | ".join(line.strip() for line in text.splitlines()[-3:] if line.strip())[:240]
    return f" (stderr: {snippet})" if snippet else ""


def _extract_reply_from_buf(stdout_buf: bytearray, req_id: int) -> dict[str, Any] | None:
    while True:
        nl = stdout_buf.find(b"\n")
        if nl < 0:
            return None
        raw_line = bytes(stdout_buf[:nl])
        del stdout_buf[: nl + 1]
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict) and msg.get("id") == req_id:
            return msg


def _read_rpc_reply(
    proc: subprocess.Popen[bytes],
    req_id: int,
    deadline: float,
    stdout_buf: bytearray,
    stderr_tail: bytearray,
    stderr_open: list[bool],
) -> dict[str, Any]:
    if proc.stdout is None:
        raise ModelDiscoveryError("codex app-server stdout unavailable")
    existing = _extract_reply_from_buf(stdout_buf, req_id)
    if existing is not None:
        return existing

    stdout_fd = proc.stdout.fileno()
    stderr_fd = proc.stderr.fileno() if (proc.stderr is not None and stderr_open[0]) else None

    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise ModelDiscoveryError(f"codex app-server timed out{_format_stderr_suffix(stderr_tail)}")
        watch = [stdout_fd]
        if stderr_fd is not None and stderr_open[0]:
            watch.append(stderr_fd)
        ready, _, _ = select.select(watch, [], [], min(0.25, rem))
        if not ready:
            if proc.poll() is not None:
                raise ModelDiscoveryError(
                    f"codex app-server exited (code={proc.returncode}){_format_stderr_suffix(stderr_tail)}"
                )
            continue
        if stderr_fd is not None and stderr_fd in ready:
            if not _drain_stderr_chunk(stderr_fd, stderr_tail):
                stderr_open[0] = False
        if stdout_fd in ready:
            chunk = os.read(stdout_fd, 65536)
            if not chunk:
                # Drain any immediately readable stderr before reporting EOF
                if stderr_fd is not None and stderr_open[0]:
                    r_err, _, _ = select.select([stderr_fd], [], [], 0.05)
                    if r_err:
                        _drain_stderr_chunk(stderr_fd, stderr_tail)
                raise ModelDiscoveryError(f"codex app-server closed stdout{_format_stderr_suffix(stderr_tail)}")
            stdout_buf.extend(chunk)
            reply = _extract_reply_from_buf(stdout_buf, req_id)
            if reply is not None:
                return reply


def discover_models_via_app_server(
    *,
    codex_binary: str,
    codex_dev_home: Path,
    source_codex_home: Path | None = None,
    timeout_sec: float = DEFAULT_DISCOVERY_TIMEOUT_SEC,
) -> list[dict[str, Any]]:
    """Query `codex app-server` `model/list` inside a strictly isolated CODEX_HOME."""
    tokens = shlex.split((codex_binary or "codex").strip())
    if not tokens:
        raise ModelDiscoveryError("codex_binary is empty")
    isolated = prepare_isolated_codex_home(
        codex_dev_home,
        source_codex_home,
        subdir="discovery_codex_home",
        seed_models_cache=False,
    )
    try:
        proc = subprocess.Popen(
            [*tokens, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            start_new_session=True,
            env={**os.environ, "CODEX_HOME": str(isolated)},
        )
    except OSError as exc:
        raise ModelDiscoveryError(f"Failed to launch codex app-server: {exc}") from exc

    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    stdout_buf = bytearray()
    stderr_tail = bytearray()
    stderr_open = [proc.stderr is not None]
    try:
        assert proc.stdin is not None

        def send(obj: dict[str, Any]) -> None:
            proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            proc.stdin.flush()

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "codex-dev", "version": "1.0.0"}}})
        init_resp = _read_rpc_reply(proc, 1, deadline, stdout_buf, stderr_tail, stderr_open)
        if init_resp.get("error"):
            raise ModelDiscoveryError(f"initialize failed: {init_resp['error']}")
        send({"jsonrpc": "2.0", "method": "initialized", "params": {}})

        models: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor: str | None = None
        for page in range(10):
            req_id = page + 2
            send({"jsonrpc": "2.0", "id": req_id, "method": "model/list", "params": {"cursor": cursor} if cursor else {}})
            resp = _read_rpc_reply(proc, req_id, deadline, stdout_buf, stderr_tail, stderr_open)
            if resp.get("error"):
                raise ModelDiscoveryError(f"model/list failed: {resp['error']}")
            res = resp.get("result")
            items = res.get("data") if isinstance(res, dict) else (res if isinstance(res, list) else [])
            for item in items if isinstance(items, list) else []:
                norm = normalize_discovered_model(item)
                if norm and norm["id"] not in seen:
                    seen.add(norm["id"])
                    models.append(norm)
            cursor = res.get("nextCursor") if isinstance(res, dict) and isinstance(res.get("nextCursor"), str) else None
            if not cursor:
                break

        if not models:
            raise ModelDiscoveryError("model/list returned zero visible models")
        return models
    finally:
        _terminate_process_group(proc)
        for s in (proc.stdin, proc.stdout, proc.stderr):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass


def _models_from_local_cache(source_codex_home: Path | None = None) -> tuple[list[dict[str, Any]], str | None]:
    hints = read_local_codex_hints(source_codex_home)
    default_slug = hints.get("default_model")
    out: list[dict[str, Any]] = []
    for raw in hints.get("cached_models") or []:
        norm = normalize_discovered_model(raw)
        if norm:
            if default_slug and norm["id"] == default_slug:
                norm["is_default"] = True
            out.append(norm)
    return out, hints.get("cache_updated_at")


def _parse_iso_ts(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _source_timestamp_str(doc: dict[str, Any] | None) -> str | None:
    if not isinstance(doc, dict):
        return None
    for key in ("source_updated_at", "fetched_at"):
        val = doc.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def is_catalog_expired(doc: dict[str, Any] | None) -> bool:
    """Return True if catalog is unhealthy, fallback/stale_error, empty, or past TTL based on real source timestamp."""
    if not isinstance(doc, dict) or not doc.get("models"):
        return True
    status = str(doc.get("status") or "").strip().lower()
    if status in {"error", "stale_error", "fallback", "empty"}:
        return True
    ts = _parse_iso_ts(_source_timestamp_str(doc))
    if ts is None:
        return True
    return (time.time() - ts) > max(60, int(doc.get("ttl_sec") or DEFAULT_CATALOG_TTL_SEC))


def in_failure_backoff(doc: dict[str, Any] | None, backoff_sec: float = DEFAULT_ERROR_BACKOFF_SEC) -> bool:
    """Return True if the last discovery attempt failed recently enough to avoid relaunching app-server."""
    if not isinstance(doc, dict) or backoff_sec <= 0:
        return False
    status = str(doc.get("status") or "").strip().lower()
    if status not in {"error", "stale_error", "fallback"}:
        return False
    attempted_ts = _parse_iso_ts(doc.get("attempted_at"))
    if attempted_ts is None:
        return False
    return (time.time() - attempted_ts) < float(backoff_sec)


def refresh_model_catalog(
    home_dir: Path,
    config: dict[str, Any],
    *,
    source_codex_home: Path | None = None,
) -> dict[str, Any]:
    """Discover models via isolated `app-server`, preserving real source timestamps on fallback/error."""
    home_dir.mkdir(parents=True, exist_ok=True)
    prev = read_json(home_dir / CATALOG_FILENAME)
    disc_cfg = config.get("model_discovery") or {}
    ttl_sec = int(disc_cfg.get("ttl_sec", DEFAULT_CATALOG_TTL_SEC))
    timeout_sec = float(disc_cfg.get("timeout_sec", DEFAULT_DISCOVERY_TIMEOUT_SEC))
    now = utc_now()

    try:
        models = discover_models_via_app_server(
            codex_binary=str(config.get("codex_binary") or "codex"),
            codex_dev_home=home_dir,
            source_codex_home=source_codex_home,
            timeout_sec=timeout_sec,
        )
        doc = {
            "source_updated_at": now,
            "fetched_at": now,
            "attempted_at": now,
            "ttl_sec": ttl_sec,
            "source": "app_server",
            "status": "ok",
            "last_error": None,
            "models": models,
        }
    except Exception as exc:
        err = str(exc).strip()[:400]
        local_models, local_updated_at = _models_from_local_cache(source_codex_home)
        prev_has_models = isinstance(prev, dict) and bool(prev.get("models"))
        prev_source = str(prev.get("source") or "") if isinstance(prev, dict) else ""
        prev_ts_str = _source_timestamp_str(prev) if prev_has_models else None
        prev_ts = _parse_iso_ts(prev_ts_str)
        local_ts = _parse_iso_ts(local_updated_at)

        # Keep last successful app_server catalog when it is at least as fresh as (or newer than) local_cache
        prefer_prev = (
            prev_has_models
            and prev_source == "app_server"
            and (not local_models or (prev_ts is not None and (local_ts is None or prev_ts >= local_ts)))
        )

        if prefer_prev:
            doc = {
                **prev,
                "source_updated_at": prev_ts_str,
                "fetched_at": prev_ts_str,
                "attempted_at": now,
                "ttl_sec": ttl_sec,
                "status": "stale_error",
                "last_error": f"Refresh failed ({err}); showing previous catalog.",
            }
        elif local_models:
            doc = {
                "source_updated_at": local_updated_at,
                "fetched_at": local_updated_at,
                "attempted_at": now,
                "ttl_sec": ttl_sec,
                "source": "local_cache",
                "status": "fallback",
                "last_error": f"app-server unavailable ({err}); using local models_cache.json.",
                "models": local_models,
            }
        elif prev_has_models:
            doc = {
                **prev,
                "source_updated_at": prev_ts_str,
                "fetched_at": prev_ts_str,
                "attempted_at": now,
                "ttl_sec": ttl_sec,
                "status": "stale_error",
                "last_error": f"Refresh failed ({err}); showing previous catalog.",
            }
        else:
            doc = {
                "source_updated_at": None,
                "fetched_at": None,
                "attempted_at": now,
                "ttl_sec": ttl_sec,
                "source": "none",
                "status": "error",
                "last_error": f"Model discovery failed ({err}) and no local cache found.",
                "models": [],
            }

    atomic_write_json(home_dir / CATALOG_FILENAME, doc)
    return {**doc, "stale_catalog": is_catalog_expired(doc)}


def load_or_discover_model_catalog(
    home_dir: Path,
    config: dict[str, Any],
    *,
    force_refresh: bool = False,
    allow_auto_refresh: bool = True,
    source_codex_home: Path | None = None,
) -> dict[str, Any]:
    if force_refresh:
        return refresh_model_catalog(home_dir, config, source_codex_home=source_codex_home)
    cached = read_json(home_dir / CATALOG_FILENAME)
    disc_cfg = config.get("model_discovery") or {}
    backoff_sec = float(disc_cfg.get("error_backoff_sec", DEFAULT_ERROR_BACKOFF_SEC))

    if isinstance(cached, dict) and cached.get("models") and not is_catalog_expired(cached):
        return {**cached, "stale_catalog": False}
    if allow_auto_refresh and not in_failure_backoff(cached, backoff_sec=backoff_sec):
        return refresh_model_catalog(home_dir, config, source_codex_home=source_codex_home)
    if isinstance(cached, dict) and isinstance(cached.get("models"), list):
        return {**cached, "stale_catalog": is_catalog_expired(cached)}
    local_models, local_updated_at = _models_from_local_cache(source_codex_home)
    return {
        "source_updated_at": local_updated_at,
        "fetched_at": local_updated_at,
        "attempted_at": None,
        "ttl_sec": DEFAULT_CATALOG_TTL_SEC,
        "source": "local_cache" if local_models else "none",
        "status": "fallback" if local_models else "empty",
        "last_error": None,
        "stale_catalog": True,
        "models": local_models,
    }
