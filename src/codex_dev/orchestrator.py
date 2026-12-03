"""Deterministic Codex Dev workflow orchestrator."""

from __future__ import annotations

import hashlib
import math
import os
import signal
import time
from pathlib import Path
from typing import Any

from .checkpoints import (
    append_checkpoint,
    get_latest_active_checkpoint,
    load_checkpoints,
    mark_checkpoints_rolled_back,
    resolve_checkpoint_ref,
    save_checkpoints,
    summarize_checkpoints,
    update_checkpoint_review,
    update_checkpoint_verification,
)
from .codex_runner import (
    BUILD_CHECKPOINT_INSTRUCTIONS,
    CodexRunOutcome,
    build_build_prompt,
    build_codex_prompt,
    build_replan_prompt,
    build_retry_prompt,
    build_review_repair_prompt,
    build_verify_repair_prompt,
    check_upstream_connectivity,
    classify_environment_exception,
    resolve_builder_writable_dirs,
    resolve_preflight_target_url,
    run_codex_exec,
)
from .config import (
    ENFORCED_SANDBOX_MODE,
    ensure_default_global_config,
    get_codex_dev_home,
    load_config,
    resolve_codex_timeouts,
    update_global_model_policy_file,
    validate_sandbox_mode,
)
from .contract import (
    list_plan_versions,
    save_immutable_contract,
    verify_contract_integrity,
)
from .model_discovery import load_or_discover_model_catalog
from .models import (
    ALLOWED_EFFORTS,
    DISALLOWED_EFFORTS,
    EXECUTION_MODE_BUILD,
    EXECUTION_MODE_REPLAN,
    EXECUTION_MODE_RETRY,
    EXECUTION_MODE_REVIEW_REPAIR,
    EXECUTION_MODE_VERIFY_REPAIR,
    InvalidModelError,
    build_model_config_snapshot,
    get_authorized_models,
    make_model_history_entry,
    promote_policy_for_plan_scope,
    resolve_task_model_policy,
    select_execution_plan,
    select_model_for_round,
    validate_global_model_policy_update,
)
from .result_schema import cross_check_builder_result_with_diff
from .state import (
    AGENT_BY_STATE,
    STATE_BLOCKED,
    STATE_COMPLETED,
    STATE_CREATED,
    STATE_EXECUTING,
    STATE_FAILED,
    STATE_PLANNED,
    STATE_REVIEWING,
    STATE_REVISING,
    STATE_VERIFYING,
    StateTransitionError,
    TaskStore,
    atomic_write_json,
    atomic_write_text,
    generate_task_id,
    read_json,
    utc_now,
)
from .verifier import parse_env_assignments, run_dependency_prepare, run_independent_verification
from .worktree import (
    commit_worktree_changes,
    create_checkpoint_commit,
    create_isolated_worktree,
    get_head_commit,
    inspect_delta_changes,
    inspect_repo,
    inspect_worktree_changes,
    is_worktree_clean,
    rollback_worktree_to_commit,
)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _merge_token_totals(current: dict[str, Any] | None, delta: dict[str, Any] | None) -> dict[str, Any] | None:
    if delta is None:
        return current
    base = dict(
        current
        or {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "available": True,
            "source": delta.get("source") or "codex_jsonl",
            "rounds_with_usage": 0,
            "rounds_missing_usage": 0,
            "partial": False,
            "estimated_missing_tokens": 0,
        }
    )
    base.update(
        {
            "input_tokens": int(base.get("input_tokens", 0)) + int(delta.get("input_tokens", 0)),
            "cached_input_tokens": int(base.get("cached_input_tokens", 0)) + int(delta.get("cached_input_tokens", 0)),
            "output_tokens": int(base.get("output_tokens", 0)) + int(delta.get("output_tokens", 0)),
            "total_tokens": int(base.get("total_tokens", 0)) + int(delta.get("total_tokens", 0)),
            "available": True,
            "source": delta.get("source") or base.get("source") or "codex_jsonl",
        }
    )
    return base


def _record_attempt_token_accounting(
    current: dict[str, Any] | None,
    *,
    exact_usage: dict[str, Any] | None,
    estimated_usage: dict[str, Any] | None,
) -> dict[str, Any]:
    """Finalize per-attempt token completeness metadata without polluting exact totals."""
    tok = dict(
        current
        or {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "available": False,
            "source": None,
        }
    )
    tok.setdefault("rounds_with_usage", 0)
    tok.setdefault("rounds_missing_usage", 0)
    tok.setdefault("partial", False)
    tok.setdefault("estimated_missing_tokens", 0)
    if exact_usage is not None:
        tok["rounds_with_usage"] = int(tok["rounds_with_usage"]) + 1
    else:
        tok["rounds_missing_usage"] = int(tok["rounds_missing_usage"]) + 1
        tok["partial"] = True
        if isinstance(estimated_usage, dict):
            tok["estimated_missing_tokens"] = int(tok["estimated_missing_tokens"]) + int(
                estimated_usage.get("total_tokens", 0)
            )
    return tok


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


def _format_retained_work_summary(
    checkpoints: list[dict[str, Any]],
    diff_info: dict[str, Any] | None,
    *,
    rollback_note: str | None = None,
) -> str:
    active = [cp for cp in checkpoints if cp.get("status") == "active"]
    lines: list[str] = []
    if rollback_note:
        lines.append(f"- Controlled rollback: {rollback_note}")
    if active:
        lines.append(f"- Retained active checkpoints ({len(active)}):")
        for cp in active[-8:]:
            lines.append(
                f"  - `{cp['checkpoint_id']}` (`{str(cp['commit_sha'])[:10]}` | stage=`{cp['stage']}` "
                f"| plan=v{cp.get('plan_version', 1)} | verify=`{cp.get('verification_status', 'unverified')}`): "
                f"{str(cp.get('summary') or '')[:140]}"
            )
    else:
        lines.append("- Retained active checkpoints: none (worktree is at base commit).")
    if isinstance(diff_info, dict) and int(diff_info.get("files_changed_count", 0)) > 0:
        files = [str(f["path"]) for f in (diff_info.get("files") or []) if isinstance(f, dict) and f.get("path")]
        lines.append(
            f"- Cumulative retained diff vs base: {diff_info['files_changed_count']} file(s) "
            f"(+{diff_info.get('total_insertions', 0)}/-{diff_info.get('total_deletions', 0)}): "
            + ", ".join(f"`{p}`" for p in files[:25])
        )
    return "\n".join(lines)


def _format_checkpoint_pointer(checkpoints: list[dict[str, Any]], base_commit: str) -> str:
    latest = get_latest_active_checkpoint(checkpoints)
    if latest:
        return (
            f"`{latest['checkpoint_id']}` @ `{str(latest['commit_sha'])[:12]}` "
            f"(plan=v{latest.get('plan_version', 1)}, stage={latest.get('stage')}, "
            f"verify={latest.get('verification_status')})"
        )
    return f"base @ `{base_commit[:12]}` (no checkpoints yet)"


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


def _format_protocol_retry_feedback(
    validation_report: dict[str, Any] | None,
    *,
    changed_files: list[str],
) -> str:
    """Format concise, factual protocol retry context when Builder structured output failed schema/consistency validation."""
    errors = list((validation_report or {}).get("errors") or [])
    source_err = str((validation_report or {}).get("source_error") or "invalid_builder_result")
    lines = [
        f"- Previous attempt exited 0, but its final structured JSON result failed strict schema/consistency validation (`{source_err}`).",
        "- This is a communication protocol retry (Repair/Replan quotas were NOT consumed; model, effort, and sandbox permissions are unchanged).",
    ]
    if errors:
        lines.append("- Validation error(s) that MUST be resolved in your final JSON response:")
        for err in errors[:10]:
            lines.append(f"  - {err}")
    if changed_files:
        lines.append(
            "- Existing worktree edits were preserved: "
            + ", ".join(f"`{p}`" for p in changed_files[:20])
        )
    lines.extend(
        [
            "- Inspect the current worktree, preserve valid edits, finish any remaining required work, and emit a final response strictly conforming to the JSON output schema.",
            "- Required top-level fields: `status`, `summary`, `files_changed`, `commands_run`, `acceptance_criteria_status`, `risks_or_notes`, `error_type`, `error_detail`, `plan_challenge` (no extra keys, no missing fields).",
            "- Ensure logical consistency: use `error_type: \"none\"` and `plan_challenge: null` for `completed` / `ready_for_verify` / `build_checkpoint`; use `error_type: \"plan_defect\"` and a non-null `plan_challenge` object ONLY when `status: \"plan_challenge\"`.",
        ]
    )
    return "\n".join(lines)


def _format_env_retry_feedback(
    env_exc: dict[str, Any],
    *,
    changed_files: list[str],
    writable_dirs: list[str],
    network_access: bool,
) -> str:
    """Format concise, factual context for the single non-escalating environment retry."""
    lines = [
        f"- Previous attempt failed due to environment/sandbox constraint (`{env_exc.get('kind')}`): {env_exc.get('detail')}",
        f"- Sandbox permissions remain locked (`{ENFORCED_SANDBOX_MODE}`, network_access={'enabled' if network_access else 'disabled (offline)'}).",
        "- Writable directories: " + ", ".join(f"`{d}`" for d in writable_dirs),
    ]
    failed_cmds = env_exc.get("failed_commands") or []
    if failed_cmds:
        lines.append("- Failed command(s) from previous attempt:")
        for item in failed_cmds[:5]:
            lines.append(
                f"  - `{item.get('command')}` (exit={item.get('exit_code')}): {str(item.get('summary') or '')[:200]}"
            )
    if changed_files:
        lines.append(
            "- Existing worktree edits were preserved: "
            + ", ".join(f"`{p}`" for p in changed_files[:20])
        )
    lines.extend(
        [
            "- Keep valid existing edits in the worktree.",
            "- Do NOT repeat unpermitted operations outside your writable directories or network boundary.",
            "- If the PLAN and specified Builder Checks can be completed cleanly within these boundaries, finish and return `status: \"ready_for_verify\"` or `status: \"completed\"` with `error_type: \"none\"`.",
            "- If a required dependency or specified Builder Check genuinely cannot execute inside this sandbox, stop immediately and return `status: \"blocked\"` with the exact `error_type` and `error_detail`.",
        ]
    )
    return "\n".join(lines)


def _format_execution_invariant_feedback(
    failure_category: str,
    reason: str,
    *,
    structured_result: dict[str, Any] | None,
    target_files: list[str] | None,
    repair_round: int,
) -> str:
    lines = [
        f"# Execution Invariant Feedback (Before Repair Round {repair_round})",
        "",
        f"The previous Builder round was rejected before verification (`{failure_category}`): {reason}",
        "",
        "## Required Action",
        "- Implement the complete immutable PLAN.md contract inside the isolated worktree in this round.",
        "- Do NOT stop early, do NOT return `status: \"partial\"`, and do NOT exit without editing the required files.",
        "- Run the sandbox-safe Builder Checks after completing your edits, then return `status: \"ready_for_verify\"` or `status: \"completed\"`.",
        "",
    ]
    unmet = [
        item
        for item in ((structured_result or {}).get("acceptance_criteria_status") or [])
        if isinstance(item, dict) and item.get("met") is False
    ]
    if unmet:
        lines.append("## Unmet Acceptance Criteria From Previous Attempt")
        for item in unmet[:15]:
            crit = str(item.get("criterion") or "").strip()
            ev = str(item.get("evidence") or "").strip()
            if crit:
                lines.append(f"- {crit}" + (f" — {ev}" if ev else ""))
        lines.append("")
    if target_files:
        lines.append("## Declared Target Files")
        lines.extend(f"- `{tf}`" for tf in target_files[:30])
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _format_verification_feedback(report: dict[str, Any], repair_round: int) -> str:
    lines = [
        f"# Verification Feedback (Before Repair Round {repair_round})",
        "",
        "Independent verification failed. Fix all issues below without weakening tests or altering the immutable plan contract.",
        "",
    ]
    ver_mode = str(report.get("verification_mode") or "full")
    omitted = [c for c in (report.get("checks") or []) if c.get("selection_status") == "omitted_by_scope"]
    if ver_mode == "incremental_failed" and omitted:
        lines.append(
            f"- **Incremental Verification Scope**: Ran {report.get('commands_executed', 0)}/{report.get('commands_total', 0)} "
            f"impacted check(s) first and stopped fast on failure ({len(omitted)} unaffected check(s) deferred until final full acceptance)."
        )
        lines.append("")
    if not report.get("contract_integrity", {}).get("valid", True):
        lines.append(f"- **Contract Integrity Violation**: {report['contract_integrity'].get('reason')}")
    for issue in report.get("diff_audit", {}).get("blocking_issues", []):
        lines.append(f"- **Integrity Audit Blocking Issue** (`{issue.get('file')}`): {issue.get('message')}")
    for chk in report.get("checks", []):
        if chk.get("executed", True) and not chk.get("passed"):
            lines.append(f"## Failed Check: `{chk['name']}` (`{chk['command']}`, exit={chk['exit_code']})")
            log_refs: list[str] = []
            if chk.get("stdout_log_path"):
                log_refs.append(f"stdout=`{chk['stdout_log_path']}`")
            if chk.get("stderr_log_path"):
                log_refs.append(f"stderr=`{chk['stderr_log_path']}`")
            if log_refs:
                lines.append(f"- Full logs: {', '.join(log_refs)}")
            stdout_body = str(chk.get("stdout_excerpt") or (chk.get("stdout_tail") or "")[-1500:]).strip()
            stderr_body = str(chk.get("stderr_excerpt") or (chk.get("stderr_tail") or "")[-1500:]).strip()
            if stdout_body:
                lines.extend(["```text", stdout_body, "```"])
            if stderr_body:
                lines.extend(["```text", stderr_body, "```"])
            lines.append("")
    return "\n".join(lines).strip() + "\n"


