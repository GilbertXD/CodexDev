# Codex Dev — Antigravity × Codex CLI Automated Development Workflow

`Codex Dev` is a globally installed, deterministic **Antigravity × Codex CLI** automated development workflow.

```text
User (Antigravity Chat: /codex-dev)
   │
   ▼
Antigravity (Architect & Reviewer)
   ├── Locks versioned immutable PLAN.v<N>.md contract
   ├── Invokes deterministic Python Orchestrator (`codex-dev`)
   │      ├── Creates isolated Git Worktree (`~/.codex-dev/worktrees/<id>`)
   │      ├── Manages fine-grained stage checkpoints & controlled rollback (`checkpoints.json`)
   │      ├── Routes 5 execution modes (Build / Verify Repair / Review Repair / Replan / Retry)
   │      ├── Runs `codex exec` & explicit `SESSION_ID` `resume` (double-locked `workspace-write`)
   │      └── Runs stack-agnostic Independent Verification & Integrity Audit
   ├── Evaluates Builder `plan_challenge` verdicts (Replan or reject)
   └── Performs Semantic Code Review (Approval guarantees a clean committed worktree)
   │
   ▼ (read-only)
Codex Dev Monitor (MCP App Side Panel · Minimal Monochrome)
```

## Architecture & Responsibilities

| Layer | Component | Responsibility |
| :--- | :--- | :--- |
| **Control & Architecture** | Antigravity (`/codex-dev` Skill) | Only control surface; authors versioned `PLAN.md`, decides model policy, evaluates `plan_challenge` / rollback decisions, and performs semantic Code Review. |
| **Builder** | Codex CLI (`codex exec` / `resume`) | Executes plans non-interactively in an isolated Git Worktree with double-locked `-s workspace-write`, per-task `CODEX_HOME`, `--json`, and `--output-schema`. |
| **Orchestrator** | Python (`src/codex_dev/`, `~/.local/bin/codex-dev`) | 9-state deterministic state machine, 5-mode execution router, stage-level checkpoint & rollback engine, separated quotas (`verify_repair`, `review_repair`, `replan`, `retry`), independent verification, and diff/contract auditing. |
| **Monitor UI** | MCP App (`mcp-app/`, `codex-dev_monitor`) | Antigravity `aux_pane` & `global` side panel (`@modelcontextprotocol/ext-apps`) opening on the Initial Page by default, showing live telemetry (execution mode, session strategy, plan version, quotas, checkpoints) plus minimal-privilege default Builder model configuration for new tasks. |

## Installation

```bash
chmod +x scripts/install.sh scripts/uninstall.sh scripts/verify_install.sh
./scripts/install.sh
./scripts/verify_install.sh
```

Installed locations:
- **Global CLI**: `~/.local/bin/codex-dev`
- **Python Runtime**: `~/.codex-dev/runtime/codex_dev`
- **Global Configuration**: `~/.codex-dev/config.json`
- **Task Persistence & Worktrees**: `~/.codex-dev/tasks/` & `~/.codex-dev/worktrees/`
- **Antigravity Plugin (Global Skill + MCP App)**: `~/.gemini/config/plugins/codex-dev/`

### Recommended Antigravity Permission Setup

Because `codex-dev` stores global task metadata, isolated Git worktrees, and runtime code under `~/.codex-dev/` (outside the active repository workspace), Antigravity's terminal sandbox may prompt on each new `codex-dev` subcommand unless allowlisted once. In Antigravity **Settings → Permissions**:

1. Add `codex-dev` to **Command Allowlist** (so orchestrator subcommands run cleanly without repeated prompts).
2. Add a **Permission Grant / Non-Workspace File Access** allowance for `~/.codex-dev` (preserving strict workspace sandboxing everywhere else).

### Builder Isolation, Environment Preparation & Exception Handling

