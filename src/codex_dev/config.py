"""Configuration management and verified local Codex model catalog loading."""

from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ENFORCED_SANDBOX_MODE = "workspace-write"


class SandboxSecurityError(ValueError):
    """Raised when configuration or caller attempts to weaken the immutable Builder sandbox."""


def validate_sandbox_mode(sandbox_mode: Any) -> str:
    """Enforce that Builder always runs inside the `workspace-write` sandbox."""
    mode = str(sandbox_mode).strip() if sandbox_mode is not None else ""
    if mode != ENFORCED_SANDBOX_MODE:
        raise SandboxSecurityError(
            f"Security boundary violation: Builder sandbox_mode is immutably locked to "
            f"'{ENFORCED_SANDBOX_MODE}' (got {sandbox_mode!r}). Downgrading to 'danger-full-access' "
            "or other sandbox modes is strictly prohibited."
        )
    return ENFORCED_SANDBOX_MODE


DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "codex_binary": "codex",
    "sandbox_mode": ENFORCED_SANDBOX_MODE,
    "max_repair_rounds": 3,
    "max_verify_repairs": 4,
    "verify_repair_resume_rounds": 2,
    "max_review_repairs": 3,
    "max_replan_rounds": 2,
    "max_env_retries": 1,
    "max_protocol_retries": 1,
    "codex_timeout_sec": 600,
    "codex_idle_timeout_sec": 300,
    "codex_post_turn_grace_sec": 4,
    "codex_active_grace_sec": 300,
    "codex_active_grace_window_sec": 60,
    "codex_max_active_extensions": 2,
    "codex_timeout_by_effort": {
        "low": 600,
        "medium": 600,
        "high": 1200,
        "xhigh": 1500,
    },
    "codex_timeout_by_complexity": {
        "low": 600,
        "medium": 600,
        "high": 1200,
    },
    "verify_timeout_sec": 300,
    "builder_env": {},
    "builder_add_dirs": [],
    "builder_isolation": "strict",
    "builder": {
        "network_access": False,
        "allow_empty_diff": False,
        "preflight_connectivity": True,
        "preflight_timeout_sec": 5,
        "preflight_url": None,
        "max_consecutive_transport_errors": 5,
    },
    "prepare": {
        "enabled": True,
        "auto_go_mod_tidy": True,
        "commands": [],
        "timeout_sec": 180,
        "env": {},
    },
    "verify": {
        "commands": [],
        "env": {},
        "no_cache": True,
        "structured_reporting": True,
        "block_on_changed_test_skip": True,
        "incremental": True,
    },
    "repo_overrides": {},
    "model_discovery": {"ttl_sec": 21600, "timeout_sec": 15},
    "model_policy": {
        "mode": "auto",
        "locked": False,
        "allow_escalation": True,
        "default_model": None,
        "authorized_models": [],
        "complexity_routing": {
            "low": None,
            "medium": None,
            "high": None,
        },
        "escalation_order": [],
        "reasoning_effort": "medium",
        "effort_locked": False,
        "effort_by_complexity": {
            "low": "low",
            "medium": "medium",
            "high": "high",
        },
        "effort_escalation_order": ["low", "medium", "high", "xhigh"],
        "max_auto_effort": "xhigh",
        "auto_promote_by_plan_scope": True,
        "plan_scope_high_target_files": 8,
        "plan_scope_high_criteria": 6,
    },
    "reviewer": {
        "mode": "inherit_session",
        "routing_supported": False,
        "model": None,
    },
    "git": {
        "branch_prefix": "codex-dev/",
        "auto_commit": False,
        "auto_push": False,
        "auto_merge": False,
    },
}