class Orchestrator:
    """High-level deterministic coordinator for Codex Dev tasks."""

    def __init__(self, home_dir: Path | None = None) -> None:
        self.home_dir = (home_dir or get_codex_dev_home()).resolve()
        self.store = TaskStore(self.home_dir)

    def resolve_task_id(self, task_id: str | None) -> str:
        if task_id:
            if not self.store.task_exists(task_id):
                raise FileNotFoundError(f"Task '{task_id}' does not exist in {self.store.tasks_dir}")
            return task_id
        active = self.store.get_active_task_id()
        if not active:
            raise FileNotFoundError("No active task found. Specify --task-id or initialize a new task.")
        return active

    def list_models(
        self,
        repo_path: Path | None = None,
        *,
        refresh: bool = False,
        allow_auto_refresh: bool = True,
    ) -> dict[str, Any]:
        cfg = load_config(repo_path=repo_path, home_dir=self.home_dir)
        catalog = load_or_discover_model_catalog(
            self.home_dir, cfg, force_refresh=refresh, allow_auto_refresh=allow_auto_refresh
        )
        models = list(catalog.get("models") or [])
        policy = cfg.get("model_policy") or {}
        model_config = build_model_config_snapshot(cfg, catalog)
        return {
            "config_home": str(self.home_dir),
            "catalog_source": model_config["catalog_source"],
            "catalog_status": model_config["catalog_status"],
            "catalog_source_updated_at": model_config["source_updated_at"],
            "catalog_fetched_at": model_config["fetched_at"],
            "catalog_attempted_at": model_config["attempted_at"],
            "catalog_stale": model_config["stale_catalog"],
            "catalog_last_error": model_config["last_error"],
            "models": models,
            "authorized_models": get_authorized_models(cfg, catalog_models=models),
            "default_model": policy.get("default_model"),
            "mode": policy.get("mode", "auto"),
            "locked": bool(policy.get("locked", False)),
            "allow_escalation": bool(policy.get("allow_escalation", True)),
            "complexity_routing": policy.get("complexity_routing") or {},
            "escalation_order": policy.get("escalation_order") or [],
            "reasoning_effort": policy.get("reasoning_effort", "medium"),
            "effort_locked": bool(policy.get("effort_locked", False)),
            "effort_by_complexity": policy.get("effort_by_complexity") or {},
            "effort_escalation_order": policy.get("effort_escalation_order") or list(ALLOWED_EFFORTS),
            "max_auto_effort": policy.get("max_auto_effort", "xhigh"),
            "auto_preview": model_config["auto_preview"],
            "health": model_config["health"],
            "model_config": model_config,
            "allowed_efforts": list(ALLOWED_EFFORTS),
            "disallowed_efforts": sorted(DISALLOWED_EFFORTS),
            "reviewer": cfg.get("reviewer") or {},
        }

    def update_model_policy(
        self,
        *,
        mode: str,
        default_model: str | None = None,
        locked: bool | None = None,
        reasoning_effort: str | None = None,
        effort_locked: bool | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Validate and atomically persist global Builder `model_policy` for newly created tasks."""
        cfg = load_config(home_dir=self.home_dir)
        catalog = load_or_discover_model_catalog(self.home_dir, cfg, force_refresh=refresh, allow_auto_refresh=True)
        updates = validate_global_model_policy_update(
            cfg,
            list(catalog.get("models") or []),
            mode=mode,
            default_model=default_model,
            locked=locked,
            reasoning_effort=reasoning_effort,
            effort_locked=effort_locked,
        )
        saved_policy = update_global_model_policy_file(self.home_dir, updates)
        return {"ok": True, "saved_policy": saved_policy, **self.list_models(allow_auto_refresh=False)}

    def _sync_diff_stats(self, state: dict[str, Any], worktree_path: Path, base_commit: str) -> dict[str, Any] | None:
        try:
            diff_info = inspect_worktree_changes(worktree_path, base_commit, include_diff=False)
            state["diff_stats"] = {
                "files_changed_count": diff_info["files_changed_count"],
                "total_insertions": diff_info["total_insertions"],
                "total_deletions": diff_info["total_deletions"],
                "added": diff_info["added"],
                "modified": diff_info["modified"],
                "deleted": diff_info["deleted"],
                "renamed": diff_info["renamed"],
                "untracked": diff_info["untracked"],
                "files": diff_info["files"],
            }
            return diff_info
        except Exception:
            return None

    def _create_checkpoint_locked(
        self,
        tid: str,
        tdir: Path,
        worktree_path: Path,
        state: dict[str, Any],
        *,
        stage: str,
        execution_mode: str,
        summary: str,
        verification_status: str = "unverified",
        review_status: str = "pending",
    ) -> dict[str, Any] | None:
        """Create a deterministic Git checkpoint commit in the isolated worktree and record it in checkpoints.json."""
        existing = load_checkpoints(tdir)
        next_cp_id = f"cp-{len(existing) + 1:03d}"
        plan_version = int(state.get("plan_version") or 1)
        round_num = int(state.get("repair_round", 0))
        attempt_num = int(state.get("execution_attempts", 0))
        commit_subject = f"codex-dev({next_cp_id}/{stage}): {summary.strip()[:120]}"
        commit_res = create_checkpoint_commit(
            worktree_path,
            commit_subject,
            trailers={
                "Codex-Dev-Task": tid,
                "Codex-Dev-Checkpoint": next_cp_id,
                "Codex-Dev-Stage": stage,
                "Codex-Dev-Mode": execution_mode,
                "Codex-Dev-Plan-Version": f"v{plan_version}",
                "Codex-Dev-Round": str(round_num),
            },
        )
        if not commit_res.get("committed"):
            return None

        entry = append_checkpoint(
            tdir,
            checkpoint_id=next_cp_id,
            commit_sha=str(commit_res["commit"]),
            parent_sha=str(commit_res["parent"]),
            stage=stage,
            execution_mode=execution_mode,
            plan_version=plan_version,
            plan_sha256=state.get("contract_sha256"),
            round_num=round_num,
            attempt=attempt_num,
            summary=summary.strip()[:300],
            files_changed=list(commit_res.get("files_changed") or []),
            verification_status=verification_status,
            review_status=review_status,
        )
        all_cps = load_checkpoints(tdir)
        state["checkpoints_summary"] = summarize_checkpoints(all_cps)
        self.store.append_event(
            tid,
            phase=state.get("current_phase") or "execute",
            agent="Orchestrator (Checkpoint)",
            event_type="checkpoint_created",
            message=(
                f"Created checkpoint {entry['checkpoint_id']} ({str(entry['commit_sha'])[:10]}, "
                f"stage={stage}, mode={execution_mode}, plan=v{plan_version}, "
                f"{len(entry['files_changed'])} file(s))"
            ),
            details={
                "checkpoint_id": entry["checkpoint_id"],
                "commit_sha": entry["commit_sha"],
                "stage": stage,
                "execution_mode": execution_mode,
                "plan_version": plan_version,
                "verification_status": verification_status,
                "files_changed": entry["files_changed"][:30],
            },
        )
        self.store.append_execution_log(
            tid,
            f"Checkpoint Created — `{entry['checkpoint_id']}` ({stage})",
            f"- Commit: `{entry['commit_sha']}` (parent `{str(entry['parent_sha'])[:12]}`)\n"
            f"- Mode: `{execution_mode}` | Plan: `v{plan_version}` | Verify: `{verification_status}`\n"
            f"- Summary: {entry['summary']}\n"
            f"- Files ({len(entry['files_changed'])}): {', '.join(f'`{f}`' for f in entry['files_changed'][:20]) or '(none)'}\n",
        )
        return entry

    def init_task(
        self,
        *,
        name: str,
        repo_path: Path,
        description: str = "",
        model_mode: str | None = None,
        model: str | None = None,
        lock_model: bool | None = None,
        complexity: str = "medium",
        reasoning_effort: str | None = None,
        lock_effort: bool | None = None,
        max_repair_rounds: int | None = None,
        max_verify_repairs: int | None = None,
        max_review_repairs: int | None = None,
        max_replan_rounds: int | None = None,
        verify_commands: list[str] | None = None,
        verify_env: list[str] | dict[str, str] | None = None,
        prepare_commands: list[str] | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a new task, validate model policy, and provision an isolated Git worktree."""
        self.store.ensure_dirs()
        repo_info = inspect_repo(repo_path)
        repo_root = Path(repo_info["repo_root"])
        cfg = load_config(repo_path=repo_root, home_dir=self.home_dir)
        parsed_verify_env = parse_env_assignments(verify_env)
        catalog = load_or_discover_model_catalog(self.home_dir, cfg, allow_auto_refresh=True)

        # Validate model & effort policy BEFORE creating worktree so invalid/locked overrides fail cleanly
        task_model_policy = resolve_task_model_policy(
            cfg,
            mode=model_mode,
            requested_model=model,
            locked=lock_model,
            complexity=complexity,
            reasoning_effort=reasoning_effort,
            lock_effort=lock_effort,
            cached_models=list(catalog.get("models") or []) or None,
        )

        tid = task_id or generate_task_id()
        tdir = self.store.task_dir(tid)
        if tdir.exists():
            raise FileExistsError(f"Task directory already exists: {tdir}")

        branch_prefix = str((cfg.get("git") or {}).get("branch_prefix") or "codex-dev/")
        branch_name = f"{branch_prefix}{tid}"
        worktree_path = self.store.worktrees_dir / tid

        wt_info = create_isolated_worktree(
            repo_root=repo_root,
            worktree_path=worktree_path,
            branch_name=branch_name,
            base_commit=repo_info["base_commit"],
        )

        created_at = utc_now()
        eff_max_verify = int(
            max_verify_repairs
            if max_verify_repairs is not None
            else (max_repair_rounds if max_repair_rounds is not None else cfg.get("max_verify_repairs", 4))
        )
        eff_max_review = int(
            max_review_repairs
            if max_review_repairs is not None
            else (max_repair_rounds if max_repair_rounds is not None else cfg.get("max_review_repairs", 3))
        )
        eff_max_replan = int(
            max_replan_rounds if max_replan_rounds is not None else cfg.get("max_replan_rounds", 2)
        )
        eff_resume_rounds = max(0, int(cfg.get("verify_repair_resume_rounds", 2)))
        max_repairs = int(
            max_repair_rounds if max_repair_rounds is not None else max(eff_max_verify, eff_max_review)
        )
        max_env_retries = min(1, max(0, int(cfg.get("max_env_retries", 1))))
        max_protocol_retries = min(2, max(0, int(cfg.get("max_protocol_retries", 1))))
        builder_cfg = cfg.get("builder") if isinstance(cfg.get("builder"), dict) else {}
        _, _, init_writable_dirs = resolve_builder_writable_dirs(
            tdir,
            Path(wt_info["worktree_path"]),
            cfg.get("builder_add_dirs") if isinstance(cfg.get("builder_add_dirs"), list) else None,
        )
        initial_boundary = {
            "sandbox_mode": validate_sandbox_mode(cfg.get("sandbox_mode")),
            "network_access": bool(builder_cfg.get("network_access", False)),
            "writable_dirs": init_writable_dirs,
            "builder_isolation": str(cfg.get("builder_isolation") or "strict"),
        }

        task_meta = {
            "task_id": tid,
            "name": name.strip() or tid,
            "description": description.strip(),
            "repo_path": str(repo_root),
            "base_branch": repo_info["base_branch"],
            "base_commit": repo_info["base_commit"],
            "main_repo_dirty_at_init": repo_info["main_repo_dirty"],
            "main_repo_dirty_count_at_init": repo_info["main_repo_dirty_count"],
            "branch": wt_info["branch"],
            "worktree_path": wt_info["worktree_path"],
            "explicit_verify_commands": verify_commands or [],
            "explicit_verify_env": parsed_verify_env,
            "explicit_prepare_commands": prepare_commands or [],
            "created_at": created_at,
        }

        initial_state = {
            "task_id": tid,
            "name": task_meta["name"],
            "status": STATE_CREATED,
            "previous_status": None,
            "current_phase": "plan",
            "current_agent": AGENT_BY_STATE[STATE_CREATED],
            "phases": {
                "plan": "running",
                "execute": "pending",
                "verify": "pending",
                "review": "pending",
            },
            "plan_version": 0,
            "execution_mode": EXECUTION_MODE_BUILD,
            "next_execution_mode": EXECUTION_MODE_BUILD,
            "next_retry_prefer_resume": False,
            "next_retry_kind": None,
            "session_strategy": "new",
            "active_session": None,
            "verify_repair_streak": 0,
            "verify_repair_resume_rounds": eff_resume_rounds,
            "quotas": {
                "verify_repair_count": 0,
                "max_verify_repairs": eff_max_verify,
                "review_repair_count": 0,
                "max_review_repairs": eff_max_review,
                "replan_count": 0,
                "max_replan_rounds": eff_max_replan,
                "retry_count": 0,
                "max_env_retries": max_env_retries,
                "protocol_retry_count": 0,
                "max_protocol_retries": max_protocol_retries,
            },
            "model_policy": task_model_policy,
            "model_history": [],
            "repair_round": 0,
            "max_repair_rounds": max_repairs,
            "env_prepared": False,
            "env_retry_count": 0,
            "max_env_retries": max_env_retries,
            "protocol_retry_count": 0,
            "max_protocol_retries": max_protocol_retries,
            "protocol_error": None,
            "environment_error": None,
            "sandbox_boundary": initial_boundary,
            "locked_sandbox_boundary": None,
            "prepare_head_sha": repo_info["base_commit"],
            "pre_prepare_allowed_files": [],
            "execution_attempts": 0,
            "failure_category": None,
            "last_error": None,
            "pending_plan_challenge": None,
            "retained_work_summary": None,
            "replan_reason": None,
            "rebuttal_note": None,
            "checkpoints_summary": summarize_checkpoints([]),
            "token_usage": {
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "available": False,
                "source": None,
                "rounds_with_usage": 0,
                "rounds_missing_usage": 0,
                "partial": False,
                "estimated_missing_tokens": 0,
            },
            "verification_summary": None,
            "diff_stats": {
                "files_changed_count": 0,
                "total_insertions": 0,
                "total_deletions": 0,
                "added": [],
                "modified": [],
                "deleted": [],
                "renamed": [],
                "untracked": [],
                "files": [],
            },
            "latest_review": None,
            "delivery": {
                "committed": False,
                "completed": False,
                "commit": None,
                "final_commit": None,
                "branch": wt_info["branch"],
                "clean": True,
                "checkpoints_count": 0,
            },
            "created_at": created_at,
            "updated_at": created_at,
        }

        with self.store.acquire_write_lock(tid):
            atomic_write_json(tdir / "task.json", task_meta)
            atomic_write_json(tdir / "state.json", initial_state)
            atomic_write_json(tdir / "reviews.json", [])
            save_checkpoints(tdir, [])
            atomic_write_text(
                tdir / "EXECUTION_LOG.md",
                f"# Execution Log — {task_meta['name']} (`{tid}`)\n\n"
                f"- Repository: `{repo_root}`\n"
                f"- Base branch / commit: `{repo_info['base_branch']}` @ `{repo_info['base_commit'][:12]}`\n"
                f"- Isolated worktree: `{wt_info['worktree_path']}` (branch `{wt_info['branch']}`)\n"
                f"- Builder model policy: `{task_model_policy['mode']}` -> `{task_model_policy['current_model']}` "
                f"(locked={task_model_policy['locked']})\n",
            )
            self.store.append_event(
                tid,
                phase="plan",
                agent=AGENT_BY_STATE[STATE_CREATED],
                event_type="task_created",
                message=f"Initialized task '{task_meta['name']}' in isolated worktree {wt_info['branch']}",
                details={
                    "repo_path": str(repo_root),
                    "worktree_path": wt_info["worktree_path"],
                    "model": task_model_policy["current_model"],
                    "model_mode": task_model_policy["mode"],
                    "locked": task_model_policy["locked"],
                },
            )
            self.store.set_active_task(tid, str(repo_root), task_meta["name"])

        return {"task": task_meta, "state": initial_state}

    def save_plan(
        self,
        task_id: str | None,
        plan_text: str,
        *,
        verify_commands: list[str] | None = None,
        verify_env: list[str] | dict[str, str] | None = None,
        prepare_commands: list[str] | None = None,
        target_files: list[str] | None = None,
        allow_replan: bool = False,
        replan_reason: str | None = None,
        retained_checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        """Save versioned immutable PLAN.md contract and transition CREATED/BLOCKED/FAILED -> PLANNED."""
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)
        parsed_verify_env = parse_env_assignments(verify_env)
        with self.store.acquire_write_lock(tid):
            state = self.store.load_state(tid)
            meta = self.store.load_task_meta(tid)
            if parsed_verify_env:
                merged_env = dict(meta.get("explicit_verify_env") or {})
                merged_env.update(parsed_verify_env)
                meta["explicit_verify_env"] = merged_env
                atomic_write_json(tdir / "task.json", meta)
            effective_verify = verify_commands if verify_commands is not None else (meta.get("explicit_verify_commands") or None)
            effective_prepare = prepare_commands if prepare_commands is not None else (meta.get("explicit_prepare_commands") or None)
            contract = save_immutable_contract(
                tdir,
                plan_text,
                explicit_verify_commands=effective_verify,
                explicit_prepare_commands=effective_prepare,
                explicit_target_files=target_files,
                allow_replan=allow_replan,
                replan_reason=replan_reason,
                retained_checkpoint_id=retained_checkpoint_id,
            )
            plan_ver = int(contract.get("plan_version") or contract.get("version") or 1)
            state["plan_version"] = plan_ver
            state["contract_sha256"] = contract["plan_sha256"]
            state["acceptance_criteria"] = contract["acceptance_criteria"]
            state["out_of_scope"] = contract.get("out_of_scope") or []
            state["environment_requirements"] = contract.get("environment_requirements") or []
            state["env_prepared"] = False
            state["pending_plan_challenge"] = None
            state["rebuttal_note"] = None

            if allow_replan and plan_ver > 1:
                state["next_execution_mode"] = EXECUTION_MODE_REPLAN
                state["active_session"] = None
                state["verify_repair_streak"] = 0
                state["replan_reason"] = replan_reason
                checkpoints = load_checkpoints(tdir)
                wt_diff = self._sync_diff_stats(state, Path(meta["worktree_path"]), meta["base_commit"])
                state["retained_work_summary"] = _format_retained_work_summary(checkpoints, wt_diff)
            else:
                state["next_execution_mode"] = EXECUTION_MODE_BUILD

            cfg = load_config(repo_path=Path(meta["repo_path"]), home_dir=self.home_dir)
            catalog = load_or_discover_model_catalog(self.home_dir, cfg, allow_auto_refresh=False)
            promotion = promote_policy_for_plan_scope(
                state["model_policy"],
                cfg,
                contract,
                cached_models=list(catalog.get("models") or []) or None,
            )

            self.store.transition(
                tid,
                state,
                STATE_PLANNED,
                event_type="plan_saved",
                message=f"Saved immutable PLAN.md v{plan_ver} contract ({len(contract['acceptance_criteria'])} acceptance criteria)",
                details={
                    "plan_version": plan_ver,
                    "plan_sha256": contract["plan_sha256"],
                    "acceptance_criteria_count": len(contract["acceptance_criteria"]),
                    "target_files": contract["target_files"],
                    "environment_requirements": contract.get("environment_requirements") or [],
                    "replan": bool(allow_replan and plan_ver > 1),
                },
            )
            if promotion.get("promoted"):
                self.store.append_event(
                    tid,
                    phase="plan",
                    agent="Orchestrator",
                    event_type="plan_scope_promoted",
                    message=str(promotion.get("reason") or "Promoted task model policy based on PLAN.md scope."),
                    details=promotion,
                )
            env_reqs = contract.get("environment_requirements") or []
            self.store.append_execution_log(
                tid,
                f"Plan Contract v{plan_ver} Locked",
                f"- Plan version: `v{plan_ver}` | SHA-256: `{contract['plan_sha256']}`\n"
                f"- Acceptance criteria: {len(contract['acceptance_criteria'])}\n"
                f"- Target files: {', '.join(contract['target_files']) or '(unspecified)'}\n"
                + (f"- Replan reason: {replan_reason}\n" if replan_reason else "")
                + (f"- Environment requirements: {'; '.join(env_reqs)}\n" if env_reqs else "")
                + (
                    f"- Scope auto-promotion: {promotion['reason']}\n"
                    if promotion.get("promoted")
                    else ""
                ),
            )
            res: dict[str, Any] = {"task_id": tid, "contract": contract, "state": state}
            if promotion.get("promoted"):
                res["plan_scope_promotion"] = promotion
            return res

    def _compute_config_sandbox_boundary(
        self,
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

    def _run_pre_prepare_locked(
        self,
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
            self.store.append_event(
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
            self.store.append_execution_log(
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
            self.store.transition(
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
            cp = self._create_checkpoint_locked(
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
            refreshed = self._compute_config_sandbox_boundary(tdir, worktree_path, cfg)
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
            self.store.transition(
                tid,
                state,
                resume_state,
                event_type="environment_unblocked",
                message="Environment preparation succeeded; task unblocked and ready for Builder execution.",
                details={"resumed_to": resume_state},
            )
        else:
            self.store.save_state(tid, state)

        return {"ok": True, "prepare": prep_report}

    def execute_round(
        self,
        task_id: str | None,
        *,
        override_model: str | None = None,
        override_effort: str | None = None,
        timeout_sec: int | None = None,
        idle_timeout_sec: int | None = None,
        escalate_model: bool = False,
        prepare_commands: list[str] | None = None,
        prepare_env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Run pre-Builder readiness gate, then execute Codex CLI Builder inside the isolated worktree."""
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)

        with self.store.acquire_write_lock(tid):
            (tdir / ".cancel").unlink(missing_ok=True)
            meta = self.store.load_task_meta(tid)
            state = self.store.load_state(tid)
            cfg = load_config(repo_path=Path(meta["repo_path"]), home_dir=self.home_dir)
            discovered_models = list(load_or_discover_model_catalog(self.home_dir, cfg, allow_auto_refresh=False).get("models") or [])
            worktree_path = Path(meta["worktree_path"])

            # 1. Verify immutable plan contract before anything else
            contract_check = verify_contract_integrity(tdir)
            if not contract_check["valid"]:
                self.store.transition(
                    tid,
                    state,
                    STATE_FAILED,
                    event_type="contract_violation",
                    message=contract_check["reason"],
                    failure_category="contract_violation",
                    last_error=contract_check["reason"],
                )
                return {"ok": False, "task_id": tid, "state": state, "error": contract_check["reason"]}

            # 2. Enforce pre-Builder environment & dependency readiness gate (NEVER start Builder if unprepared)
            if not state.get("env_prepared", False) or prepare_commands is not None:
                prep_res = self._run_pre_prepare_locked(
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

            # 3. Lock immutable sandbox boundary on initial execution; never expand permissions on retries
            configured_boundary = self._compute_config_sandbox_boundary(tdir, worktree_path, cfg)
            locked_raw = state.get("locked_sandbox_boundary")
            if not isinstance(locked_raw, dict):
                locked_raw = configured_boundary
                state["locked_sandbox_boundary"] = locked_raw
            sandbox_mode = validate_sandbox_mode(locked_raw.get("sandbox_mode"))
            locked_network_access = bool(locked_raw.get("network_access", False))
            locked_extra_add_dirs = list(locked_raw.get("extra_add_dirs") or [])
            locked_isolation = str(locked_raw.get("builder_isolation") or "strict")
            _, _, locked_writable_dirs = resolve_builder_writable_dirs(tdir, worktree_path, locked_extra_add_dirs)
            public_boundary = {
                "sandbox_mode": sandbox_mode,
                "network_access": locked_network_access,
                "writable_dirs": locked_writable_dirs,
                "builder_isolation": locked_isolation,
            }
            state["sandbox_boundary"] = public_boundary
            builder_cfg = cfg.get("builder") if isinstance(cfg.get("builder"), dict) else {}
            builder_env_cfg = cfg.get("builder_env") if isinstance(cfg.get("builder_env"), dict) else None

            # 3b. Per-attempt host-side upstream connectivity preflight (fail fast before spawning Builder)
            if bool(builder_cfg.get("preflight_connectivity", True)):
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
                    self.store.append_execution_log(
                        tid,
                        "Pre-Builder Upstream Connectivity Preflight (FAILED)",
                        f"- Target: `{preflight['target_url']}` (host=`{preflight['host']}`, port=`{preflight['port']}`)\n"
                        f"- Resolved IPs: `{preflight['resolved_ips'] or 'none'}` | Proxy: `{preflight['proxy_used'] or 'direct/TUN'}`\n"
                        f"- Duration: `{preflight['duration_sec']}s` (timeout=`{preflight['timeout_sec']}s`)\n"
                        f"- Error: {preflight['error']}\n"
                        + (f"- Hint: {preflight['hint']}\n" if preflight.get("hint") else ""),
                    )
                    self.store.transition(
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
                self.store.append_event(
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

            # 4. Determine Execution Mode, Session Strategy, and (Model, Effort) Plan
            repair_round = int(state.get("repair_round", 0))
            quotas = state.setdefault(
                "quotas",
                {
                    "verify_repair_count": 0,
                    "max_verify_repairs": int(state.get("max_repair_rounds", 4)),
                    "review_repair_count": 0,
                    "max_review_repairs": int(state.get("max_repair_rounds", 3)),
                    "replan_count": 0,
                    "max_replan_rounds": 2,
                    "retry_count": 0,
                    "max_env_retries": int(state.get("max_env_retries", 1)),
                },
            )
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
                self.store.transition(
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
            self.store.transition(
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
                    "sandbox_boundary": public_boundary,
                },
            )

            plan_path = tdir / "PLAN.md"
            plan_text = plan_path.read_text(encoding="utf-8")
            contract_doc = read_json(tdir / "contract.json") or {}
            plan_version = int(contract_doc.get("plan_version") or contract_doc.get("version") or state.get("plan_version") or 1)
            builder_checks = list(contract_doc.get("builder_checks") or [])
            target_files = list(contract_doc.get("target_files") or [])
            out_of_scope = list(contract_doc.get("out_of_scope") or [])
            acceptance_criteria = list(contract_doc.get("acceptance_criteria") or [])
            feedback_path = tdir / "FEEDBACK.md"
            feedback_text = feedback_path.read_text(encoding="utf-8") if feedback_path.is_file() else ""
            checkpoints_before = load_checkpoints(tdir)
            pre_round_head = get_head_commit(worktree_path)

            eff_timeout, eff_idle_timeout = resolve_codex_timeouts(
                cfg,
                explicit_timeout_sec=timeout_sec,
                explicit_idle_timeout_sec=idle_timeout_sec,
                complexity=state["model_policy"].get("complexity"),
                reasoning_effort=selection.reasoning_effort,
            )
            codex_bin = str(cfg.get("codex_binary") or "codex")
            active_grace_sec = int(cfg.get("codex_active_grace_sec", 300))

            def _live_usage_cb(usage: dict[str, Any]) -> None:
                state["token_usage"] = _merge_token_totals(state.get("token_usage"), usage)
                self.store.save_state(tid, state)

            def _compose_prompts(
                *,
                mode: str,
                is_resume: bool,
                env_retry_feedback: str | None = None,
                eff_retry_kind: str = "environment",
            ) -> tuple[str, str | None]:
                """Return (primary_prompt, fallback_new_session_prompt)."""
                if mode == EXECUTION_MODE_RETRY:
                    retry_file = (
                        tdir / "PROTOCOL_RETRY_CONTEXT.md"
                        if eff_retry_kind == "protocol"
                        else tdir / "ENV_RETRY_CONTEXT.md"
                    )
                    ctx = (
                        env_retry_feedback
                        or (
                            retry_file.read_text(encoding="utf-8")
                            if retry_file.is_file()
                            else ""
                        )
                        or feedback_text
                        or "Previous attempt was interrupted before completion. Continue cleanly within the locked sandbox."
                    )
                    prim = build_retry_prompt(
                        task_name=meta["name"],
                        retry_context=ctx,
                        worktree_path=worktree_path,
                        is_resume=is_resume,
                        retry_kind=eff_retry_kind,
                        plan_text=None if is_resume else plan_text,
                        plan_version=plan_version,
                        feedback_text=feedback_text if (not is_resume and repair_round > 0 and eff_retry_kind == "environment") else None,
                        writable_dirs=locked_writable_dirs,
                        builder_checks=builder_checks or None,
                        builder_network_access=locked_network_access,
                    )
                    fb = (
                        build_retry_prompt(
                            task_name=meta["name"],
                            retry_context=ctx,
                            worktree_path=worktree_path,
                            is_resume=False,
                            retry_kind=eff_retry_kind,
                            plan_text=plan_text,
                            plan_version=plan_version,
                            feedback_text=feedback_text if repair_round > 0 else None,
                            writable_dirs=locked_writable_dirs,
                            builder_checks=builder_checks or None,
                            builder_network_access=locked_network_access,
                        )
                        if is_resume
                        else None
                    )
                    return prim, fb

                if mode == EXECUTION_MODE_VERIFY_REPAIR:
                    cp_ptr = _format_checkpoint_pointer(checkpoints_before, meta["base_commit"])
                    prim = build_verify_repair_prompt(
                        task_name=meta["name"],
                        verification_feedback=feedback_text or "Independent verification failed. Inspect and fix all failures.",
                        repair_round=repair_round,
                        worktree_path=worktree_path,
                        is_resume=is_resume,
                        plan_text=None if is_resume else plan_text,
                        plan_version=plan_version,
                        writable_dirs=locked_writable_dirs,
                        builder_checks=builder_checks or None,
                        builder_network_access=locked_network_access,
                        checkpoint_summary=cp_ptr,
                    )
                    fb = (
                        build_verify_repair_prompt(
                            task_name=meta["name"],
                            verification_feedback=feedback_text or "Independent verification failed. Inspect and fix all failures.",
                            repair_round=repair_round,
                            worktree_path=worktree_path,
                            is_resume=False,
                            plan_text=plan_text,
                            plan_version=plan_version,
                            writable_dirs=locked_writable_dirs,
                            builder_checks=builder_checks or None,
                            builder_network_access=locked_network_access,
                            checkpoint_summary=cp_ptr,
                        )
                        if is_resume
                        else None
                    )
                    return prim, fb

                if mode == EXECUTION_MODE_REVIEW_REPAIR:
                    cur_files = [
                        str(f["path"])
                        for f in (state.get("diff_stats") or {}).get("files", [])
                        if isinstance(f, dict) and f.get("path")
                    ]
                    prim = build_review_repair_prompt(
                        task_name=meta["name"],
                        review_feedback=feedback_text or "Address all requested code review changes.",
                        repair_round=repair_round,
                        worktree_path=worktree_path,
                        writable_dirs=locked_writable_dirs,
                        builder_network_access=locked_network_access,
                        target_files=target_files or None,
                        out_of_scope=out_of_scope or None,
                        acceptance_criteria=acceptance_criteria or None,
                        builder_checks=builder_checks or None,
                        checkpoint_pointer=_format_checkpoint_pointer(checkpoints_before, meta["base_commit"]),
                        changed_files=cur_files or None,
                        plan_file_path=plan_path,
                    )
                    return prim, None

                if mode == EXECUTION_MODE_REPLAN:
                    retained = str(state.get("retained_work_summary") or "").strip()
                    if not retained:
                        wt_diff = inspect_worktree_changes(worktree_path, meta["base_commit"], include_diff=False)
                        retained = _format_retained_work_summary(checkpoints_before, wt_diff)
                    prim = build_replan_prompt(
                        task_name=meta["name"],
                        plan_text=plan_text,
                        plan_version=plan_version,
                        worktree_path=worktree_path,
                        retained_summary=retained,
                        replan_reason=state.get("replan_reason"),
                        writable_dirs=locked_writable_dirs,
                        builder_checks=builder_checks or None,
                        builder_network_access=locked_network_access,
                    )
                    return prim, None

                # Default: BUILD mode
                prim = build_build_prompt(
                    task_name=meta["name"],
                    plan_text=plan_text,
                    plan_version=plan_version,
                    worktree_path=worktree_path,
                    writable_dirs=locked_writable_dirs,
                    builder_checks=builder_checks or None,
                    builder_network_access=locked_network_access,
                    rebuttal_note=state.get("rebuttal_note"),
                )
                latest = get_latest_active_checkpoint(checkpoints_before)
                if latest and latest["stage"] == "build_unit":
                    prim += "\nContinue from the retained build units:\n" + _format_retained_work_summary(
                        checkpoints_before, state.get("diff_stats"),
                    )
                return prim, None

            def _run_single_builder_attempt(
                *,
                attempt_mode: str,
                attempt_resume_id: str | None,
                primary_prompt: str,
                fb_prompt: str | None,
                attempt_timeout: int,
                remaining_extensions: int,
                is_env_retry: bool,
                is_protocol_retry: bool = False,
            ) -> CodexRunOutcome:
                attempt_num = int(state.get("execution_attempts", 0)) + 1
                state["execution_attempts"] = attempt_num
                self.store.save_state(tid, state)

                att_outcome = run_codex_exec(
                    store=self.store,
                    task_id=tid,
                    worktree_path=worktree_path,
                    codex_binary=codex_bin,
                    model=selection.model,
                    sandbox_mode=sandbox_mode,
                    reasoning_effort=selection.reasoning_effort,
                    prompt=primary_prompt,
                    timeout_sec=attempt_timeout,
                    repair_round=repair_round,
                    attempt=attempt_num,
                    idle_timeout_sec=eff_idle_timeout,
                    post_turn_grace_sec=float(cfg.get("codex_post_turn_grace_sec", 4)),
                    active_grace_sec=active_grace_sec,
                    active_grace_window_sec=int(cfg.get("codex_active_grace_window_sec", 60)),
                    max_active_extensions=remaining_extensions,
                    builder_env=builder_env_cfg,
                    builder_add_dirs=locked_extra_add_dirs or None,
                    builder_isolation=locked_isolation,
                    builder_network_access=locked_network_access,
                    max_consecutive_transport_errors=int(builder_cfg.get("max_consecutive_transport_errors", 5)),
                    execution_mode=attempt_mode,
                    resume_session_id=attempt_resume_id,
                    fallback_prompt=fb_prompt,
                    on_token_usage=_live_usage_cb,
                )

                state["session_strategy"] = att_outcome.session_strategy
                if att_outcome.thread_id:
                    prev_sess = state.get("active_session") if isinstance(state.get("active_session"), dict) else {}
                    same_tid = prev_sess.get("thread_id") == att_outcome.thread_id
                    state["active_session"] = {
                        "thread_id": att_outcome.thread_id,
                        "model": selection.model,
                        "reasoning_effort": selection.reasoning_effort,
                        "plan_version": plan_version,
                        "mode": attempt_mode,
                        "turns": (int(prev_sess.get("turns", 0)) + 1) if same_tid else 1,
                        "updated_at": utc_now(),
                    }

                state["token_usage"] = _record_attempt_token_accounting(
                    state.get("token_usage"),
                    exact_usage=att_outcome.token_usage,
                    estimated_usage=att_outcome.estimated_token_usage,
                )

                if is_env_retry:
                    history_entry = make_model_history_entry(
                        round_num=repair_round,
                        role="builder",
                        model_name=selection.model,
                        mode=selection.mode,
                        reason=(
                            f"Environment retry {state.get('env_retry_count', 1)}/{state.get('max_env_retries', 1)} "
                            f"retaining model '{selection.model}' and effort '{selection.reasoning_effort}' (no escalation, permissions unchanged)."
                        ),
                        token_usage=att_outcome.token_usage,
                        execution_mode=EXECUTION_MODE_RETRY,
                        session_strategy=att_outcome.session_strategy,
                        thread_id=att_outcome.thread_id,
                    )
                    history_entry["locked"] = selection.locked
                    history_entry["reasoning_effort"] = selection.reasoning_effort
                    history_entry["env_retry"] = True
                    history_entry["protocol_retry"] = False
                elif is_protocol_retry:
                    history_entry = make_model_history_entry(
                        round_num=repair_round,
                        role="builder",
                        model_name=selection.model,
                        mode=selection.mode,
                        reason=(
                            f"Protocol retry {state.get('protocol_retry_count', 1)}/{state.get('max_protocol_retries', 1)} "
                            f"after invalid_builder_result, retaining model '{selection.model}' and effort '{selection.reasoning_effort}' "
                            "(no escalation, repair quotas preserved)."
                        ),
                        token_usage=att_outcome.token_usage,
                        execution_mode=EXECUTION_MODE_RETRY,
                        session_strategy=att_outcome.session_strategy,
                        thread_id=att_outcome.thread_id,
                    )
                    history_entry["locked"] = selection.locked
                    history_entry["reasoning_effort"] = selection.reasoning_effort
                    history_entry["env_retry"] = False
                    history_entry["protocol_retry"] = True
                else:
                    history_entry = make_model_history_entry(
                        round_num=repair_round,
                        role="builder",
                        selection=selection,
                        token_usage=att_outcome.token_usage,
                        execution_mode=attempt_mode,
                        session_strategy=att_outcome.session_strategy,
                        thread_id=att_outcome.thread_id,
                    )
                    history_entry["env_retry"] = False
                    history_entry["protocol_retry"] = False
                history_entry["attempt"] = attempt_num
                if att_outcome.token_usage is None and att_outcome.estimated_token_usage is not None:
                    history_entry["estimated_token_usage"] = att_outcome.estimated_token_usage
                state.setdefault("model_history", []).append(history_entry)

                self._sync_diff_stats(state, worktree_path, meta["base_commit"])

                retry_tag = (
                    " [Environment Retry]"
                    if is_env_retry
                    else (" [Protocol Retry]" if is_protocol_retry else "")
                )
                self.store.append_execution_log(
                    tid,
                    f"Builder Round {repair_round} Attempt {attempt_num}{retry_tag} ({attempt_mode}/{att_outcome.session_strategy} · {selection.model})",
                    f"- Mode: `{attempt_mode}` | Session: `{att_outcome.session_strategy}`"
                    + (f" (`{att_outcome.thread_id}`)" if att_outcome.thread_id else "")
                    + "\n"
                    f"- Exit code: `{att_outcome.exit_code}` | Duration: `{att_outcome.duration_sec}s` "
                    f"(timeout={attempt_timeout}s, idle_timeout={eff_idle_timeout}s)\n"
                    f"- Sandbox: `{sandbox_mode}` (network_access=`{locked_network_access}`)\n"
                    f"- Timed out: `{att_outcome.timed_out}` ({att_outcome.timeout_reason or 'n/a'}) | Cancelled: `{att_outcome.cancelled}`\n"
                    f"- JSONL log: `{att_outcome.raw_jsonl_path}`\n"
                    f"- Selection rationale: {history_entry['reason']}\n"
                    f"- Token usage: `{att_outcome.token_usage or 'unavailable'}`\n"
                    f"- Summary: {(att_outcome.structured_result or {}).get('summary') or att_outcome.error_message or 'N/A'}\n",
                )
                return att_outcome

            def _run_builder(
                *,
                attempt_mode: str,
                attempt_resume_id: str | None,
                env_retry_feedback: str | None = None,
                is_env_retry: bool = False,
                is_protocol_retry: bool = False,
                eff_retry_kind: str = "environment",
            ) -> CodexRunOutcome:
                prompt, fallback = _compose_prompts(
                    mode=attempt_mode, is_resume=bool(attempt_resume_id),
                    env_retry_feedback=env_retry_feedback, eff_retry_kind=eff_retry_kind,
                )
                if state.get("build_in_progress") and attempt_mode == EXECUTION_MODE_RETRY:
                    prompt += "\n" + BUILD_CHECKPOINT_INSTRUCTIONS
                    if fallback:
                        fallback += "\n" + BUILD_CHECKPOINT_INSTRUCTIONS

                deadline = time.monotonic() + eff_timeout
                attempt_timeout = eff_timeout
                remaining_extensions = int(cfg.get("codex_max_active_extensions", 2))
                while True:
                    outcome = _run_single_builder_attempt(
                        attempt_mode=attempt_mode, attempt_resume_id=attempt_resume_id,
                        primary_prompt=prompt, fb_prompt=fallback,
                        attempt_timeout=attempt_timeout, remaining_extensions=remaining_extensions,
                        is_env_retry=is_env_retry,
                        is_protocol_retry=is_protocol_retry,
                    )
                    result = outcome.structured_result or {}
                    if not outcome.ok or result.get("status") != "build_checkpoint":
                        return outcome
                    summary = str(result.get("summary") or "").strip()
                    if not state.get("build_in_progress") or not summary or result.get("error_type") != "none":
                        return outcome
                    checkpoint = self._create_checkpoint_locked(
                        tid, tdir, worktree_path, state, stage="build_unit",
                        execution_mode=attempt_mode, summary=summary,
                    )
                    if checkpoint is None:
                        return outcome

                    deadline += outcome.active_extensions_used * active_grace_sec
                    remaining_extensions -= outcome.active_extensions_used
                    attempt_timeout = math.ceil(deadline - time.monotonic())
                    if attempt_timeout <= 0:
                        outcome.ok = False
                        outcome.timed_out = True
                        outcome.timeout_reason = "wall_clock"
                        outcome.failure_category = "timeout"
                        outcome.error_message = "Build time budget exhausted after saving " + checkpoint["checkpoint_id"]
                        return outcome
                    attempt_mode = EXECUTION_MODE_BUILD
                    attempt_resume_id = outcome.thread_id
                    is_env_retry = False
                    is_protocol_retry = False
                    full_prompt, _ = _compose_prompts(mode=attempt_mode, is_resume=False)
                    continuation = (
                        f"Checkpoint {checkpoint['checkpoint_id']} saved: {summary}. "
                        "Inspect the retained worktree and continue with the next unfinished PLAN unit. "
                        + BUILD_CHECKPOINT_INSTRUCTIONS
                    )
                    if attempt_resume_id:
                        prompt, fallback = continuation, full_prompt + "\n" + continuation
                    else:
                        prompt, fallback = full_prompt + "\n" + continuation, None

            outcome = _run_builder(
                attempt_mode=exec_plan.execution_mode,
                attempt_resume_id=exec_plan.resume_session_id,
                is_env_retry=False,
                eff_retry_kind=retry_kind,
            )

            # Clear one-shot retry hints once attempted (re-set below if another retry is needed)
            state["next_retry_prefer_resume"] = False
            state["next_retry_kind"] = None
            state["rebuttal_note"] = None

            if outcome.cancelled:
                self.store.transition(
                    tid,
                    state,
                    STATE_BLOCKED,
                    event_type="builder_cancelled",
                    message=outcome.error_message or "Builder execution cancelled.",
                    failure_category="cancelled",
                    last_error=outcome.error_message,
                )
                return {"ok": False, "task_id": tid, "outcome": outcome.__dict__, "state": state}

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
                self.store.transition(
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

            # 4b. Protocol / Structured Result Validation Gate (1 automatic retry, no model escalation, no repair/replan quota consumed)
            if outcome.failure_category == "invalid_builder_result":
                first_validation = dict(outcome.result_validation or {})
                jsonl_paths = [outcome.raw_jsonl_path]
                proto_retry_count = int(state.get("protocol_retry_count", 0))
                max_proto_retries = min(2, max(0, int(state.get("max_protocol_retries", cfg.get("max_protocol_retries", 1)))))
                quotas.setdefault("protocol_retry_count", proto_retry_count)
                quotas.setdefault("max_protocol_retries", max_proto_retries)

                self.store.append_event(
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
                    changed_paths = [
                        str(f["path"])
                        for f in (state.get("diff_stats") or {}).get("files", [])
                        if isinstance(f, dict) and f.get("path")
                    ]
                    proto_fb = _format_protocol_retry_feedback(
                        first_validation,
                        changed_files=changed_paths,
                    )
                    atomic_write_text(tdir / "PROTOCOL_RETRY_CONTEXT.md", proto_fb + "\n")
                    self.store.append_event(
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
                    outcome = _run_builder(
                        attempt_mode=EXECUTION_MODE_RETRY,
                        attempt_resume_id=outcome.thread_id,
                        env_retry_feedback=proto_fb,
                        is_env_retry=False,
                        is_protocol_retry=True,
                        eff_retry_kind="protocol",
                    )
                    jsonl_paths.append(outcome.raw_jsonl_path)

                    if outcome.cancelled:
                        self.store.transition(
                            tid,
                            state,
                            STATE_BLOCKED,
                            event_type="builder_cancelled",
                            message=outcome.error_message or "Builder execution cancelled.",
                            failure_category="cancelled",
                            last_error=outcome.error_message,
                        )
                        return {"ok": False, "task_id": tid, "outcome": outcome.__dict__, "state": state}

                    if outcome.failure_category == "upstream_connectivity_failure":
                        err_msg = (outcome.error_message or "Codex CLI upstream connectivity failure.")[:800]
                        state["next_execution_mode"] = EXECUTION_MODE_RETRY
                        state["next_retry_prefer_resume"] = bool(outcome.has_model_progress and outcome.thread_id)
                        state["next_retry_kind"] = "transient" if outcome.has_model_progress else "protocol"
                        self.store.transition(
                            tid,
                            state,
                            STATE_BLOCKED,
                            event_type="upstream_connectivity_blocked",
                            message=f"Builder aborted due to upstream connectivity failure during protocol retry (quotas preserved): {err_msg[:300]}",
                            failure_category="upstream_connectivity_failure",
                            last_error=err_msg,
                            details={"stage": "execute", "exit_code": outcome.exit_code, "repair_round": repair_round},
                        )
                        return {
                            "ok": False,
                            "stage": "execute",
                            "next_action": "blocked_connectivity",
                            "task_id": tid,
                            "outcome": outcome.__dict__,
                            "state": state,
                        }

                    if outcome.failure_category != "invalid_builder_result":
                        state["protocol_error"] = None
                        self.store.append_event(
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
                    changed_paths = [
                        str(f["path"])
                        for f in (state.get("diff_stats") or {}).get("files", [])
                        if isinstance(f, dict) and f.get("path")
                    ]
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
                    self.store.append_execution_log(
                        tid,
                        "Invalid Builder Result Blocked (Protocol Failure)",
                        f"- Source error: `{proto_report['source_error']}`\n"
                        f"- Protocol retries used: `{state['protocol_retry_count']}/{max_proto_retries}` (Repair round preserved at `{repair_round}`)\n"
                        f"- Errors:\n" + "\n".join(f"  - {e}" for e in (retry_validation.get("errors") or first_validation.get("errors") or [])[:10]) + "\n",
                    )
                    self.store.transition(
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
                    return {
                        "ok": False,
                        "stage": "execute",
                        "next_action": "blocked_invalid_builder_result",
                        "task_id": tid,
                        "outcome": outcome.__dict__,
                        "protocol_report": proto_report,
                        "state": state,
                    }

            # 5. Separate Environment Exception Handling (max 1 automatic retry, no model escalation, no permission expansion, no repair/replan quota consumed)
            env_exc = classify_environment_exception(outcome)
            if env_exc is not None:
                first_env_exc = env_exc
                jsonl_paths = [outcome.raw_jsonl_path]
                env_retry_count = int(state.get("env_retry_count", 0))
                max_env_retries = min(1, max(0, int(state.get("max_env_retries", 1))))

                self.store.append_event(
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
                    changed_paths = [
                        str(f["path"])
                        for f in (state.get("diff_stats") or {}).get("files", [])
                        if isinstance(f, dict) and f.get("path")
                    ]
                    env_fb = _format_env_retry_feedback(
                        first_env_exc,
                        changed_files=changed_paths,
                        writable_dirs=locked_writable_dirs,
                        network_access=locked_network_access,
                    )
                    atomic_write_text(tdir / "ENV_RETRY_CONTEXT.md", env_fb + "\n")
                    self.store.append_event(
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
                            "sandbox_boundary": public_boundary,
                            "first_error": first_env_exc,
                        },
                    )

                    outcome = _run_builder(
                        attempt_mode=EXECUTION_MODE_RETRY,
                        attempt_resume_id=None,
                        env_retry_feedback=env_fb,
                        is_env_retry=True,
                        eff_retry_kind="environment",
                    )
                    jsonl_paths.append(outcome.raw_jsonl_path)

                    if outcome.cancelled:
                        self.store.transition(
                            tid,
                            state,
                            STATE_BLOCKED,
                            event_type="builder_cancelled",
                            message=outcome.error_message or "Builder execution cancelled.",
                            failure_category="cancelled",
                            last_error=outcome.error_message,
                        )
                        return {"ok": False, "task_id": tid, "outcome": outcome.__dict__, "state": state}

                    retry_env_exc = classify_environment_exception(outcome)
                    # A build continuation can fail after the environment retry already saved its unit.
                    if retry_env_exc is None and (outcome.ok or outcome.execution_mode == EXECUTION_MODE_BUILD):
                        final_env_exc = None
                        state["environment_error"] = None
                        self.store.append_event(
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
                    changed_paths = [
                        str(f["path"])
                        for f in (state.get("diff_stats") or {}).get("files", [])
                        if isinstance(f, dict) and f.get("path")
                    ]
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
                        "sandbox_boundary": public_boundary,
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
                    self.store.append_execution_log(
                        tid,
                        "Environment Exception Escalated to Antigravity",
                        f"- Kind: `{final_env_exc['kind']}`\n"
                        f"- Environment retries used: `{state['env_retry_count']}/{max_env_retries}` (Repair round preserved at `{repair_round}`)\n"
                        f"- Worktree preserved: `{worktree_path}` ({len(changed_paths)} changed file(s))\n"
                        f"- First error: {first_env_exc['detail']}\n"
                        + (f"- Retry error: {final_env_exc['detail']}\n" if len(jsonl_paths) > 1 else ""),
                    )
                    self.store.transition(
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
                    return {
                        "ok": False,
                        "next_action": "blocked_environment",
                        "task_id": tid,
                        "outcome": outcome.__dict__,
                        "environment_report": env_report,
                        "state": state,
                    }

            if not outcome.ok:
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
                self.store.transition(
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

            # 6. Structured Plan Challenge Gate (Replan trigger with strict evidence validation)
            sr_status = str((outcome.structured_result or {}).get("status") or "").strip().lower()
            if sr_status == "plan_challenge":
                valid_ch, normalized_ch, ch_err = _validate_plan_challenge(outcome.structured_result)
                if not valid_ch or normalized_ch is None:
                    self.store.append_event(
                        tid,
                        phase="execute",
                        agent="Orchestrator",
                        event_type="plan_challenge_rejected_invalid",
                        message=f"Rejected invalid plan_challenge without substantive evidence: {ch_err}",
                        details={"reason": ch_err},
                    )
                    fb_invalid = (
                        "# Invalid Plan Challenge Rejected by Framework\n\n"
                        f"Your `status: \"plan_challenge\"` submission was rejected: {ch_err}\n\n"
                        "## Required Action\n"
                        "- Either complete the implementation according to the locked PLAN.md, OR\n"
                        "- Re-submit `status: \"plan_challenge\"` with concrete file paths, symbol names, or command outputs proving a substantive PLAN defect.\n"
                    )
                    atomic_write_text(tdir / "FEEDBACK.md", fb_invalid)
                    state["next_execution_mode"] = EXECUTION_MODE_RETRY
                    state["next_retry_prefer_resume"] = bool(outcome.thread_id)
                    state["next_retry_kind"] = "challenge_rebuttal"
                    self.store.transition(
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
                pre_replan_cp = self._create_checkpoint_locked(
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
                self.store.append_execution_log(
                    tid,
                    f"Plan Challenge Submitted (PLAN v{plan_version})",
                    f"- Claim: {normalized_ch['claim']}\n"
                    f"- Evidence:\n" + "\n".join(f"  - {e}" for e in normalized_ch["evidence"]) + "\n"
                    + (f"- Suggested adjustment: {normalized_ch['suggested_adjustment']}\n" if normalized_ch.get("suggested_adjustment") else "")
                    + (f"- Pre-replan checkpoint: `{pre_replan_cp['checkpoint_id']}`\n" if pre_replan_cp else ""),
                )
                self.store.transition(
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

            # 7. Deterministic post-execution invariant guard: reject partial/no-op exits before verify
            allow_empty_diff = bool(builder_cfg.get("allow_empty_diff", False))
            # Measure delta relative to pre-round HEAD checkpoint (or initial prepare_head_sha during retry)
            delta_base = (
                str(state.get("prepare_head_sha") or meta["base_commit"])
                if exec_plan.execution_mode == EXECUTION_MODE_RETRY
                else pre_round_head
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
                    fb_text = _format_execution_invariant_feedback(
                        inv_category,
                        inv_reason,
                        structured_result=outcome.structured_result,
                        target_files=target_files,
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
                    self.store.transition(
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
                    return {
                        "ok": False,
                        "next_action": "repair_available",
                        "task_id": tid,
                        "outcome": outcome.__dict__,
                        "state": state,
                    }

                self.store.transition(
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
                return {
                    "ok": False,
                    "next_action": "blocked_retry_limit",
                    "task_id": tid,
                    "outcome": outcome.__dict__,
                    "state": state,
                }

            # 8. Builder completed cleanly -> cross-check self-reported files against real Git diff, then create checkpoint before VERIFYING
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
                self.store.append_event(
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
            cp_entry = self._create_checkpoint_locked(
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
            self._sync_diff_stats(state, worktree_path, meta["base_commit"])

            self.store.transition(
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

    def prepare_task(
        self,
        task_id: str | None,
        *,
        prepare_commands: list[str] | None = None,
        timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        """Run pre-Builder environment & dependency preparation explicitly without burning a repair round."""
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)
        with self.store.acquire_write_lock(tid):
            meta = self.store.load_task_meta(tid)
            state = self.store.load_state(tid)
            cfg = load_config(repo_path=Path(meta["repo_path"]), home_dir=self.home_dir)
            prep_res = self._run_pre_prepare_locked(
                tid,
                tdir,
                meta,
                state,
                cfg,
                prepare_commands=prepare_commands,
                timeout_sec=timeout_sec,
                refresh_boundary_on_explicit_prepare=True,
            )
            return {
                "ok": prep_res["ok"],
                "next_action": "ready_to_execute" if prep_res["ok"] else "blocked_dependency_prepare",
                "task_id": tid,
                "report": prep_res["prepare"],
                "state": state,
            }

    def verify_task(
        self,
        task_id: str | None,
        *,
        verify_commands: list[str] | None = None,
        verify_env: list[str] | dict[str, str] | None = None,
        prepare_commands: list[str] | None = None,
        skip_prepare: bool = False,
        timeout_sec: int | None = None,
        from_failed: bool = False,
        force_full: bool = False,
    ) -> dict[str, Any]:
        """Run non-sandbox dependency preparation (if needed) and independent verification."""
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)
        call_verify_env = parse_env_assignments(verify_env)

        with self.store.acquire_write_lock(tid):
            meta = self.store.load_task_meta(tid)
            state = self.store.load_state(tid)
            cfg = load_config(repo_path=Path(meta["repo_path"]), home_dir=self.home_dir)
            effective_verify_env = {**dict(meta.get("explicit_verify_env") or {}), **call_verify_env}

            if state["status"] != STATE_VERIFYING:
                allow_from_failed = False
                ev_type = "verification_started"
                ev_msg = "Starting independent verification."
                if state["status"] == STATE_FAILED and from_failed:
                    if state.get("failure_category") != "timeout":
                        raise StateTransitionError(
                            "verify --from-failed is only permitted when failure_category == 'timeout' "
                            f"(current failure_category={state.get('failure_category')!r})."
                        )
                    wt_diff = inspect_worktree_changes(
                        Path(meta["worktree_path"]), meta["base_commit"], include_diff=False
                    )
                    if wt_diff["files_changed_count"] <= 0:
                        raise StateTransitionError(
                            "verify --from-failed refused: isolated worktree has no modified or untracked files to verify."
                        )
                    allow_from_failed = True
                    ev_type = "verification_started_from_failed"
                    ev_msg = (
                        "Architect explicitly invoked verification on worktree artifacts after timeout "
                        f"({wt_diff['files_changed_count']} changed files)."
                    )
                self.store.transition(
                    tid,
                    state,
                    STATE_VERIFYING,
                    event_type=ev_type,
                    message=ev_msg,
                    allow_failed_to_verify=allow_from_failed,
                )
            else:
                state["failure_category"] = None
                state["last_error"] = None
                state["verification_summary"] = None
                self.store.save_state(tid, state)
                self.store.append_event(
                    tid,
                    phase="verify",
                    agent="Orchestrator (Verifier)",
                    event_type="verification_started",
                    message="Running independent verification commands and diff integrity audit.",
                )

            # Remove stale verification.json from any previous round so readers never render outdated checks
            stale_ver = tdir / "verification.json"
            if stale_ver.is_file():
                try:
                    stale_ver.unlink()
                except OSError:
                    pass

            # Post-Builder dependency tidy (e.g. go mod tidy when go.mod changed)
            prep_report: dict[str, Any] | None = None
            extra_allowed_files: list[str] = list(state.get("pre_prepare_allowed_files") or [])
            worktree_path = Path(meta["worktree_path"])
            if not skip_prepare:
                prep_report = run_dependency_prepare(
                    task_dir=tdir,
                    worktree_path=worktree_path,
                    base_commit=meta["base_commit"],
                    config=cfg,
                    explicit_commands=prepare_commands,
                    explicit_env=effective_verify_env or None,
                    phase="post",
                )
                if prep_report["ran"]:
                    extra_allowed_files = sorted(
                        set(extra_allowed_files) | set(prep_report.get("generated_allowed_files") or [])
                    )
                    self.store.append_event(
                        tid,
                        phase="verify",
                        agent="Orchestrator (Verifier)",
                        event_type="prepare_completed" if prep_report["passed"] else "prepare_failed",
                        message=(
                            f"Post-Builder dependency tidy {'passed' if prep_report['passed'] else 'failed'} "
                            f"({prep_report['commands_passed']}/{prep_report['commands_total']}, source={prep_report['command_source']})."
                        ),
                        details={
                            "phase": "post",
                            "source": prep_report["command_source"],
                            "commands_passed": prep_report["commands_passed"],
                            "commands_total": prep_report["commands_total"],
                        },
                    )
                    self.store.append_execution_log(
                        tid,
                        f"Post-Builder Dependency Tidy ({'PASSED' if prep_report['passed'] else 'FAILED'})",
                        f"- Source: `{prep_report['command_source']}` | Passed: `{prep_report['commands_passed']}/{prep_report['commands_total']}`\n"
                        + (
                            "- Failures:\n" + "\n".join(f"  - {r}" for r in prep_report["failure_reasons"]) + "\n"
                            if prep_report["failure_reasons"]
                            else ""
                        ),
                    )
                    if not prep_report["passed"]:
                        err_msg = "; ".join(prep_report["failure_reasons"])[:800] or "Post-Builder dependency tidy failed."
                        # Do NOT burn a code-repair round on external dependency/network preparation errors
                        self.store.transition(
                            tid,
                            state,
                            STATE_BLOCKED,
                            event_type="dependency_prepare_blocked",
                            message=(
                                f"Post-Builder dependency tidy failed outside sandbox (repair round not consumed): {err_msg}"
                            ),
                            failure_category="dependency_prepare_failure",
                            last_error=err_msg,
                            details={"stage": "post_execute", "prepare": prep_report},
                        )
                        return {
                            "ok": False,
                            "next_action": "blocked_dependency_prepare",
                            "task_id": tid,
                            "prepare": prep_report,
                            "report": None,
                            "state": state,
                        }
                    if not is_worktree_clean(worktree_path):
                        self._create_checkpoint_locked(
                            tid,
                            tdir,
                            worktree_path,
                            state,
                            stage="post_tidy",
                            execution_mode=str(state.get("execution_mode") or EXECUTION_MODE_BUILD),
                            summary=f"Post-Builder dependency tidy ({prep_report['command_source']})",
                            verification_status="unverified",
                            review_status="pending",
                        )

            # If verify was invoked directly (e.g. --from-failed after timeout) with uncommitted edits, snapshot first
            if not is_worktree_clean(worktree_path):
                self._create_checkpoint_locked(
                    tid,
                    tdir,
                    worktree_path,
                    state,
                    stage="pre_verify_snapshot",
                    execution_mode=str(state.get("execution_mode") or EXECUTION_MODE_BUILD),
                    summary="Snapshot uncommitted worktree edits before independent verification",
                    verification_status="unverified",
                    review_status="pending",
                )

            eff_timeout = int(timeout_sec if timeout_sec is not None else cfg.get("verify_timeout_sec", 300))
            explicit_cmds = verify_commands if verify_commands is not None else (meta.get("explicit_verify_commands") or None)

            # Resolve latest active verified checkpoint on the same PLAN contract for deterministic incremental delta selection
            current_head = get_head_commit(worktree_path)
            cur_plan_version = int(state.get("plan_version") or 1)
            cur_plan_sha = state.get("contract_sha256")
            delta_base_cp: dict[str, Any] | None = None
            for cp in reversed(load_checkpoints(tdir)):
                if cp.get("status") != "active":
                    continue
                if cp.get("commit_sha") == current_head:
                    continue
                if cp.get("verification_status") not in {"passed", "failed"}:
                    continue
                if int(cp.get("plan_version") or 0) != cur_plan_version:
                    continue
                if cur_plan_sha and cp.get("plan_sha256") and cp.get("plan_sha256") != cur_plan_sha:
                    continue
                delta_base_cp = cp
                break

            delta_files: list[str] | None = None
            prev_check_outcomes: dict[str, str] | None = None
            if delta_base_cp is not None:
                try:
                    inc_delta = inspect_delta_changes(
                        worktree_path,
                        str(delta_base_cp["commit_sha"]),
                        to_ref=current_head,
                        include_diff=False,
                    )
                    delta_files = list(inc_delta.get("all_changed_files") or [])
                except Exception:
                    delta_files = None
                vmeta = delta_base_cp.get("verification_meta")
                if isinstance(vmeta, dict) and isinstance(vmeta.get("check_outcomes"), dict):
                    prev_check_outcomes = {str(k): str(v) for k, v in vmeta["check_outcomes"].items()}

            report = run_independent_verification(
                task_dir=tdir,
                worktree_path=worktree_path,
                base_commit=meta["base_commit"],
                config=cfg,
                explicit_commands=explicit_cmds,
                explicit_env=effective_verify_env or None,
                timeout_sec=eff_timeout,
                extra_allowed_files=extra_allowed_files,
                prepare_report=prep_report if (prep_report and prep_report["ran"]) else None,
                delta_files=delta_files,
                delta_base_checkpoint=delta_base_cp,
                previous_check_outcomes=prev_check_outcomes,
                force_full=force_full,
            )

            state["diff_stats"] = report["diff_stats"]
            skip_detection = str(report.get("skip_detection") or "heuristic")
            raw_skipped_total = report.get("skipped_tests_total")
            skipped_total: int | None = None if raw_skipped_total is None else int(raw_skipped_total)
            skipped_names = list(report.get("skipped_tests") or [])
            ver_mode = str(report.get("verification_mode") or "full")
            inc_policy = report.get("incremental_policy") or {}
            state["verification_summary"] = {
                "verified_at": report["verified_at"],
                "passed": report["passed"],
                "verification_mode": ver_mode,
                "final_full_verified": bool(report.get("final_full_verified", True)),
                "command_source": report["command_source"],
                "commands_total": report["commands_total"],
                "commands_executed": int(report.get("commands_executed", report["commands_total"])),
                "commands_omitted": int(report.get("commands_omitted", 0)),
                "commands_passed": report["commands_passed"],
                "commands_failed": report["commands_failed"],
                "incremental_policy": inc_policy,
                "skip_detection": skip_detection,
                "skipped_tests_total": skipped_total,
                "skipped_tests": skipped_names,
                "contract_valid": report["contract_integrity"]["valid"],
                "blocking_audit_issues": len(report["diff_audit"]["blocking_issues"]),
                "warnings": len(report["diff_audit"]["warnings"]),
                "same_package_companions": list(report["diff_audit"].get("same_package_companions") or []),
                "checks": [
                    {
                        "name": c["name"],
                        "kind": c["kind"],
                        "command": c["command"],
                        "executed": bool(c.get("executed", True)),
                        "selection_status": str(c.get("selection_status") or "executed"),
                        "selection_phase": str(c.get("selection_phase") or "full"),
                        "selection_reason": str(c.get("selection_reason") or ""),
                        "passed": c["passed"],
                        "exit_code": c["exit_code"],
                        "duration_sec": c["duration_sec"],
                        "skip_detection": str(c.get("skip_detection") or "not_applicable"),
                        "skipped_count": None if c.get("skipped_count") is None else int(c["skipped_count"]),
                        **(
                            {
                                k: c[k]
                                for k in ("stdout_log_path", "stderr_log_path")
                                if c.get(k)
                            }
                            if (c.get("executed", True) and not c["passed"])
                            else {}
                        ),
                    }
                    for c in report["checks"]
                ],
                "failure_reasons": report["failure_reasons"],
            }

            # Update latest active checkpoint verification status without rewriting Git commits
            update_checkpoint_verification(
                tdir,
                verification_status="passed" if report["passed"] else "failed",
                summary={
                    "commands_passed": report["commands_passed"],
                    "commands_executed": int(report.get("commands_executed", report["commands_total"])),
                    "commands_omitted": int(report.get("commands_omitted", 0)),
                    "commands_total": report["commands_total"],
                    "verification_mode": ver_mode,
                    "final_full_verified": bool(report.get("final_full_verified", True)),
                    "check_outcomes": dict(report.get("check_outcomes") or {}),
                    "passed": report["passed"],
                },
            )
            state["checkpoints_summary"] = summarize_checkpoints(load_checkpoints(tdir))

            if skipped_total is None:
                skip_log_part = f" | Skipped tests: `unobservable` ({skip_detection})"
            elif skipped_total > 0:
                skip_log_part = f" | Skipped tests: `{skipped_total}` ({skip_detection})"
            else:
                skip_log_part = ""

            omitted_log_part = (
                f" | Omitted by scope: `{report.get('commands_omitted', 0)}`"
                if int(report.get("commands_omitted", 0)) > 0
                else ""
            )
            self.store.append_execution_log(
                tid,
                f"Independent Verification ({'PASSED' if report['passed'] else 'FAILED'})",
                f"- Mode: `{ver_mode}` (final_full_verified=`{report.get('final_full_verified', True)}`)\n"
                f"- Source: `{report['command_source']}` | Passed: `{report['commands_passed']}/{report['commands_total']}` "
                f"(executed=`{report.get('commands_executed', report['commands_total'])}`{omitted_log_part})"
                + skip_log_part
                + "\n"
                f"- Contract integrity: `{report['contract_integrity']['valid']}`\n"
                f"- Audit blocking issues: `{len(report['diff_audit']['blocking_issues'])}` | Warnings: `{len(report['diff_audit']['warnings'])}`\n"
                f"- Changed files: `{report['diff_stats']['files_changed_count']}` "
                f"(+{report['diff_stats']['total_insertions']}/-{report['diff_stats']['total_deletions']})\n",
            )

            if report["passed"]:
                state["verify_repair_streak"] = 0
                if skipped_total is None:
                    skip_note = ", skips unobservable"
                elif skipped_total > 0:
                    skip_note = f", {skipped_total} test(s) skipped"
                else:
                    skip_note = ""
                self.store.transition(
                    tid,
                    state,
                    STATE_REVIEWING,
                    event_type="verification_passed",
                    message=(
                        f"Independent verification passed ({report['commands_passed']}/{report['commands_total']} checks{skip_note}); "
                        "handing off to Antigravity Reviewer."
                    ),
                    details={
                        "commands_passed": report["commands_passed"],
                        "commands_total": report["commands_total"],
                        "skip_detection": skip_detection,
                        "skipped_tests_total": skipped_total,
                    },
                )
                return {"ok": True, "next_action": "review_required", "task_id": tid, "report": report, "state": state}

            # Verification failed -> deterministic Verification Repair routing (no model involved in feedback)
            quotas = state.setdefault(
                "quotas",
                {
                    "verify_repair_count": 0,
                    "max_verify_repairs": int(state.get("max_repair_rounds", 4)),
                    "review_repair_count": 0,
                    "max_review_repairs": int(state.get("max_repair_rounds", 3)),
                    "replan_count": 0,
                    "max_replan_rounds": 2,
                    "retry_count": 0,
                    "max_env_retries": int(state.get("max_env_retries", 1)),
                },
            )
            cur_verify = int(quotas.get("verify_repair_count", 0))
            max_verify = int(quotas.get("max_verify_repairs", state.get("max_repair_rounds", 4)))
            repair_round = int(state.get("repair_round", 0))
            err_summary = "; ".join(report["failure_reasons"])[:800] or "Independent verification failed."

            if cur_verify < max_verify:
                next_round = repair_round + 1
                next_verify = cur_verify + 1
                next_streak = int(state.get("verify_repair_streak", 0)) + 1
                state["repair_round"] = next_round
                quotas["verify_repair_count"] = next_verify
                state["verify_repair_streak"] = next_streak
                state["next_execution_mode"] = EXECUTION_MODE_VERIFY_REPAIR
                fb_text = _format_verification_feedback(report, next_verify)
                atomic_write_text(tdir / "FEEDBACK.md", fb_text)
                self.store.transition(
                    tid,
                    state,
                    STATE_REVISING,
                    event_type="verification_failed",
                    message=(
                        f"Verification failed ({err_summary}). Prepared verification repair "
                        f"{next_verify}/{max_verify} (streak={next_streak})."
                    ),
                    failure_category="test_failure",
                    last_error=err_summary,
                    details={
                        "repair_round": next_round,
                        "verify_repair_count": next_verify,
                        "max_verify_repairs": max_verify,
                        "verify_repair_streak": next_streak,
                        "next_execution_mode": EXECUTION_MODE_VERIFY_REPAIR,
                    },
                )
                return {
                    "ok": False,
                    "next_action": "repair_available",
                    "task_id": tid,
                    "report": report,
                    "state": state,
                }

            # Verification repair quota exhausted -> BLOCKED
            self.store.transition(
                tid,
                state,
                STATE_BLOCKED,
                event_type="retry_limit_exceeded",
                message=f"Verification failed and max verify repairs ({max_verify}) reached: {err_summary}",
                failure_category="retry_limit_exceeded",
                last_error=err_summary,
                details={
                    "repair_round": repair_round,
                    "verify_repair_count": cur_verify,
                    "max_verify_repairs": max_verify,
                },
            )
            return {
                "ok": False,
                "next_action": "blocked_retry_limit",
                "task_id": tid,
                "report": report,
                "state": state,
            }

    def run_round(
        self,
        task_id: str | None,
        *,
        override_model: str | None = None,
        override_effort: str | None = None,
        codex_timeout_sec: int | None = None,
        codex_idle_timeout_sec: int | None = None,
        verify_commands: list[str] | None = None,
        verify_env: list[str] | dict[str, str] | None = None,
        prepare_commands: list[str] | None = None,
        skip_prepare: bool = False,
        verify_timeout_sec: int | None = None,
        force_full_verify: bool = False,
    ) -> dict[str, Any]:
        """Run one deterministic Pre-Prepare -> Execute -> Checkpoint -> Post-Tidy -> Verify cycle."""
        parsed_verify_env = parse_env_assignments(verify_env)
        exec_res = self.execute_round(
            task_id,
            override_model=override_model,
            override_effort=override_effort,
            timeout_sec=codex_timeout_sec,
            idle_timeout_sec=codex_idle_timeout_sec,
            prepare_commands=prepare_commands,
            prepare_env=parsed_verify_env or None,
        )
        if not exec_res["ok"]:
            stage = str(exec_res.get("stage") or "execute")
            next_action = exec_res.get("next_action") or (
                "blocked" if exec_res["state"]["status"] == STATE_BLOCKED else "failed"
            )
            out: dict[str, Any] = {
                "ok": False,
                "stage": stage,
                "next_action": next_action,
                "task_id": exec_res["task_id"],
                "execution": None if stage in {"prepare", "preflight"} else exec_res,
                "verification": None,
                "state": exec_res["state"],
            }
            if stage == "prepare" and "prepare" in exec_res:
                out["prepare"] = exec_res["prepare"]
            if "preflight" in exec_res:
                out["preflight"] = exec_res["preflight"]
            if "environment_report" in exec_res:
                out["environment_report"] = exec_res["environment_report"]
            if "protocol_report" in exec_res:
                out["protocol_report"] = exec_res["protocol_report"]
            if "plan_challenge" in exec_res:
                out["plan_challenge"] = exec_res["plan_challenge"]
            return out

        ver_res = self.verify_task(
            exec_res["task_id"],
            verify_commands=verify_commands,
            verify_env=parsed_verify_env or None,
            skip_prepare=skip_prepare,
            timeout_sec=verify_timeout_sec,
            force_full=force_full_verify,
        )
        return {
            "ok": ver_res["ok"],
            "stage": "verify",
            "next_action": ver_res["next_action"],
            "task_id": exec_res["task_id"],
            "execution": exec_res,
            "verification": ver_res,
            "state": ver_res["state"],
        }

    def record_review(
        self,
        task_id: str | None,
        *,
        verdict: str,
        summary: str,
        feedback: str = "",
        issues: list[str] | None = None,
        acknowledged_warnings: list[str] | None = None,
        evidence: list[str] | None = None,
        reviewer_model: str | None = None,
    ) -> dict[str, Any]:
        """Record Antigravity's semantic Code Review verdict and drive Completed (clean worktree) / Revising / Blocked."""
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)
        verdict_norm = verdict.strip().lower()
        if verdict_norm not in {"approve", "request_changes", "block"}:
            raise ValueError("verdict must be one of: approve, request_changes, block")

        with self.store.acquire_write_lock(tid):
            meta = self.store.load_task_meta(tid)
            state = self.store.load_state(tid)
            worktree_path = Path(meta["worktree_path"])
            if state["status"] != STATE_REVIEWING:
                raise RuntimeError(
                    f"Cannot record review while task is in state '{state['status']}' (expected '{STATE_REVIEWING}')."
                )

            policy = state.get("model_policy") or {}
            eff_reviewer_model = (
                reviewer_model
                if reviewer_model and policy.get("reviewer_routing_supported")
                else "Antigravity (session model)"
            )
            repair_round = int(state.get("repair_round", 0))
            quotas = state.setdefault(
                "quotas",
                {
                    "verify_repair_count": 0,
                    "max_verify_repairs": int(state.get("max_repair_rounds", 4)),
                    "review_repair_count": 0,
                    "max_review_repairs": int(state.get("max_repair_rounds", 3)),
                    "replan_count": 0,
                    "max_replan_rounds": 2,
                    "retry_count": 0,
                    "max_env_retries": int(state.get("max_env_retries", 1)),
                },
            )
            ack_list = [w.strip() for w in (acknowledged_warnings or []) if w.strip()]
            evidence_list = [e.strip() for e in (evidence or []) if e.strip()]

            review_entry = {
                "round": repair_round,
                "verdict": verdict_norm,
                "summary": summary.strip(),
                "issues": [i.strip() for i in (issues or []) if i.strip()],
                "acknowledged_warnings": ack_list,
                "evidence": evidence_list,
                "feedback": feedback.strip(),
                "reviewer_model": eff_reviewer_model,
                "timestamp": utc_now(),
            }

            reviews = read_json(tdir / "reviews.json", default=[])
            if not isinstance(reviews, list):
                reviews = []
            reviews.append(review_entry)
            atomic_write_json(tdir / "reviews.json", reviews)

            state["latest_review"] = review_entry
            if ack_list and isinstance(state.get("verification_summary"), dict):
                state["verification_summary"]["acknowledged_warnings"] = ack_list
            state.setdefault("model_history", []).append(
                make_model_history_entry(
                    round_num=repair_round,
                    role="reviewer",
                    model_name=eff_reviewer_model,
                    mode=policy.get("reviewer_mode", "inherit_session"),
                    reason=f"Semantic code review verdict: {verdict_norm}",
                    token_usage=None,
                )
            )

            self.store.append_execution_log(
                tid,
                f"Antigravity Code Review — {verdict_norm.upper()} (round {repair_round})",
                f"- Reviewer: `{eff_reviewer_model}`\n"
                f"- Summary: {review_entry['summary']}\n"
                + (
                    "- Issues:\n" + "\n".join(f"  - {item}" for item in review_entry["issues"]) + "\n"
                    if review_entry["issues"]
                    else ""
                )
                + (
                    "- Acknowledged Warnings:\n"
                    + "\n".join(f"  - {item}" for item in ack_list)
                    + "\n"
                    if ack_list
                    else ""
                )
                + (
                    "- Evidence:\n"
                    + "\n".join(f"  - {item}" for item in evidence_list)
                    + "\n"
                    if evidence_list
                    else ""
                ),
            )

            if verdict_norm == "approve":
                # Guarantee clean worktree on completion (no manual delivery commit gate needed)
                if not is_worktree_clean(worktree_path):
                    self._create_checkpoint_locked(
                        tid,
                        tdir,
                        worktree_path,
                        state,
                        stage="final_clean",
                        execution_mode=str(state.get("execution_mode") or EXECUTION_MODE_BUILD),
                        summary=f"Finalize clean worktree on review approval: {review_entry['summary'][:120]}",
                        verification_status="passed",
                        review_status="approved",
                    )
                else:
                    update_checkpoint_review(
                        tdir,
                        review_status="approved",
                        review_summary=review_entry["summary"],
                    )

                all_cps = load_checkpoints(tdir)
                cp_summary = summarize_checkpoints(all_cps)
                state["checkpoints_summary"] = cp_summary
                final_head = get_head_commit(worktree_path)
                wt_clean = is_worktree_clean(worktree_path)
                state["delivery"] = {
                    "committed": True,
                    "completed": True,
                    "commit": final_head,
                    "final_commit": final_head,
                    "branch": meta["branch"],
                    "clean": wt_clean,
                    "checkpoints_count": cp_summary["active_count"],
                    "completed_at": utc_now(),
                }
                approve_details: dict[str, Any] = {
                    "verdict": "approve",
                    "round": repair_round,
                    "final_commit": final_head,
                    "branch": meta["branch"],
                    "worktree_clean": wt_clean,
                    "checkpoints_count": cp_summary["active_count"],
                }
                if ack_list:
                    approve_details["acknowledged_warnings"] = ack_list
                if evidence_list:
                    approve_details["evidence"] = evidence_list
                self.store.transition(
                    tid,
                    state,
                    STATE_COMPLETED,
                    event_type="review_approved",
                    message=(
                        f"Code Review approved ({review_entry['summary']}); isolated worktree branch "
                        f"{meta['branch']} @ {final_head[:12]} is clean and complete."
                    ),
                    details=approve_details,
                )
                return {
                    "ok": True,
                    "next_action": "completed",
                    "task_id": tid,
                    "review": review_entry,
                    "branch": meta["branch"],
                    "final_commit": final_head,
                    "worktree_clean": wt_clean,
                    "checkpoints_summary": cp_summary,
                    "state": state,
                }

            if verdict_norm == "block":
                update_checkpoint_review(
                    tdir,
                    review_status="changes_requested",
                    review_summary=review_entry["summary"],
                )
                state["checkpoints_summary"] = summarize_checkpoints(load_checkpoints(tdir))
                self.store.transition(
                    tid,
                    state,
                    STATE_BLOCKED,
                    event_type="review_blocked",
                    message=f"Code Review blocked task: {review_entry['summary']}",
                    failure_category="review_failure",
                    last_error=review_entry["summary"],
                    details={"verdict": "block", "round": repair_round},
                )
                return {"ok": False, "next_action": "blocked", "task_id": tid, "review": review_entry, "state": state}

            # request_changes -> fresh-session Review Repair with slim contract & targeted feedback
            update_checkpoint_review(
                tdir,
                review_status="changes_requested",
                review_summary=review_entry["summary"],
            )
            state["checkpoints_summary"] = summarize_checkpoints(load_checkpoints(tdir))

            fb_parts = [f"# Antigravity Code Review Feedback (Round {repair_round})", "", review_entry["summary"], ""]
            if review_entry["issues"]:
                fb_parts.append("## Required Fixes")
                fb_parts.extend(f"- {item}" for item in review_entry["issues"])
                fb_parts.append("")
            if review_entry["feedback"]:
                fb_parts.append("## Detailed Notes")
                fb_parts.append(review_entry["feedback"])
                fb_parts.append("")
            atomic_write_text(tdir / "FEEDBACK.md", "\n".join(fb_parts))
            atomic_write_json(tdir / "REVIEW_FEEDBACK.json", review_entry)

            cur_review_repairs = int(quotas.get("review_repair_count", 0))
            max_review_repairs = int(quotas.get("max_review_repairs", state.get("max_repair_rounds", 3)))

            if cur_review_repairs < max_review_repairs:
                next_round = repair_round + 1
                next_rev_rep = cur_review_repairs + 1
                state["repair_round"] = next_round
                quotas["review_repair_count"] = next_rev_rep
                state["verify_repair_streak"] = 0
                # Fresh session for Review Repair: clear active_session so Builder never inherits prior trajectory
                state["active_session"] = None
                state["next_execution_mode"] = EXECUTION_MODE_REVIEW_REPAIR
                self.store.transition(
                    tid,
                    state,
                    STATE_REVISING,
                    event_type="review_changes_requested",
                    message=(
                        f"Review requested changes ({review_entry['summary']}). "
                        f"Prepared Review Repair {next_rev_rep}/{max_review_repairs} (new session, slim context)."
                    ),
                    failure_category="review_failure",
                    last_error=review_entry["summary"],
                    details={
                        "repair_round": next_round,
                        "review_repair_count": next_rev_rep,
                        "max_review_repairs": max_review_repairs,
                        "next_execution_mode": EXECUTION_MODE_REVIEW_REPAIR,
                    },
                )
                return {"ok": False, "next_action": "repair_available", "task_id": tid, "review": review_entry, "state": state}

            self.store.transition(
                tid,
                state,
                STATE_BLOCKED,
                event_type="retry_limit_exceeded",
                message=f"Review requested changes, but max review repairs ({max_review_repairs}) reached: {review_entry['summary']}",
                failure_category="retry_limit_exceeded",
                last_error=review_entry["summary"],
                details={
                    "repair_round": repair_round,
                    "review_repair_count": cur_review_repairs,
                    "max_review_repairs": max_review_repairs,
                },
            )
            return {"ok": False, "next_action": "blocked_retry_limit", "task_id": tid, "review": review_entry, "state": state}

    def list_checkpoints(self, task_id: str | None = None) -> dict[str, Any]:
        """Read-only inspection of checkpoint ledger and versioned PLAN history."""
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)
        meta = self.store.load_task_meta(tid)
        checkpoints = load_checkpoints(tdir)
        wt = Path(meta["worktree_path"])
        return {
            "task_id": tid,
            "branch": meta["branch"],
            "base_commit": meta["base_commit"],
            "current_head": get_head_commit(wt) if wt.is_dir() else None,
            "worktree_clean": is_worktree_clean(wt) if wt.is_dir() else None,
            "summary": summarize_checkpoints(checkpoints),
            "checkpoints": checkpoints,
            "plan_versions": list_plan_versions(tdir),
        }

    def rollback_task(
        self,
        task_id: str | None,
        *,
        target_ref: str,
        reason: str = "Controlled rollback requested by upper layer",
    ) -> dict[str, Any]:
        """Deterministically roll back the isolated worktree to a checkpoint/commit chosen by the upper layer."""
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)
        with self.store.acquire_write_lock(tid):
            meta = self.store.load_task_meta(tid)
            state = self.store.load_state(tid)
            wt = Path(meta["worktree_path"])

            target_sha, target_cp_id = resolve_checkpoint_ref(tdir, meta["base_commit"], target_ref)
            rb_res = rollback_worktree_to_commit(wt, target_sha)
            rolled_back_ids = mark_checkpoints_rolled_back(
                tdir,
                target_sha=rb_res["current_head"],
                target_checkpoint_id=target_cp_id,
                reason=reason,
            )
            all_cps = load_checkpoints(tdir)
            state["checkpoints_summary"] = summarize_checkpoints(all_cps)
            state["active_session"] = None
            state["verify_repair_streak"] = 0
            self._sync_diff_stats(state, wt, meta["base_commit"])
            affected_ids = {target_cp_id, *rolled_back_ids}
            rewound_build = any(
                cp["stage"] == "build_unit" and cp["checkpoint_id"] in affected_ids
                for cp in all_cps
            )
            if (
                rolled_back_ids and rewound_build
                and state["status"] in {STATE_VERIFYING, STATE_REVIEWING, STATE_COMPLETED}
            ):
                # The verified/reviewed tip was discarded. Resume the locked plan from the retained layer.
                state["next_execution_mode"] = EXECUTION_MODE_BUILD
                state["verification_summary"] = None
                state["latest_review"] = None
                state["delivery"] = {
                    "committed": False, "completed": False, "commit": None, "final_commit": None,
                    "branch": meta["branch"], "clean": rb_res["clean"],
                    "checkpoints_count": state["checkpoints_summary"]["active_count"],
                }
                (tdir / "verification.json").unlink(missing_ok=True)
                self.store.transition(
                    tid, state, STATE_REVISING, event_type="build_rollback",
                    message=f"Resume Build from {target_ref} after rollback: {reason}",
                )
            else:
                self.store.save_state(tid, state)

            self.store.append_event(
                tid,
                phase=state.get("current_phase") or "plan",
                agent="Orchestrator (Rollback)",
                event_type="checkpoint_rollback",
                message=(
                    f"Rolled back worktree {str(rb_res['previous_head'])[:10]} -> "
                    f"{str(rb_res['current_head'])[:10]}"
                    + (f" ({target_cp_id})" if target_cp_id else "")
                    + f"; invalidated {len(rolled_back_ids)} checkpoint(s): {reason[:200]}"
                ),
                details={
                    "target_ref": target_ref,
                    "target_checkpoint_id": target_cp_id,
                    "previous_head": rb_res["previous_head"],
                    "current_head": rb_res["current_head"],
                    "rolled_back_checkpoints": rolled_back_ids,
                    "clean": rb_res["clean"],
                    "reason": reason,
                },
            )
            self.store.append_execution_log(
                tid,
                "Controlled Checkpoint Rollback",
                f"- Target: `{target_ref}` -> `{rb_res['current_head']}`"
                + (f" (`{target_cp_id}`)" if target_cp_id else "")
                + "\n"
                f"- Previous HEAD: `{rb_res['previous_head']}` | Clean: `{rb_res['clean']}`\n"
                f"- Invalidated checkpoints: {', '.join(f'`{c}`' for c in rolled_back_ids) or '(none)'}\n"
                f"- Reason: {reason}\n",
            )
            return {
                "ok": True,
                "task_id": tid,
                "target_ref": target_ref,
                "target_checkpoint_id": target_cp_id,
                "previous_head": rb_res["previous_head"],
                "current_head": rb_res["current_head"],
                "clean": rb_res["clean"],
                "rolled_back_checkpoints": rolled_back_ids,
                "state": state,
            }

    def resolve_plan_challenge(
        self,
        task_id: str | None,
        *,
        decision: str,
        reason: str = "",
        plan_text: str | None = None,
        rollback_to: str | None = None,
        verify_commands: list[str] | None = None,
        verify_env: list[str] | dict[str, str] | None = None,
        prepare_commands: list[str] | None = None,
        target_files: list[str] | None = None,
        fresh_session: bool = False,
    ) -> dict[str, Any]:
        """Record Planner's verdict on a Builder plan challenge (accept -> optional rollback + new PLAN vN+1; reject -> continue)."""
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)
        dec = decision.strip().lower()
        if dec not in {"accept", "reject"}:
            raise ValueError("decision must be 'accept' or 'reject'.")

        with self.store.acquire_write_lock(tid):
            meta = self.store.load_task_meta(tid)
            state = self.store.load_state(tid)
            wt = Path(meta["worktree_path"])
            quotas = state.setdefault(
                "quotas",
                {
                    "verify_repair_count": 0,
                    "max_verify_repairs": int(state.get("max_repair_rounds", 4)),
                    "review_repair_count": 0,
                    "max_review_repairs": int(state.get("max_repair_rounds", 3)),
                    "replan_count": 0,
                    "max_replan_rounds": 2,
                    "retry_count": 0,
                    "max_env_retries": int(state.get("max_env_retries", 1)),
                },
            )
            pending = state.get("pending_plan_challenge")

            if dec == "reject":
                if not reason.strip():
                    raise ValueError("Rejecting a plan challenge requires a non-empty --reason explaining the clarification.")
                state["pending_plan_challenge"] = None
                state["rebuttal_note"] = reason.strip()
                fb_rebuttal = (
                    "# Planner Verdict: Plan Challenge Rejected\n\n"
                    f"Your challenge against PLAN v{state.get('plan_version', 1)} was reviewed and rejected.\n\n"
                    f"## Planner Clarification\n{reason.strip()}\n\n"
                    "## Required Action\n"
                    "- Continue implementing the locked PLAN strictly within the sandbox and target files.\n"
                    "- Do NOT re-submit the same challenge.\n"
                )
                atomic_write_text(tdir / "FEEDBACK.md", fb_rebuttal)
                has_sess = bool(isinstance(state.get("active_session"), dict) and state["active_session"].get("thread_id"))
                if fresh_session or not has_sess:
                    state["active_session"] = None
                    state["next_execution_mode"] = EXECUTION_MODE_BUILD
                    state["next_retry_prefer_resume"] = False
                else:
                    state["next_execution_mode"] = EXECUTION_MODE_RETRY
                    state["next_retry_prefer_resume"] = True
                    state["next_retry_kind"] = "challenge_rebuttal"

                self.store.append_execution_log(
                    tid,
                    "Plan Challenge Rejected by Planner",
                    f"- Reason / Clarification: {reason.strip()}\n"
                    f"- Replan quota unchanged: `{quotas.get('replan_count', 0)}/{quotas.get('max_replan_rounds', 2)}`\n",
                )
                self.store.transition(
                    tid,
                    state,
                    STATE_REVISING,
                    event_type="plan_challenge_rejected",
                    message=f"Planner rejected plan challenge (Replan quota preserved): {reason.strip()[:240]}",
                    agent="Antigravity (Architect)",
                    details={"decision": "reject", "fresh_session": fresh_session},
                )
                return {
                    "ok": True,
                    "decision": "reject",
                    "next_action": "ready_to_execute",
                    "task_id": tid,
                    "state": state,
                }

            # dec == "accept"
            if not plan_text or not plan_text.strip():
                raise ValueError("Accepting a plan challenge requires updated PLAN markdown text (--plan-file or --plan-text).")
            cur_replans = int(quotas.get("replan_count", 0))
            max_replans = int(quotas.get("max_replan_rounds", 2))
            if cur_replans >= max_replans:
                self.store.transition(
                    tid,
                    state,
                    STATE_BLOCKED,
                    event_type="replan_limit_exceeded",
                    message=f"Cannot accept Replan: max replan rounds ({max_replans}) already reached.",
                    failure_category="replan_limit_exceeded",
                    last_error=f"Max replan rounds ({max_replans}) reached.",
                    details={"replan_count": cur_replans, "max_replan_rounds": max_replans},
                )
                return {
                    "ok": False,
                    "decision": "accept",
                    "next_action": "blocked_replan_limit",
                    "task_id": tid,
                    "state": state,
                }

            rollback_info: dict[str, Any] | None = None
            rollback_note: str | None = None
            retained_cp_id: str | None = None
            if rollback_to and rollback_to.strip():
                target_sha, target_cp_id = resolve_checkpoint_ref(tdir, meta["base_commit"], rollback_to)
                rb_res = rollback_worktree_to_commit(wt, target_sha)
                rolled_back_ids = mark_checkpoints_rolled_back(
                    tdir,
                    target_sha=rb_res["current_head"],
                    target_checkpoint_id=target_cp_id,
                    reason=reason or "Controlled rollback during approved Replan",
                )
                retained_cp_id = target_cp_id
                rollback_info = {
                    "target_ref": rollback_to,
                    "target_checkpoint_id": target_cp_id,
                    "previous_head": rb_res["previous_head"],
                    "current_head": rb_res["current_head"],
                    "rolled_back_checkpoints": rolled_back_ids,
                }
                rollback_note = (
                    f"Rolled back to `{rollback_to}` (`{rb_res['current_head'][:10]}`); "
                    f"invalidated {len(rolled_back_ids)} checkpoint(s)."
                )
            else:
                latest_cp = get_latest_active_checkpoint(load_checkpoints(tdir))
                retained_cp_id = latest_cp["checkpoint_id"] if latest_cp else None

            parsed_verify_env = parse_env_assignments(verify_env)
            if parsed_verify_env:
                merged_env = dict(meta.get("explicit_verify_env") or {})
                merged_env.update(parsed_verify_env)
                meta["explicit_verify_env"] = merged_env
                atomic_write_json(tdir / "task.json", meta)

            effective_verify = verify_commands if verify_commands is not None else (meta.get("explicit_verify_commands") or None)
            effective_prepare = prepare_commands if prepare_commands is not None else (meta.get("explicit_prepare_commands") or None)
            eff_reason = reason.strip() or (
                str((pending or {}).get("challenge", {}).get("claim") or "Approved Architect Replan")
            )
            contract = save_immutable_contract(
                tdir,
                plan_text,
                explicit_verify_commands=effective_verify,
                explicit_prepare_commands=effective_prepare,
                explicit_target_files=target_files,
                allow_replan=True,
                replan_reason=eff_reason,
                retained_checkpoint_id=retained_cp_id,
            )
            plan_ver = int(contract["plan_version"])
            all_cps = load_checkpoints(tdir)
            wt_diff = self._sync_diff_stats(state, wt, meta["base_commit"])
            retained_summary = _format_retained_work_summary(all_cps, wt_diff, rollback_note=rollback_note)
            atomic_write_text(tdir / "RETAINED_WORK.md", retained_summary + "\n")

            quotas["replan_count"] = cur_replans + 1
            state["plan_version"] = plan_ver
            state["contract_sha256"] = contract["plan_sha256"]
            state["acceptance_criteria"] = contract["acceptance_criteria"]
            state["out_of_scope"] = contract.get("out_of_scope") or []
            state["environment_requirements"] = contract.get("environment_requirements") or []
            state["env_prepared"] = False
            state["pending_plan_challenge"] = None
            state["replan_reason"] = eff_reason
            state["retained_work_summary"] = retained_summary
            state["checkpoints_summary"] = summarize_checkpoints(all_cps)
            state["active_session"] = None
            state["verify_repair_streak"] = 0
            state["next_execution_mode"] = EXECUTION_MODE_REPLAN
            state["next_retry_prefer_resume"] = False
            state["next_retry_kind"] = None

            cfg = load_config(repo_path=Path(meta["repo_path"]), home_dir=self.home_dir)
            catalog = load_or_discover_model_catalog(self.home_dir, cfg, allow_auto_refresh=False)
            promotion = promote_policy_for_plan_scope(
                state["model_policy"],
                cfg,
                contract,
                cached_models=list(catalog.get("models") or []) or None,
            )

            self.store.append_execution_log(
                tid,
                f"Replan Approved — Locked PLAN v{plan_ver}",
                f"- Replan round: `{quotas['replan_count']}/{max_replans}`\n"
                f"- Reason: {eff_reason}\n"
                f"- SHA-256: `{contract['plan_sha256']}`\n"
                + (f"- Rollback: {rollback_note}\n" if rollback_note else "- Rollback: none (existing checkpoints retained)\n")
                + f"- Retained work:\n{retained_summary}\n",
            )
            self.store.transition(
                tid,
                state,
                STATE_PLANNED,
                event_type="replan_approved",
                message=(
                    f"Planner approved Replan {quotas['replan_count']}/{max_replans}: locked PLAN v{plan_ver} "
                    f"(next mode=replan, fresh session)."
                ),
                agent="Antigravity (Architect)",
                details={
                    "plan_version": plan_ver,
                    "plan_sha256": contract["plan_sha256"],
                    "replan_count": quotas["replan_count"],
                    "max_replan_rounds": max_replans,
                    "rollback": rollback_info,
                    "retained_checkpoint_id": retained_cp_id,
                },
            )
            res: dict[str, Any] = {
                "ok": True,
                "decision": "accept",
                "next_action": "ready_to_execute",
                "task_id": tid,
                "contract": contract,
                "rollback": rollback_info,
                "retained_work_summary": retained_summary,
                "state": state,
            }
            if promotion.get("promoted"):
                res["plan_scope_promotion"] = promotion
            return res

    def cancel_task(self, task_id: str | None, reason: str = "Cancelled by user") -> dict[str, Any]:
        """Gracefully cancel an active or paused task without destructive git cleanup."""
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)
        atomic_write_text(tdir / ".cancel", f"{utc_now()} {reason}\n")

        run_pid_info = self.store.read_run_pid(tid)
        terminated_pid: int | None = None
        if run_pid_info:
            pid = int(run_pid_info.get("pid") or 0)
            pgid = int(run_pid_info.get("pgid") or pid)
            if _pid_alive(pid):
                terminated_pid = pid
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and _pid_alive(pid):
                    time.sleep(0.1)
                if _pid_alive(pid):
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass

        # Wait briefly for writer to release lock if it was handling cancellation
        for _ in range(15):
            try:
                with self.store.acquire_write_lock(tid):
                    state = self.store.load_state(tid)
                    if state["status"] != STATE_BLOCKED or state.get("failure_category") != "cancelled":
                        if state["status"] != STATE_COMPLETED:
                            self.store.transition(
                                tid,
                                state,
                                STATE_BLOCKED,
                                event_type="task_cancelled",
                                message=reason,
                                failure_category="cancelled",
                                last_error=reason,
                            )
                    self.store.clear_run_pid(tid)
                    return {"cancelled": True, "task_id": tid, "terminated_pid": terminated_pid, "state": state}
            except Exception:
                time.sleep(0.2)

        return {"cancelled": True, "task_id": tid, "terminated_pid": terminated_pid, "state": self.store.load_state(tid)}

    def recover_task(self, task_id: str | None) -> dict[str, Any]:
        """Recover a task interrupted by an unexpected process crash."""
        tid = self.resolve_task_id(task_id)
        with self.store.acquire_write_lock(tid):
            state = self.store.load_state(tid)
            run_pid_info = self.store.read_run_pid(tid)
            if state["status"] in {STATE_EXECUTING, STATE_VERIFYING}:
                alive = bool(run_pid_info and _pid_alive(int(run_pid_info.get("pid") or 0)))
                if not alive:
                    self.store.clear_run_pid(tid)
                    has_sess = bool(isinstance(state.get("active_session"), dict) and state["active_session"].get("thread_id"))
                    if has_sess:
                        state["next_execution_mode"] = EXECUTION_MODE_RETRY
                        state["next_retry_prefer_resume"] = True
                        state["next_retry_kind"] = "transient"
                    self.store.transition(
                        tid,
                        state,
                        STATE_FAILED,
                        event_type="task_recovered",
                        message="Recovered interrupted task after unexpected worker termination.",
                        failure_category="execution_failure",
                        last_error="Worker process terminated unexpectedly before completing phase.",
                    )
                    return {"recovered": True, "task_id": tid, "state": state}
            return {"recovered": False, "task_id": tid, "state": state}

    def deliver_task(
        self,
        task_id: str | None,
        *,
        confirm_commit: bool = False,
        commit_message: str | None = None,
    ) -> dict[str, Any]:
        """Read-only completion & isolated branch summary (manual delivery confirmation gate has been removed)."""
        del confirm_commit, commit_message  # Manual confirmation commit gate removed; framework manages commits directly
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)
        meta = self.store.load_task_meta(tid)
        state = self.store.load_state(tid)
        wt = Path(meta["worktree_path"])
        diff_info = inspect_worktree_changes(wt, meta["base_commit"], include_diff=False)
        checkpoints = load_checkpoints(tdir)
        cp_summary = summarize_checkpoints(checkpoints)
        head_sha = get_head_commit(wt)
        wt_clean = is_worktree_clean(wt)
        is_done = state["status"] == STATE_COMPLETED

        return {
            "task_id": tid,
            "status": state["status"],
            "completed": is_done,
            "committed": is_done and wt_clean,
            "requires_confirmation": False,
            "repo_path": meta["repo_path"],
            "worktree_path": meta["worktree_path"],
            "branch": meta["branch"],
            "base_branch": meta["base_branch"],
            "base_commit": meta["base_commit"],
            "commit": head_sha,
            "final_commit": head_sha if is_done else None,
            "worktree_clean": wt_clean,
            "checkpoints_summary": cp_summary,
            "diff_stats": {
                "files_changed_count": diff_info["files_changed_count"],
                "total_insertions": diff_info["total_insertions"],
                "total_deletions": diff_info["total_deletions"],
                "files": diff_info["files"],
            },
            "note": (
                "Task is complete on the isolated worktree branch with a clean working tree. "
                "No push or merge to main was performed."
                if is_done
                else f"Task is currently in state '{state['status']}' (manual delivery confirmation gate is disabled)."
            ),
        }

    def get_status(self, task_id: str | None = None, *, events_limit: int = 50) -> dict[str, Any]:
        """Read-only full status snapshot for CLI and Monitor inspection."""
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)
        meta = self.store.load_task_meta(tid)
        state = self.store.load_state(tid)
        events = self.store.read_events(tid, limit=events_limit)
        verification = read_json(tdir / "verification.json")
        result = read_json(tdir / "RESULT.json")
        environment_report = read_json(tdir / "ENVIRONMENT_REPORT.json")
        protocol_error_report = read_json(tdir / "PROTOCOL_ERROR_REPORT.json")
        preflight_report = read_json(tdir / "PREFLIGHT_REPORT.json")
        plan_challenge = read_json(tdir / "PLAN_CHALLENGE.json")
        reviews = read_json(tdir / "reviews.json", default=[])
        checkpoints = load_checkpoints(tdir)
        plan_versions = list_plan_versions(tdir)
        return {
            "task": meta,
            "state": state,
            "events": events,
            "verification": verification,
            "result": result,
            "environment_report": environment_report,
            "protocol_error_report": protocol_error_report,
            "preflight_report": preflight_report,
            "plan_challenge": plan_challenge,
            "reviews": reviews,
            "checkpoints": checkpoints,
            "plan_versions": plan_versions,
        }

    def get_diff(
        self,
        task_id: str | None = None,
        *,
        include_diff: bool = True,
        from_ref: str | None = None,
    ) -> dict[str, Any]:
        """Read-only diff inspection inside task worktree (cumulative vs base_commit, or delta vs from_ref)."""
        tid = self.resolve_task_id(task_id)
        tdir = self.store.task_dir(tid)
        meta = self.store.load_task_meta(tid)
        base_ref = meta["base_commit"]
        if from_ref and from_ref.strip():
            base_ref, _ = resolve_checkpoint_ref(tdir, meta["base_commit"], from_ref)
        return inspect_worktree_changes(
            Path(meta["worktree_path"]),
            base_ref,
            include_diff=include_diff,
        )

    def ensure_config(self, overwrite: bool = False) -> Path:
        cfg = load_config(home_dir=self.home_dir)
        catalog = load_or_discover_model_catalog(self.home_dir, cfg, allow_auto_refresh=True)
        return ensure_default_global_config(
            home_dir=self.home_dir,
            overwrite=overwrite,
            discovered_models=list(catalog.get("models") or []) or None,
        )
