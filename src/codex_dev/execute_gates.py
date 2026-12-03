"""Ordered checks and state transitions for Builder execution under the task write lock."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .builder_loop import (
    BuilderSessionRunner,
    RoundContext,
    SandboxBoundary,
    create_checkpoint_locked,
    get_changed_paths,
    sync_diff_stats,
)
from .checkpoints import load_checkpoints
from .codex_runner import (
    CodexRunOutcome,
    check_upstream_connectivity,
    classify_environment_exception,
    resolve_builder_writable_dirs,
    resolve_preflight_target_url,
)
from .config import validate_sandbox_mode
from .contract import verify_contract_integrity
from .feedback import (
    format_env_retry_feedback,
    format_execution_invariant_feedback,
    format_invalid_challenge_feedback,
    format_protocol_retry_feedback,
)
from .models import (
    EXECUTION_MODE_BUILD,
    EXECUTION_MODE_REPLAN,
    EXECUTION_MODE_RETRY,
    EXECUTION_MODE_REVIEW_REPAIR,
    EXECUTION_MODE_VERIFY_REPAIR,
    ExecutionPlan,
    InvalidModelError,
    select_execution_plan,
)
from .result_schema import cross_check_builder_result_with_diff
from .state import (
    STATE_BLOCKED,
    STATE_EXECUTING,
    STATE_FAILED,
    STATE_PLANNED,
    STATE_REVISING,
    STATE_VERIFYING,
    TaskStore,
    atomic_write_json,
    atomic_write_text,
    read_json,
    utc_now,
)
from .verifier import run_dependency_prepare
from .worktree import get_head_commit, inspect_delta_changes, is_worktree_clean


def check_contract(store: TaskStore, tid: str, tdir: Path, state: dict[str, Any]) -> dict[str, Any] | None:
    contract_check = verify_contract_integrity(tdir)
    if not contract_check["valid"]:
        store.transition(
            tid,
            state,
            STATE_FAILED,
            event_type="contract_violation",
            message=contract_check["reason"],
            failure_category="contract_violation",
            last_error=contract_check["reason"],
        )
        return {"ok": False, "task_id": tid, "state": state, "error": contract_check["reason"]}
    return None


def _compute_config_sandbox_boundary(
    tdir: Path,
    worktree_path: Path,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    sandbox_mode = validate_sandbox_mode(cfg.get("sandbox_mode"))
    builder_cfg = cfg.get("builder") if isinstance(cfg.get("builder"), dict) else {}
    extra_add_dirs = [
        str(Path(d).expanduser().resolve())
        for d in (cfg.get("builder_add_dirs") if isinstance(cfg.get("builder_add_dirs"), list) else [])
        if isinstance(d, str) and d.strip()
    ]
    eff_isolation = str(cfg.get("builder_isolation") or "strict")
    if eff_isolation not in ("strict", "inherit"):
        eff_isolation = "strict"
    _, _, writable_dirs = resolve_builder_writable_dirs(tdir, worktree_path, extra_add_dirs)
    return {
        "sandbox_mode": sandbox_mode,
        "network_access": bool(builder_cfg.get("network_access", False)),
        "extra_add_dirs": extra_add_dirs,
        "writable_dirs": writable_dirs,
        "builder_isolation": eff_isolation,
    }

def run_pre_prepare_locked(
    store: TaskStore,
    tid: str,
    tdir: Path,
    meta: dict[str, Any],
    state: dict[str, Any],
    cfg: dict[str, Any],
    *,
    prepare_commands: list[str] | None = None,
    explicit_env: dict[str, str] | None = None,
    timeout_sec: int | None = None,
    refresh_boundary_on_explicit_prepare: bool = False,
) -> dict[str, Any]:
    """Run pre-Builder environment & dependency preparation while holding the task write lock."""
    worktree_path = Path(meta["worktree_path"])
    effective_prep = (
        prepare_commands
        if prepare_commands is not None
        else (meta.get("explicit_prepare_commands") or None)
    )
    effective_env = {**dict(meta.get("explicit_verify_env") or {}), **dict(explicit_env or {})}
    codex_bin = str(cfg.get("codex_binary") or "codex")

    prep_report = run_dependency_prepare(
        task_dir=tdir,
        worktree_path=worktree_path,
        base_commit=meta["base_commit"],
        config=cfg,
        explicit_commands=effective_prep,
        explicit_env=effective_env or None,
        timeout_sec=timeout_sec,
        phase="pre",
        check_codex_binary=codex_bin,
    )

    if prep_report["ran"]:
        store.append_event(
            tid,
            phase="plan" if state.get("repair_round", 0) == 0 else "repair",
            agent="Orchestrator (Environment Prepare)",
            event_type="prepare_completed" if prep_report["passed"] else "prepare_failed",
            message=(
                f"Pre-Builder environment preparation {'passed' if prep_report['passed'] else 'failed'} "
                f"({prep_report['commands_passed']}/{prep_report['commands_total']} checks, source={prep_report['command_source']})."
            ),
            details={
                "phase": "pre",
                "commands_passed": prep_report["commands_passed"],
                "commands_total": prep_report["commands_total"],
                "source": prep_report["command_source"],
            },
        )
        store.append_execution_log(
            tid,
            f"Pre-Builder Environment Preparation ({'PASSED' if prep_report['passed'] else 'FAILED'})",
            f"- Source: `{prep_report['command_source']}` | Passed: `{prep_report['commands_passed']}/{prep_report['commands_total']}`\n"
            + (
                "- Failures:\n" + "\n".join(f"  - {r}" for r in prep_report["failure_reasons"]) + "\n"
                if prep_report["failure_reasons"]
                else ""
            ),
        )

    if not prep_report["passed"]:
        state["env_prepared"] = False
        err_msg = "; ".join(prep_report["failure_reasons"])[:800] or "Pre-Builder environment preparation failed."
        store.transition(
            tid,
            state,
            STATE_BLOCKED,
            event_type="dependency_prepare_blocked",
            message=f"Environment preparation failed before starting Builder (repair round not consumed): {err_msg}",
            failure_category="dependency_prepare_failure",
            last_error=err_msg,
            details={"stage": "pre_execute", "prepare": prep_report},
        )
        return {
            "ok": False,
            "next_action": "blocked_dependency_prepare",
            "prepare": prep_report,
        }

    # On initial pre-Builder prepare (before any Builder execution attempt), capture prepare outputs
    # as a clean `post_prepare` checkpoint so Builder's delta is cleanly measured relative to HEAD.
    if int(state.get("execution_attempts", 0)) == 0 and not is_worktree_clean(worktree_path):
        cp = create_checkpoint_locked(
            store,
            tid,
            tdir,
            worktree_path,
            state,
            stage="post_prepare",
            execution_mode="prepare",
            summary=f"Pre-Builder dependency/environment preparation ({prep_report['command_source']})",
            verification_status="not_applicable",
            review_status="pending",
        )
        if cp:
            state["prepare_head_sha"] = cp["commit_sha"]
    elif int(state.get("execution_attempts", 0)) == 0:
        state["prepare_head_sha"] = get_head_commit(worktree_path)

    merged_allowed = sorted(
        set(state.get("pre_prepare_allowed_files") or [])
        | set(prep_report.get("generated_allowed_files") or [])
    )
    state["pre_prepare_allowed_files"] = merged_allowed
    state["env_prepared"] = True

    if refresh_boundary_on_explicit_prepare and state.get("locked_sandbox_boundary") is not None:
        # Explicit upper-layer prepare_task refreshes configured boundary (still strictly workspace-write)
        refreshed = _compute_config_sandbox_boundary(tdir, worktree_path, cfg)
        state["locked_sandbox_boundary"] = refreshed
        state["sandbox_boundary"] = {k: v for k, v in refreshed.items() if k != "extra_add_dirs"}

    if state["status"] == STATE_BLOCKED and state.get("failure_category") in {
        "dependency_prepare_failure",
        "environment_failure",
    }:
        was_env_failure = state.get("failure_category") == "environment_failure"
        state["env_retry_count"] = 0
        state["environment_error"] = None
        if was_env_failure:
            # Host prepare resolved missing dep/env issue -> retry in clean fresh session with preserved worktree
            state["next_execution_mode"] = EXECUTION_MODE_RETRY
            state["next_retry_prefer_resume"] = False
            state["next_retry_kind"] = "environment"
            state["active_session"] = None
        resume_state = STATE_REVISING if int(state.get("repair_round", 0)) > 0 else STATE_PLANNED
        store.transition(
            tid,
            state,
            resume_state,
            event_type="environment_unblocked",
            message="Environment preparation succeeded; task unblocked and ready for Builder execution.",
            details={"resumed_to": resume_state},
        )
    else:
        store.save_state(tid, state)

    return {"ok": True, "prepare": prep_report}


def check_environment_ready(
    store: TaskStore,
    tid: str,
    tdir: Path,
    state: dict[str, Any],
    meta: dict[str, Any],
    cfg: dict[str, Any],
    *,
    prepare_commands: list[str] | None,
    prepare_env: dict[str, str] | None,
) -> dict[str, Any] | None:
    if not state.get("env_prepared", False) or prepare_commands is not None:
        prep_res = run_pre_prepare_locked(
            store,
            tid,
            tdir,
            meta,
            state,
            cfg,
            prepare_commands=prepare_commands,
            explicit_env=prepare_env,
        )
        if not prep_res["ok"]:
            return {
                "ok": False,
                "stage": "prepare",
                "next_action": "blocked_dependency_prepare",
                "task_id": tid,
                "prepare": prep_res["prepare"],
                "state": state,
            }
    return None


def lock_sandbox_boundary(
    tdir: Path,
    worktree_path: Path,
    state: dict[str, Any],
    cfg: dict[str, Any],
) -> SandboxBoundary:
    configured_boundary = _compute_config_sandbox_boundary(tdir, worktree_path, cfg)
    locked_raw = state.get("locked_sandbox_boundary")
    if not isinstance(locked_raw, dict):
        locked_raw = configured_boundary
        state["locked_sandbox_boundary"] = locked_raw
    sandbox_mode = validate_sandbox_mode(locked_raw.get("sandbox_mode"))
    locked_network_access = bool(locked_raw.get("network_access", False))
    locked_extra_add_dirs = list(locked_raw.get("extra_add_dirs") or [])
    locked_isolation = str(locked_raw.get("builder_isolation") or "strict")
    _, _, locked_writable_dirs = resolve_builder_writable_dirs(tdir, worktree_path, locked_extra_add_dirs)
    sandbox = SandboxBoundary(
        mode=sandbox_mode,
        network_access=locked_network_access,
        extra_add_dirs=tuple(d for d in locked_extra_add_dirs if isinstance(d, str)),
        writable_dirs=tuple(locked_writable_dirs),
        isolation=locked_isolation,
    )
    public_boundary = {
        "sandbox_mode": sandbox_mode,
        "network_access": locked_network_access,
        "writable_dirs": locked_writable_dirs,
        "builder_isolation": locked_isolation,
    }
    state["sandbox_boundary"] = public_boundary
    return sandbox


def check_upstream_preflight(
    store: TaskStore,
    tid: str,
    tdir: Path,
    state: dict[str, Any],
    builder_cfg: dict[str, Any],
    builder_env_cfg: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not bool(builder_cfg.get("preflight_connectivity", True)):
        return None

    preflight_url = resolve_preflight_target_url(builder_cfg, builder_env_cfg)
    preflight_timeout = float(builder_cfg.get("preflight_timeout_sec", 5.0))
    preflight_env = {**os.environ, **(builder_env_cfg or {})}
    preflight = check_upstream_connectivity(
        preflight_url,
        timeout_sec=preflight_timeout,
        env=preflight_env,
    )
    atomic_write_json(tdir / "PREFLIGHT_REPORT.json", preflight)
    state["preflight"] = preflight
    if not preflight["ok"]:
        err_msg = (
            f"Upstream Codex connectivity preflight failed for {preflight['target_url']} "
            f"({preflight['duration_sec']}s): {preflight['error']}"
        )
        store.append_execution_log(
            tid,
            "Pre-Builder Upstream Connectivity Preflight (FAILED)",
            f"- Target: `{preflight['target_url']}` (host=`{preflight['host']}`, port=`{preflight['port']}`)\n"
            f"- Resolved IPs: `{preflight['resolved_ips'] or 'none'}` | Proxy: `{preflight['proxy_used'] or 'direct/TUN'}`\n"
            f"- Duration: `{preflight['duration_sec']}s` (timeout=`{preflight['timeout_sec']}s`)\n"
            f"- Error: {preflight['error']}\n"
            + (f"- Hint: {preflight['hint']}\n" if preflight.get("hint") else ""),
        )
        store.transition(
            tid,
            state,
            STATE_BLOCKED,
            event_type="preflight_connectivity_blocked",
            message=(
                f"Builder not started — upstream connectivity preflight failed in "
                f"{preflight['duration_sec']}s (repair round & env_prepared preserved): {preflight['error']}"
            ),
            failure_category="upstream_connectivity_failure",
            last_error=err_msg[:800],
            details={"stage": "preflight", "preflight": preflight},
        )
        return {
            "ok": False,
            "stage": "preflight",
            "next_action": "blocked_connectivity",
            "task_id": tid,
            "preflight": preflight,
            "state": state,
        }
    store.append_event(
        tid,
        phase="execute",
        agent="Orchestrator (Preflight)",
        event_type="preflight_connectivity_passed",
        message=(
            f"Upstream connectivity preflight passed for {preflight['target_url']} "
            f"in {preflight['duration_sec']}s."
        ),
        details={
            "target_url": preflight["target_url"],
            "resolved_ips": preflight["resolved_ips"],
            "proxy_used": preflight["proxy_used"],
            "duration_sec": preflight["duration_sec"],
        },
    )
    return None


def start_builder_execution(
    store: TaskStore,
    tid: str,
    state: dict[str, Any],
    cfg: dict[str, Any],
    discovered_models: list[dict[str, Any]],
    *,
    repair_round: int,
    override_model: str | None,
    override_effort: str | None,
    escalate_model: bool,
) -> tuple[ExecutionPlan, str]:
    exec_mode = str(state.get("next_execution_mode") or EXECUTION_MODE_BUILD)
    retry_prefer_resume = bool(state.get("next_retry_prefer_resume", False))
    retry_kind = str(state.get("next_retry_kind") or "environment")
    verify_streak = int(state.get("verify_repair_streak", 0))
    max_verify_resume = int(state.get("verify_repair_resume_rounds", cfg.get("verify_repair_resume_rounds", 2)))
    active_session = state.get("active_session") if isinstance(state.get("active_session"), dict) else None

    try:
        exec_plan = select_execution_plan(
            state["model_policy"],
            cfg,
            execution_mode=exec_mode,
            verify_repair_streak=verify_streak,
            max_verify_resume_rounds=max_verify_resume,
            active_session=active_session,
            retry_prefer_resume=retry_prefer_resume,
            override_model=override_model,
            override_effort=override_effort,
            explicit_escalate=escalate_model,
            cached_models=discovered_models or None,
        )
    except InvalidModelError as exc:
        store.transition(
            tid,
            state,
            STATE_FAILED,
            event_type="invalid_model",
            message=str(exc),
            failure_category="invalid_model",
            last_error=str(exc),
        )
        raise

    selection = exec_plan.selection
    if exec_plan.execution_mode != EXECUTION_MODE_RETRY:
        state["build_in_progress"] = exec_plan.execution_mode == EXECUTION_MODE_BUILD
    state["execution_mode"] = exec_plan.execution_mode
    state["session_strategy"] = exec_plan.session_strategy
    state["model_policy"]["current_model"] = selection.model
    if selection.reasoning_effort:
        state["model_policy"]["current_reasoning_effort"] = selection.reasoning_effort
        state["model_policy"]["reasoning_effort"] = selection.reasoning_effort

    next_attempt_preview = int(state.get("execution_attempts", 0)) + 1
    store.transition(
        tid,
        state,
        STATE_EXECUTING,
        event_type="builder_started",
        message=(
            f"Handing off to Codex CLI Builder (mode={exec_plan.execution_mode}, "
            f"session={exec_plan.session_strategy}, round {repair_round}, attempt {next_attempt_preview}, "
            f"model={selection.model}, effort={selection.reasoning_effort or 'default'}): {selection.reason}"
        ),
        details={
            "execution_mode": exec_plan.execution_mode,
            "session_strategy": exec_plan.session_strategy,
            "resume_session_id": exec_plan.resume_session_id,
            "round": repair_round,
            "attempt": next_attempt_preview,
            "model": selection.model,
            "reasoning_effort": selection.reasoning_effort,
            "mode": selection.mode,
            "locked": selection.locked,
            "effort_locked": selection.effort_locked,
            "escalated_from": selection.escalated_from,
            "effort_escalated_from": selection.effort_escalated_from,
            "sandbox_boundary": state["sandbox_boundary"],
        },
    )

    return exec_plan, retry_kind


def _cancelled_execution(context: RoundContext, outcome: CodexRunOutcome) -> dict[str, Any] | None:
    store, tid, state = context.store, context.task_id, context.state
    if not outcome.cancelled:
        return None

    store.transition(
        tid,
        state,
        STATE_BLOCKED,
        event_type="builder_cancelled",
        message=outcome.error_message or "Builder execution cancelled.",
        failure_category="cancelled",
        last_error=outcome.error_message,
    )
    return {"ok": False, "task_id": tid, "outcome": outcome.__dict__, "state": state}


def check_initial_outcome(context: RoundContext, outcome: CodexRunOutcome) -> dict[str, Any] | None:
    cancelled = _cancelled_execution(context, outcome)
    if cancelled is not None:
        return cancelled

    store, tid, state = context.store, context.task_id, context.state
    exec_plan = context.exec_plan
    repair_round = context.repair_round
    if outcome.failure_category == "upstream_connectivity_failure":
        err_msg = (outcome.error_message or "Codex CLI upstream connectivity failure.")[:800]
        if outcome.has_model_progress and outcome.thread_id:
            state["next_execution_mode"] = EXECUTION_MODE_RETRY
            state["next_retry_prefer_resume"] = True
            state["next_retry_kind"] = "transient"
        else:
            # Preserve original mode for clean restart without burning quotas or escalating
            state["next_execution_mode"] = exec_plan.execution_mode
            state["next_retry_prefer_resume"] = False
        store.transition(
            tid,
            state,
            STATE_BLOCKED,
            event_type="upstream_connectivity_blocked",
            message=(
                f"Builder aborted due to upstream connectivity failure (quotas preserved): "
                f"{err_msg[:300]}"
            ),
            failure_category="upstream_connectivity_failure",
            last_error=err_msg,
            details={
                "stage": "execute",
                "exit_code": outcome.exit_code,
                "duration_sec": outcome.duration_sec,
                "repair_round": repair_round,
            },
        )
        return {
            "ok": False,
            "stage": "execute",
            "next_action": "blocked_connectivity",
            "task_id": tid,
            "outcome": outcome.__dict__,
            "state": state,
        }

    return None


def check_protocol_retry(runner: BuilderSessionRunner, outcome: CodexRunOutcome) -> tuple[CodexRunOutcome, dict[str, Any] | None]:
    if outcome.failure_category != "invalid_builder_result":
        return outcome, None

    context = runner.context
    store, tid, state = context.store, context.task_id, context.state
    tdir = context.task_dir
    worktree_path = context.worktree_path
    repair_round = context.repair_round
    quotas = context.quotas
    selection = context.exec_plan.selection
    cfg = context.config

    first_validation = dict(outcome.result_validation or {})
    jsonl_paths = [outcome.raw_jsonl_path]
    proto_retry_count = int(state.get("protocol_retry_count", 0))
    max_proto_retries = min(2, max(0, int(state.get("max_protocol_retries", cfg.get("max_protocol_retries", 1)))))
    quotas.setdefault("protocol_retry_count", proto_retry_count)
    quotas.setdefault("max_protocol_retries", max_proto_retries)

    store.append_event(
        tid,
        phase="execute",
        agent="Orchestrator",
        event_type="invalid_builder_result_detected",
        message=(
            f"Builder structured output failed strict validation ({first_validation.get('source_error') or 'invalid_builder_result'}): "
            f"{(outcome.error_message or 'missing or invalid structured result')[:240]}"
        ),
        details={
            "source_error": first_validation.get("source_error"),
            "errors": list(first_validation.get("errors") or [])[:10],
            "protocol_retry_count": proto_retry_count,
            "max_protocol_retries": max_proto_retries,
            "repair_round": repair_round,
        },
    )

    if proto_retry_count < max_proto_retries:
        state["protocol_retry_count"] = proto_retry_count + 1
        quotas["protocol_retry_count"] = state["protocol_retry_count"]
        quotas["retry_count"] = int(quotas.get("retry_count", 0)) + 1
        changed_paths = get_changed_paths(state.get("diff_stats"))
        proto_fb = format_protocol_retry_feedback(
            first_validation,
            changed_files=changed_paths,
        )
        atomic_write_text(tdir / "PROTOCOL_RETRY_CONTEXT.md", proto_fb + "\n")
        store.append_event(
            tid,
            phase="execute",
            agent="Orchestrator",
            event_type="protocol_retry_started",
            message=(
                f"Starting protocol retry {state['protocol_retry_count']}/{max_proto_retries} "
                f"after invalid_builder_result (mode=retry, session={'resume' if outcome.thread_id else 'new'}, "
                f"model={selection.model}, effort={selection.reasoning_effort}, repair_round={repair_round} unchanged)."
            ),
            details={
                "protocol_retry_count": state["protocol_retry_count"],
                "max_protocol_retries": max_proto_retries,
                "repair_round": repair_round,
                "model": selection.model,
                "reasoning_effort": selection.reasoning_effort,
                "first_validation": first_validation,
            },
        )
        outcome = runner.run(
            attempt_mode=EXECUTION_MODE_RETRY,
            attempt_resume_id=outcome.thread_id,
            env_retry_feedback=proto_fb,
            is_env_retry=False,
            is_protocol_retry=True,
            eff_retry_kind="protocol",
        )
        jsonl_paths.append(outcome.raw_jsonl_path)

        cancelled = _cancelled_execution(context, outcome)
        if cancelled is not None:
            return outcome, cancelled

        if outcome.failure_category == "upstream_connectivity_failure":
            err_msg = (outcome.error_message or "Codex CLI upstream connectivity failure.")[:800]
            state["next_execution_mode"] = EXECUTION_MODE_RETRY
            state["next_retry_prefer_resume"] = bool(outcome.has_model_progress and outcome.thread_id)
            state["next_retry_kind"] = "transient" if outcome.has_model_progress else "protocol"
            store.transition(
                tid,
                state,
                STATE_BLOCKED,
                event_type="upstream_connectivity_blocked",
                message=f"Builder aborted due to upstream connectivity failure during protocol retry (quotas preserved): {err_msg[:300]}",
                failure_category="upstream_connectivity_failure",
                last_error=err_msg,
                details={"stage": "execute", "exit_code": outcome.exit_code, "repair_round": repair_round},
            )
            return outcome, {
                "ok": False,
                "stage": "execute",
                "next_action": "blocked_connectivity",
                "task_id": tid,
                "outcome": outcome.__dict__,
                "state": state,
            }

        if outcome.failure_category != "invalid_builder_result":
            state["protocol_error"] = None
            store.append_event(
                tid,
                phase="execute",
                agent="Orchestrator",
                event_type="protocol_retry_succeeded",
                message=(
                    f"Protocol retry {state['protocol_retry_count']}/{max_proto_retries} produced a "
                    f"schema-valid Builder result (ok={outcome.ok}, repair quotas preserved)."
                ),
                details={
                    "protocol_retry_count": state["protocol_retry_count"],
                    "repair_round": repair_round,
                    "ok": outcome.ok,
                },
            )

    if outcome.failure_category == "invalid_builder_result":
        retry_validation = dict(outcome.result_validation or {})
        changed_paths = get_changed_paths(state.get("diff_stats"))
        proto_report = {
            "reported_at": utc_now(),
            "failure_category": "invalid_builder_result",
            "source_error": retry_validation.get("source_error") or first_validation.get("source_error"),
            "detail": (outcome.error_message or retry_validation.get("reason") or "Invalid Builder structured result.")[:800],
            "first_validation": first_validation,
            "retry_validation": retry_validation if len(jsonl_paths) > 1 else None,
            "protocol_retry_count": int(state.get("protocol_retry_count", 0)),
            "max_protocol_retries": max_proto_retries,
            "repair_round": repair_round,
            "repair_round_consumed": False,
            "model": selection.model,
            "reasoning_effort": selection.reasoning_effort,
            "model_escalated": False,
            "worktree_path": str(worktree_path),
            "worktree_preserved": worktree_path.is_dir(),
            "files_changed_count": int((state.get("diff_stats") or {}).get("files_changed_count", 0)),
            "files_changed": changed_paths,
            "raw_jsonl_paths": jsonl_paths,
            "result_file_path": outcome.result_file_path,
        }
        atomic_write_json(tdir / "PROTOCOL_ERROR_REPORT.json", proto_report)
        state["protocol_error"] = proto_report
        state["next_execution_mode"] = EXECUTION_MODE_RETRY
        state["next_retry_prefer_resume"] = bool(outcome.thread_id)
        state["next_retry_kind"] = "protocol"
        store.append_execution_log(
            tid,
            "Invalid Builder Result Blocked (Protocol Failure)",
            f"- Source error: `{proto_report['source_error']}`\n"
            f"- Protocol retries used: `{state['protocol_retry_count']}/{max_proto_retries}` (Repair round preserved at `{repair_round}`)\n"
            f"- Errors:\n" + "\n".join(f"  - {e}" for e in (retry_validation.get("errors") or first_validation.get("errors") or [])[:10]) + "\n",
        )
        store.transition(
            tid,
            state,
            STATE_BLOCKED,
            event_type="invalid_builder_result_blocked",
            message=(
                f"Builder output failed strict schema/consistency validation after "
                f"{state['protocol_retry_count']}/{max_proto_retries} protocol retry(s) "
                f"(repair quotas preserved): {proto_report['detail'][:260]}"
            ),
            agent="Antigravity (Architect)",
            failure_category="invalid_builder_result",
            last_error=proto_report["detail"],
            details={
                "source_error": proto_report["source_error"],
                "errors": list((retry_validation.get("errors") or first_validation.get("errors") or []))[:10],
                "protocol_retry_count": state["protocol_retry_count"],
                "max_protocol_retries": max_proto_retries,
                "repair_round": repair_round,
                "worktree_preserved": True,
            },
        )
        return outcome, {
            "ok": False,
            "stage": "execute",
            "next_action": "blocked_invalid_builder_result",
            "task_id": tid,
            "outcome": outcome.__dict__,
            "protocol_report": proto_report,
            "state": state,
        }

    return outcome, None


def check_environment_retry(runner: BuilderSessionRunner, outcome: CodexRunOutcome) -> tuple[CodexRunOutcome, dict[str, Any] | None]:
    first_env_exc = classify_environment_exception(outcome)
    if first_env_exc is None:
        return outcome, None

    context = runner.context
    store, tid, state = context.store, context.task_id, context.state
    tdir = context.task_dir
    worktree_path = context.worktree_path
    repair_round = context.repair_round
    quotas = context.quotas
    selection = context.exec_plan.selection

    jsonl_paths = [outcome.raw_jsonl_path]
    env_retry_count = int(state.get("env_retry_count", 0))
    max_env_retries = min(1, max(0, int(state.get("max_env_retries", 1))))

    store.append_event(
        tid,
        phase="execute",
        agent="Orchestrator",
        event_type="environment_exception_detected",
        message=f"Detected Builder environment exception ({first_env_exc['kind']}): {first_env_exc['detail'][:240]}",
        details={
            "kind": first_env_exc["kind"],
            "source": first_env_exc["source"],
            "env_retry_count": env_retry_count,
            "max_env_retries": max_env_retries,
            "repair_round": repair_round,
        },
    )

    final_env_exc: dict[str, Any] | None = first_env_exc
    if env_retry_count < max_env_retries:
        state["env_retry_count"] = env_retry_count + 1
        quotas["retry_count"] = int(quotas.get("retry_count", 0)) + 1
        changed_paths = get_changed_paths(state.get("diff_stats"))
        env_fb = format_env_retry_feedback(
            first_env_exc,
            changed_files=changed_paths,
            writable_dirs=context.sandbox.writable_dirs,
            network_access=context.sandbox.network_access,
        )
        atomic_write_text(tdir / "ENV_RETRY_CONTEXT.md", env_fb + "\n")
        store.append_event(
            tid,
            phase="execute",
            agent="Orchestrator",
            event_type="environment_retry_started",
            message=(
                f"Starting environment retry {state['env_retry_count']}/{max_env_retries} "
                f"(mode=retry, session=new, model={selection.model}, effort={selection.reasoning_effort}, "
                f"repair_round={repair_round} unchanged, permissions unchanged)."
            ),
            details={
                "env_retry_count": state["env_retry_count"],
                "max_env_retries": max_env_retries,
                "repair_round": repair_round,
                "model": selection.model,
                "reasoning_effort": selection.reasoning_effort,
                "sandbox_boundary": state["sandbox_boundary"],
                "first_error": first_env_exc,
            },
        )

        outcome = runner.run(
            attempt_mode=EXECUTION_MODE_RETRY,
            attempt_resume_id=None,
            env_retry_feedback=env_fb,
            is_env_retry=True,
            eff_retry_kind="environment",
        )
        jsonl_paths.append(outcome.raw_jsonl_path)

        cancelled = _cancelled_execution(context, outcome)
        if cancelled is not None:
            return outcome, cancelled

        retry_env_exc = classify_environment_exception(outcome)
        # A build continuation can fail after the environment retry already saved its unit.
        if retry_env_exc is None and (outcome.ok or outcome.execution_mode == EXECUTION_MODE_BUILD):
            final_env_exc = None
            state["environment_error"] = None
            store.append_event(
                tid,
                phase="execute",
                agent="Orchestrator",
                event_type="environment_retry_succeeded",
                message=(
                    f"Environment retry {state['env_retry_count']}/{max_env_retries} succeeded "
                    f"without model escalation or permission expansion."
                ),
                details={
                    "env_retry_count": state["env_retry_count"],
                    "repair_round": repair_round,
                },
            )
        else:
            final_env_exc = retry_env_exc or {
                "kind": first_env_exc["kind"],
                "detail": (outcome.error_message or first_env_exc["detail"])[:800],
                "source": "retry_failed",
                "failed_commands": [],
            }

    if final_env_exc is not None:
        changed_paths = get_changed_paths(state.get("diff_stats"))
        env_report = {
            "reported_at": utc_now(),
            "kind": final_env_exc["kind"],
            "detail": final_env_exc["detail"],
            "first_error": first_env_exc,
            "retry_error": final_env_exc if len(jsonl_paths) > 1 else None,
            "env_retry_count": int(state.get("env_retry_count", 0)),
            "max_env_retries": max_env_retries,
            "repair_round": repair_round,
            "repair_round_consumed": False,
            "model": selection.model,
            "reasoning_effort": selection.reasoning_effort,
            "model_escalated": False,
            "permission_expanded": False,
            "sandbox_boundary": state["sandbox_boundary"],
            "worktree_path": str(worktree_path),
            "worktree_preserved": worktree_path.is_dir(),
            "files_changed_count": int((state.get("diff_stats") or {}).get("files_changed_count", 0)),
            "files_changed": changed_paths,
            "raw_jsonl_paths": jsonl_paths,
            "result_file_path": outcome.result_file_path,
            "execution_log_path": str(tdir / "EXECUTION_LOG.md"),
        }
        atomic_write_json(tdir / "ENVIRONMENT_REPORT.json", env_report)
        state["environment_error"] = env_report
        state["next_execution_mode"] = EXECUTION_MODE_RETRY
        state["next_retry_prefer_resume"] = False
        state["next_retry_kind"] = "environment"
        err_headline = f"[{final_env_exc['kind']}] {final_env_exc['detail']}"
        store.append_execution_log(
            tid,
            "Environment Exception Escalated to Antigravity",
            f"- Kind: `{final_env_exc['kind']}`\n"
            f"- Environment retries used: `{state['env_retry_count']}/{max_env_retries}` (Repair round preserved at `{repair_round}`)\n"
            f"- Worktree preserved: `{worktree_path}` ({len(changed_paths)} changed file(s))\n"
            f"- First error: {first_env_exc['detail']}\n"
            + (f"- Retry error: {final_env_exc['detail']}\n" if len(jsonl_paths) > 1 else ""),
        )
        store.transition(
            tid,
            state,
            STATE_BLOCKED,
            event_type="environment_blocked",
            message=(
                f"Builder blocked by environment exception after {state['env_retry_count']}/{max_env_retries} "
                f"retry(s); escalating to Antigravity: {err_headline[:300]}"
            ),
            agent="Antigravity (Architect)",
            failure_category="environment_failure",
            last_error=err_headline[:800],
            details={
                "kind": final_env_exc["kind"],
                "env_retry_count": state["env_retry_count"],
                "max_env_retries": max_env_retries,
                "repair_round": repair_round,
                "worktree_preserved": True,
            },
        )
        return outcome, {
            "ok": False,
            "next_action": "blocked_environment",
            "task_id": tid,
            "outcome": outcome.__dict__,
            "environment_report": env_report,
            "state": state,
        }

    return outcome, None


def check_builder_failure(context: RoundContext, outcome: CodexRunOutcome) -> dict[str, Any] | None:
    if outcome.ok:
        return None

    store, tid, state = context.store, context.task_id, context.state
    if outcome.thread_id and outcome.has_model_progress and outcome.failure_category in {"execution_failure", "timeout"}:
        state["next_execution_mode"] = EXECUTION_MODE_RETRY
        state["next_retry_prefer_resume"] = True
        state["next_retry_kind"] = "transient"
    if outcome.failure_category == "invalid_builder_result":
        state["next_execution_mode"] = EXECUTION_MODE_RETRY
        state["next_retry_prefer_resume"] = bool(outcome.thread_id)
        state["next_retry_kind"] = "protocol"
    target_st = (
        STATE_BLOCKED
        if outcome.failure_category in {"builder_blocked", "invalid_builder_result"}
        else STATE_FAILED
    )
    store.transition(
        tid,
        state,
        target_st,
        event_type=(
            "invalid_builder_result_blocked"
            if outcome.failure_category == "invalid_builder_result"
            else ("builder_blocked" if target_st == STATE_BLOCKED else "builder_failed")
        ),
        message=outcome.error_message or f"Builder failed (exit={outcome.exit_code})",
        failure_category=outcome.failure_category or "execution_failure",
        last_error=outcome.error_message,
        details={"exit_code": outcome.exit_code, "timed_out": outcome.timed_out},
    )
    return {
        "ok": False,
        **(
            {"next_action": "blocked_invalid_builder_result"}
            if outcome.failure_category == "invalid_builder_result"
            else {}
        ),
        "task_id": tid,
        "outcome": outcome.__dict__,
        "state": state,
    }


def check_plan_challenge(context: RoundContext, outcome: CodexRunOutcome) -> dict[str, Any] | None:
    sr_status = str((outcome.structured_result or {}).get("status") or "").strip().lower()
    if sr_status != "plan_challenge":
        return None

    store, tid, state = context.store, context.task_id, context.state
    tdir = context.task_dir
    worktree_path = context.worktree_path
    exec_plan = context.exec_plan
    plan_version = context.plan_version
    repair_round = context.repair_round
    quotas = context.quotas
    valid_ch, normalized_ch, ch_err = _validate_plan_challenge(outcome.structured_result)
    if not valid_ch or normalized_ch is None:
        store.append_event(
            tid,
            phase="execute",
            agent="Orchestrator",
            event_type="plan_challenge_rejected_invalid",
            message=f"Rejected invalid plan_challenge without substantive evidence: {ch_err}",
            details={"reason": ch_err},
        )
        fb_invalid = format_invalid_challenge_feedback(ch_err)
        atomic_write_text(tdir / "FEEDBACK.md", fb_invalid)
        state["next_execution_mode"] = EXECUTION_MODE_RETRY
        state["next_retry_prefer_resume"] = bool(outcome.thread_id)
        state["next_retry_kind"] = "challenge_rebuttal"
        store.transition(
            tid,
            state,
            STATE_REVISING,
            event_type="plan_challenge_invalid",
            message=f"Builder submitted invalid plan_challenge ({ch_err}); returning to Builder without consuming Replan quota.",
            failure_category="invalid_plan_challenge",
            last_error=ch_err,
        )
        return {
            "ok": False,
            "stage": "execute",
            "next_action": "challenge_rejected_retry",
            "task_id": tid,
            "outcome": outcome.__dict__,
            "state": state,
        }

    # Valid plan_challenge: preserve any uncommitted work as a `pre_replan` checkpoint before Planner decides
    pre_replan_cp = create_checkpoint_locked(
        store,
        tid,
        tdir,
        worktree_path,
        state,
        stage="pre_replan",
        execution_mode=exec_plan.execution_mode,
        summary=f"Pre-replan snapshot before Planner evaluates challenge: {normalized_ch['claim'][:100]}",
        verification_status="unverified",
        review_status="pending",
    )
    all_cps = load_checkpoints(tdir)
    challenge_report = {
        "submitted_at": utc_now(),
        "plan_version": plan_version,
        "execution_mode": exec_plan.execution_mode,
        "round": repair_round,
        "thread_id": outcome.thread_id,
        "challenge": normalized_ch,
        "pre_replan_checkpoint_id": pre_replan_cp["checkpoint_id"] if pre_replan_cp else None,
        "pre_replan_commit_sha": pre_replan_cp["commit_sha"] if pre_replan_cp else get_head_commit(worktree_path),
        "active_checkpoints": [cp for cp in all_cps if cp.get("status") == "active"],
        "replan_count": int(quotas.get("replan_count", 0)),
        "max_replan_rounds": int(quotas.get("max_replan_rounds", 2)),
    }
    atomic_write_json(tdir / "PLAN_CHALLENGE.json", challenge_report)
    state["pending_plan_challenge"] = challenge_report
    store.append_execution_log(
        tid,
        f"Plan Challenge Submitted (PLAN v{plan_version})",
        f"- Claim: {normalized_ch['claim']}\n"
        f"- Evidence:\n" + "\n".join(f"  - {e}" for e in normalized_ch["evidence"]) + "\n"
        + (f"- Suggested adjustment: {normalized_ch['suggested_adjustment']}\n" if normalized_ch.get("suggested_adjustment") else "")
        + (f"- Pre-replan checkpoint: `{pre_replan_cp['checkpoint_id']}`\n" if pre_replan_cp else ""),
    )
    store.transition(
        tid,
        state,
        STATE_BLOCKED,
        event_type="plan_challenge_submitted",
        message=f"Builder challenged PLAN v{plan_version} with evidence; awaiting Planner verdict: {normalized_ch['claim'][:200]}",
        agent="Antigravity (Architect)",
        failure_category="plan_challenge_pending",
        last_error=normalized_ch["claim"][:800],
        details={
            "plan_version": plan_version,
            "pre_replan_checkpoint_id": challenge_report["pre_replan_checkpoint_id"],
            "evidence_count": len(normalized_ch["evidence"]),
        },
    )
    return {
        "ok": False,
        "stage": "execute",
        "next_action": "plan_challenge_review",
        "task_id": tid,
        "outcome": outcome.__dict__,
        "plan_challenge": challenge_report,
        "state": state,
    }


def check_round_diff(context: RoundContext, outcome: CodexRunOutcome) -> tuple[dict[str, Any], dict[str, Any] | None]:
    store, tid, state = context.store, context.task_id, context.state
    tdir = context.task_dir
    worktree_path = context.worktree_path
    repair_round = context.repair_round
    quotas = context.quotas
    builder_cfg = context.builder_config

    allow_empty_diff = bool(builder_cfg.get("allow_empty_diff", False))
    # Measure delta relative to pre-round HEAD checkpoint (or initial prepare_head_sha during retry)
    delta_base = (
        str(state.get("prepare_head_sha") or context.meta["base_commit"])
        if context.exec_plan.execution_mode == EXECUTION_MODE_RETRY
        else context.pre_round_head
    )
    round_delta = inspect_delta_changes(worktree_path, delta_base, to_ref=None, include_diff=False)
    builder_delta_count = int(round_delta.get("files_changed_count", 0))
    inv_category, inv_reason = _check_post_execution_invariants(
        outcome.structured_result,
        state.get("diff_stats"),
        allow_empty_diff=allow_empty_diff,
        effective_files_changed=builder_delta_count,
        has_build_unit=(state.get("checkpoints_summary") or {}).get("latest_stage") == "build_unit",
    )
    if inv_category is not None and inv_reason is not None:
        cur_verify_repairs = int(quotas.get("verify_repair_count", 0))
        max_verify_repairs = int(quotas.get("max_verify_repairs", state.get("max_repair_rounds", 4)))
        if cur_verify_repairs < max_verify_repairs:
            next_round = repair_round + 1
            state["repair_round"] = next_round
            quotas["verify_repair_count"] = cur_verify_repairs + 1
            fb_text = format_execution_invariant_feedback(
                inv_category,
                inv_reason,
                structured_result=outcome.structured_result,
                target_files=context.contract["target_files"],
                repair_round=next_round,
            )
            atomic_write_text(tdir / "FEEDBACK.md", fb_text)
            if inv_category == "builder_partial" and outcome.thread_id:
                # Resume same session to finish partial implementation instead of rebuilding context from scratch
                state["next_execution_mode"] = EXECUTION_MODE_RETRY
                state["next_retry_prefer_resume"] = True
                state["next_retry_kind"] = "partial"
            else:
                state["verify_repair_streak"] = int(state.get("verify_repair_streak", 0)) + 1
                state["next_execution_mode"] = EXECUTION_MODE_VERIFY_REPAIR
            store.transition(
                tid,
                state,
                STATE_REVISING,
                event_type="execution_invariant_failed",
                message=(
                    f"Post-execution invariant failed ({inv_category}): {inv_reason} "
                    f"Prepared repair round {next_round}/{max_verify_repairs}."
                ),
                failure_category=inv_category,
                last_error=inv_reason,
                details={
                    "invariant": inv_category,
                    "files_changed": builder_delta_count,
                    "repair_round": next_round,
                    "max_repair_rounds": max_verify_repairs,
                    "next_execution_mode": state["next_execution_mode"],
                },
            )
            return round_delta, {
                "ok": False,
                "next_action": "repair_available",
                "task_id": tid,
                "outcome": outcome.__dict__,
                "state": state,
            }

        store.transition(
            tid,
            state,
            STATE_BLOCKED,
            event_type="retry_limit_exceeded",
            message=f"Post-execution invariant failed ({inv_category}) and max verify repairs ({max_verify_repairs}) reached: {inv_reason}",
            failure_category="retry_limit_exceeded",
            last_error=inv_reason,
            details={
                "invariant": inv_category,
                "files_changed": builder_delta_count,
                "repair_round": repair_round,
                "max_repair_rounds": max_verify_repairs,
            },
        )
        return round_delta, {
            "ok": False,
            "next_action": "blocked_retry_limit",
            "task_id": tid,
            "outcome": outcome.__dict__,
            "state": state,
        }

    return round_delta, None


def complete_execution(
    context: RoundContext,
    outcome: CodexRunOutcome,
    round_delta: dict[str, Any],
) -> dict[str, Any]:
    store, tid, state = context.store, context.task_id, context.state
    tdir = context.task_dir
    worktree_path = context.worktree_path
    exec_plan = context.exec_plan
    repair_round = context.repair_round
    diff_cross_check = cross_check_builder_result_with_diff(
        outcome.structured_result,
        list(round_delta.get("all_changed_files") or []),
    )
    result_doc_disk = read_json(tdir / "RESULT.json")
    if isinstance(result_doc_disk, dict):
        result_doc_disk["diff_cross_check"] = diff_cross_check
        atomic_write_json(tdir / "RESULT.json", result_doc_disk)
    state["last_result_cross_check"] = diff_cross_check
    if diff_cross_check["has_discrepancy"]:
        store.append_event(
            tid,
            phase="execute",
            agent="Orchestrator",
            event_type="builder_result_diff_discrepancy",
            message=(
                "Builder self-reported files_changed differed from actual Git diff "
                f"(reported_not_in_diff={len(diff_cross_check['reported_not_in_diff'])}, "
                f"actual_not_reported={len(diff_cross_check['actual_not_reported'])}); "
                "using actual Git diff as source of truth."
            ),
            details=diff_cross_check,
        )

    state["build_in_progress"] = False
    cp_stage = _stage_for_mode(exec_plan.execution_mode)
    cp_summary = str((outcome.structured_result or {}).get("summary") or f"Builder {exec_plan.execution_mode} round {repair_round}").strip()
    cp_entry = create_checkpoint_locked(
        store,
        tid,
        tdir,
        worktree_path,
        state,
        stage=cp_stage,
        execution_mode=exec_plan.execution_mode,
        summary=cp_summary,
        verification_status="unverified",
        review_status="pending",
    )
    sync_diff_stats(state, worktree_path, context.meta["base_commit"])

    store.transition(
        tid,
        state,
        STATE_VERIFYING,
        event_type="builder_completed",
        message=(
            f"Codex CLI finished {exec_plan.execution_mode} ({outcome.session_strategy}, round {repair_round}) "
            f"in {outcome.duration_sec}s"
            + (f" -> checkpoint {cp_entry['checkpoint_id']}" if cp_entry else "")
            + "; ready for independent verification."
        ),
        details={
            "execution_mode": exec_plan.execution_mode,
            "session_strategy": outcome.session_strategy,
            "thread_id": outcome.thread_id,
            "duration_sec": outcome.duration_sec,
            "files_changed": state["diff_stats"]["files_changed_count"],
            "checkpoint_id": cp_entry["checkpoint_id"] if cp_entry else None,
            "checkpoint_sha": cp_entry["commit_sha"] if cp_entry else None,
        },
    )
    res_out: dict[str, Any] = {"ok": True, "task_id": tid, "outcome": outcome.__dict__, "state": state}
    if cp_entry:
        res_out["checkpoint"] = cp_entry
    return res_out


def _validate_plan_challenge(structured_result: dict[str, Any] | None) -> tuple[bool, dict[str, Any] | None, str]:
    """Validate that a Builder `plan_challenge` contains substantive claim and concrete evidence."""
    if not isinstance(structured_result, dict):
        return (False, None, "Missing structured result for plan_challenge.")
    raw = structured_result.get("plan_challenge")
    if not isinstance(raw, dict):
        return (
            False,
            None,
            "Builder returned status='plan_challenge' without a structured `plan_challenge` object.",
        )
    claim = str(raw.get("claim") or "").strip()
    raw_ev = raw.get("evidence")
    evidence = [str(e).strip() for e in (raw_ev if isinstance(raw_ev, list) else []) if str(e).strip()]
    affected = [
        str(a).strip()
        for a in (raw.get("affected_criteria") if isinstance(raw.get("affected_criteria"), list) else [])
        if str(a).strip()
    ]
    suggested = str(raw.get("suggested_adjustment") or "").strip()
    wt_modified = bool(raw.get("worktree_modified", False))

    if len(claim) < 8:
        return (
            False,
            None,
            "Invalid plan_challenge: `claim` must clearly state the substantive PLAN defect (>= 8 chars).",
        )
    if not evidence:
        return (
            False,
            None,
            "Invalid plan_challenge: `evidence` must include at least one concrete file path, symbol, or command output.",
        )
    normalized = {
        "claim": claim[:1200],
        "evidence": evidence[:20],
        "affected_criteria": affected[:15],
        "suggested_adjustment": suggested[:1200],
        "worktree_modified": wt_modified,
    }
    return (True, normalized, "")


def _stage_for_mode(execution_mode: str) -> str:
    return {
        EXECUTION_MODE_BUILD: "post_build",
        EXECUTION_MODE_VERIFY_REPAIR: "post_verify_repair",
        EXECUTION_MODE_REVIEW_REPAIR: "post_review_repair",
        EXECUTION_MODE_REPLAN: "post_replan",
        EXECUTION_MODE_RETRY: "post_retry",
    }.get(execution_mode, "post_build")


def _check_post_execution_invariants(
    structured_result: dict[str, Any] | None,
    diff_stats: dict[str, Any] | None,
    *,
    allow_empty_diff: bool = False,
    effective_files_changed: int | None = None,
    has_build_unit: bool = False,
) -> tuple[str | None, str | None]:
    """Enforce deterministic post-execution invariants before entering host verification.

    Prevents incomplete (`status == 'partial'`) or zero-change (`files_changed_count == 0`)
    Builder exits from silently passing host verification against an unmodified baseline.
    """
    files_changed = (
        int(effective_files_changed)
        if effective_files_changed is not None
        else int((diff_stats or {}).get("files_changed_count", 0))
    )
    status = str((structured_result or {}).get("status") or "").strip().lower()
    summary = str((structured_result or {}).get("summary") or "").strip()

    if status == "build_checkpoint":
        return ("builder_partial", "Build checkpoint needs a completed build unit, a summary, and new worktree edits.")

    if has_build_unit and status not in {"completed", "ready_for_verify", "partial"}:
        return ("builder_partial", "Build units were saved but the Builder did not report plan completion.")

    if status == "partial":
        detail = f" ({summary[:240]})" if summary else ""
        return (
            "builder_partial",
            f"Builder exited with status='partial' ({files_changed} file(s) changed){detail}; "
            "complete implementation is required before verification.",
        )

    if not allow_empty_diff and files_changed == 0:
        detail = f" (Builder summary: {summary[:240]})" if summary else ""
        return (
            "empty_diff",
            f"Builder exited with zero worktree file changes relative to pre-round checkpoint{detail}; "
            "refusing to run verification against an unchanged baseline.",
        )

    return (None, None)