def get_codex_dev_home() -> Path:
    """Return the persistent Codex Dev home directory."""
    env_home = os.environ.get("CODEX_DEV_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".codex-dev").resolve()


def get_codex_home() -> Path:
    """Return the Codex CLI home directory (read-only inspection)."""
    env_codex = os.environ.get("CODEX_HOME")
    if env_codex:
        return Path(env_codex).expanduser().resolve()
    return (Path.home() / ".codex").resolve()


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def read_local_codex_hints(codex_home: Path | None = None) -> dict[str, Any]:
    """Inspect local Codex CLI config.toml and models_cache.json (read-only).

    Never assumes Codex CLI exposes a live model discovery API; only reads
    already-verified local files when present.
    """
    home = codex_home or get_codex_home()
    default_model: str | None = None
    default_effort: str | None = None
    codex_cli_path: str | None = None
    cached_models: list[dict[str, Any]] = []

    config_toml = home / "config.toml"
    if config_toml.is_file():
        try:
            text = config_toml.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r'^\s*model\s*=\s*"([^"]+)"', text, re.MULTILINE)
            if m:
                default_model = m.group(1).strip()
            e = re.search(r'^\s*model_reasoning_effort\s*=\s*"([^"]+)"', text, re.MULTILINE)
            if e:
                default_effort = e.group(1).strip()
            c = re.search(r'^\s*CODEX_CLI_PATH\s*=\s*"([^"]+)"', text, re.MULTILINE)
            if c and Path(c.group(1).strip()).is_file():
                codex_cli_path = c.group(1).strip()
        except OSError:
            pass

    cache_file = home / "models_cache.json"
    cache_updated_at: str | None = None
    if cache_file.is_file():
        try:
            st = cache_file.stat()
            cache_updated_at = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("fetched_at"), str) and raw["fetched_at"].strip():
                try:
                    datetime.fromisoformat(raw["fetched_at"].strip().replace("Z", "+00:00"))
                    cache_updated_at = raw["fetched_at"].strip()
                except ValueError:
                    pass
            models = raw.get("models", raw if isinstance(raw, list) else [])
            for item in models:
                if not isinstance(item, dict):
                    continue
                slug = item.get("slug")
                vis = item.get("visibility", "list")
                if isinstance(slug, str) and slug.strip() and vis == "list":
                    entry: dict[str, Any] = {
                        "slug": slug.strip(),
                        "display_name": str(item.get("display_name") or slug.strip()),
                        "default_reasoning_level": item.get("default_reasoning_level"),
                    }
                    if isinstance(item.get("supported_reasoning_levels"), list):
                        entry["supported_reasoning_levels"] = item["supported_reasoning_levels"]
                    elif isinstance(item.get("supported_efforts"), list):
                        entry["supported_efforts"] = item["supported_efforts"]
                    cached_models.append(entry)
        except (OSError, json.JSONDecodeError):
            pass

    return {
        "default_model": default_model,
        "default_effort": default_effort,
        "codex_cli_path": codex_cli_path,
        "cached_models": cached_models,
        "cache_updated_at": cache_updated_at,
    }


def _resolve_repo_override(repo_overrides: Any, repo_path: Path) -> dict[str, Any] | None:
    """Return matching per-repository override dict from global config.repo_overrides."""
    if not isinstance(repo_overrides, dict):
        return None
    resolved_target = Path(repo_path).expanduser().resolve()
    for raw_key, value in repo_overrides.items():
        if not isinstance(raw_key, str) or not raw_key.strip() or not isinstance(value, dict):
            continue
        try:
            candidate = Path(raw_key.strip()).expanduser().resolve()
        except OSError:
            continue
        if candidate == resolved_target:
            return value
    return None