- **Immutable Sandbox Boundary (`workspace-write`)**: Codex CLI always runs in an isolated Git worktree (`~/.codex-dev/worktrees/<task_id>`) with `-s workspace-write` and `approval_policy="never"`. Downgrading to `danger-full-access` is rejected, and permissions (`network_access`, `builder_add_dirs`, `builder_isolation`) never expand on retries.
- **Strict Per-Task Builder Isolation (`builder_isolation: "strict"`, default)**: Before launching `codex exec` or `codex exec ... resume <SESSION_ID>`, the Orchestrator provisions a per-task isolated `CODEX_HOME` at `~/.codex-dev/tasks/<task_id>/codex_home` (symlinking `auth.json` read-only and seeding a local copy of `models_cache.json` without modifying `~/.codex/`) and disables third-party plugins, apps, hooks, skill search, and notifications so resumable sessions stay strictly isolated per task.
- **5 Execution Modes & Context Management**:
  - **Build** starts with the full locked plan. For a layered change, the Builder finishes each unit (for example, data, service, then API) before starting the next. Each intermediate `build_unit` checkpoint resumes the build automatically. The last unit uses `post_build`, then host verification runs on the cumulative changes. A single-unit build needs one commit.
  - **Verification Repair** (`resume` for R1–R2, `new` + model escalation on R3+): Deterministic Verifier feedback without LLM involvement; R1 keeps same model & effort for prompt cache reuse, R2 keeps same model & escalates effort, R3+ falls back to fresh session + model escalation (with automatic fresh-session fallback if resume fails at startup).
  - **Review Repair** (`new`): Fresh session without full `PLAN.md` or prior history; injects slim contract constraints (`Target Files`, `Out of Scope`, `Builder Checks`, acceptance criteria), Reviewer's targeted feedback, and lightweight checkpoint/file pointers.
  - **Replan** (`new`): Triggered by evidence-backed `plan_challenge` approved by Planner (`codex-dev replan --decision accept`), with optional deterministic rollback (`git reset --hard` + `git clean -fd`) and versioned `PLAN.v<N>.md` / `contract.v<N>.json` + retained work summary.
  - **Retry** (`new` or `resume` by failure state): Handles environment, network, dependency, permission, and transient/partial interruptions without expanding permissions or consuming Repair/Replan quotas.
- **Framework-Managed Checkpoints & Clean Worktree Completion**: Framework commits stage-level checkpoints (`post_prepare`, `post_build`, `post_verify_repair`, `post_review_repair`, `pre_replan`, etc.) strictly on `codex-dev/<task_id>` with `checkpoints.json` tracking `plan_version`, verification status, and review status. Upon Review approval (`COMPLETED`), the isolated worktree is guaranteed clean and committed (manual delivery confirmation gate removed; never auto-pushed or auto-merged to `main`).
- **Pre-Builder Environment Preparation & Post-Builder Tidy**: Antigravity inspects toolchains and dependencies from `PLAN.md` (`## Environment Requirements`) and prepares dependencies on the host before starting Builder (`codex-dev prepare` / `run-round` pre-gate). If preparation fails, Builder is never launched. Post-execution dependency tidy (such as `go mod tidy` when `go.mod` changes) is retained before host verification.
- **Fail-Fast Upstream Connectivity Preflight (`builder.preflight_connectivity: true`, default)**: Before every Builder launch (initial round, retries, and repair rounds), the Orchestrator performs a host-side TCP/TLS (or proxy) reachability check (`builder.preflight_timeout_sec: 5`, target auto-resolved from `builder.preflight_url` / `OPENAI_BASE_URL` / `https://chatgpt.com`) without relaxing Builder's sandbox (`network_access: false`). If unreachable — or if Codex CLI emits consecutive upstream transport errors (`builder.max_consecutive_transport_errors: 5`) with zero model progress — the run fails fast into `BLOCKED` (`upstream_connectivity_failure`, `PREFLIGHT_REPORT.json`) while preserving `env_prepared`, `repair_round`, `env_retry_count`, and current model/effort.
- **Strict Builder Structured Output Validation (`invalid_builder_result`)**: The Python Orchestrator validates Builder's `--output-last-message` against `codex_result.schema.json` (zero-dependency full JSON Schema check + cross-field logical consistency, never filling defaults) and cross-checks self-reported `files_changed` against actual Git diff. Missing or malformed results trigger **1 automatic protocol retry** (retaining model, effort, and repair quotas) before escalating `blocked_invalid_builder_result` rather than entering verification or burning Repair rounds.
- **Verbatim Builder Checks vs Host Verify & Incremental Change-Scope Verification**: `## Builder Checks` hold minimal sufficient offline sandbox-safe self-checks (local compile, typecheck, focused unit tests) so Builder catches routine errors before handoff, while `## Verification Commands` run authoritative host-level regression/integration acceptance and integrity audits. When `PLAN.md` declares per-command `paths` and `depends_on` scopes, intermediate repairs deterministically run previously failed + delta-impacted + transitively dependent checks first (recording omitted checks separately from in-test skips), then automatically execute all remaining checks on the same commit before entering `REVIEWING` (falling back conservatively to full verification on unmapped or global/config changes).
- **Separated Environment Retries vs Code Repairs**: Permission, dependency, and environment exceptions trigger at most **1 automatic retry** (retaining the same model/effort, permissions, worktree edits, and `repair_round`), then persist `ENVIRONMENT_REPORT.json` and escalate `blocked_environment` to Antigravity — keeping all 3 code repair rounds reserved strictly for compile, test, and review fixes.
- **Post-Turn Grace Period (`codex_post_turn_grace_sec: 4`)**: After `turn.completed` arrives and the structured output file is saved on disk, lingering Codex CLI teardown processes are gracefully terminated after the short grace window.

