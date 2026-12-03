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


class ModelDiscoveryError(RuntimeError):
    """Raised when `codex app-server` `model/list` fails."""


def normalize_discovered_model(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize a model entry from `app-server` or `models_cache.json`, filtering `max`/`ultra`."""
    if not isinstance(raw, dict):
        return None
    model_id = str(raw.get("id") or raw.get("model") or raw.get("slug") or "").strip()
    if not model_id:
        return None
    vis = raw.get("visibility")
    if bool(raw.get("hidden", False)) or (isinstance(vis, str) and vis.strip().lower() not in {"list", "visible", "public"}):
        return None

    raw_effs: list[str] = []
    for key, subkey in (
        ("supportedReasoningEfforts", "reasoningEffort"),
        ("supported_reasoning_levels", "effort"),
        ("supported_efforts", None),
    ):
        items = raw.get(key)
        if isinstance(items, list) and items:
            for it in items:
                val = it.get(subkey) if (subkey and isinstance(it, dict)) else (it if isinstance(it, str) else None)
                if isinstance(val, str) and val.strip():
                    raw_effs.append(val.strip().lower())
            break

    supported = [e for e in ALLOWED_EFFORTS if e in raw_effs]
    filtered_out = [e for e in dict.fromkeys(raw_effs) if e in DISALLOWED_EFFORTS]
    raw_def = str(
        raw.get("defaultReasoningEffort") or raw.get("default_reasoning_effort") or raw.get("default_reasoning_level") or ""
    ).strip().lower()
    if supported:
        default_eff = raw_def if raw_def in supported else ("medium" if "medium" in supported else supported[0])
    else:
        default_eff = raw_def if raw_def in ALLOWED_EFFORTS else "medium"

    return {
        "id": model_id,
        "slug": model_id,
        "display_name": str(raw.get("displayName") or raw.get("display_name") or model_id).strip() or model_id,
        "is_default": bool(raw.get("isDefault", raw.get("is_default", False))),
        "default_reasoning_effort": default_eff,
        "supported_efforts": supported,
        "disallowed_efforts_filtered": filtered_out,
    }


def _read_rpc_reply(proc: subprocess.Popen[str], req_id: int, deadline: float) -> dict[str, Any]:
    if proc.stdout is None:
        raise ModelDiscoveryError("codex app-server stdout unavailable")
    fd = proc.stdout.fileno()
    buf = ""
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise ModelDiscoveryError("codex app-server timed out")
        ready, _, _ = select.select([fd], [], [], min(0.25, rem))
        if not ready:
            if proc.poll() is not None:
                raise ModelDiscoveryError(f"codex app-server exited (code={proc.returncode})")
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            raise ModelDiscoveryError("codex app-server closed stdout")
        buf += chunk.decode("utf-8", errors="replace")
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == req_id:
                return msg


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
            text=True,
            start_new_session=True,
            env={**os.environ, "CODEX_HOME": str(isolated)},
        )
    except OSError as exc:
        raise ModelDiscoveryError(f"Failed to launch codex app-server: {exc}") from exc

    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    try:
        assert proc.stdin is not None

        def send(obj: dict[str, Any]) -> None:
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "codex-dev", "version": "1.0.0"}}})
        init_resp = _read_rpc_reply(proc, 1, deadline)
        if init_resp.get("error"):
            raise ModelDiscoveryError(f"initialize failed: {init_resp['error']}")
        send({"jsonrpc": "2.0", "method": "initialized", "params": {}})

        models: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor: str | None = None
        for page in range(10):
            req_id = page + 2
            send({"jsonrpc": "2.0", "id": req_id, "method": "model/list", "params": {"cursor": cursor} if cursor else {}})
            resp = _read_rpc_reply(proc, req_id, deadline)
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


def _models_from_local_cache(source_codex_home: Path | None = None) -> list[dict[str, Any]]:
    hints = read_local_codex_hints(source_codex_home)
    default_slug = hints.get("default_model")
    out: list[dict[str, Any]] = []
    for raw in hints.get("cached_models") or []:
        norm = normalize_discovered_model(raw)
        if norm:
            if default_slug and norm["id"] == default_slug:
                norm["is_default"] = True
            out.append(norm)
    return out


def is_catalog_expired(doc: dict[str, Any] | None) -> bool:
    if not isinstance(doc, dict) or not doc.get("models") or not isinstance(doc.get("fetched_at"), str):
        return True
    try:
        ts = datetime.fromisoformat(doc["fetched_at"].replace("Z", "+00:00")).timestamp()
    except ValueError:
        return True
    return (time.time() - ts) > max(60, int(doc.get("ttl_sec") or DEFAULT_CATALOG_TTL_SEC))


def refresh_model_catalog(
    home_dir: Path,
    config: dict[str, Any],
    *,
    source_codex_home: Path | None = None,
) -> dict[str, Any]:
    """Discover models via isolated `app-server`, falling back to local cache or previous catalog."""
    home_dir.mkdir(parents=True, exist_ok=True)
    prev = read_json(home_dir / CATALOG_FILENAME)
    disc_cfg = config.get("model_discovery") or {}
    ttl_sec = int(disc_cfg.get("ttl_sec", DEFAULT_CATALOG_TTL_SEC))
    timeout_sec = float(disc_cfg.get("timeout_sec", DEFAULT_DISCOVERY_TIMEOUT_SEC))

    try:
        models = discover_models_via_app_server(
            codex_binary=str(config.get("codex_binary") or "codex"),
            codex_dev_home=home_dir,
            source_codex_home=source_codex_home,
            timeout_sec=timeout_sec,
        )
        doc = {"fetched_at": utc_now(), "ttl_sec": ttl_sec, "source": "app_server", "status": "ok", "last_error": None, "models": models}
    except Exception as exc:
        err = str(exc).strip()[:400]
        local_models = _models_from_local_cache(source_codex_home)
        if local_models:
            doc = {
                "fetched_at": utc_now(),
                "ttl_sec": ttl_sec,
                "source": "local_cache",
                "status": "fallback",
                "last_error": f"app-server unavailable ({err}); using local models_cache.json.",
                "models": local_models,
            }
        elif isinstance(prev, dict) and prev.get("models"):
            doc = {**prev, "status": "stale_error", "last_error": f"Refresh failed ({err}); showing previous catalog."}
        else:
            doc = {
                "fetched_at": utc_now(),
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
    if isinstance(cached, dict) and cached.get("models") and not is_catalog_expired(cached):
        return {**cached, "stale_catalog": False}
    if allow_auto_refresh:
        return refresh_model_catalog(home_dir, config, source_codex_home=source_codex_home)
    if isinstance(cached, dict) and isinstance(cached.get("models"), list):
        return {**cached, "stale_catalog": is_catalog_expired(cached)}
    local_models = _models_from_local_cache(source_codex_home)
    return {
        "fetched_at": None,
        "ttl_sec": DEFAULT_CATALOG_TTL_SEC,
        "source": "local_cache" if local_models else "none",
        "status": "fallback" if local_models else "empty",
        "last_error": None,
        "stale_catalog": True,
        "models": local_models,
    }
