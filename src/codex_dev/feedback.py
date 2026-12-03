"""Pure rendering of Builder prompts and workflow feedback."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .checkpoints import get_latest_active_checkpoint
from .config import ENFORCED_SANDBOX_MODE


def _sandbox_header_lines(
    *,
    worktree_path: Path,
    writable_dirs: list[str] | None,
    builder_network_access: bool,
) -> list[str]:
    eff_writable = writable_dirs or [str(worktree_path)]
    writable_desc = ", ".join(f"`{d}`" for d in eff_writable)
    network_desc = "enabled" if builder_network_access else "disabled (offline)"
    return [
        "=== SANDBOX & PERMISSIONS ===",
        f"- Sandbox mode: `{ENFORCED_SANDBOX_MODE}` (immutable; permission expansion is prohibited).",
        f"- Working directory: `{worktree_path}`",
        f"- Writable directories: {writable_desc}",
        f"- Network access: {network_desc}",
        "- Environment & dependencies: Prepared upstream by the upper layer.",
        "=== END SANDBOX & PERMISSIONS ===",
    ]


def _builder_checks_lines(builder_checks: list[str] | None) -> list[str]:
    if not builder_checks:
        return []
    return [
        "",
        "=== BUILDER CHECKS ===",
        "Run these minimal sufficient sandbox-safe dev self-checks (local compile, typecheck, focused unit tests) inside the locked sandbox and resolve routine errors BEFORE handoff. Host Verifier independently runs full regression, integration, and integrity acceptance checks.",
        *(f"- `{cmd}`" for cmd in builder_checks),
        "=== END BUILDER CHECKS ===",
    ]


BUILD_CHECKPOINT_INSTRUCTIONS = (
    "Implement one independently reversible unit at a time, in dependency order. For example, "
    "finish the data layer and its tests before starting the service layer, then the API layer. "
    "Use the units that fit this PLAN. When a unit is complete and implementation remains, "
    "run relevant sandbox-safe local compile/type/unit self-checks for that unit if feasible, "
    "resolve routine errors, then stop before editing the next unit and return "
    "status='build_checkpoint', error_type='none', and a short commit summary naming the unit and change. "
    "The framework commits the current worktree and continues the build. For the final (or only) unit, "
    "run the specified Builder Checks inside the sandbox, fix routine compile/type/test errors locally, "
    "and return ready_for_verify or completed with a summary naming the final unit."
)


def build_build_prompt(
    *,
    task_name: str,
    plan_text: str,
    plan_version: int = 1,
    worktree_path: Path,
    writable_dirs: list[str] | None = None,
    builder_checks: list[str] | None = None,
    builder_network_access: bool = False,
    rebuttal_note: str | None = None,
) -> str:
    """Build prompt for initial Build mode (new session + full immutable PLAN)."""
    parts = [
        f"You are the Builder agent executing task '{task_name}' (mode=build, plan_version=v{plan_version}) inside an isolated Git worktree.",
        "",
        *_sandbox_header_lines(
            worktree_path=worktree_path,
            writable_dirs=writable_dirs,
            builder_network_access=builder_network_access,
        ),
        "",
        "CORE CONSTRAINTS:",
        "1. Complete the FULL implementation of the immutable PLAN across build units and declared Target Files; do NOT expand task scope or exit with partial/zero edits when unblocked.",
        "2. Environment and dependencies are prepared upstream. Do NOT request expanded permissions, attempt to bypass sandbox boundaries, or loop on blocked workarounds.",
        "3. If you encounter a permission denial or missing dependency/tool that blocks required edits or specified Builder Checks, stop retrying the blocked operation and report it truthfully (`status: \"blocked\"`, `error_type: \"permission_denied\" | \"missing_dependency\" | \"environment_error\"`, with the exact command and error in `error_detail`).",
        "4. If you discover a concrete, substantive defect or impossibility in the PLAN itself (NOT a routine implementation bug), return `status: \"plan_challenge\"`, `error_type: \"plan_defect\"`, and populate `plan_challenge` with specific file/symbol/command evidence so the Planner can evaluate it. Otherwise set `plan_challenge: null`.",
        "5. " + BUILD_CHECKPOINT_INSTRUCTIONS,
        "6. Run the specified sandbox-safe Builder Checks locally to catch and fix routine compile, type, lint, and unit-test errors before handoff; do NOT attempt host-only/network-dependent integration commands outside your sandbox boundary.",
        "7. Do NOT weaken, delete, or skip tests, linters, or type checks, and do NOT run `git commit`, `git push`, `git merge`, or destructive git clean commands (the framework manages checkpoints).",
        "8. Return your final response strictly conforming to the provided JSON output schema.",
        "",
        f"=== IMMUTABLE PLAN CONTRACT (v{plan_version}) ===",
        plan_text.strip(),
        "=== END PLAN CONTRACT ===",
        *_builder_checks_lines(builder_checks),
    ]
    if rebuttal_note and rebuttal_note.strip():
        parts.extend(
            [
                "",
                "=== PLANNER CLARIFICATION (PLAN CHALLENGE REJECTED) ===",
                rebuttal_note.strip(),
                "=== END PLANNER CLARIFICATION ===",
            ]
        )
    return "\n".join(parts) + "\n"


def build_verify_repair_prompt(
    *,
    task_name: str,
    verification_feedback: str,
    repair_round: int,
    worktree_path: Path,
    is_resume: bool,
    plan_text: str | None = None,
    plan_version: int = 1,
    writable_dirs: list[str] | None = None,
    builder_checks: list[str] | None = None,
    builder_network_access: bool = False,
    checkpoint_summary: str | None = None,
) -> str:
    """Build prompt for Verification Repair (incremental feedback on resume; full fallback on new session)."""
    if is_resume:
        parts = [
            f"=== VERIFICATION REPAIR ROUND {repair_round} (RESUME SESSION) ===",
            "Host independent verification failed on your previous checkpoint. Fix every issue below strictly within the existing immutable PLAN and sandbox boundaries.",
            "- Do NOT weaken, delete, or skip tests, linters, or type checks.",
            "- Do NOT run `git commit`, `git push`, `git merge`, or destructive git clean commands.",
            "- Return your final response strictly conforming to the JSON output schema (with `plan_challenge: null` unless submitting an evidence-backed plan challenge).",
            "",
            verification_feedback.strip(),
            "=== END VERIFICATION FEEDBACK ===",
        ]
        return "\n".join(parts) + "\n"

    # Fresh-session fallback (R3+ escalation or unavailable resume session)
    parts = [
        f"You are the Builder agent executing Verification Repair round {repair_round} (mode=verify_repair, fresh session) for task '{task_name}' inside an isolated Git worktree.",
        "",
        *_sandbox_header_lines(
            worktree_path=worktree_path,
            writable_dirs=writable_dirs,
            builder_network_access=builder_network_access,
        ),
        "",
        "CORE CONSTRAINTS:",
        "1. Inspect the existing worktree changes, preserve valid progress, and fix ALL independent verification failures listed below without violating the immutable PLAN.",
        "2. Do NOT weaken, delete, or skip tests, linters, or type checks, and do NOT run `git commit`, `git push`, `git merge`, or destructive git clean commands.",
        "3. If a substantive PLAN defect makes verification impossible, return `status: \"plan_challenge\"`, `error_type: \"plan_defect\"`, and concrete evidence in `plan_challenge`; otherwise `plan_challenge: null`.",
        "4. Return your final response strictly conforming to the provided JSON output schema.",
    ]
    if checkpoint_summary and checkpoint_summary.strip():
        parts.extend(
            [
                "",
                "=== CURRENT CHECKPOINT STATE ===",
                checkpoint_summary.strip(),
                "=== END CHECKPOINT STATE ===",
            ]
        )
    if plan_text and plan_text.strip():
        parts.extend(
            [
                "",
                f"=== IMMUTABLE PLAN CONTRACT (v{plan_version}) ===",
                plan_text.strip(),
                "=== END PLAN CONTRACT ===",
            ]
        )
    parts.extend(_builder_checks_lines(builder_checks))
    parts.extend(
        [
            "",
            f"=== REPAIR ROUND {repair_round} VERIFICATION FEEDBACK (ADDRESS EVERY ITEM) ===",
            verification_feedback.strip(),
            "=== END FEEDBACK ===",
        ]
    )
    return "\n".join(parts) + "\n"


def build_review_repair_prompt(
    *,
    task_name: str,
    review_feedback: str,
    repair_round: int,
    worktree_path: Path,
    writable_dirs: list[str] | None = None,
    builder_network_access: bool = False,
    target_files: list[str] | None = None,
    out_of_scope: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    builder_checks: list[str] | None = None,
    checkpoint_pointer: str | None = None,
    changed_files: list[str] | None = None,
    plan_file_path: Path | None = None,
) -> str:
    """Build slim, targeted prompt for Review Repair (fresh session; NO full PLAN or prior trajectory)."""
    parts = [
        f"You are the Builder agent executing Review Repair round {repair_round} (mode=review_repair, fresh session) for task '{task_name}' inside an isolated Git worktree.",
        "This is a fresh session intentionally isolated from prior implementation history so you can investigate locally and fix every Review finding cleanly.",
        "",
        *_sandbox_header_lines(
            worktree_path=worktree_path,
            writable_dirs=writable_dirs,
            builder_network_access=builder_network_access,
        ),
        "",
        "=== ESSENTIAL CONSTRAINTS (SLIM CONTRACT) ===",
        "- Fix ONLY the issues requested in the Review Feedback below without causing regressions.",
        "- Do NOT weaken, delete, or skip tests, linters, or type checks, and do NOT run `git commit`, `git push`, `git merge`, or destructive git clean commands.",
        "- Return your final response strictly conforming to the JSON output schema (`plan_challenge: null` unless submitting an evidence-backed plan challenge).",
    ]
    if target_files:
        parts.append("- Allowed Target Files scope: " + ", ".join(f"`{f}`" for f in target_files[:30]))
    if out_of_scope:
        parts.append("- Out of Scope (do NOT touch): " + "; ".join(out_of_scope[:10]))
    if acceptance_criteria:
        parts.append("- Key Acceptance Criteria to preserve:")
        for crit in acceptance_criteria[:12]:
            parts.append(f"  - {crit}")
    parts.append("=== END ESSENTIAL CONSTRAINTS ===")

    parts.extend(_builder_checks_lines(builder_checks))

    # Lightweight pointers instead of full PLAN / full history
    pointer_lines: list[str] = []
    if checkpoint_pointer:
        pointer_lines.append(f"- Current checkpoint: {checkpoint_pointer}")
    if changed_files:
        pointer_lines.append(
            "- Currently modified files in worktree: " + ", ".join(f"`{f}`" for f in changed_files[:25])
        )
    if plan_file_path is not None:
        pointer_lines.append(
            f"- Read-only PLAN reference (inspect ONLY if you need to double-check a specific requirement): `{plan_file_path}`"
        )
    if pointer_lines:
        parts.extend(["", "=== LIGHTWEIGHT POINTERS ===", *pointer_lines, "=== END POINTERS ==="])

    parts.extend(
        [
            "",
            f"=== REVIEW REPAIR ROUND {repair_round} FEEDBACK (ADDRESS EVERY ITEM) ===",
            review_feedback.strip(),
            "=== END REVIEW FEEDBACK ===",
        ]
    )
    return "\n".join(parts) + "\n"


def build_replan_prompt(
    *,
    task_name: str,
    plan_text: str,
    plan_version: int,
    worktree_path: Path,
    retained_summary: str,
    replan_reason: str | None = None,
    writable_dirs: list[str] | None = None,
    builder_checks: list[str] | None = None,
    builder_network_access: bool = False,
) -> str:
    """Build prompt for Replan mode (fresh session + updated full PLAN vN + retained work summary)."""
    parts = [
        f"You are the Builder agent executing task '{task_name}' after an approved Replan (mode=replan, plan_version=v{plan_version}, fresh session) inside an isolated Git worktree.",
        "",
        *_sandbox_header_lines(
            worktree_path=worktree_path,
            writable_dirs=writable_dirs,
            builder_network_access=builder_network_access,
        ),
        "",
        "CORE CONSTRAINTS:",
        "1. Implement the FULL updated PLAN contract below. Build on top of any retained checkpoints in the worktree without unnecessarily discarding valid retained work.",
        "2. Do NOT weaken, delete, or skip tests, linters, or type checks, and do NOT run `git commit`, `git push`, `git merge`, or destructive git clean commands.",
        "3. Return your final response strictly conforming to the provided JSON output schema.",
        "",
        "=== RETAINED WORK & REPLAN CONTEXT ===",
    ]
    if replan_reason and replan_reason.strip():
        parts.append(f"- Replan reason: {replan_reason.strip()}")
    parts.append(retained_summary.strip() or "- Worktree was rolled back to base commit; no prior changes retained.")
    parts.extend(
        [
            "=== END RETAINED WORK ===",
            "",
            f"=== UPDATED IMMUTABLE PLAN CONTRACT (v{plan_version}) ===",
            plan_text.strip(),
            "=== END PLAN CONTRACT ===",
            *_builder_checks_lines(builder_checks),
        ]
    )
    return "\n".join(parts) + "\n"


def build_retry_prompt(
    *,
    task_name: str,
    retry_context: str,
    worktree_path: Path,
    is_resume: bool,
    retry_kind: str = "environment",
    plan_text: str | None = None,
    plan_version: int = 1,
    feedback_text: str | None = None,
    writable_dirs: list[str] | None = None,
    builder_checks: list[str] | None = None,
    builder_network_access: bool = False,
) -> str:
    """Build prompt for Retry mode (resume for mid-turn transient/partial; new session for env/startup)."""
    if is_resume:
        if retry_kind == "partial":
            header = "=== CONTINUE INCOMPLETE EXECUTION (RESUME SESSION) ==="
        elif retry_kind == "protocol":
            header = "=== PROTOCOL / STRUCTURED OUTPUT RETRY (RESUME SESSION — QUOTAS PRESERVED) ==="
        else:
            header = "=== ENVIRONMENT / TRANSIENT RETRY (RESUME SESSION — PERMISSIONS UNCHANGED) ==="
        parts = [
            header,
            retry_context.strip(),
            "- Inspect current worktree state, preserve valid edits, finish all remaining required work within the locked sandbox, and return the JSON result schema.",
            "=== END RETRY CONTEXT ===",
        ]
        return "\n".join(parts) + "\n"

    parts = [
        f"You are the Builder agent retrying task '{task_name}' (mode=retry, kind={retry_kind}, fresh session) inside an isolated Git worktree.",
        "",
        *_sandbox_header_lines(
            worktree_path=worktree_path,
            writable_dirs=writable_dirs,
            builder_network_access=builder_network_access,
        ),
        "",
        "CORE CONSTRAINTS:",
        "1. Complete the implementation strictly within the immutable PLAN and locked sandbox permissions.",
        "2. Keep valid existing worktree edits; do NOT repeat blocked unpermitted operations.",
        "3. Do NOT run `git commit`, `git push`, `git merge`, or destructive git clean commands.",
        "4. Return your final response strictly conforming to the provided JSON output schema.",
    ]
    if plan_text and plan_text.strip():
        parts.extend(
            [
                "",
                f"=== IMMUTABLE PLAN CONTRACT (v{plan_version}) ===",
                plan_text.strip(),
                "=== END PLAN CONTRACT ===",
            ]
        )
    parts.extend(_builder_checks_lines(builder_checks))
    section_title = (
        "=== PROTOCOL / STRUCTURED OUTPUT RETRY CONTEXT (QUOTAS PRESERVED) ==="
        if retry_kind == "protocol"
        else "=== ENVIRONMENT RETRY CONTEXT (PERMISSIONS UNCHANGED) ==="
    )
    section_end = (
        "=== END PROTOCOL RETRY CONTEXT ==="
        if retry_kind == "protocol"
        else "=== END ENVIRONMENT RETRY CONTEXT ==="
    )
    parts.extend(
        [
            "",
            section_title,
            retry_context.strip(),
            section_end,
        ]
    )
    if feedback_text and feedback_text.strip():
        parts.extend(
            [
                "",
                "=== ACTIVE REPAIR FEEDBACK ===",
                feedback_text.strip(),
                "=== END FEEDBACK ===",
            ]
        )
    return "\n".join(parts) + "\n"


def build_codex_prompt(
    *,
    task_name: str,
    plan_text: str,
    feedback_text: str | None,
    repair_round: int,
    worktree_path: Path,
    writable_dirs: list[str] | None = None,
    builder_checks: list[str] | None = None,
    builder_network_access: bool = False,
    env_retry_feedback: str | None = None,
) -> str:
    """Backward-compatible prompt builder wrapper."""
    if env_retry_feedback and env_retry_feedback.strip():
        return build_retry_prompt(
            task_name=task_name,
            retry_context=env_retry_feedback,
            worktree_path=worktree_path,
            is_resume=False,
            retry_kind="environment",
            plan_text=plan_text,
            feedback_text=feedback_text if repair_round > 0 else None,
            writable_dirs=writable_dirs,
            builder_checks=builder_checks,
            builder_network_access=builder_network_access,
        )
    if repair_round > 0 and feedback_text and feedback_text.strip():
        return build_verify_repair_prompt(
            task_name=task_name,
            verification_feedback=feedback_text,
            repair_round=repair_round,
            worktree_path=worktree_path,
            is_resume=False,
            plan_text=plan_text,
            writable_dirs=writable_dirs,
            builder_checks=builder_checks,
            builder_network_access=builder_network_access,
        )
    return build_build_prompt(
        task_name=task_name,
        plan_text=plan_text,
        worktree_path=worktree_path,
        writable_dirs=writable_dirs,
        builder_checks=builder_checks,
        builder_network_access=builder_network_access,
    )


def format_retained_work_summary(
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


def format_checkpoint_pointer(checkpoints: list[dict[str, Any]], base_commit: str) -> str:
    latest = get_latest_active_checkpoint(checkpoints)
    if latest:
        return (
            f"`{latest['checkpoint_id']}` @ `{str(latest['commit_sha'])[:12]}` "
            f"(plan=v{latest.get('plan_version', 1)}, stage={latest.get('stage')}, "
            f"verify={latest.get('verification_status')})"
        )
    return f"base @ `{base_commit[:12]}` (no checkpoints yet)"


def format_protocol_retry_feedback(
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


def format_env_retry_feedback(
    env_exc: dict[str, Any],
    *,
    changed_files: list[str],
    writable_dirs: Sequence[str],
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


def format_execution_invariant_feedback(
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


def format_verification_feedback(report: dict[str, Any], repair_round: int) -> str:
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


def format_invalid_challenge_feedback(ch_err: str) -> str:
    return (
        "# Invalid Plan Challenge Rejected by Framework\n\n"
        f"Your `status: \"plan_challenge\"` submission was rejected: {ch_err}\n\n"
        "## Required Action\n"
        "- Either complete the implementation according to the locked PLAN.md, OR\n"
        "- Re-submit `status: \"plan_challenge\"` with concrete file paths, symbol names, or command outputs proving a substantive PLAN defect.\n"
    )
