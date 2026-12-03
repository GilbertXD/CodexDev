# Codex Dev Orchestrator CLI Reference

Binary: `codex-dev` (installed globally at `~/.local/bin/codex-dev`; fallback `python3 ~/.codex-dev/runtime/run_cli.py`).
All commands output structured JSON to stdout.

## Configuration & Models

- `codex-dev config-init [--overwrite]` — Initialize `~/.codex-dev/config.json` from dynamically discovered Codex models (or local fallback).
- `codex-dev models [--repo <path>] [--refresh | --no-refresh]` — Show dynamically discovered models (`id`, `display_name`, `default_reasoning_effort`, `supported_efforts`, `efforts_known`), catalog source/freshness, active routing preview, and health/conflict status.
- `codex-dev model-policy [--mode auto|manual] [--model <id>] [--lock-model|--no-lock-model] [--reasoning-effort low|medium|high|xhigh] [--lock-effort|--no-lock-effort]` — Persist global default Builder `model_policy` in `~/.codex-dev/config.json` (applies to newly created tasks only; never alters running tasks).

## Task Lifecycle

- `codex-dev init --name <title> --repo <path> [--description <text>] [--complexity low|medium|high] [--model-mode auto|manual] [--model <id>] [--lock-model] [--reasoning-effort low|medium|high|xhigh] [--lock-effort] [--max-verify-repairs 4] [--max-review-repairs 3] [--max-replan-rounds 2] [--verify-cmd <cmd>] [--verify-env KEY=VAL] [--prepare-cmd <cmd>]`
- `codex-dev plan [--task-id <id>] (--plan-file <path|-> | --plan-text <md>) [--verify-cmd <cmd>] [--verify-env KEY=VAL] [--prepare-cmd <cmd>] [--target-file <path>] [--allow-replan]` — Lock versioned `PLAN.v<N>.md` and `contract.v<N>.json` (also updating canonical `PLAN.md` / `contract.json`).
- `codex-dev prepare [--task-id <id>] [--prepare-cmd <cmd>] [--timeout <sec>]` — Run pre-Builder host environment & dependency preparation (commits initial `post_prepare` checkpoint when baseline artifacts change; unblocks `dependency_prepare_failure` / `environment_failure` without consuming repair/replan quotas).
- `codex-dev execute [--task-id <id>] [--model <id>] [--reasoning-effort low|medium|high|xhigh] [--timeout <sec>] [--idle-timeout <sec>] [--escalate]` — Route execution across the 5 modes (`build`, `verify_repair`, `review_repair`, `replan`, `retry`) inside the immutable `workspace-write` sandbox with per-task `CODEX_HOME`, explicit `SESSION_ID` resume where applicable, and automatic checkpoints after each completed Build unit and on stage completion.
- `codex-dev verify [--task-id <id>] [--verify-cmd <cmd>] [--verify-env KEY=VAL] [--prepare-cmd <cmd>] [--skip-prepare] [--timeout <sec>] [--from-failed] [--full]` — Run post-Builder dependency tidy and authoritative host-level verification (uses deterministic change-scope incremental fast-fail + automatic final full gate on intermediate repairs when `PLAN.md` declares check scopes/dependencies; `--full` forces single-pass full verification); updates checkpoint verification status in `checkpoints.json`.
- `codex-dev run-round [--task-id <id>] [--model <id>] [--reasoning-effort low|medium|high|xhigh] [--codex-timeout <sec>] [--codex-idle-timeout <sec>] [--verify-cmd <cmd>] [--verify-env KEY=VAL] [--prepare-cmd <cmd>] [--skip-prepare] [--verify-timeout <sec>] [--full-verify]` — Run full deterministic Pre-Prepare -> Execute -> Checkpoint -> Post-Tidy -> Verify cycle.
- `codex-dev review [--task-id <id>] --verdict <approve|request_changes|block> --summary <text> [--issue <item>]... [--ack-warning <note>]... [--evidence <path_or_note>]... [--feedback <text>]` — Approve immediately finalizes a clean committed worktree (`COMPLETED`, no manual delivery gate); `request_changes` schedules a fresh-session slim-context Review Repair.

## Checkpoints, Rollback & Replan

- `codex-dev checkpoints [--task-id <id>]` — Inspect `checkpoints.json` ledger, current HEAD, clean status, and versioned PLAN history.
- `codex-dev rollback [--task-id <id>] --to <cp-XXX|sha|base> [--reason <text>]` — Deterministically roll back the isolated worktree (`git reset --hard` + `git clean -fd`, preserving gitignored dependency caches) and mark invalidated checkpoints.
- `codex-dev replan [--task-id <id>] --decision <accept|reject> [--reason <text>] [--plan-file <path|->] [--rollback-to <cp-XXX|sha|base>] [--fresh-session]` — Record Planner's verdict on a Builder `plan_challenge`.

## Inspection & Control

- `codex-dev status [--task-id <id>] [--events-limit 50]` — Full read-only snapshot (state, quotas, active session, checkpoints, plan versions, verification, reviews, plan challenge, environment/preflight reports).
- `codex-dev list [--limit 20]` — List recent tasks across all repositories.
- `codex-dev diff [--task-id <id>] [--summary-only] [--from-ref <cp-XXX|sha|base>]` — Inspect cumulative worktree diff or delta relative to a checkpoint.
- `codex-dev cancel [--task-id <id>] [--reason <text>]` — Safely terminate active Builder process and mark task `BLOCKED` (`cancelled`).
- `codex-dev recover [--task-id <id>]` — Recover a task interrupted by unexpected process termination.
- `codex-dev deliver [--task-id <id>]` — Read-only completion and isolated branch summary (manual delivery confirmation gate has been removed).
