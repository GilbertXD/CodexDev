"""Model policy validation, selection, locking, escalation, effort routing, and token tracking."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any


class InvalidModelError(ValueError):
    """Raised when an unverified/unauthorized model ID or disallowed reasoning effort is requested."""


VALID_COMPLEXITIES = {"low", "medium", "high"}
COMPLEXITY_RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2}
VALID_MODES = {"auto", "manual"}
ALLOWED_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
DISALLOWED_EFFORTS: frozenset[str] = frozenset({"max", "ultra"})
DEFAULT_EFFORT_BY_COMPLEXITY: dict[str, str] = {
    "low": "low",
    "medium": "medium",
    "high": "high",
}

EXECUTION_MODE_BUILD = "build"
EXECUTION_MODE_VERIFY_REPAIR = "verify_repair"
EXECUTION_MODE_REVIEW_REPAIR = "review_repair"
EXECUTION_MODE_REPLAN = "replan"
EXECUTION_MODE_RETRY = "retry"

VALID_EXECUTION_MODES: frozenset[str] = frozenset(
    {
        EXECUTION_MODE_BUILD,
        EXECUTION_MODE_VERIFY_REPAIR,
        EXECUTION_MODE_REVIEW_REPAIR,
        EXECUTION_MODE_REPLAN,
        EXECUTION_MODE_RETRY,
    }
)


@dataclass(frozen=True)
class ModelSelection:
    model: str
    mode: str  # "auto" | "manual"
    locked: bool
    reason: str
    escalated_from: str | None = None
    reasoning_effort: str | None = None
    effort_escalated_from: str | None = None
    effort_locked: bool = False


@dataclass(frozen=True)
class ExecutionPlan:
    execution_mode: str  # build | verify_repair | review_repair | replan | retry
    session_strategy: str  # new | resume
    resume_session_id: str | None
    selection: ModelSelection
    fallback_note: str | None = None


def _catalog_entry(model_id: str | None, catalog: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    if not isinstance(model_id, str) or not model_id.strip() or not catalog:
        return None
    target = model_id.strip()
    for item in catalog:
        if isinstance(item, dict) and str(item.get("id") or item.get("slug") or "").strip() == target:
            return item
    return None


def _catalog_default_id(catalog: list[dict[str, Any]] | None) -> str | None:
    if not catalog:
        return None
    for item in catalog:
        if isinstance(item, dict) and item.get("is_default"):
            mid = str(item.get("id") or item.get("slug") or "").strip()
            if mid:
                return mid
    for item in catalog:
        if isinstance(item, dict):
            mid = str(item.get("id") or item.get("slug") or "").strip()
            if mid:
                return mid
    return None


def get_authorized_models(
    config: dict[str, Any],
    catalog_models: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Return deduplicated selectable Builder model IDs (discovered catalog primary, static config fallback)."""
    if catalog_models:
        ids = list(
            dict.fromkeys(
                str(m.get("id") or m.get("slug") or "").strip()
                for m in catalog_models
                if isinstance(m, dict) and str(m.get("id") or m.get("slug") or "").strip()
            )
        )
        if ids:
            return ids
    policy = config.get("model_policy") or {}
    return list(
        dict.fromkeys(
            item.strip()
            for item in (policy.get("authorized_models") or [])
            if isinstance(item, str) and item.strip()
        )
    )


def _task_allowed_models(
    task_model_policy: dict[str, Any],
    config: dict[str, Any],
    catalog_models: list[dict[str, Any]] | None = None,
) -> list[str]:
    return list(
        dict.fromkeys(
            [
                *(m.strip() for m in (task_model_policy.get("authorized_models") or []) if isinstance(m, str) and m.strip()),
                *get_authorized_models(config, catalog_models=catalog_models),
            ]
        )
    )


def validate_model_id(
    model_id: str | None,
    config: dict[str, Any],
    *,
    catalog_models: list[dict[str, Any]] | None = None,
    allowed_override: list[str] | None = None,
) -> str:
    """Strictly validate that model_id is non-empty and available; never silently substitute."""
    if not isinstance(model_id, str) or not model_id.strip():
        raise InvalidModelError(
            "No Builder model specified. Run `codex-dev models --refresh` or configure model_policy."
        )
    candidate = model_id.strip()
    allowed = allowed_override if allowed_override else get_authorized_models(config, catalog_models=catalog_models)
    if not allowed:
        raise InvalidModelError(
            f"Cannot use model '{candidate}': no discovered or configured models are available."
        )
    if candidate not in allowed:
        raise InvalidModelError(
            f"Model '{candidate}' is not in the available model catalog: {', '.join(allowed)}."
        )
    return candidate


def _effort_rank(effort: str) -> int:
    try:
        return ALLOWED_EFFORTS.index(effort)
    except ValueError:
        return -1


def get_model_supported_efforts(
    model_id: str,
    cached_models: list[dict[str, Any]] | None = None,
) -> list[str] | None:
    """Return allowed efforts supported by model_id from discovered catalog.

    Three-state contract:
      - Non-empty list: explicitly supported allowed efforts
      - Empty list `[]`: source explicitly declared effort metadata, but none are allowed
      - `None`: capability unknown (model missing from catalog or source omitted effort metadata)
    """
    item = _catalog_entry(model_id, cached_models)
    if not item:
        return None
    if item.get("efforts_known") is False or item.get("supported_efforts") is None:
        return None
    if not isinstance(item.get("supported_efforts"), list):
        return None
    filtered = [
        str(e).strip().lower()
        for e in item["supported_efforts"]
        if isinstance(e, str) and str(e).strip().lower() in ALLOWED_EFFORTS
    ]
    return [e for e in ALLOWED_EFFORTS if e in filtered]


def _select_auto_model(
    config: dict[str, Any],
    complexity: str,
    *,
    authorized: list[str],
    cached_models: list[dict[str, Any]] | None = None,
) -> str | None:
    """Single source of truth for Auto-mode initial model selection (shared by preview, init, and scope promotion)."""
    policy = config.get("model_policy") or {}
    eff_complexity = complexity if complexity in VALID_COMPLEXITIES else "medium"
    routing = policy.get("complexity_routing") or {}
    routed = str(routing.get(eff_complexity) or "").strip() or None if isinstance(routing, dict) else None
    if routed and authorized and routed not in authorized:
        routed = None
    if routed:
        return routed

    persisted_model = str(policy.get("default_model") or "").strip() or None
    valid_def = persisted_model if (persisted_model and (not authorized or persisted_model in authorized)) else None
    cat_def = _catalog_default_id(cached_models)
    base_default = valid_def or cat_def or (authorized[0] if authorized else None)

    if eff_complexity == "high":
        cat_hi = next((m for m in authorized if m != base_default), base_default) if authorized else base_default
        return cat_hi or base_default
    return base_default


