"""Builder sessions, attempt accounting, and layered Build execution."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .checkpoints import append_checkpoint, get_latest_active_checkpoint, load_checkpoints, summarize_checkpoints
from .codex_runner import CodexRunOutcome, run_codex_exec
from .feedback import (
    BUILD_CHECKPOINT_INSTRUCTIONS,
    build_build_prompt,
    build_replan_prompt,
    build_retry_prompt,
    build_review_repair_prompt,
    build_verify_repair_prompt,
    format_checkpoint_pointer,
    format_retained_work_summary,
)
from .models import (
    EXECUTION_MODE_BUILD,
    EXECUTION_MODE_REPLAN,
    EXECUTION_MODE_RETRY,
    EXECUTION_MODE_REVIEW_REPAIR,
    EXECUTION_MODE_VERIFY_REPAIR,
    ExecutionPlan,
    make_model_history_entry,
)
from .state import TaskStore, utc_now
from .worktree import create_checkpoint_commit, inspect_worktree_changes


@dataclass(frozen=True)
class SandboxBoundary:
    mode: str
    network_access: bool
    extra_add_dirs: tuple[str, ...]
    writable_dirs: tuple[str, ...]
    isolation: str


@dataclass(frozen=True)
class RoundContext:
    """Fixed round inputs with references to the live task state and its quotas."""

    store: TaskStore
    task_id: str
    task_dir: Path
    worktree_path: Path
    meta: dict[str, Any]
    state: dict[str, Any]
    quotas: dict[str, Any]
    config: dict[str, Any]
    builder_config: dict[str, Any]
    builder_env: dict[str, str] | None
    sandbox: SandboxBoundary
    contract: dict[str, Any]
    exec_plan: ExecutionPlan
    repair_round: int
    plan_version: int
    plan_text: str
    feedback_text: str
    checkpoints_before: list[dict[str, Any]]
    pre_round_head: str
    codex_binary: str
    timeout_sec: int
    idle_timeout_sec: int
    active_grace_sec: int


def get_changed_paths(diff_stats: dict[str, Any] | None) -> list[str]:
    return [
        str(f["path"])
        for f in (diff_stats or {}).get("files", [])
        if isinstance(f, dict) and f.get("path")
    ]


def sync_diff_stats(state: dict[str, Any], worktree_path: Path, base_commit: str) -> dict[str, Any] | None:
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

def create_checkpoint_locked(
    store: TaskStore,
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
    store.append_event(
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
    store.append_execution_log(
        tid,
        f"Checkpoint Created — `{entry['checkpoint_id']}` ({stage})",
        f"- Commit: `{entry['commit_sha']}` (parent `{str(entry['parent_sha'])[:12]}`)\n"
        f"- Mode: `{execution_mode}` | Plan: `v{plan_version}` | Verify: `{verification_status}`\n"
        f"- Summary: {entry['summary']}\n"
        f"- Files ({len(entry['files_changed'])}): {', '.join(f'`{f}`' for f in entry['files_changed'][:20]) or '(none)'}\n",
    )
    return entry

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


class BuilderSessionRunner:
    """Run Builder attempts under the caller's existing task write lock."""

    def __init__(self, context: RoundContext) -> None:
        self.context = context

    def run(
        self,
        *,
        attempt_mode: str,
        attempt_resume_id: str | None,
        env_retry_feedback: str | None = None,
        is_env_retry: bool = False,
        is_protocol_retry: bool = False,
        eff_retry_kind: str = "environment",
    ) -> CodexRunOutcome:
        context = self.context
        state = context.state
        prompt, fallback = self._compose_prompts(
            mode=attempt_mode, is_resume=bool(attempt_resume_id),
            env_retry_feedback=env_retry_feedback, eff_retry_kind=eff_retry_kind,
        )
        if state.get("build_in_progress") and attempt_mode == EXECUTION_MODE_RETRY:
            prompt += "\n" + BUILD_CHECKPOINT_INSTRUCTIONS
            if fallback:
                fallback += "\n" + BUILD_CHECKPOINT_INSTRUCTIONS

        deadline = time.monotonic() + context.timeout_sec
        attempt_timeout = context.timeout_sec
        remaining_extensions = int(context.config.get("codex_max_active_extensions", 2))
        while True:
            outcome = self._run_single_builder_attempt(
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
            checkpoint = create_checkpoint_locked(
                context.store, context.task_id, context.task_dir, context.worktree_path, state,
                stage="build_unit",
                execution_mode=attempt_mode, summary=summary,
            )
            if checkpoint is None:
                return outcome

            deadline += outcome.active_extensions_used * context.active_grace_sec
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
            full_prompt, _ = self._compose_prompts(mode=attempt_mode, is_resume=False)
            continuation = (
                f"Checkpoint {checkpoint['checkpoint_id']} saved: {summary}. "
                "Inspect the retained worktree and continue with the next unfinished PLAN unit. "
                + BUILD_CHECKPOINT_INSTRUCTIONS
            )
            if attempt_resume_id:
                prompt, fallback = continuation, full_prompt + "\n" + continuation
            else:
                prompt, fallback = full_prompt + "\n" + continuation, None

    def _record_live_usage(self, usage: dict[str, Any]) -> None:
        state = self.context.state
        state["token_usage"] = _merge_token_totals(state.get("token_usage"), usage)
        self.context.store.save_state(self.context.task_id, state)

    def _compose_prompts(
        self,
        *,
        mode: str,
        is_resume: bool,
        env_retry_feedback: str | None = None,
        eff_retry_kind: str = "environment",
    ) -> tuple[str, str | None]:
        """Return (primary_prompt, fallback_new_session_prompt)."""
        context = self.context
        state = context.state
        task_name = context.meta["name"]
        base_commit = context.meta["base_commit"]
        worktree_path = context.worktree_path
        plan_text = context.plan_text
        plan_version = context.plan_version
        repair_round = context.repair_round
        feedback_text = context.feedback_text
        checkpoints_before = context.checkpoints_before
        writable_dirs = list(context.sandbox.writable_dirs)
        builder_checks = context.contract["builder_checks"] or None
        if mode == EXECUTION_MODE_RETRY:
            retry_file = (
                context.task_dir / "PROTOCOL_RETRY_CONTEXT.md"
                if eff_retry_kind == "protocol"
                else context.task_dir / "ENV_RETRY_CONTEXT.md"
            )
            retry_context = (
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
                task_name=task_name,
                retry_context=retry_context,
                worktree_path=worktree_path,
                is_resume=is_resume,
                retry_kind=eff_retry_kind,
                plan_text=None if is_resume else plan_text,
                plan_version=plan_version,
                feedback_text=feedback_text if (not is_resume and repair_round > 0 and eff_retry_kind == "environment") else None,
                writable_dirs=writable_dirs,
                builder_checks=builder_checks,
                builder_network_access=context.sandbox.network_access,
            )
            fb = (
                build_retry_prompt(
                    task_name=task_name,
                    retry_context=retry_context,
                    worktree_path=worktree_path,
                    is_resume=False,
                    retry_kind=eff_retry_kind,
                    plan_text=plan_text,
                    plan_version=plan_version,
                    feedback_text=feedback_text if repair_round > 0 else None,
                    writable_dirs=writable_dirs,
                    builder_checks=builder_checks,
                    builder_network_access=context.sandbox.network_access,
                )
                if is_resume
                else None
            )
            return prim, fb

        if mode == EXECUTION_MODE_VERIFY_REPAIR:
            cp_ptr = format_checkpoint_pointer(checkpoints_before, base_commit)
            prim = build_verify_repair_prompt(
                task_name=task_name,
                verification_feedback=feedback_text or "Independent verification failed. Inspect and fix all failures.",
                repair_round=repair_round,
                worktree_path=worktree_path,
                is_resume=is_resume,
                plan_text=None if is_resume else plan_text,
                plan_version=plan_version,
                writable_dirs=writable_dirs,
                builder_checks=builder_checks,
                builder_network_access=context.sandbox.network_access,
                checkpoint_summary=cp_ptr,
            )
            fb = (
                build_verify_repair_prompt(
                    task_name=task_name,
                    verification_feedback=feedback_text or "Independent verification failed. Inspect and fix all failures.",
                    repair_round=repair_round,
                    worktree_path=worktree_path,
                    is_resume=False,
                    plan_text=plan_text,
                    plan_version=plan_version,
                    writable_dirs=writable_dirs,
                    builder_checks=builder_checks,
                    builder_network_access=context.sandbox.network_access,
                    checkpoint_summary=cp_ptr,
                )
                if is_resume
                else None
            )
            return prim, fb

        if mode == EXECUTION_MODE_REVIEW_REPAIR:
            cur_files = get_changed_paths(state.get("diff_stats"))
            prim = build_review_repair_prompt(
                task_name=task_name,
                review_feedback=feedback_text or "Address all requested code review changes.",
                repair_round=repair_round,
                worktree_path=worktree_path,
                writable_dirs=writable_dirs,
                builder_network_access=context.sandbox.network_access,
                target_files=context.contract["target_files"] or None,
                out_of_scope=context.contract["out_of_scope"] or None,
                acceptance_criteria=context.contract["acceptance_criteria"] or None,
                builder_checks=builder_checks,
                checkpoint_pointer=format_checkpoint_pointer(checkpoints_before, base_commit),
                changed_files=cur_files or None,
                plan_file_path=context.task_dir / "PLAN.md",
            )
            return prim, None

        if mode == EXECUTION_MODE_REPLAN:
            retained = str(state.get("retained_work_summary") or "").strip()
            if not retained:
                wt_diff = inspect_worktree_changes(worktree_path, base_commit, include_diff=False)
                retained = format_retained_work_summary(checkpoints_before, wt_diff)
            prim = build_replan_prompt(
                task_name=task_name,
                plan_text=plan_text,
                plan_version=plan_version,
                worktree_path=worktree_path,
                retained_summary=retained,
                replan_reason=state.get("replan_reason"),
                writable_dirs=writable_dirs,
                builder_checks=builder_checks,
                builder_network_access=context.sandbox.network_access,
            )
            return prim, None

        # Default: BUILD mode
        prim = build_build_prompt(
            task_name=task_name,
            plan_text=plan_text,
            plan_version=plan_version,
            worktree_path=worktree_path,
            writable_dirs=writable_dirs,
            builder_checks=builder_checks,
            builder_network_access=context.sandbox.network_access,
            rebuttal_note=state.get("rebuttal_note"),
        )
        latest = get_latest_active_checkpoint(checkpoints_before)
        if latest and latest["stage"] == "build_unit":
            prim += "\nContinue from the retained build units:\n" + format_retained_work_summary(
                checkpoints_before, state.get("diff_stats"),
            )
        return prim, None

    def _run_single_builder_attempt(
        self,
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
        context = self.context
        store = context.store
        tid = context.task_id
        state = context.state
        sandbox = context.sandbox
        cfg = context.config
        repair_round = context.repair_round
        selection = context.exec_plan.selection
        attempt_num = int(state.get("execution_attempts", 0)) + 1
        state["execution_attempts"] = attempt_num
        store.save_state(tid, state)

        att_outcome = run_codex_exec(
            store=store,
            task_id=tid,
            worktree_path=context.worktree_path,
            codex_binary=context.codex_binary,
            model=selection.model,
            sandbox_mode=sandbox.mode,
            reasoning_effort=selection.reasoning_effort,
            prompt=primary_prompt,
            timeout_sec=attempt_timeout,
            repair_round=repair_round,
            attempt=attempt_num,
            idle_timeout_sec=context.idle_timeout_sec,
            post_turn_grace_sec=float(cfg.get("codex_post_turn_grace_sec", 4)),
            active_grace_sec=context.active_grace_sec,
            active_grace_window_sec=int(cfg.get("codex_active_grace_window_sec", 60)),
            max_active_extensions=remaining_extensions,
            builder_env=context.builder_env,
            builder_add_dirs=list(sandbox.extra_add_dirs) or None,
            builder_isolation=sandbox.isolation,
            builder_network_access=sandbox.network_access,
            max_consecutive_transport_errors=int(context.builder_config.get("max_consecutive_transport_errors", 5)),
            execution_mode=attempt_mode,
            resume_session_id=attempt_resume_id,
            fallback_prompt=fb_prompt,
            on_token_usage=self._record_live_usage,
        )

        state["session_strategy"] = att_outcome.session_strategy
        if att_outcome.thread_id:
            prev_sess = state.get("active_session") if isinstance(state.get("active_session"), dict) else {}
            same_tid = prev_sess.get("thread_id") == att_outcome.thread_id
            state["active_session"] = {
                "thread_id": att_outcome.thread_id,
                "model": selection.model,
                "reasoning_effort": selection.reasoning_effort,
                "plan_version": context.plan_version,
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

        sync_diff_stats(state, context.worktree_path, context.meta["base_commit"])

        retry_tag = (
            " [Environment Retry]"
            if is_env_retry
            else (" [Protocol Retry]" if is_protocol_retry else "")
        )
        store.append_execution_log(
            tid,
            f"Builder Round {repair_round} Attempt {attempt_num}{retry_tag} ({attempt_mode}/{att_outcome.session_strategy} · {selection.model})",
            f"- Mode: `{attempt_mode}` | Session: `{att_outcome.session_strategy}`"
            + (f" (`{att_outcome.thread_id}`)" if att_outcome.thread_id else "")
            + "\n"
            f"- Exit code: `{att_outcome.exit_code}` | Duration: `{att_outcome.duration_sec}s` "
            f"(timeout={attempt_timeout}s, idle_timeout={context.idle_timeout_sec}s)\n"
            f"- Sandbox: `{sandbox.mode}` (network_access=`{sandbox.network_access}`)\n"
            f"- Timed out: `{att_outcome.timed_out}` ({att_outcome.timeout_reason or 'n/a'}) | Cancelled: `{att_outcome.cancelled}`\n"
            f"- JSONL log: `{att_outcome.raw_jsonl_path}`\n"
            f"- Selection rationale: {history_entry['reason']}\n"
            f"- Token usage: `{att_outcome.token_usage or 'unavailable'}`\n"
            f"- Summary: {(att_outcome.structured_result or {}).get('summary') or att_outcome.error_message or 'N/A'}\n",
        )
        return att_outcome