You can pass environment overrides (such as `GOPROXY`, `TEST_DATABASE_URL`, or task-specific live test targets) to Verify and Prepare stages via:
1. Global `~/.codex-dev/config.json` (`verify.env` / `prepare.env`)
2. Shared repository `<repo>/.codex-dev.json`
3. Non-intrusive per-repository `repo_overrides` inside `~/.codex-dev/config.json`
4. Machine-local `<repo>/.codex-dev.local.json`
5. Task/command-level `--verify-env KEY=VALUE` on `init`, `plan`, `verify`, or `run-round` (highest precedence; persisted per task, with only key names recorded in `verification.json`)

```json
{
  "prepare": {
    "enabled": true,
    "auto_go_mod_tidy": true,
    "commands": [],
    "timeout_sec": 180,
    "env": {}
  },
  "verify": {
    "commands": [],
    "env": {
      "GOPROXY": "https://goproxy.cn,direct"
    }
  },
  "repo_overrides": {
    "/path/to/your-repo": {
      "verify": {
        "env": {
          "TEST_DATABASE_URL": "postgres://user:pass@localhost:5432/app?sslmode=disable"
        }
      }
    }
  }
}
```

### Skipped-Test Visibility

Independent verification parses test runner output across Go (`--- SKIP:`), Python (`unittest` / `pytest`), Rust (`ignored`), Node (`node --test`), and Jest/Vitest. Any skipped tests are recorded in `verification.json` (`skipped_tests_total`, `skipped_tests`), surfaced as a non-blocking `skipped_tests` audit warning, and highlighted in the **Codex Dev Monitor** side panel so silently skipped integration suites never go unnoticed.

## Usage in Antigravity Chat

In **any** Git repository open in Antigravity:

- Start a task (auto model routing):
  ```text
  /codex-dev Add rate limiting middleware with full unit tests
  ```
- Start a task with a specific locked Builder model:
  ```text
  /codex-dev Use locked model gpt-6-luna to fix the CSV parser edge cases
  ```
- Query status or open the monitor:
  ```text
  /codex-dev Show current task status and open Codex Dev Monitor
  ```
- Stop a running task:
  ```text
  /codex-dev Stop the current task
  ```
- Roll back a build unit:
  Run `codex-dev checkpoints --task-id <id>` and find the last unit to keep by its summary. For example, if `cp-002` contains the service layer, `codex-dev rollback --task-id <id> --to cp-002` keeps the data and service commits and discards later work on the task branch. Run `codex-dev run-round --task-id <id>` to rebuild the remaining unit and verify the new tip.

### Recalculate Token Usage

```bash
codex-dev recalculate-usage --task-id <task-id>
```

The command reads that task's `codex_round_*.jsonl` logs and prints recalculated statistics as JSON. It leaves the logs and `state.json` untouched. Older tasks are recalculated in their own state when they next run a Builder attempt.

Codex reports `turn.completed.usage` as a Session total. Codex Dev counts only the increase per `thread_id` for input, cached input, output, and total tokens. Cached input is already part of input. When a later snapshot from the same Session accounts for a timed-out attempt, the reported increase can include its usage. `partial` and `estimated_missing_tokens` describe only gaps that remain after replay.

## Model Policy Configuration

Edit `~/.codex-dev/config.json` (global) or `<repo>/.codex-dev.json` (repository override):

```json
{
  "model_policy": {
    "mode": "auto",
    "locked": false,
    "allow_escalation": true,
    "default_model": "gpt-6-luna",
    "authorized_models": ["gpt-6-luna", "gpt-6.2-sol"],
    "complexity_routing": {
      "low": "gpt-6-luna",
      "medium": "gpt-6-luna",
      "high": "gpt-6.2-sol"
    },
    "escalation_order": ["gpt-6-luna", "gpt-6.2-sol"],
    "reasoning_effort": "medium",
    "effort_locked": false,
    "effort_by_complexity": {
      "low": "low",
      "medium": "medium",
      "high": "high"
    },
    "effort_escalation_order": ["low", "medium", "high", "xhigh"],
    "max_auto_effort": "xhigh"
  }
}
```

- Only models listed in `authorized_models` are accepted; unverified or unauthorized model IDs are rejected immediately.
- Allowed reasoning efforts are `low`, `medium`, `high`, and `xhigh`. `max` and `ultra` are **permanently disabled** and rejected if requested.
- On repair rounds after test/execution failures, `auto` mode escalates model first and then `reasoning_effort` up to `max_auto_effort` (clamped to the model's `supported_efforts`). On targeted `review_failure` rounds, current effort is retained unless overridden.
- Reviewer inherits the active Antigravity session model by default.

## Verification & Testing

```bash
# Run Mock Codex orchestrator test suite (all 8 test suites / 11+ scenarios)
python3 -m unittest tests/test_orchestrator.py -v

# Run MCP App stdio protocol & live read-only snapshot test
node tests/test_mcp_server.mjs

# Verify global installation and Antigravity plugin registration
./scripts/verify_install.sh
```
