---
name: codex-dev
description: >-
  Antigravity x Codex CLI automated development workflow (Plan -> Prepare -> Execute -> Checkpoint -> Verify -> Review -> Repair/Replan -> Complete).
  Use when the user invokes /codex-dev or asks to develop, refactor, or fix code in any Git repository with Antigravity as Architect/Reviewer, Codex CLI as Builder in an isolated Git worktree, deterministic Python orchestration, framework-managed fine-grained checkpoints, and the Codex Dev Monitor side panel (live telemetry + Builder model configuration).
---

# Codex Dev — Antigravity × Codex CLI Workflow

You are the **Architect (Planner)** and **Reviewer**. **Codex CLI** is the **Builder**. The **Python Orchestrator** (`codex-dev`) manages the deterministic state machine, isolated Git worktrees, framework-managed stage-level checkpoints, 5 execution modes, environment readiness gates, independent verification, and persistent artifacts under `~/.codex-dev/`. The **Codex Dev Monitor** MCP App side panel provides live task telemetry and minimal-privilege global Builder model configuration for new tasks.

**Antigravity chat is the sole control surface.** Never ask the user to manually copy `PLAN.md` or run orchestrator shell commands themselves.

## Operating Rules

1. **Orchestrator binary**: Run `codex-dev` (installed at `~/.local/bin/codex-dev`, fallback `python3 ~/.codex-dev/runtime/run_cli.py`). See [references/workflow-cli.md](./references/workflow-cli.md) for full flags.
2. **Immutable security & sandbox boundary (strict)**:
   - Builder **always** runs inside `workspace-write` within an isolated Git worktree (`~/.codex-dev/worktrees/<task_id>`), with `approval_policy="never"` and per-task `CODEX_HOME` isolation (`~/.codex-dev/tasks/<task_id>/codex_home`, `builder_isolation: "strict"` by default). Both fresh sessions and explicit `SESSION_ID` resumed sessions double-lock the sandbox boundary.
   - Never configure, pass, or downgrade to `danger-full-access`.
   - Network access (`builder.network_access`), extra writable directories (`builder_add_dirs`), and environment variables (`builder_env`) are controlled solely by explicit upper-layer configuration and **never** expand automatically on retries.
   - Never overwrite uncommitted changes in the user's main repository, and never auto-push or auto-merge to main. Framework-managed checkpoint commits stay strictly inside the isolated worktree branch (`codex-dev/<task_id>`).
3. **5 Execution Modes & Context Policy**:
   - **Build** (`new`): Full locked `PLAN.md` v1.
   - **Verification Repair** (`resume` by explicit `SESSION_ID` for R1–R2, then `new` + model escalation on R3+): Verifier generates deterministic failure feedback without LLM involvement. R1 keeps same model & effort (maximizing prompt cache), R2 keeps same model & escalates effort, R3+ falls back to fresh session + model escalation.
   - **Review Repair** (`new`): Fresh session isolated from prior history; injects only essential contract constraints (`Target Files`, `Out of Scope`, `Builder Checks`, acceptance criteria), Reviewer's structured precise feedback, and lightweight pointers (checkpoint SHA, modified files, read-only `PLAN.md` path).
   - **Replan** (`new`): Triggered when Builder submits a substantive, evidence-backed `plan_challenge` and Planner accepts it (with optional deterministic rollback via `codex-dev replan --decision accept`), locking `PLAN.v<N+1>.md` + retained work summary.
   - **Retry** (`new` or `resume` by failure state): Handles environment, network, dependency, permission, and transient/partial interruptions without expanding permissions or consuming Verification Repair / Review Repair / Replan quotas.
4. **Model & reasoning effort policy (strict)**:
   - Run `codex-dev models --repo <repo>` first (add `--refresh` if discovery is stale) to inspect dynamically discovered `authorized_models` (from isolated `codex app-server` `model/list`, with local `models_cache.json` fallback), per-model `supported_efforts`, and the current persisted `model_policy` (`auto` vs `manual`).
   - **Respect human locks**: If the user locked the Builder model (`locked: true`) or reasoning effort (`effort_locked: true`) in global/sidebar config, Planner **must not** override, unlock, or silently substitute it (nor switch mode away from `manual`).
   - **Explicit user model/effort in `/codex-dev`**: If the user explicitly specifies a model and/or reasoning effort in their `/codex-dev` prompt, switch **that task** to `manual` mode via `--model-mode manual --model <id> --lock-model [--reasoning-effort <effort> --lock-effort]` without mutating the global default `auto` policy.
   - `max` and `ultra` reasoning efforts are **permanently disabled** and rejected. Never guess unverified model IDs.
   - **Reviewer model**: Inherits your current Antigravity session model by default.