def _select_auto_route(
    config: dict[str, Any],
    complexity: str,
    *,
    authorized: list[str],
    cached_models: list[dict[str, Any]] | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Single source of truth for Auto-mode (model, reasoning_effort, clamp_note) selection."""
    policy = config.get("model_policy") or {}
    eff_complexity = complexity if complexity in VALID_COMPLEXITIES else "medium"
    chosen_model = _select_auto_model(config, eff_complexity, authorized=authorized, cached_models=cached_models)
    max_auto = _normalize_max_auto_effort(policy.get("max_auto_effort", "xhigh"))
    raw_effort_map = policy.get("effort_by_complexity")
    raw_tier_val = raw_effort_map.get(eff_complexity) if isinstance(raw_effort_map, dict) else None
    raw_effort = (
        raw_tier_val.strip().lower()
        if isinstance(raw_tier_val, str) and raw_tier_val.strip()
        else DEFAULT_EFFORT_BY_COMPLEXITY[eff_complexity]
    )
    if not chosen_model:
        eff_val, note = validate_reasoning_effort(raw_effort, max_effort=max_auto, clamp=True)
        return None, eff_val, note
    try:
        eff_val, note = validate_reasoning_effort(
            raw_effort,
            model_id=chosen_model,
            cached_models=cached_models,
            max_effort=max_auto,
            clamp=True,
        )
        return chosen_model, eff_val, note
    except InvalidModelError as exc:
        return chosen_model, None, str(exc)


def summarize_model_policy_state(
    config: dict[str, Any],
    catalog: dict[str, Any],
) -> dict[str, Any]:
    """Build Auto routing preview and policy health warnings (single source of truth in Python)."""
    models = list(catalog.get("models") or [])
    policy = config.get("model_policy") or {}
    mode = str(policy.get("mode") or "auto").strip().lower()
    locked = bool(policy.get("locked", False))
    effort_locked = bool(policy.get("effort_locked", False))
    default_model = str(policy.get("default_model") or "").strip() or None
    reasoning_effort = str(policy.get("reasoning_effort") or "medium").strip().lower()
    selectable = get_authorized_models(config, catalog_models=models)
    catalog_ids = {str(m.get("id") or m.get("slug") or "").strip() for m in models if isinstance(m, dict)}
    routing = policy.get("complexity_routing") or {}

    auto_preview: dict[str, dict[str, Any]] = {}
    for tier in ("low", "medium", "high"):
        chosen_m, chosen_e, _ = _select_auto_route(config, tier, authorized=selectable, cached_models=models)
        sup = get_model_supported_efforts(chosen_m, models) if chosen_m else None
        auto_preview[tier] = {
            "model": chosen_m,
            "effort": chosen_e,
            "efforts_known": (sup is not None) if chosen_m else False,
        }

    warnings: list[str] = []
    conflicts = [str(c) for c in (config.get("_model_policy_conflicts") or []) if str(c).strip()]
    warnings.extend(conflicts)
    stale_models: list[str] = []
    locked_missing = False
    effort_unsupported = False
    effort_unknown = False

    if catalog.get("status") in {"error", "stale_error", "fallback"} and catalog.get("last_error"):
        warnings.append(str(catalog["last_error"]))
    if catalog_ids:
        if default_model and default_model not in catalog_ids:
            stale_models.append(default_model)
            if locked or mode == "manual":
                locked_missing = True
                warnings.append(
                    f"Locked/selected model '{default_model}' is missing from the discovered catalog and will NOT be silently replaced."
                )
        for tier in ("low", "medium", "high"):
            rm = str(routing.get(tier) or "").strip() if isinstance(routing, dict) else ""
            if rm and rm not in catalog_ids and rm not in stale_models:
                stale_models.append(rm)
        if (mode == "manual" or effort_locked) and default_model and default_model in catalog_ids:
            sup = get_model_supported_efforts(default_model, models)
            if sup is None:
                effort_unknown = True
                warnings.append(
                    f"Model '{default_model}' does not advertise supported reasoning efforts; effort capability is unverified."
                )
            elif reasoning_effort not in ALLOWED_EFFORTS or reasoning_effort not in sup:
                effort_unsupported = True
                warnings.append(f"Configured reasoning_effort '{reasoning_effort}' is unsupported for '{default_model}'.")
    elif locked or mode == "manual":
        locked_missing = bool(default_model)
        if locked_missing:
            warnings.append(
                f"Locked/selected model '{default_model}' cannot be verified because no discovered catalog is available."
            )

    return {
        "auto_preview": auto_preview,
        "health": {
            "healthy": (
                not locked_missing
                and not effort_unsupported
                and not conflicts
                and catalog.get("status") != "error"
            ),
            "locked_model_missing": locked_missing,
            "locked_effort_unsupported": effort_unsupported,
            "effort_capability_unknown": effort_unknown,
            "conflicts": conflicts,
            "stale_models": stale_models,
            "warnings": warnings,
        },
    }


def build_model_config_snapshot(
    config: dict[str, Any],
    catalog: dict[str, Any],
) -> dict[str, Any]:
    """Build canonical model_config snapshot consumed by CLI, MCP Server, and Sidebar UI."""
    models = list(catalog.get("models") or [])
    policy = config.get("model_policy") or {}
    summary = summarize_model_policy_state(config, catalog)
    mode = "manual" if str(policy.get("mode") or "auto").strip().lower() == "manual" else "auto"
    default_model = str(policy.get("default_model") or "").strip() or None
    reasoning_effort = str(policy.get("reasoning_effort") or "medium").strip().lower()
    source_updated_at = catalog.get("source_updated_at") or catalog.get("fetched_at")
    return {
        "catalog_source": str(catalog.get("source") or "none"),
        "catalog_status": str(catalog.get("status") or ("ok" if models else "empty")),
        "source_updated_at": source_updated_at,
        "fetched_at": source_updated_at,
        "attempted_at": catalog.get("attempted_at"),
        "stale_catalog": bool(catalog.get("stale_catalog", False)),
        "last_error": catalog.get("last_error"),
        "models": models,
        "policy": {
            "mode": mode,
            "default_model": default_model,
            "locked": bool(policy.get("locked", False)),
            "reasoning_effort": reasoning_effort,
            "effort_locked": bool(policy.get("effort_locked", False)),
        },
        "auto_preview": summary["auto_preview"],
        "health": summary["health"],
        "warnings": list(summary["health"]["warnings"]),
        "locked_model_missing": bool(summary["health"]["locked_model_missing"]),
    }


def validate_global_model_policy_update(
    config: dict[str, Any],
    catalog_models: list[dict[str, Any]] | None,
    *,
    mode: str,
    default_model: str | None = None,
    locked: bool | None = None,
    reasoning_effort: str | None = None,
    effort_locked: bool | None = None,
) -> dict[str, Any]:
    """Validate and construct the `model_policy` dict to persist in global `~/.codex-dev/config.json`."""
    eff_mode = str(mode or "").strip().lower()
    if eff_mode not in VALID_MODES:
        raise InvalidModelError(f"Invalid model policy mode '{mode}'; expected 'auto' or 'manual'.")
    selectable = get_authorized_models(config, catalog_models=catalog_models)
    cur = config.get("model_policy") or {}

    if eff_mode == "manual":
        cand_m = (default_model or "").strip() or str(cur.get("default_model") or _catalog_default_id(catalog_models) or "").strip()
        chosen_m = validate_model_id(cand_m, config, catalog_models=catalog_models)
        entry = _catalog_entry(chosen_m, catalog_models)
        cand_e = (reasoning_effort or "").strip().lower() or str((entry or {}).get("default_reasoning_effort") or "medium")
        chosen_e, _ = validate_reasoning_effort(cand_e, model_id=chosen_m, cached_models=catalog_models, clamp=False)
        eff_locked = True if locked is None else bool(locked)
        out: dict[str, Any] = {
            "mode": "manual",
            "default_model": chosen_m,
            "locked": eff_locked,
            "allow_escalation": not eff_locked,
            "reasoning_effort": chosen_e,
            "effort_locked": False if effort_locked is None else bool(effort_locked),
        }
        if selectable:
            out["authorized_models"] = selectable
        return out

    cat_def = _catalog_default_id(catalog_models) or (selectable[0] if selectable else cur.get("default_model"))
    chosen_def = (
        default_model.strip()
        if isinstance(default_model, str) and default_model.strip() and (not selectable or default_model.strip() in selectable)
        else (str(cur.get("default_model") or "").strip() if str(cur.get("default_model") or "").strip() in selectable else cat_def)
    )
    if reasoning_effort and reasoning_effort.strip():
        chosen_e, _ = validate_reasoning_effort(reasoning_effort, model_id=chosen_def, cached_models=catalog_models, clamp=False)
    else:
        cur_e = str(cur.get("reasoning_effort") or "medium").strip().lower()
        chosen_e = cur_e if cur_e in ALLOWED_EFFORTS else "medium"
    eff_locked_auto = False if locked is None else bool(locked)
    eff_effort_locked_auto = False if effort_locked is None else bool(effort_locked)
    out = {
        "mode": "auto",
        "default_model": chosen_def,
        "locked": eff_locked_auto,
        "allow_escalation": not eff_locked_auto,
        "reasoning_effort": chosen_e,
        "effort_locked": eff_effort_locked_auto,
    }
    if selectable:
        out["authorized_models"] = selectable
        cur_esc = [m for m in (cur.get("escalation_order") or []) if m in selectable]
        if not cur_esc and chosen_def:
            hi = selectable[1] if (len(selectable) > 1 and selectable[0] == chosen_def) else selectable[0]
            out["escalation_order"] = list(dict.fromkeys([chosen_def, hi]))
    return out


def _normalize_max_auto_effort(raw_max: Any) -> str:
    if isinstance(raw_max, str):
        val = raw_max.strip().lower()
        if val in ALLOWED_EFFORTS:
            return val
        if val in DISALLOWED_EFFORTS:
            return "xhigh"
    return "xhigh"


def _normalize_effort_order(raw_order: Any, max_auto_effort: str) -> list[str]:
    cap_rank = _effort_rank(max_auto_effort)
    seen: set[str] = set()
    out: list[str] = []
    if isinstance(raw_order, list):
        for item in raw_order:
            if not isinstance(item, str):
                continue
            val = item.strip().lower()
            if val in ALLOWED_EFFORTS and _effort_rank(val) <= cap_rank and val not in seen:
                seen.add(val)
                out.append(val)
    if not out:
        out = [e for e in ALLOWED_EFFORTS if _effort_rank(e) <= cap_rank]
    return out


def validate_reasoning_effort(
    effort: str | None,
    *,
    model_id: str | None = None,
    cached_models: list[dict[str, Any]] | None = None,
    max_effort: str | None = None,
    clamp: bool = False,
) -> tuple[str, str | None]:
    """Validate (and optionally clamp in auto mode) reasoning effort.

    `max` and `ultra` are permanently disabled. Explicit requests always raise InvalidModelError.
    """
    if not isinstance(effort, str) or not effort.strip():
        raise InvalidModelError(
            f"Reasoning effort must be one of: {', '.join(ALLOWED_EFFORTS)}."
        )
    cand = effort.strip().lower()
    note_parts: list[str] = []

    if cand in DISALLOWED_EFFORTS:
        if not clamp:
            raise InvalidModelError(
                f"Reasoning effort '{cand}' is permanently disabled in Codex Dev "
                f"(disallowed: {', '.join(sorted(DISALLOWED_EFFORTS))}; "
                f"allowed: {', '.join(ALLOWED_EFFORTS)})."
            )
        clamped = _normalize_max_auto_effort(max_effort)
        note_parts.append(f"clamped disabled effort '{cand}' to '{clamped}'")
        cand = clamped

    if cand not in ALLOWED_EFFORTS:
        raise InvalidModelError(
            f"Invalid reasoning effort '{cand}'. Allowed efforts: {', '.join(ALLOWED_EFFORTS)} "
            f"(permanently disabled: {', '.join(sorted(DISALLOWED_EFFORTS))})."
        )

    if max_effort is not None and clamp:
        cap = _normalize_max_auto_effort(max_effort)
        if _effort_rank(cand) > _effort_rank(cap):
            note_parts.append(f"capped effort '{cand}' at max_auto_effort='{cap}'")
            cand = cap

    supported = get_model_supported_efforts(model_id, cached_models) if model_id else None
    if supported is not None:
        if not supported:
            raise InvalidModelError(
                f"Model '{model_id}' does not support any allowed reasoning effort "
                f"(allowed: {', '.join(ALLOWED_EFFORTS)}; permanently disabled: {', '.join(sorted(DISALLOWED_EFFORTS))})."
            )
        if cand not in supported:
            if not clamp:
                raise InvalidModelError(
                    f"Reasoning effort '{cand}' is not supported by model '{model_id}' "
                    f"(supported allowed efforts: {', '.join(supported)})."
                )
            # Clamp downward to highest supported effort <= cand, else lowest supported
            lower = [e for e in supported if _effort_rank(e) <= _effort_rank(cand)]
            fallback = lower[-1] if lower else supported[0]
            note_parts.append(f"clamped unsupported effort '{cand}' for '{model_id}' to '{fallback}'")
            cand = fallback

    return cand, ("; ".join(note_parts) if note_parts else None)


def resolve_task_model_policy(
    config: dict[str, Any],
    *,
    mode: str | None = None,
    requested_model: str | None = None,
    locked: bool | None = None,
    complexity: str = "medium",
    reasoning_effort: str | None = None,
    lock_effort: bool | None = None,
    cached_models: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build and validate a task-level 2D (model, reasoning_effort) policy snapshot.

    Three independent dimensions:
      - `mode` (`auto` | `manual`): decides initial model selection only.
      - `locked` (Model Lock): controls whether subsequent model changes/escalation are permitted.
      - `effort_locked` (Effort Lock): controls whether subsequent effort changes/escalation are permitted.

    Precedence:
      Global human hard lock > Current conversation explicit args > Sidebar global default > Auto routing.
    """
    conflicts = [str(c) for c in (config.get("_model_policy_conflicts") or []) if str(c).strip()]
    if conflicts:
        raise InvalidModelError("Model policy configuration conflict: " + "; ".join(conflicts))

    policy = config.get("model_policy") or {}
    eff_complexity = complexity if complexity in VALID_COMPLEXITIES else "medium"
    authorized = get_authorized_models(config, catalog_models=cached_models)

    persisted_mode = str(policy.get("mode") or "auto").strip().lower()
    persisted_model_locked = bool(policy.get("locked", False))
    persisted_effort_locked = bool(policy.get("effort_locked", False))
    persisted_model = str(policy.get("default_model") or "").strip() or None
    persisted_effort = str(policy.get("reasoning_effort") or "").strip().lower() or None
    req_model = requested_model.strip() if isinstance(requested_model, str) and requested_model.strip() else None
    req_effort = reasoning_effort.strip().lower() if isinstance(reasoning_effort, str) and reasoning_effort.strip() else None

    auto_routed_effort: str | None = None
    auto_routed_note: str | None = None

    # 1) Model dimension (Global hard lock > Conversation explicit > Sidebar default > Auto route)
    if persisted_model_locked:
        if not persisted_model:
            raise InvalidModelError("Builder model is locked in user config, but default_model is empty.")
        if mode is not None and mode != persisted_mode:
            raise InvalidModelError(
                f"Builder model is manually locked to '{persisted_model}' (mode='{persisted_mode}'); cannot override mode to '{mode}'."
            )
        if locked is False:
            raise InvalidModelError(f"Builder model is manually locked to '{persisted_model}'; Planner cannot unlock it.")
        if req_model and req_model != persisted_model:
            raise InvalidModelError(
                f"Builder model is manually locked to '{persisted_model}'; Planner cannot override it to '{req_model}'."
            )
        eff_mode, eff_locked, allow_escalation = "manual", True, False
        chosen = validate_model_id(persisted_model, config, catalog_models=cached_models)
        reason = f"User-locked manual model '{chosen}' enforced for entire task."
    elif req_model is not None:
        eff_mode = "manual" if mode is None else mode
        if eff_mode not in VALID_MODES:
            raise InvalidModelError(f"Invalid model policy mode '{eff_mode}'; expected 'auto' or 'manual'.")
        # Explicit chat model defaults to locked; user explicitly passing --no-lock-model (locked=False) unlocks it.
        eff_locked = True if locked is None else bool(locked)
        allow_escalation = not eff_locked
        chosen = validate_model_id(req_model, config, catalog_models=cached_models)
        reason = (
            f"Manual model '{chosen}' locked for entire task."
            if eff_locked
            else f"Manual model '{chosen}' selected (escalation allowed)."
        )
    else:
        eff_mode = mode if mode is not None else persisted_mode
        if eff_mode not in VALID_MODES:
            raise InvalidModelError(f"Invalid model policy mode '{eff_mode}'; expected 'auto' or 'manual'.")
        # Inherit sidebar/global lock state verbatim; NEVER force-lock an explicitly unlocked Manual default.
        eff_locked = bool(policy.get("locked", False)) if locked is None else bool(locked)
        allow_escalation = (not eff_locked) if locked is not None else (bool(policy.get("allow_escalation", True)) and not eff_locked)

        if eff_mode == "manual":
            chosen = validate_model_id(persisted_model, config, catalog_models=cached_models)
            reason = (
                f"Manual model '{chosen}' locked for entire task."
                if eff_locked
                else f"Manual model '{chosen}' inherited from sidebar (escalation allowed)."
            )
        else:
            auto_m, auto_routed_effort, auto_routed_note = _select_auto_route(
                config, eff_complexity, authorized=authorized, cached_models=cached_models
            )
            chosen = validate_model_id(auto_m, config, catalog_models=cached_models)
            reason = f"Auto-selected verified model '{chosen}' for complexity='{eff_complexity}'."

    raw_esc_order = policy.get("escalation_order") or []
    escalation_order = [m for m in raw_esc_order if isinstance(m, str) and m in authorized]
    if chosen not in escalation_order and chosen in authorized:
        escalation_order.insert(0, chosen)
    if allow_escalation and not raw_esc_order and len(authorized) >= 2:
        for m in authorized:
            if m not in escalation_order:
                escalation_order.append(m)
                if len(escalation_order) >= 3:
                    break

    max_auto_effort = _normalize_max_auto_effort(policy.get("max_auto_effort", "xhigh"))
    effort_escalation_order = _normalize_effort_order(policy.get("effort_escalation_order"), max_auto_effort)

    raw_effort_map = policy.get("effort_by_complexity")
    effort_by_complexity: dict[str, str] = {}
    for tier, default_val in DEFAULT_EFFORT_BY_COMPLEXITY.items():
        raw_tier_val = raw_effort_map.get(tier) if isinstance(raw_effort_map, dict) else None
        if isinstance(raw_tier_val, str) and raw_tier_val.strip():
            effort_by_complexity[tier], _ = validate_reasoning_effort(raw_tier_val, max_effort=max_auto_effort, clamp=True)
        else:
            effort_by_complexity[tier] = default_val

    # 2) Effort dimension (independent of mode/model-lock; Global hard lock > Conversation explicit > Sidebar/Auto)
    if persisted_effort_locked:
        if not persisted_effort:
            raise InvalidModelError("Builder reasoning_effort is locked in user config, but empty.")
        if lock_effort is False:
            raise InvalidModelError(f"Builder reasoning_effort is manually locked to '{persisted_effort}'; Planner cannot unlock it.")
        if req_effort is not None and req_effort != persisted_effort:
            raise InvalidModelError(
                f"Builder reasoning_effort is manually locked to '{persisted_effort}'; Planner cannot override it to '{req_effort}'."
            )
        chosen_effort, _ = validate_reasoning_effort(persisted_effort, model_id=chosen, cached_models=cached_models, clamp=False)
        eff_effort_locked = True
        effort_reason = f"user-locked reasoning_effort='{chosen_effort}'"
    elif req_effort is not None:
        chosen_effort, _ = validate_reasoning_effort(req_effort, model_id=chosen, cached_models=cached_models, clamp=False)
        eff_effort_locked = True if lock_effort is None else bool(lock_effort)
        effort_reason = f"explicit reasoning_effort='{chosen_effort}'" + (" (locked)" if eff_effort_locked else " (escalation allowed)")
    else:
        eff_effort_locked = bool(policy.get("effort_locked", False)) if lock_effort is None else bool(lock_effort)
        if eff_mode == "auto" and not eff_effort_locked:
            if auto_routed_effort is not None:
                chosen_effort, clamp_note = auto_routed_effort, auto_routed_note
            else:
                cand_effort = effort_by_complexity.get(eff_complexity) or str(policy.get("reasoning_effort") or "medium")
                chosen_effort, clamp_note = validate_reasoning_effort(
                    cand_effort, model_id=chosen, cached_models=cached_models, max_effort=max_auto_effort, clamp=True
                )
            effort_reason = f"effort='{chosen_effort}' for complexity='{eff_complexity}'"
            if clamp_note:
                effort_reason += f" ({clamp_note})"
        else:
            entry = _catalog_entry(chosen, cached_models)
            cand_effort = (
                persisted_effort
                or (str((entry or {}).get("default_reasoning_effort") or "").strip().lower() or None)
                or "medium"
            )
            chosen_effort, _ = validate_reasoning_effort(
                cand_effort,
                model_id=chosen,
                cached_models=cached_models,
                clamp=False,
            )
            effort_reason = f"effort='{chosen_effort}'" + (" (locked)" if eff_effort_locked else "")

    full_reason = f"{reason} [{effort_reason}]"

    reviewer_cfg = config.get("reviewer") or {}
    reviewer_routing_supported = bool(reviewer_cfg.get("routing_supported", False))
    reviewer_model = (
        reviewer_cfg.get("model")
        if reviewer_routing_supported and reviewer_cfg.get("model")
        else "inherit_session"
    )

    return {
        "mode": eff_mode,
        "locked": eff_locked,
        "allow_escalation": allow_escalation,
        "complexity": eff_complexity,
        "initial_model": chosen,
        "current_model": chosen,
        "authorized_models": authorized,
        "escalation_order": escalation_order,
        "initial_reasoning_effort": chosen_effort,
        "current_reasoning_effort": chosen_effort,
        "reasoning_effort": chosen_effort,
        "effort_locked": eff_effort_locked,
        "effort_by_complexity": effort_by_complexity,
        "effort_escalation_order": effort_escalation_order,
        "max_auto_effort": max_auto_effort,
        "initial_reason": full_reason,
        "reviewer_mode": "explicit" if reviewer_routing_supported and reviewer_cfg.get("model") else "inherit_session",
        "reviewer_model": reviewer_model,
        "reviewer_routing_supported": reviewer_routing_supported,
    }


def select_model_for_round(
    task_model_policy: dict[str, Any],
    config: dict[str, Any],
    *,
    repair_round: int,
    override_model: str | None = None,
    override_effort: str | None = None,
    escalate: bool = False,
    escalation_reason: str | None = None,
    failure_category: str | None = None,
    cached_models: list[dict[str, Any]] | None = None,
) -> ModelSelection:
    """Select and validate the Builder (model, reasoning_effort) pair for an execution/repair round."""
    mode = str(task_model_policy.get("mode") or "auto")
    locked = bool(task_model_policy.get("locked", False))
    allow_escalation = bool(task_model_policy.get("allow_escalation", True)) and not locked
    current = str(task_model_policy.get("current_model") or task_model_policy.get("initial_model") or "")
    current_effort_raw = str(
        task_model_policy.get("current_reasoning_effort")
        or task_model_policy.get("reasoning_effort")
        or "medium"
    )
    effort_locked = bool(task_model_policy.get("effort_locked", False))
    max_auto_effort = _normalize_max_auto_effort(task_model_policy.get("max_auto_effort", "xhigh"))
    effort_order = _normalize_effort_order(task_model_policy.get("effort_escalation_order"), max_auto_effort)

    task_allowed = _task_allowed_models(task_model_policy, config, cached_models)
    validated_current = validate_model_id(current, config, allowed_override=task_allowed or None)
    validated_current_effort, _ = validate_reasoning_effort(
        current_effort_raw,
        model_id=validated_current,
        cached_models=cached_models,
        max_effort=None if effort_locked else max_auto_effort,
        clamp=not effort_locked,
    )

    chosen_model = validated_current
    chosen_mode = mode
    model_escalated_from: str | None = None
    reason_parts: list[str] = []

    if override_model:
        validated = validate_model_id(override_model, config, allowed_override=task_allowed or None)
        if locked and validated != validated_current:
            raise InvalidModelError(
                f"Task model is locked to '{validated_current}'. Unlock or start a new task to change to '{validated}'."
            )
        chosen_model = validated
        chosen_mode = "manual"
        if validated != validated_current:
            model_escalated_from = validated_current
        reason_parts.append(f"Explicit per-round model override to '{validated}'.")
    elif escalate and repair_round > 0 and allow_escalation:
        nxt = _next_model(
            validated_current,
            task_model_policy,
            config,
            cached_models=cached_models,
            required_effort=validated_current_effort if effort_locked else None,
        )
        if nxt:
            chosen_model = nxt
            model_escalated_from = validated_current
            reason_parts.append(
                escalation_reason
                or f"Auto-escalated model from '{validated_current}' to '{chosen_model}' for repair round {repair_round}."
            )

    chosen_effort = validated_current_effort
    effort_escalated_from: str | None = None

    if override_effort is not None:
        validated_eff, _ = validate_reasoning_effort(
            override_effort,
            model_id=chosen_model,
            cached_models=cached_models,
            clamp=False,
        )
        if effort_locked and validated_eff != validated_current_effort:
            raise InvalidModelError(
                f"Task reasoning effort is locked to '{validated_current_effort}'. "
                f"Unlock or start a new task to change to '{validated_eff}'."
            )
        if validated_eff != validated_current_effort:
            effort_escalated_from = validated_current_effort
        chosen_effort = validated_eff
        reason_parts.append(f"Explicit per-round reasoning_effort override to '{chosen_effort}'.")
    else:
        # Strict validation when effort_locked=True (never auto-adjust locked effort); clamp only when unlocked
        chosen_effort, clamp_note = validate_reasoning_effort(
            validated_current_effort,
            model_id=chosen_model,
            cached_models=cached_models,
            max_effort=None if effort_locked else max_auto_effort,
            clamp=not effort_locked,
        )
        if clamp_note:
            reason_parts.append(clamp_note)

        # Dynamic effort escalation on repair rounds when model did not escalate
        # and failure was NOT a straightforward review_failure.
        should_escalate_effort = (
            escalate
            and repair_round > 0
            and not effort_locked
            and model_escalated_from is None
            and failure_category != "review_failure"
        )
        if should_escalate_effort:
            next_effort = _next_effort(chosen_effort, chosen_model, effort_order, cached_models)
            if next_effort:
                effort_escalated_from = chosen_effort
                chosen_effort = next_effort
                reason_parts.append(
                    f"Auto-escalated reasoning_effort from '{effort_escalated_from}' to '{chosen_effort}' "
                    f"for repair round {repair_round} (failure={failure_category or 'unspecified'})."
                )

    if not reason_parts:
        if repair_round == 0:
            reason_parts.append(
                str(
                    task_model_policy.get("initial_reason")
                    or f"Selected '{chosen_model}' (effort='{chosen_effort}') for initial build round."
                )
            )
        elif locked:
            reason_parts.append(
                f"Retaining locked model '{chosen_model}' (effort='{chosen_effort}') for repair round {repair_round}."
            )
        elif failure_category == "review_failure":
            reason_parts.append(
                f"Retaining verified model '{chosen_model}' and effort='{chosen_effort}' for targeted review repair round {repair_round}."
            )
        else:
            reason_parts.append(
                f"Retaining verified model '{chosen_model}' (effort='{chosen_effort}') for repair round {repair_round}."
            )

    return ModelSelection(
        model=chosen_model,
        mode=chosen_mode,
        locked=locked,
        reason=" ".join(reason_parts),
        escalated_from=model_escalated_from,
        reasoning_effort=chosen_effort,
        effort_escalated_from=effort_escalated_from,
        effort_locked=effort_locked,
    )


def _classify_target_layer(path: str) -> str:
    p = path.strip().lower()
    if "migration" in p or p.endswith(".sql") or p.endswith("schema.prisma"):
        return "migration"
    if (
        p.startswith("tests/")
        or "/tests/" in p
        or "/test/" in p
        or "/__tests__/" in p
        or p.endswith("_test.go")
        or p.endswith("_test.py")
        or p.endswith("_test.rs")
        or ".test." in p
        or ".spec." in p
        or p.split("/")[-1].startswith("test_")
    ):
        return "tests"
    if p.endswith(".md") or p.startswith("docs/") or "/docs/" in p:
        return "docs"
    base = p.split("/")[-1]
    if (
        base.startswith("dockerfile")
        or base.startswith("docker-compose")
        or base.startswith(".env")
        or base in {"makefile", "pyproject.toml", "package.json", "go.mod", "cargo.toml"}
        or p.startswith("configs/")
        or "/configs/" in p
        or base.endswith((".yaml", ".yml", ".toml"))
    ):
        return "config_deploy"
    return "source"


def assess_plan_complexity(
    contract: dict[str, Any] | None,
    *,
    high_target_files: int = 8,
    high_criteria: int = 6,
) -> tuple[str, list[str]]:
    """Deterministically estimate minimum complexity tier from a locked PLAN.md contract."""
    if not isinstance(contract, dict):
        return ("low", [])
    target_files = [str(f).strip() for f in (contract.get("target_files") or []) if str(f).strip()]
    criteria = [str(c).strip() for c in (contract.get("acceptance_criteria") or []) if str(c).strip()]
    layers = {_classify_target_layer(f) for f in target_files}

    reasons: list[str] = []
    if len(target_files) >= max(1, int(high_target_files)):
        reasons.append(f"{len(target_files)} target files (>= {int(high_target_files)})")
    if len(criteria) >= max(1, int(high_criteria)) and len(target_files) >= 4:
        reasons.append(f"{len(criteria)} acceptance criteria across {len(target_files)} target files")
    if {"migration", "source", "tests"}.issubset(layers):
        reasons.append("cross-layer scope spanning database migrations, source code, and tests")
    if reasons:
        return ("high", reasons)

    med_reasons: list[str] = []
    if len(target_files) >= 4:
        med_reasons.append(f"{len(target_files)} target files")
    if {"source", "tests"}.issubset(layers) and len(criteria) >= 3:
        med_reasons.append(f"source + tests with {len(criteria)} acceptance criteria")
    if med_reasons:
        return ("medium", med_reasons)

    return ("low", [])


def promote_policy_for_plan_scope(
    task_model_policy: dict[str, Any],
    config: dict[str, Any],
    contract: dict[str, Any] | None,
    *,
    cached_models: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Promote auto-routed task complexity/model/effort upward when locked PLAN.md scope warrants it.

    Strictly preserves manual mode, locked models, locked efforts, and authorized_models validation.
    Never downgrades complexity.
    """
    policy_cfg = config.get("model_policy") or {}
    if not bool(policy_cfg.get("auto_promote_by_plan_scope", True)):
        return {"promoted": False}
    if str(task_model_policy.get("mode") or "auto") != "auto":
        return {"promoted": False}
    if bool(task_model_policy.get("locked", False)):
        return {"promoted": False}

    cur_comp = str(task_model_policy.get("complexity") or "medium")
    if cur_comp not in COMPLEXITY_RANK:
        cur_comp = "medium"

    high_tf = int(policy_cfg.get("plan_scope_high_target_files", 8))
    high_ac = int(policy_cfg.get("plan_scope_high_criteria", 6))
    recommended, reasons = assess_plan_complexity(
        contract,
        high_target_files=high_tf,
        high_criteria=high_ac,
    )
    if COMPLEXITY_RANK.get(recommended, 0) <= COMPLEXITY_RANK[cur_comp]:
        return {"promoted": False}

    authorized = _task_allowed_models(task_model_policy, config, cached_models)
    old_model = str(task_model_policy.get("current_model") or task_model_policy.get("initial_model") or "")
    routed_model = _select_auto_model(config, recommended, authorized=authorized, cached_models=cached_models)
    cand_model = routed_model or old_model or policy_cfg.get("default_model") or (authorized[0] if authorized else None)
    new_model = validate_model_id(cand_model, config, allowed_override=authorized or None)

    old_effort = str(
        task_model_policy.get("current_reasoning_effort")
        or task_model_policy.get("reasoning_effort")
        or "medium"
    )
    effort_locked = bool(task_model_policy.get("effort_locked", False))
    max_auto_effort = _normalize_max_auto_effort(task_model_policy.get("max_auto_effort", "xhigh"))
    effort_map = task_model_policy.get("effort_by_complexity") or DEFAULT_EFFORT_BY_COMPLEXITY

    if effort_locked:
        # Strict validation: never auto-adjust locked effort; refuse promoting to an incompatible model
        sup_new = get_model_supported_efforts(new_model, cached_models)
        if sup_new is not None and old_effort not in sup_new:
            return {"promoted": False}
        new_effort = old_effort
    else:
        cand_effort = str(effort_map.get(recommended) or old_effort)
        validated_effort, _ = validate_reasoning_effort(
            cand_effort,
            model_id=new_model,
            cached_models=cached_models,
            max_effort=max_auto_effort,
            clamp=True,
        )
        # Never downgrade effort when promoting scope
        new_effort = (
            validated_effort
            if _effort_rank(validated_effort) >= _effort_rank(old_effort)
            else old_effort
        )

    reason_text = (
        f"Auto-promoted complexity from '{cur_comp}' to '{recommended}' based on PLAN.md scope "
        f"({'; '.join(reasons)}): model '{old_model}' -> '{new_model}', effort '{old_effort}' -> '{new_effort}'."
    )

    task_model_policy["complexity"] = recommended
    task_model_policy["scope_promoted_from"] = cur_comp
    task_model_policy["scope_promotion_reasons"] = reasons
    task_model_policy["initial_model"] = new_model
    task_model_policy["current_model"] = new_model
    task_model_policy["initial_reasoning_effort"] = new_effort
    task_model_policy["current_reasoning_effort"] = new_effort
    task_model_policy["reasoning_effort"] = new_effort
    task_model_policy["initial_reason"] = reason_text

    esc_order = list(task_model_policy.get("escalation_order") or [])
    if new_model not in esc_order and new_model in authorized:
        esc_order.insert(0, new_model)
        task_model_policy["escalation_order"] = esc_order

    return {
        "promoted": True,
        "from_complexity": cur_comp,
        "to_complexity": recommended,
        "from_model": old_model,
        "to_model": new_model,
        "from_effort": old_effort,
        "to_effort": new_effort,
        "reasons": reasons,
        "reason": reason_text,
    }


def _next_effort(
    current_effort: str,
    model_id: str,
    effort_order: list[str],
    cached_models: list[dict[str, Any]] | None = None,
) -> str | None:
    supported = get_model_supported_efforts(model_id, cached_models)
    if supported is not None and not supported:
        return None
    effective_order = [e for e in effort_order if supported is None or e in supported]
    if current_effort in effective_order:
        idx = effective_order.index(current_effort)
        if idx + 1 < len(effective_order):
            return effective_order[idx + 1]
    return None


def _next_model(
    current_model: str,
    task_model_policy: dict[str, Any],
    config: dict[str, Any],
    cached_models: list[dict[str, Any]] | None = None,
    required_effort: str | None = None,
) -> str | None:
    authorized = _task_allowed_models(task_model_policy, config, cached_models)
    esc_order = [m for m in (task_model_policy.get("escalation_order") or []) if m in authorized]
    if current_model in esc_order:
        idx = esc_order.index(current_model)
        for candidate in esc_order[idx + 1 :]:
            validated = validate_model_id(candidate, config, allowed_override=authorized or None)
            if required_effort is not None:
                sup = get_model_supported_efforts(validated, cached_models)
                if sup is not None and required_effort not in sup:
                    continue
            return validated
    return None


def select_execution_plan(
    task_model_policy: dict[str, Any],
    config: dict[str, Any],
    *,
    execution_mode: str,
    verify_repair_streak: int = 0,
    max_verify_resume_rounds: int = 2,
    active_session: dict[str, Any] | None = None,
    retry_prefer_resume: bool = False,
    override_model: str | None = None,
    override_effort: str | None = None,
    explicit_escalate: bool = False,
    cached_models: list[dict[str, Any]] | None = None,
) -> ExecutionPlan:
    """Determine (session_strategy, resume_session_id, model, reasoning_effort) for one of the 5 execution modes.

    Verification Repair policy:
      - Round 1 (streak == 1): Resume same session, same model, same effort (maximize prompt cache hit).
      - Round 2 (streak == 2): Resume same session, same model, escalate reasoning_effort by 1 step (if auto & unlocked).
      - Round 3+ (streak > max_verify_resume_rounds): Fresh session ('new') + escalate model (fallback to effort if at top model).
    Review Repair policy:
      - Always fresh session ('new'); retain model & effort unless explicitly overridden/escalated.
    Replan / Build policy:
      - Always fresh session ('new').
    Retry policy:
      - Never escalates model or effort; session_strategy follows `retry_prefer_resume` if active thread_id exists.
    """
    eff_mode = execution_mode if execution_mode in VALID_EXECUTION_MODES else EXECUTION_MODE_BUILD
    policy_mode = str(task_model_policy.get("mode") or "auto")
    locked = bool(task_model_policy.get("locked", False))
    allow_escalation = bool(task_model_policy.get("allow_escalation", True)) and not locked
    effort_locked = bool(task_model_policy.get("effort_locked", False))
    max_auto_effort = _normalize_max_auto_effort(task_model_policy.get("max_auto_effort", "xhigh"))
    effort_order = _normalize_effort_order(task_model_policy.get("effort_escalation_order"), max_auto_effort)

    task_allowed = _task_allowed_models(task_model_policy, config, cached_models)
    current_model = validate_model_id(
        str(task_model_policy.get("current_model") or task_model_policy.get("initial_model") or ""),
        config,
        allowed_override=task_allowed or None,
    )
    current_effort_raw = str(
        task_model_policy.get("current_reasoning_effort")
        or task_model_policy.get("reasoning_effort")
        or "medium"
    )
    current_effort, _ = validate_reasoning_effort(
        current_effort_raw,
        model_id=current_model,
        cached_models=cached_models,
        max_effort=None if effort_locked else max_auto_effort,
        clamp=not effort_locked,
    )

    session_tid = (
        str(active_session.get("thread_id") or "").strip()
        if isinstance(active_session, dict)
        else ""
    ) or None
    session_model = (
        str(active_session.get("model") or "").strip()
        if isinstance(active_session, dict)
        else ""
    ) or None

    chosen_model = current_model
    chosen_mode = policy_mode
    model_escalated_from: str | None = None
    chosen_effort = current_effort
    effort_escalated_from: str | None = None
    session_strategy = "new"
    resume_session_id: str | None = None
    fallback_note: str | None = None
    reason_parts: list[str] = []

    # Handle explicit overrides first
    if override_model:
        validated = validate_model_id(override_model, config, allowed_override=task_allowed or None)
        if locked and validated != current_model:
            raise InvalidModelError(
                f"Task model is locked to '{current_model}'. Unlock or start a new task to change to '{validated}'."
            )
        if validated != current_model:
            model_escalated_from = current_model
        chosen_model = validated
        chosen_mode = "manual"
        reason_parts.append(f"Explicit model override to '{validated}'.")

    if override_effort is not None:
        validated_eff, _ = validate_reasoning_effort(
            override_effort,
            model_id=chosen_model,
            cached_models=cached_models,
            clamp=False,
        )
        if effort_locked and validated_eff != current_effort:
            raise InvalidModelError(
                f"Task reasoning effort is locked to '{current_effort}'. "
                f"Unlock or start a new task to change to '{validated_eff}'."
            )
        if validated_eff != current_effort:
            effort_escalated_from = current_effort
        chosen_effort = validated_eff
        reason_parts.append(f"Explicit reasoning_effort override to '{chosen_effort}'.")

    if eff_mode == EXECUTION_MODE_BUILD:
        session_strategy = "new"
        if not reason_parts:
            reason_parts.append(
                str(
                    task_model_policy.get("initial_reason")
                    or f"Build mode (new session): '{chosen_model}' (effort='{chosen_effort}')."
                )
            )
    elif eff_mode == EXECUTION_MODE_REPLAN:
        session_strategy = "new"
        if not reason_parts:
            reason_parts.append(
                f"Replan mode (new session with updated PLAN): '{chosen_model}' (effort='{chosen_effort}')."
            )
    elif eff_mode == EXECUTION_MODE_RETRY:
        # Strict non-escalation invariant for Retry
        if retry_prefer_resume and session_tid and (session_model is None or session_model == chosen_model):
            session_strategy = "resume"
            resume_session_id = session_tid
            reason_parts.append(
                f"Retry mode (resume session {session_tid[:12]}): retaining '{chosen_model}' (effort='{chosen_effort}', no escalation)."
            )
        else:
            session_strategy = "new"
            if retry_prefer_resume and not session_tid:
                fallback_note = "No active thread_id available for retry resume; starting fresh session."
            reason_parts.append(
                f"Retry mode (new session): retaining '{chosen_model}' (effort='{chosen_effort}', no escalation)."
            )
    elif eff_mode == EXECUTION_MODE_REVIEW_REPAIR:
        session_strategy = "new"
        if explicit_escalate and not override_model and allow_escalation:
            nxt = _next_model(
                current_model,
                task_model_policy,
                config,
                cached_models=cached_models,
                required_effort=current_effort if effort_locked else None,
            )
            if nxt:
                model_escalated_from = current_model
                chosen_model = nxt
                reason_parts.append(
                    f"Review Repair (new session): explicitly escalated model '{current_model}' -> '{chosen_model}'."
                )
        if override_effort is None:
            chosen_effort, clamp_note = validate_reasoning_effort(
                current_effort,
                model_id=chosen_model,
                cached_models=cached_models,
                max_effort=None if effort_locked else max_auto_effort,
                clamp=not effort_locked,
            )
            if clamp_note:
                reason_parts.append(clamp_note)
        if not reason_parts:
            reason_parts.append(
                f"Review Repair (new session, slim context): retaining '{chosen_model}' (effort='{chosen_effort}')."
            )
    elif eff_mode == EXECUTION_MODE_VERIFY_REPAIR:
        streak = max(1, int(verify_repair_streak))
        resume_cap = max(0, int(max_verify_resume_rounds))
        can_resume = bool(
            session_tid
            and (session_model is None or session_model == chosen_model)
            and model_escalated_from is None
            and not explicit_escalate
        )

        if streak <= resume_cap and can_resume:
            session_strategy = "resume"
            resume_session_id = session_tid
            if streak == 1:
                # Round 1: Same model + same effort to maximize prompt cache hit
                if not reason_parts:
                    reason_parts.append(
                        f"Verification Repair #{streak} (resume {session_tid[:12]}): "
                        f"retaining same model '{chosen_model}' and effort '{chosen_effort}' for cache reuse."
                    )
            else:
                # Round 2 (within resume_cap): Same model + escalate effort by 1 step (when effort unlocked)
                if override_effort is None and not effort_locked:
                    nxt_eff = _next_effort(chosen_effort, chosen_model, effort_order, cached_models)
                    if nxt_eff:
                        effort_escalated_from = chosen_effort
                        chosen_effort = nxt_eff
                        reason_parts.append(
                            f"Verification Repair #{streak} (resume {session_tid[:12]}): "
                            f"same model '{chosen_model}', escalated effort '{effort_escalated_from}' -> '{chosen_effort}'."
                        )
                if not reason_parts:
                    reason_parts.append(
                        f"Verification Repair #{streak} (resume {session_tid[:12]}): "
                        f"retaining same model '{chosen_model}' (effort='{chosen_effort}')."
                    )
        else:
            # Round 3+ (past resume cap) OR no resumable session / explicit escalation -> Fresh session + escalate model
            session_strategy = "new"
            if streak <= resume_cap and not session_tid:
                fallback_note = "No resumable thread_id available; fell back to fresh session for Verification Repair."
            should_esc_model = (
                (streak > resume_cap or explicit_escalate)
                and not override_model
                and allow_escalation
            )
            if should_esc_model:
                nxt_m = _next_model(
                    current_model,
                    task_model_policy,
                    config,
                    cached_models=cached_models,
                    required_effort=current_effort if effort_locked else None,
                )
                if nxt_m:
                    model_escalated_from = current_model
                    chosen_model = nxt_m
                    reason_parts.append(
                        f"Verification Repair #{streak} (new session after {resume_cap} resume round(s)): "
                        f"escalated model '{current_model}' -> '{chosen_model}'."
                    )
            if override_effort is None:
                chosen_effort, clamp_note = validate_reasoning_effort(
                    current_effort,
                    model_id=chosen_model,
                    cached_models=cached_models,
                    max_effort=None if effort_locked else max_auto_effort,
                    clamp=not effort_locked,
                )
                if clamp_note:
                    reason_parts.append(clamp_note)
                if (
                    model_escalated_from is None
                    and streak >= 2
                    and not effort_locked
                ):
                    nxt_eff = _next_effort(chosen_effort, chosen_model, effort_order, cached_models)
                    if nxt_eff:
                        effort_escalated_from = chosen_effort
                        chosen_effort = nxt_eff
                        reason_parts.append(
                            f"Verification Repair #{streak} (new session): "
                            f"escalated effort '{effort_escalated_from}' -> '{chosen_effort}'."
                        )
            if not reason_parts:
                reason_parts.append(
                    f"Verification Repair #{streak} (new session): using '{chosen_model}' (effort='{chosen_effort}')."
                )

    selection = ModelSelection(
        model=chosen_model,
        mode=chosen_mode,
        locked=locked,
        reason=" ".join(reason_parts),
        escalated_from=model_escalated_from,
        reasoning_effort=chosen_effort,
        effort_escalated_from=effort_escalated_from,
        effort_locked=effort_locked,
    )
    return ExecutionPlan(
        execution_mode=eff_mode,
        session_strategy=session_strategy,
        resume_session_id=resume_session_id,
        selection=selection,
        fallback_note=fallback_note,
    )


def make_model_history_entry(
    *,
    round_num: int,
    role: str,
    selection: ModelSelection | None = None,
    model_name: str | None = None,
    mode: str = "auto",
    reason: str = "",
    token_usage: dict[str, Any] | None = None,
    execution_mode: str | None = None,
    session_strategy: str | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Create a structured per-round model usage ledger record."""
    entry: dict[str, Any] = {
        "round": round_num,
        "role": role,
        "model": selection.model if selection else (model_name or "unknown"),
        "mode": selection.mode if selection else mode,
        "locked": selection.locked if selection else False,
        "reason": selection.reason if selection else reason,
        "escalated_from": selection.escalated_from if selection else None,
        "reasoning_effort": selection.reasoning_effort if selection else None,
        "effort_escalated_from": selection.effort_escalated_from if selection else None,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "token_usage": token_usage,
    }
    if execution_mode is not None:
        entry["execution_mode"] = execution_mode
    if session_strategy is not None:
        entry["session_strategy"] = session_strategy
    if thread_id is not None:
        entry["thread_id"] = thread_id
    return entry