def _check_repo_hard_lock_conflicts(
    global_mp: dict[str, Any],
    layer_data: dict[str, Any],
    source_label: str,
) -> list[str]:
    """Detect conflicts where a repo-level config attempts to override or unlock global human hard locks."""
    layer_mp = layer_data.get("model_policy")
    if not isinstance(layer_mp, dict):
        return []
    conflicts: list[str] = []

    if bool(global_mp.get("locked", False)):
        g_model = str(global_mp.get("default_model") or "").strip() or None
        g_mode = str(global_mp.get("mode") or "manual").strip().lower()
        if "locked" in layer_mp and not bool(layer_mp.get("locked")):
            conflicts.append(
                f"{source_label} attempts to unlock model_policy.locked, conflicting with global human model lock ('{g_model or ''}')."
            )
        if "allow_escalation" in layer_mp and bool(layer_mp.get("allow_escalation")):
            conflicts.append(
                f"{source_label} attempts to enable allow_escalation, conflicting with global human model lock ('{g_model or ''}')."
            )
        if "mode" in layer_mp and str(layer_mp.get("mode") or "").strip().lower() != g_mode:
            conflicts.append(
                f"{source_label} sets model_policy.mode='{layer_mp.get('mode')}', conflicting with global human model lock (mode='{g_mode}')."
            )
        if "default_model" in layer_mp:
            l_model = str(layer_mp.get("default_model") or "").strip() or None
            if l_model and l_model != g_model:
                conflicts.append(
                    f"{source_label} sets model_policy.default_model='{l_model}', conflicting with global human model lock ('{g_model or ''}')."
                )

    if bool(global_mp.get("effort_locked", False)):
        g_effort = str(global_mp.get("reasoning_effort") or "").strip().lower() or None
        if "effort_locked" in layer_mp and not bool(layer_mp.get("effort_locked")):
            conflicts.append(
                f"{source_label} attempts to unlock model_policy.effort_locked, conflicting with global human effort lock ('{g_effort or ''}')."
            )
        if "reasoning_effort" in layer_mp:
            l_effort = str(layer_mp.get("reasoning_effort") or "").strip().lower() or None
            if l_effort and l_effort != g_effort:
                conflicts.append(
                    f"{source_label} sets model_policy.reasoning_effort='{l_effort}', conflicting with global human effort lock ('{g_effort or ''}')."
                )

    return conflicts


def load_config(repo_path: Path | None = None, home_dir: Path | None = None) -> dict[str, Any]:
    """Load merged global + repository configuration.

    Precedence (lowest to highest):
      1. DEFAULT_CONFIG
      2. ~/.codex-dev/config.json (global defaults)
      3. <repo>/.codex-dev.json (shared repository config)
      4. ~/.codex-dev/config.json -> repo_overrides[<resolved_repo_path>] (non-intrusive local per-repo overrides)
      5. <repo>/.codex-dev.local.json (machine-local repository overrides)
      6. CODEX_DEV_CODEX_BIN environment variable
      Global human hard locks (`locked: true` / `effort_locked: true` in ~/.codex-dev/config.json)
      are never silently overwritten by repository-level configs; conflicts are preserved in `_model_policy_conflicts`.
    """
    home = home_dir or get_codex_dev_home()
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    global_repo_overrides: Any = None
    global_mp: dict[str, Any] = {}
    hard_lock_conflicts: list[str] = []

    global_path = home / "config.json"
    if global_path.is_file():
        try:
            global_data = json.loads(global_path.read_text(encoding="utf-8"))
            if isinstance(global_data, dict):
                global_repo_overrides = global_data.get("repo_overrides")
                if isinstance(global_data.get("model_policy"), dict):
                    global_mp = copy.deepcopy(global_data["model_policy"])
                cfg = _deep_merge(cfg, global_data)
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid global config at {global_path}: {exc}") from exc

    if repo_path is not None:
        repo_root = Path(repo_path)
        repo_cfg_path = repo_root / ".codex-dev.json"
        if repo_cfg_path.is_file():
            try:
                repo_data = json.loads(repo_cfg_path.read_text(encoding="utf-8"))
                if isinstance(repo_data, dict):
                    hard_lock_conflicts.extend(_check_repo_hard_lock_conflicts(global_mp, repo_data, ".codex-dev.json"))
                    cfg = _deep_merge(cfg, repo_data)
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"Invalid repository config at {repo_cfg_path}: {exc}") from exc

        repo_override = _resolve_repo_override(global_repo_overrides, repo_root)
        if repo_override:
            override_clean = {k: v for k, v in repo_override.items() if k != "repo_overrides"}
            hard_lock_conflicts.extend(_check_repo_hard_lock_conflicts(global_mp, override_clean, "repo_overrides"))
            cfg = _deep_merge(cfg, override_clean)

        repo_local_cfg_path = repo_root / ".codex-dev.local.json"
        if repo_local_cfg_path.is_file():
            try:
                local_data = json.loads(repo_local_cfg_path.read_text(encoding="utf-8"))
                if isinstance(local_data, dict):
                    hard_lock_conflicts.extend(
                        _check_repo_hard_lock_conflicts(global_mp, local_data, ".codex-dev.local.json")
                    )
                    cfg = _deep_merge(cfg, local_data)
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"Invalid local repository config at {repo_local_cfg_path}: {exc}") from exc

    # Re-enforce global human hard locks so repository layers never silently weaken or replace them
    if bool(global_mp.get("locked", False)):
        cfg["model_policy"]["locked"] = True
        cfg["model_policy"]["allow_escalation"] = False
        if global_mp.get("mode"):
            cfg["model_policy"]["mode"] = global_mp["mode"]
        if global_mp.get("default_model"):
            cfg["model_policy"]["default_model"] = global_mp["default_model"]
    if bool(global_mp.get("effort_locked", False)):
        cfg["model_policy"]["effort_locked"] = True
        if global_mp.get("reasoning_effort"):
            cfg["model_policy"]["reasoning_effort"] = global_mp["reasoning_effort"]
    if hard_lock_conflicts:
        cfg["_model_policy_conflicts"] = hard_lock_conflicts

    # Environment override for codex binary (used by mock testing and custom installs)
    env_bin = os.environ.get("CODEX_DEV_CODEX_BIN")
    if env_bin:
        cfg["codex_binary"] = env_bin

    cfg["sandbox_mode"] = validate_sandbox_mode(cfg.get("sandbox_mode"))
    return cfg