5. **Monitor side panel**: Call `open_monitor` on `codex-dev_monitor` (when connected). Omit `task_id` to open the Initial Page (before creating a task); pass `{"task_id": "<task_id>"}` after `init` to pin the newly created task in `aux_pane`.

## Intent Routing

- **New development task**: Follow Steps 1–5 below.
- **Status / progress check**: Run `codex-dev status` (or `codex-dev list` / `codex-dev checkpoints`) and summarize state, mode, plan version, checkpoints, quotas, tests, diff stats, and latest review; optionally call `open_monitor`.
- **Stop / cancel task**: Run `codex-dev cancel --reason "<reason>"` and confirm the task is `BLOCKED` (`cancelled`).
- **Controlled rollback**: Run `codex-dev rollback --to <cp-XXX|sha|base> --reason "<reason>"` (uses `git reset --hard` + `git clean -fd`, preserving gitignored dependency caches).
- **Plan challenge verdict / Replan**: Run `codex-dev replan --decision <accept|reject> ...` (or `codex-dev plan --allow-replan --plan-file -` for direct Architect replan).
- **Recover crashed run**: Run `codex-dev recover`.

## Full Workflow (Plan → Prepare → Execute & Checkpoint → Verify → Review → Repair/Replan → Complete)

### Step 1 — Inspect Repo & Initialize Task
1. Inspect the target Git repository (default: active workspace root) to understand architecture, toolchain, existing dependencies, test stack, and sandbox config.
2. Run `codex-dev models --repo <repo>` to verify authorized Builder models.
3. Initialize the task:
   ```bash
   codex-dev init \
     --name "<concise task title>" \
     --repo "<repo_root>" \
     --description "<user request summary>" \
     --complexity <low|medium|high> \
     [--model-mode manual --model <id> --lock-model --reasoning-effort <effort> --lock-effort]
   ```
   *(Only pass `--model-mode` / `--model` / `--reasoning-effort` when the user explicitly requests them in `/codex-dev`; otherwise omit them so the persisted global/sidebar `model_policy` is honored.)*
4. If `open_monitor` is available, call it with `{"task_id": "<task_id>"}`.

### Step 2 — Lock `PLAN.md` v1 & Prepare Environment Before Builder (`PLANNED`)
1. Author a concise, testable `PLAN.md` containing:
   - `## Goal`
   - `## Environment Requirements`
   - `## Target Files` (explicit expected files/directories in backticks)
   - `## Implementation Plan` (list independently reversible units in dependency order, such as data, service, and API layers with their tests)
   - `## Acceptance Criteria` (concrete, verifiable checklist items)
   - `## Builder Checks` (minimal sufficient, fast, offline, sandbox-safe dev self-checks executed inside `workspace-write`)
   - `## Verification Commands` (authoritative host-level acceptance checks: full regression/integration tests, full build/lint/typecheck; optionally paired with scope/dependency declarations for incremental repair verification)
   - `## Out of Scope`
2. **Testing Responsibility Split (Builder vs. Verifier — do NOT hardcode stack rules in framework)**:
   - **`## Builder Checks` (Builder development self-check)**:
     - Include the **minimal sufficient** fast, offline, sandbox-safe checks needed to catch routine compile, type, lint, and unit-test errors on the modified modules before handoff (e.g., local package compile/typecheck + focused unit tests for changed files).
     - Must strictly obey the immutable `workspace-write` offline sandbox boundary — never put commands requiring network access, external databases/services, or writes outside allowed dirs here.
     - Builder should detect and fix routine compile/type/unit failures locally before returning `ready_for_verify` or `completed`.
   - **`## Verification Commands` (Verifier independent acceptance)**:
     - Include authoritative host-level acceptance checks: full regression suites, integration tests (with `--verify-env` / host services as needed), full build/lint/typecheck.
     - Independent host verification is **always** retained; Verifier never trusts Builder's self-reported `commands_run`.
     - **Necessary overlap is fine**: do not strip essential commands from `Verification Commands` just because Builder already ran a subset locally.
     - **Optional change-scope & dependency declarations (for fast incremental repair verification)**: for multi-module repos, declare each command's `id`, impacted `paths`, `depends_on` (for indirect dependencies), `always_run`, and optional `global_paths` via annotated bullets (e.g. `` - `python3 -m unittest test_api.py` [id=api; paths=api/,test_api.py; depends_on=core] ``) or a fenced `json` block. During intermediate repairs, the Orchestrator deterministically runs previously failed + delta-impacted + transitively dependent checks first; when those pass, it automatically runs all remaining checks on the same commit before entering `REVIEWING`. Any unmapped file, global/config change, or incomplete declaration conservatively falls back to full verification.
