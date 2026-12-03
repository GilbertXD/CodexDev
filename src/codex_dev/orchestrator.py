"""Deterministic Codex Dev workflow orchestrator."""

from __future__ import annotations

import hashlib
import os
import signal
import time
from pathlib import Path
from typing import Any

from .builder_loop import (
    BuilderSessionRunner,
    RoundContext,
    create_checkpoint_locked,
    sync_diff_stats,
)
from .checkpoints import (
    get_latest_active_checkpoint,
    load_checkpoints,
    mark_checkpoints_rolled_back,
    resolve_checkpoint_ref,
    save_checkpoints,
    summarize_checkpoints,
    update_checkpoint_review,
    update_checkpoint_verification,
)
from .codex_runner import resolve_builder_writable_dirs
from .config import (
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
from .execute_gates import (
    check_builder_failure,
    check_contract,
    check_environment_ready,
    check_environment_retry,
    check_initial_outcome,
    check_plan_challenge,
    check_protocol_retry,
    check_round_diff,
    check_upstream_preflight,
    complete_execution,
    lock_sandbox_boundary,
    run_pre_prepare_locked,
    start_builder_execution,
)
from .feedback import (
    format_retained_work_summary,
    format_verification_feedback,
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
    build_model_config_snapshot,
    get_authorized_models,
    make_model_history_entry,
    promote_policy_for_plan_scope,
    resolve_task_model_policy,
    select_model_for_round,
    validate_global_model_policy_update,
)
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
                wt_diff = sync_diff_stats(state, Path(meta["worktree_path"]), meta["base_commit"])
                state["retained_work_summary"] = format_retained_work_summary(checkpoints, wt_diff)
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

            stop = check_contract(self.store, tid, tdir, state)
            if stop is not None:
                return stop

            stop = check_environment_ready(
                self.store, tid, tdir, state, meta, cfg,
                prepare_commands=prepare_commands, prepare_env=prepare_env,
            )
            if stop is not None:
                return stop

            sandbox = lock_sandbox_boundary(tdir, worktree_path, state, cfg)
            builder_cfg = cfg.get("builder") if isinstance(cfg.get("builder"), dict) else {}
            builder_env_cfg = cfg.get("builder_env") if isinstance(cfg.get("builder_env"), dict) else None
            stop = check_upstream_preflight(self.store, tid, tdir, state, builder_cfg, builder_env_cfg)
            if stop is not None:
                return stop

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
            exec_plan, retry_kind = start_builder_execution(
                self.store, tid, state, cfg, discovered_models,
                repair_round=repair_round,
                override_model=override_model,
                override_effort=override_effort,
                escalate_model=escalate_model,
            )

            plan_path = tdir / "PLAN.md"
            plan_text = plan_path.read_text(encoding="utf-8")
            contract_doc = read_json(tdir / "contract.json") or {}
            plan_version = int(contract_doc.get("plan_version") or contract_doc.get("version") or state.get("plan_version") or 1)
            for key in ("builder_checks", "target_files", "out_of_scope", "acceptance_criteria"):
                contract_doc[key] = list(contract_doc.get(key) or [])
            feedback_path = tdir / "FEEDBACK.md"
            feedback_text = feedback_path.read_text(encoding="utf-8") if feedback_path.is_file() else ""
            checkpoints_before = load_checkpoints(tdir)
            pre_round_head = get_head_commit(worktree_path)

            eff_timeout, eff_idle_timeout = resolve_codex_timeouts(
                cfg,
                explicit_timeout_sec=timeout_sec,
                explicit_idle_timeout_sec=idle_timeout_sec,
                complexity=state["model_policy"].get("complexity"),
                reasoning_effort=exec_plan.selection.reasoning_effort,
            )
            codex_bin = str(cfg.get("codex_binary") or "codex")
            active_grace_sec = int(cfg.get("codex_active_grace_sec", 300))

            context = RoundContext(
                store=self.store,
                task_id=tid,
                task_dir=tdir,
                worktree_path=worktree_path,
                meta=meta,
                state=state,
                quotas=quotas,
                config=cfg,
                builder_config=builder_cfg,
                builder_env=builder_env_cfg,
                sandbox=sandbox,
                contract=contract_doc,
                exec_plan=exec_plan,
                repair_round=repair_round,
                plan_version=plan_version,
                plan_text=plan_text,
                feedback_text=feedback_text,
                checkpoints_before=checkpoints_before,
                pre_round_head=pre_round_head,
                codex_binary=codex_bin,
                timeout_sec=eff_timeout,
                idle_timeout_sec=eff_idle_timeout,
                active_grace_sec=active_grace_sec,
            )
            runner = BuilderSessionRunner(context)

            outcome = runner.run(
                attempt_mode=exec_plan.execution_mode,
                attempt_resume_id=exec_plan.resume_session_id,
                is_env_retry=False,
                eff_retry_kind=retry_kind,
            )

            # Clear one-shot retry hints once attempted (re-set below if another retry is needed)
            state["next_retry_prefer_resume"] = False
            state["next_retry_kind"] = None
            state["rebuttal_note"] = None

            stop = check_initial_outcome(context, outcome)
            if stop is not None:
                return stop

            outcome, stop = check_protocol_retry(runner, outcome)
            if stop is not None:
                return stop

            outcome, stop = check_environment_retry(runner, outcome)
            if stop is not None:
                return stop

            stop = check_builder_failure(context, outcome)
            if stop is not None:
                return stop

            stop = check_plan_challenge(context, outcome)
            if stop is not None:
                return stop

            round_delta, stop = check_round_diff(context, outcome)
            if stop is not None:
                return stop

            return complete_execution(context, outcome, round_delta)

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
            prep_res = run_pre_prepare_locked(
                self.store,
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
                        create_checkpoint_locked(
                            self.store,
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
                create_checkpoint_locked(
                    self.store,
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
                fb_text = format_verification_feedback(report, next_verify)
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
                    create_checkpoint_locked(
                        self.store,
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
            sync_diff_stats(state, wt, meta["base_commit"])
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
            wt_diff = sync_diff_stats(state, wt, meta["base_commit"])
            retained_summary = format_retained_work_summary(all_cps, wt_diff, rollback_note=rollback_note)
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