def resolve_codex_timeouts(
    config: dict[str, Any],
    *,
    explicit_timeout_sec: int | None = None,
    explicit_idle_timeout_sec: int | None = None,
    complexity: str | None = None,
    reasoning_effort: str | None = None,
) -> tuple[int, int]:
    """Resolve effective (total_timeout_sec, idle_timeout_sec) dynamically.

    - Explicit caller overrides always win.
    - Otherwise total timeout scales up using codex_timeout_by_effort and
      codex_timeout_by_complexity (e.g., high -> 1200s) so deep reasoning runs
      are not prematurely killed while still emitting events.
    - Idle timeout catches genuine hangs with zero output events (0 disables).
    """
    if explicit_timeout_sec is not None:
        total_timeout = max(1, int(explicit_timeout_sec))
    else:
        base_timeout = int(config.get("codex_timeout_sec", 600))
        candidates = [base_timeout]
        effort_map = config.get("codex_timeout_by_effort") or {}
        if reasoning_effort and isinstance(effort_map, dict) and reasoning_effort in effort_map:
            try:
                candidates.append(int(effort_map[reasoning_effort]))
            except (TypeError, ValueError):
                pass
        comp_map = config.get("codex_timeout_by_complexity") or {}
        if complexity and isinstance(comp_map, dict) and complexity in comp_map:
            try:
                candidates.append(int(comp_map[complexity]))
            except (TypeError, ValueError):
                pass
        total_timeout = max(1, max(candidates))

    if explicit_idle_timeout_sec is not None:
        idle_timeout = max(0, int(explicit_idle_timeout_sec))
    else:
        raw_idle = config.get("codex_idle_timeout_sec", 300)
        idle_timeout = max(0, int(raw_idle)) if raw_idle is not None else 0
        if idle_timeout > 0 and explicit_timeout_sec is not None:
            idle_timeout = min(idle_timeout, total_timeout)

    if idle_timeout > total_timeout:
        idle_timeout = total_timeout

    return total_timeout, idle_timeout