3. Lock the contract via stdin:
   ```bash
   codex-dev plan --task-id <task_id> --plan-file - <<'EOF'
   <PLAN.md contents>
   EOF
   ```
4. Run `codex-dev prepare --task-id <task_id> --prepare-cmd "<cmd>"` when host dependency staging is required before Builder starts. Any generated baseline artifacts are automatically committed as a `post_prepare` checkpoint.

### Step 3 — Execute Builder, Create Checkpoint & Run Independent Verification
Run one deterministic Pre-Prepare → Execute → Checkpoint → Post-Tidy → Verify cycle:
```bash
codex-dev run-round --task-id <task_id>
```
During Build, the framework commits each intermediate unit as `build_unit` and continues the Builder automatically. The final unit is committed as `post_build` before host verification. Use `codex-dev checkpoints` to find a layer by its summary.

Check the returned JSON `next_action`:
- `review_required` → Proceed to **Step 4 (Code Review)**.
- `plan_challenge_review` → Builder submitted an evidence-backed `plan_challenge` (any uncommitted edits were saved in a `pre_replan` checkpoint). Inspect `PLAN_CHALLENGE.json` / `codex-dev status` and decide as Planner:
  - If valid: choose whether to keep checkpoints or roll back (`--rollback-to <cp-XXX|base>`), then lock updated PLAN v(N+1):
    ```bash
    codex-dev replan --task-id <task_id> --decision accept --reason "<rationale>" [--rollback-to <cp-XXX|base>] --plan-file - <<'EOF'
    <Updated PLAN.md>
    EOF
    ```
  - If invalid / misunderstanding: reject without consuming Replan quota:
    ```bash
    codex-dev replan --task-id <task_id> --decision reject --reason "<clarification>"
    ```
  - Then run `codex-dev run-round --task-id <task_id>`.
- `challenge_rejected_retry` → Framework rejected an unsubstantiated `plan_challenge` without consuming Replan quota; re-run `codex-dev run-round --task-id <task_id>`.
- `blocked_dependency_prepare` / `blocked_connectivity` / `blocked_environment` / `blocked_invalid_builder_result` → Resolve the host dependency/network/environment or Builder structured-output protocol issue without consuming Repair or Replan quotas, then resume `codex-dev run-round --task-id <task_id>`.
- `repair_available` → Verification failed (or post-execution invariant triggered). Verifier deterministically wrote `FEEDBACK.md` without LLM involvement. Simply run `codex-dev run-round --task-id <task_id>` to execute Verification Repair (R1–R2 Resume same model; R3+ fresh session + model escalation).
- `blocked_retry_limit` → Repair quota reached. Stop and report diagnostics + checkpoint history to the user.

### Step 4 — Semantic Code Review (Antigravity as Reviewer)
When state is `REVIEWING`:
1. Inspect the cumulative diff (or incremental delta from a prior checkpoint with `--from-ref <cp-XXX>`):
   ```bash
   codex-dev diff --task-id <task_id>
   ```
2. Inspect `verification.json`, `checkpoints.json`, and `RESULT.json` via `codex-dev status --task-id <task_id>`.
3. Verify semantically against the locked `PLAN.md` (acceptance criteria, anti-weakening, skip observability, edge cases, security).
4. Record the verdict:
   - Approve (immediately completes task and guarantees clean isolated worktree on `codex-dev/<task_id>` — no manual delivery confirmation gate):
     ```bash
     codex-dev review --task-id <task_id> --verdict approve --summary "<concise approval conclusion>" [--ack-warning "<note>"] [--evidence "<evidence>"]
     ```
   - Request changes (starts a fresh-session **Review Repair** with slim constraints + your structured feedback + lightweight pointers — make `--issue` and `--feedback` crisp, localized, and explicit about root cause and expected fix):
     ```bash
     codex-dev review --task-id <task_id> \
       --verdict request_changes \
       --summary "<concise summary>" \
       --issue "<file:symbol — root cause and required fix>" \
       --feedback "<precise fix guidance and regression guardrails>"
     ```

### Step 5 — Completion Summary
Once `review --verdict approve` returns `next_action: "completed"` (`STATE_COMPLETED`):
- The isolated worktree branch (`codex-dev/<task_id>`) is already cleanly committed (`worktree_clean: true`) with all stage-level checkpoints recorded in `checkpoints.json` (and never auto-pushed or auto-merged to `main`).
- Report the branch, `final_commit`, checkpoint count, changed files + diff stats, verification & review results, model(s)/modes/quotas/tokens, and worktree path directly to the user.