def ensure_default_global_config(
    home_dir: Path | None = None,
    codex_home: Path | None = None,
    overwrite: bool = False,
    discovered_models: list[dict[str, Any]] | None = None,
) -> Path:
    """Create ~/.codex-dev/config.json seeded from discovered models (or local Codex hints) if absent."""
    home = home_dir or get_codex_dev_home()
    home.mkdir(parents=True, exist_ok=True)
    cfg_path = home / "config.json"
    if cfg_path.exists() and not overwrite:
        return cfg_path

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    hints = read_local_codex_hints(codex_home)
    catalog = discovered_models or hints["cached_models"]
    slugs = [str(m.get("id") or m.get("slug") or "").strip() for m in catalog if isinstance(m, dict)]
    slugs = [s for s in slugs if s]
    default_model = next(
        (str(m.get("id") or m.get("slug") or "").strip() for m in catalog if isinstance(m, dict) and m.get("is_default")),
        None,
    ) or hints["default_model"]

    if default_model and default_model not in slugs:
        slugs.append(default_model)

    if slugs:
        cfg["model_policy"]["authorized_models"] = slugs
        chosen_default = default_model if default_model in slugs else slugs[0]
        high_model = slugs[1] if (len(slugs) > 1 and slugs[0] == chosen_default) else slugs[0]
        cfg["model_policy"]["default_model"] = chosen_default
        cfg["model_policy"]["complexity_routing"] = {"low": chosen_default, "medium": chosen_default, "high": high_model}
        cfg["model_policy"]["escalation_order"] = list(dict.fromkeys([chosen_default, high_model]))

    if hints["default_effort"]:
        raw_effort = str(hints["default_effort"]).strip().lower()
        if raw_effort in ("low", "medium", "high", "xhigh"):
            cfg["model_policy"]["reasoning_effort"] = raw_effort
        elif raw_effort in ("max", "ultra"):
            cfg["model_policy"]["reasoning_effort"] = "high"
    if hints.get("codex_cli_path"):
        cfg["codex_binary"] = hints["codex_cli_path"]

    tmp_path = home / f".config.json.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, cfg_path)
    return cfg_path


ALLOWED_MODEL_POLICY_UPDATE_KEYS = frozenset(
    {
        "mode",
        "default_model",
        "locked",
        "allow_escalation",
        "reasoning_effort",
        "effort_locked",
        "authorized_models",
        "complexity_routing",
        "escalation_order",
    }
)


def update_global_model_policy_file(home_dir: Path, policy_updates: dict[str, Any]) -> dict[str, Any]:
    """Atomically update ONLY allowed `model_policy` fields in `~/.codex-dev/config.json`."""
    bad = sorted(k for k in policy_updates if k not in ALLOWED_MODEL_POLICY_UPDATE_KEYS)
    if bad:
        raise ValueError(f"Disallowed model_policy key(s): {', '.join(bad)}")

    home = home_dir.expanduser().resolve()
    home.mkdir(parents=True, exist_ok=True)
    cfg_path = home / "config.json"
    with (home / ".config.lock").open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            cfg = (
                json.loads(cfg_path.read_text(encoding="utf-8"))
                if cfg_path.is_file()
                else copy.deepcopy(DEFAULT_CONFIG)
            )
            if not isinstance(cfg, dict):
                cfg = copy.deepcopy(DEFAULT_CONFIG)
            merged = copy.deepcopy(DEFAULT_CONFIG["model_policy"])
            if isinstance(cfg.get("model_policy"), dict):
                merged.update(cfg["model_policy"])
            merged.update(copy.deepcopy(policy_updates))
            cfg["model_policy"] = merged
            cfg["sandbox_mode"] = validate_sandbox_mode(cfg.get("sandbox_mode", ENFORCED_SANDBOX_MODE))

            tmp = home / f".config.json.tmp.{os.getpid()}.{secrets.token_hex(4)}"
            try:
                with tmp.open("w", encoding="utf-8") as fh:
                    json.dump(cfg, fh, indent=2, ensure_ascii=False)
                    fh.write("\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, cfg_path)
            except Exception:
                with contextlib.suppress(OSError):
                    tmp.unlink()
                raise
            return merged
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
