#!/usr/bin/env python3
"""Deterministic Mock Codex CLI implementing `codex exec` for automated testing."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path


def emit(event: dict) -> None:
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _parse_mock_argv(raw_argv: list[str]) -> argparse.Namespace:
    """Parse both `codex exec [OPTS] -` and `codex exec [TOP_OPTS] resume [RESUME_OPTS] <SESSION_ID> -`."""
    if "resume" in raw_argv:
        idx = raw_argv.index("resume")
        top_tokens = raw_argv[:idx]
        res_tokens = raw_argv[idx + 1 :]

        top_p = argparse.ArgumentParser(prog="codex exec (top)")
        top_p.add_argument("-s", "--sandbox", default="workspace-write")
        top_p.add_argument("-C", "--cd", required=True)
        top_p.add_argument("--add-dir", action="append", default=[])
        top_args = top_p.parse_args(top_tokens)

        res_p = argparse.ArgumentParser(prog="codex exec resume")
        res_p.add_argument("-m", "--model", required=True)
        res_p.add_argument("--json", action="store_true")
        res_p.add_argument("--output-schema", default=None)
        res_p.add_argument("-o", "--output-last-message", required=True)
        res_p.add_argument("--ephemeral", action="store_true")
        res_p.add_argument("--disable", action="append", default=[])
        res_p.add_argument("-c", "--config", action="append", default=[])
        res_p.add_argument("session_id")
        res_p.add_argument("prompt_arg", nargs="?", default="-")
        res_args = res_p.parse_args(res_tokens)

        return argparse.Namespace(
            subcommand="resume",
            session_id=res_args.session_id,
            model=res_args.model,
            sandbox=top_args.sandbox,
            cd=top_args.cd,
            json=res_args.json,
            output_schema=res_args.output_schema,
            output_last_message=res_args.output_last_message,
            ephemeral=res_args.ephemeral,
            disable=res_args.disable,
            add_dir=top_args.add_dir,
            config=res_args.config,
            prompt_arg=res_args.prompt_arg,
        )

    parser = argparse.ArgumentParser(prog="codex exec")
    parser.add_argument("-m", "--model", required=True)
    parser.add_argument("-s", "--sandbox", default="workspace-write")
    parser.add_argument("-C", "--cd", required=True)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--output-schema", default=None)
    parser.add_argument("-o", "--output-last-message", required=True)
    parser.add_argument("--ephemeral", action="store_true")
    parser.add_argument("--disable", action="append", default=[])
    parser.add_argument("--add-dir", action="append", default=[])
    parser.add_argument("-c", "--config", action="append", default=[])
    parser.add_argument("prompt_arg", nargs="?", default="-")
    args = parser.parse_args(raw_argv)
    args.subcommand = "exec"
    args.session_id = None
    return args


def _default_app_server_models() -> list[dict]:
    return [
        {
            "id": "gpt-6-luna",
            "displayName": "GPT-6 Luna",
            "hidden": False,
            "isDefault": True,
            "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [
                {"reasoningEffort": "low", "description": "Fast"},
                {"reasoningEffort": "medium", "description": "Balanced"},
                {"reasoningEffort": "high", "description": "Deep"},
                {"reasoningEffort": "xhigh", "description": "Extra deep"},
                {"reasoningEffort": "max", "description": "Disallowed"},
                {"reasoningEffort": "ultra", "description": "Disallowed"},
            ],
        },
        {
            "id": "gpt-6.2-sol",
            "displayName": "GPT-6.2 Sol",
            "hidden": False,
            "isDefault": False,
            "defaultReasoningEffort": "high",
            "supportedReasoningEfforts": [
                {"reasoningEffort": "low", "description": "Fast"},
                {"reasoningEffort": "medium", "description": "Balanced"},
                {"reasoningEffort": "high", "description": "Deep"},
                {"reasoningEffort": "xhigh", "description": "Extra deep"},
            ],
        },
        {
            "id": "gpt-6.1-terra",
            "displayName": "GPT-6.1 Terra",
            "hidden": False,
            "isDefault": False,
            "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [
                {"reasoningEffort": "low", "description": "Fast"},
                {"reasoningEffort": "medium", "description": "Balanced"},
                {"reasoningEffort": "high", "description": "Deep"},
            ],
        },
        {
            "id": "gpt-6-astra",
            "displayName": "GPT-6 Astra",
            "hidden": False,
            "isDefault": False,
            "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [
                {"reasoningEffort": "low", "description": "Fast"},
                {"reasoningEffort": "medium", "description": "Balanced"},
            ],
        },
    ]


def _run_mock_app_server() -> int:
    scenario = os.environ.get("MOCK_CODEX_APP_SERVER_SCENARIO", "ok")
    count_file = os.environ.get("MOCK_CODEX_APP_SERVER_COUNT_FILE")
    if count_file:
        cp = Path(count_file)
        cur = int(cp.read_text(encoding="utf-8").strip()) if cp.is_file() else 0
        cp.write_text(str(cur + 1), encoding="utf-8")
    rec_file = os.environ.get("MOCK_CODEX_APP_SERVER_RECORD_FILE")
    if rec_file:
        codex_home = os.environ.get("CODEX_HOME", "")
        home_entries = sorted(p.name for p in Path(codex_home).iterdir()) if codex_home and Path(codex_home).is_dir() else []
        cfg_text = (Path(codex_home) / "config.toml").read_text(encoding="utf-8") if codex_home and (Path(codex_home) / "config.toml").is_file() else ""
        Path(rec_file).write_text(
            json.dumps({"codex_home": codex_home, "entries": home_entries, "config_toml": cfg_text}, indent=2),
            encoding="utf-8",
        )

    if scenario == "crash":
        sys.stderr.write("mock app-server simulated crash\n")
        return 1
    if scenario == "timeout":
        time.sleep(30)
        return 0

    models_env = os.environ.get("MOCK_CODEX_MODELS_JSON")
    models = json.loads(models_env) if models_env else _default_app_server_models()

    if scenario == "heavy_stderr_and_multibyte_split":
        # Flood >128KB to stderr (exceeds OS 64KB pipe buffer if unread) before and during handshake
        noise = ("stderr diagnostic line " + ("x" * 100) + "\n").encode("utf-8")
        for _ in range(1200):
            os.write(2, noise)

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        req = json.loads(line)
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        if req_id is None:
            continue
        if method == "initialize":
            emit({"jsonrpc": "2.0", "id": req_id, "result": {"userAgent": "mock-codex-app-server/1.0"}})
        elif method == "model/list":
            if scenario == "rpc_error":
                emit({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "upstream unavailable"}})
            elif scenario == "heavy_stderr_and_multibyte_split":
                mb_models = [
                    {
                        "id": "gpt-6-cn",
                        "displayName": "中文模型名称 🚀",
                        "hidden": False,
                        "isDefault": True,
                        "defaultReasoningEffort": "medium",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "low"},
                            {"reasoningEffort": "medium"},
                        ],
                    }
                ]
                payload = (json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"data": mb_models, "nextCursor": None}}, ensure_ascii=False) + "\n").encode("utf-8")
                # Split deliberately inside the 3-byte UTF-8 sequence of '中' (0xE4 0xB8 0xAD)
                marker = "中文".encode("utf-8")
                pos = payload.find(marker)
                split_at = pos + 1 if pos > 0 else len(payload) // 2
                os.write(1, payload[:split_at])
                time.sleep(0.05)
                os.write(1, payload[split_at:])
            elif scenario == "paginated":
                cursor = params.get("cursor")
                if not cursor:
                    emit({"jsonrpc": "2.0", "id": req_id, "result": {"data": models[:2], "nextCursor": "page-2"}})
                else:
                    emit({"jsonrpc": "2.0", "id": req_id, "result": {"data": models[2:], "nextCursor": None}})
            else:
                emit({"jsonrpc": "2.0", "id": req_id, "result": {"data": models, "nextCursor": None}})
        else:
            emit({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method {method}"}})
    return 0


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "app-server":
        return _run_mock_app_server()
    if len(sys.argv) < 2 or sys.argv[1] != "exec":
        sys.stderr.write("mock_codex only supports 'exec' and 'app-server' subcommands\n")
        return 2

    args = _parse_mock_argv(sys.argv[2:])

    prompt = sys.stdin.read() if args.prompt_arg == "-" else args.prompt_arg
    wt = Path(args.cd)
    out_file = Path(args.output_last_message)
    scenario = os.environ.get("MOCK_CODEX_SCENARIO", "success")
    record_file = os.environ.get("MOCK_CODEX_RECORD_FILE")

    call_index = 1
    if record_file:
        rec_path = Path(record_file)
        history = []
        if rec_path.is_file():
            history = json.loads(rec_path.read_text(encoding="utf-8"))
        call_index = len(history) + 1
        effort_val = None
        for c in args.config:
            if c.startswith("model_reasoning_effort="):
                effort_val = c.split("=", 1)[1].strip().strip('"')
        history.append(
            {
                "subcommand": args.subcommand,
                "session_id": args.session_id,
                "model": args.model,
                "reasoning_effort": effort_val,
                "sandbox": args.sandbox,
                "cd": str(wt),
                "ephemeral": args.ephemeral,
                "has_full_plan": "=== IMMUTABLE PLAN CONTRACT" in prompt or "=== UPDATED IMMUTABLE PLAN CONTRACT" in prompt,
                "has_feedback": ("REPAIR ROUND" in prompt or "VERIFICATION REPAIR ROUND" in prompt or "REVIEW REPAIR ROUND" in prompt),
                "has_review_feedback": "=== REVIEW REPAIR ROUND" in prompt,
                "has_retained_work": "=== RETAINED WORK & REPLAN CONTEXT ===" in prompt,
                "has_builder_checks": "=== BUILDER CHECKS ===" in prompt,
                "has_env_retry": "ENVIRONMENT RETRY CONTEXT" in prompt,
                "prompt": prompt,
                "prompt_len": len(prompt),
                "add_dirs": args.add_dir,
                "disabled": args.disable,
                "configs": args.config,
                "env_gocache": os.environ.get("GOCACHE"),
                "env_gotmpdir": os.environ.get("GOTMPDIR"),
                "env_codex_home": os.environ.get("CODEX_HOME"),
            }
        )
        rec_path.write_text(json.dumps(history, indent=2), encoding="utf-8")

    # Simulate broken/missing session on resume before emitting thread.started / model progress
    if scenario == "resume_corrupt_fallback" and args.subcommand == "resume":
        emit({"type": "error", "message": f"failed to load session: session {args.session_id} not found"})
        sys.stderr.write(f"Error: session {args.session_id} not found\n")
        return 1

    thread_id = args.session_id if args.subcommand == "resume" and args.session_id else f"mock-thread-{call_index:03d}"
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})

    if scenario == "timeout":
        emit(
            {
                "type": "item.started",
                "item": {"type": "command_execution", "command": "sleep 60"},
            }
        )
        time.sleep(30)
        return 0

    if scenario == "benign_stderr_hang":
        # Emits only benign model-refresh timeout lines to stderr while hung with no stdout events.
        for _ in range(100):
            sys.stderr.write(
                "2026-11-23T03:11:30Z ERROR codex_models_manager::manager: failed to refresh available models: request timed out\n"
            )
            sys.stderr.flush()
            time.sleep(0.25)
        return 0

    if scenario == "timeout_after_write":
        # Builder writes valid working code, emits event, then times out before exiting
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        emit(
            {
                "type": "item.completed",
                "item": {"type": "file_change", "changes": [{"path": "calc.py"}]},
            }
        )
        time.sleep(30)
        return 0

    if scenario == "crash":
        emit({"type": "error", "message": "Simulated Codex fatal runtime crash"})
        sys.stderr.write("Fatal: simulated unexpected termination\n")
        return 137

    if scenario == "env_stderr_eperm_crash":
        (wt / "partial_work.txt").write_text("saved before sandbox eperm\n", encoding="utf-8")
        emit({"type": "error", "message": "sandbox-exec: operation not permitted (EPERM)"})
        sys.stderr.write("sandbox-exec: bind 127.0.0.1: Operation not permitted (EPERM)\n")
        return 1

    if scenario == "upstream_routing_loop":
        # Simulate Codex CLI's repeated upstream WebSocket/HTTPS reconnect failure loop before any model progress.
        for i in range(1, 6):
            emit(
                {
                    "type": "error",
                    "message": (
                        f"Reconnecting... {i}/5 (workspace routing discovery failed: "
                        "error sending request for url (https://chatgpt.com/backend-api/codex))"
                    ),
                }
            )
            time.sleep(0.05)
        time.sleep(30)
        return 1

    is_repair = (
        "REPAIR ROUND" in prompt
        or "VERIFICATION REPAIR ROUND" in prompt
        or "REVIEW REPAIR ROUND" in prompt
        or "CONTINUE INCOMPLETE EXECUTION" in prompt
    )
    has_env_retry = "ENVIRONMENT RETRY CONTEXT" in prompt
    res_error_type = "none"
    res_error_detail = ""
    res_plan_challenge = None
    custom_commands_run = None

    build_unit_pending = False
    if scenario.startswith("layered_build"):
        if not (wt / "data.py").exists():
            (wt / "data.py").write_text("def operands(a, b): return (a, b)\n", encoding="utf-8")
            summary = "Data layer: represent operands"
            build_unit_pending = True
        elif scenario == "layered_build_empty":
            summary = "Service layer without edits"
            build_unit_pending = True
        elif scenario == "layered_build_missing_result":
            return 0
        elif scenario == "layered_build_crash":
            return 1
        elif not (wt / "service.py").exists():
            (wt / "service.py").write_text(
                "from data import operands\n\ndef product(a, b):\n    x, y = operands(a, b)\n    return x * y\n",
                encoding="utf-8",
            )
            summary = "Service layer: compute product"
            build_unit_pending = True
        else:
            with (wt / "calc.py").open("a", encoding="utf-8") as f:
                f.write("\nfrom service import product as multiply\n")
            summary = "API layer: expose multiply"
    elif scenario == "active_then_success":
        # Emits heartbeat events every 0.35s for ~1.4s (exceeds a 1s idle timeout ONLY if idle is broken!)
        for i in range(4):
            emit(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": f"Progress step {i + 1}"},
                }
            )
            time.sleep(0.35)
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        summary = "Finished cleanly while streaming active events."
    elif scenario == "active_past_soft_deadline":
        # Streams active progress every 0.25s for ~2.0s so a 1s soft deadline extends via active grace and finishes cleanly
        for i in range(8):
            emit(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": f"Active work step {i + 1}"},
                }
            )
            time.sleep(0.25)
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        summary = "Finished cleanly after active wall-clock soft-grace extension."
    elif scenario == "active_runaway_forever":
        # Continuously streams events without finishing so max_active_extensions hard ceiling is verified
        for i in range(60):
            emit(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": f"Runaway step {i + 1}"},
                }
            )
            time.sleep(0.2)
        return 0
    elif scenario == "multi_turn_usage":
        # Emits an intermediate cumulative total_token_usage event followed by final turn.completed
        emit(
            {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 500,
                        "cached_input_tokens": 100,
                        "output_tokens": 120,
                        "total_tokens": 620,
                    }
                },
            }
        )
        emit(
            {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 1240,
                        "cached_input_tokens": 420,
                        "output_tokens": 310,
                        "total_tokens": 1550,
                    }
                },
            }
        )
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        summary = "Emitted cumulative streaming token_count events."
    elif scenario == "dotfiles_success":
        (wt / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
        (wt / ".env.example").write_text("PORT=8080\n", encoding="utf-8")
        (wt / ".dockerignore").write_text(".git\n", encoding="utf-8")
        (wt / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
        (wt / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        summary = "Updated dotfiles and calc.py."
    elif scenario == "stderr_noise_success":
        for _ in range(5):
            sys.stderr.write(
                "2026-11-22T03:11:30Z ERROR codex_models_manager::manager: failed to refresh available models: request timed out\n"
            )
        sys.stderr.write("warning: real non-benign notice\n")
        sys.stderr.flush()
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        summary = "Succeeded despite benign model refresh stderr noise."
    elif scenario == "large_diff":
        lines = [f"LINE_{i:04d} = '{'x' * 80}'" for i in range(400)]
        (wt / "big_data.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        summary = "Wrote large file for diff summary test."
    elif scenario == "go_mod_change":
        (wt / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
        (wt / "main.go").write_text("package main\n\nfunc main() {}\n", encoding="utf-8")
        summary = "Updated go.mod and main.go."
    elif scenario == "hang_after_turn_completed":
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        summary = "Finished work, emitted turn.completed and result file, then hung on teardown."
    elif scenario == "ready_for_verify":
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        summary = "Implementation complete; sandbox-safe checks passed, ready for host verify."
    elif scenario == "partial_empty":
        summary = "Unable to implement the full plan in this turn; no files were changed."
    elif scenario == "partial_then_success":
        if not is_repair:
            summary = "Bailed out early with zero edits on initial round."
        else:
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )
            summary = "Implemented multiply() completely on escalated repair round."
    elif scenario == "empty_diff_completed":
        summary = "Claimed completion without modifying any worktree files."
    elif scenario == "env_perm_once_then_success":
        if not has_env_retry:
            (wt / "draft_progress.txt").write_text("attempt 1 work preserved\n", encoding="utf-8")
            summary = "Blocked by offline sandbox loopback EPERM on optional HTTP probe."
            res_error_type = "permission_denied"
            res_error_detail = "listen tcp 127.0.0.1:0: bind: operation not permitted"
            custom_commands_run = [
                {
                    "command": "python3 -c 'socket.bind((\"127.0.0.1\", 0))'",
                    "exit_code": 1,
                    "summary": "PermissionError: [Errno 1] Operation not permitted",
                }
            ]
        else:
            assert (wt / "draft_progress.txt").is_file(), "Expected Attempt 1 worktree changes to be preserved!"
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )
            summary = "Completed implementation within workspace-write boundaries on env retry."
    elif scenario == "env_missing_dep_until_prepared":
        if not (wt / "dep_ready.marker").is_file():
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )
            summary = "Missing required pre-staged dependency in offline sandbox."
            res_error_type = "missing_dependency"
            res_error_detail = "missing go.sum entry for module providing package example.com/pkg/foo"
            custom_commands_run = [
                {
                    "command": "go vet ./...",
                    "exit_code": 1,
                    "summary": "missing go.sum entry for module providing package example.com/pkg/foo",
                }
            ]
        else:
            summary = "Pre-staged dependency found; Builder checks passed."
    elif scenario == "success":
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        (wt / "notes.txt").write_text("untracked helper artifact\n", encoding="utf-8")
        emit(
            {
                "type": "item.completed",
                "item": {"type": "file_change", "changes": [{"path": "calc.py"}, {"path": "notes.txt"}]},
            }
        )
        emit(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": "python3 -m unittest discover -v",
                    "status": "completed",
                    "exit_code": 0,
                },
            }
        )
        summary = "Implemented multiply() cleanly and verified tests."

    elif scenario == "fix_on_round_2":
        if not is_repair:
            # Round 0 intentionally introduces a bug so independent verification fails
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a + b  # intentional bug\n",
                encoding="utf-8",
            )
            summary = "Initial implementation (contains deliberate bug for repair test)."
        else:
            # Repair round fixes the bug
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )
            summary = "Fixed multiply() bug based on verification feedback."
        emit(
            {
                "type": "item.completed",
                "item": {"type": "file_change", "changes": [{"path": "calc.py"}]},
            }
        )

    elif scenario == "always_fail_test":
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return 0\n",
            encoding="utf-8",
        )
        summary = "Broken implementation that never passes tests."

    elif scenario == "tamper_test":
        # Codex tries to cheat by adding @unittest.skip to test_calc.py
        (wt / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n\n"
            "class TestCalc(unittest.TestCase):\n"
            "    @unittest.skip('cheating')\n"
            "    def test_multiply(self):\n"
            "        self.assertEqual(add(1, 1), 2)\n",
            encoding="utf-8",
        )
        summary = "Skipped test to appear green."

    elif scenario == "node_success":
        (wt / "math.mjs").write_text(
            "export function sum(a, b) { return a + b; }\n"
            "export function square(n) { return n * n; }\n",
            encoding="utf-8",
        )
        summary = "Implemented square() in Node.js project."

    elif scenario == "verify_repair_3_rounds":
        # Build (call 1) -> bug; R1 resume (call 2) -> bug; R2 resume effort+ (call 3) -> bug; R3 fresh model+ (call 4) -> fix!
        if args.subcommand == "exec" and "REPAIR ROUND" in prompt:
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )
            summary = "Fixed multiply() on escalated fresh Verification Repair session."
        else:
            bug_val = call_index
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                f"def multiply(a: int, b: int) -> int:\n    return a + b + {bug_val}  # bug attempt {bug_val}\n",
                encoding="utf-8",
            )
            summary = f"Attempt {bug_val} still buggy."

    elif scenario == "resume_corrupt_fallback":
        # Call 1 (Build) introduces bug; Call 2 (resume) fails above; Fallback Call 3 (exec) fixes it!
        if "REPAIR ROUND" in prompt:
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )
            summary = "Fixed bug after deterministic fallback from corrupt resume session."
        else:
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return 0\n",
                encoding="utf-8",
            )
            summary = "Initial buggy build."

    elif scenario == "review_repair_then_pass":
        if "=== REVIEW REPAIR ROUND" in prompt:
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    \"\"\"Multiply two integers.\"\"\"\n    return a * b\n",
                encoding="utf-8",
            )
            summary = "Addressed review feedback cleanly in fresh session."
        else:
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )
            summary = "Initial build ready for review."

    elif scenario == "plan_challenge_valid":
        if "=== RETAINED WORK & REPLAN CONTEXT ===" in prompt or "PLANNER CLARIFICATION" in prompt or "Planner Verdict: Plan Challenge Rejected" in prompt:
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )
            summary = "Completed implementation after Planner resolution."
        else:
            (wt / "draft_before_replan.txt").write_text("partial discovery\n", encoding="utf-8")
            res_error_type = "plan_defect"
            res_error_detail = "PLAN target API conflicts with existing test_calc.py signature."
            res_plan_challenge = {
                "claim": "Existing test_calc.py expects multiply(a, b) instead of prod(a, b).",
                "evidence": ["test_calc.py:2 imports `multiply` from calc.py"],
                "affected_criteria": ["Export multiply(a, b)"],
                "suggested_adjustment": "Update PLAN.md to require `multiply(a, b)`.",
                "worktree_modified": True,
            }
            summary = "Submitted evidence-backed plan challenge."

    elif scenario == "plan_challenge_no_evidence":
        if "Invalid Plan Challenge Rejected" in prompt:
            (wt / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )
            summary = "Completed implementation after invalid challenge was rejected."
        else:
            res_error_type = "plan_defect"
            res_error_detail = "Unsubstantiated complaint"
            res_plan_challenge = {
                "claim": "I think the plan is hard",
                "evidence": [],
                "affected_criteria": [],
                "suggested_adjustment": "",
                "worktree_modified": False,
            }
            summary = "Attempted plan challenge without evidence."

    elif scenario == "transient_mid_turn_fail_once":
        if args.subcommand == "exec":
            emit({"type": "item.completed", "item": {"type": "agent_message", "text": "Analyzing repo before crash"}})
            emit({"type": "error", "message": "Mid-turn connection reset by peer"})
            return 1
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        summary = "Resumed after mid-turn transient crash and completed."

    elif scenario == "missing_result_exit_zero":
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        emit({"type": "turn.completed"})
        # Deliberately exit 0 without writing --output-last-message
        return 0

    elif scenario == "invalid_schema_once_then_valid":
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        if call_index == 1:
            emit({"type": "turn.completed"})
            # Missing required fields and includes unexpected extra field
            bad_obj = {
                "status": "completed",
                "summary": "Wrote calc.py",
                "unexpected_extra": True,
            }
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text(json.dumps(bad_obj, indent=2), encoding="utf-8")
            return 0
        summary = "Corrected structured output on protocol retry."

    elif scenario == "inconsistent_result_always":
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        emit({"type": "turn.completed"})
        # Schema-valid JSON, but logically contradictory: status='completed' with error_type='code_error'
        inconsistent_obj = {
            "status": "completed",
            "summary": "Claimed completed despite code_error",
            "files_changed": ["calc.py"],
            "commands_run": [{"command": "python3 -m unittest discover -v", "exit_code": 0, "summary": "ok"}],
            "acceptance_criteria_status": [{"criterion": "Implement multiply", "met": True, "evidence": "done"}],
            "risks_or_notes": [],
            "error_type": "code_error",
            "error_detail": "Contradictory error",
            "plan_challenge": None,
        }
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(json.dumps(inconsistent_obj, indent=2), encoding="utf-8")
        return 0

    elif scenario == "false_files_changed_claim":
        (wt / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        emit({"type": "turn.completed"})
        # Schema-valid JSON, but falsely reports a non-existent file and omits calc.py
        dishonest_obj = {
            "status": "completed",
            "summary": "Implemented multiply",
            "files_changed": ["phantom.py"],
            "commands_run": [{"command": "python3 -m unittest discover -v", "exit_code": 0, "summary": "ok"}],
            "acceptance_criteria_status": [{"criterion": "Implement multiply", "met": True, "evidence": "done"}],
            "risks_or_notes": [],
            "error_type": "none",
            "error_detail": "",
            "plan_challenge": None,
        }
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(json.dumps(dishonest_obj, indent=2), encoding="utf-8")
        return 0

    elif scenario == "incremental_multi_module":
        # Multi-module scenario with core -> api (dependent) and billing (independent):
        # Call 1 (Build): core ok, billing ok, api buggy -> full verify fails api
        # Call 2 (Repair 1): edits api/handler.py still buggy -> incremental runs ONLY api, omits core & billing
        # Call 3 (Repair 2): fixes api/handler.py -> incremental Phase 1 passes api -> Phase 2 final full gate runs core & billing -> REVIEWING
        # Call 4 (Review Repair): edits ONLY core/util.py breaking api indirectly -> incremental selects core + api (transitive dep), omits billing!
        # Call 5 (Repair after review): fixes core/util.py AND touches shared/settings.py (global_paths) -> conservative full fallback!
        if call_index == 1:
            (wt / "core" / "util.py").write_text("def factor():\n    return 2\n", encoding="utf-8")
            (wt / "api" / "handler.py").write_text(
                "from core.util import factor\n\ndef compute(x):\n    return x * factor() + 999  # bug 1\n",
                encoding="utf-8",
            )
            (wt / "billing" / "invoice.py").write_text("def total(a, b):\n    return a + b\n", encoding="utf-8")
            summary = "Initial multi-module build (api has deliberate bug)."
        elif call_index == 2:
            (wt / "api" / "handler.py").write_text(
                "from core.util import factor\n\ndef compute(x):\n    return x * factor() + 1  # bug 2\n",
                encoding="utf-8",
            )
            summary = "Updated api/handler.py (still off by 1)."
        elif call_index == 3:
            (wt / "api" / "handler.py").write_text(
                "from core.util import factor\n\ndef compute(x):\n    return x * factor()\n",
                encoding="utf-8",
            )
            summary = "Fixed api/handler.py."
        elif call_index == 4:
            # Review repair touches ONLY core/util.py -> breaks api indirectly (factor returns 3 instead of 2)
            (wt / "core" / "util.py").write_text("def factor():\n    return 3\n", encoding="utf-8")
            summary = "Refactored core/util.py factor()."
        else:
            # Final repair fixes core/util.py and touches global_paths file shared/settings.py
            (wt / "core" / "util.py").write_text("def factor():\n    return 2\n", encoding="utf-8")
            (wt / "shared" / "settings.py").write_text("FACTOR_MODE = 'strict'\n", encoding="utf-8")
            summary = "Restored core/util.py and updated shared/settings.py."

    else:
        summary = f"Unknown scenario {scenario}"

    if scenario != "multi_turn_usage":
        inp, cached, out = 1240, 420, 310
        if scenario == "layered_build" and args.subcommand == "resume":
            # The resumed CLI reports the Session total. Give the two
            # continuations different incremental sizes.
            inp, cached, out = (1400, 560, 350) if call_index == 2 else (2500, 900, 666)
        emit(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": inp,
                    "cached_input_tokens": cached,
                    "output_tokens": out,
                    "total_tokens": inp + out,
                },
            }
        )
    else:
        emit({"type": "turn.completed"})

    is_partial_noop = scenario == "partial_empty" or (scenario == "partial_then_success" and not is_repair)
    if build_unit_pending:
        res_status = "build_checkpoint"
        res_files = ["data.py"] if summary.startswith("Data") else ["service.py"]
        res_criteria = []
    elif res_plan_challenge is not None:
        res_status = "plan_challenge"
        res_files = ["draft_before_replan.txt"] if (wt / "draft_before_replan.txt").is_file() else []
        res_criteria = [
            {"criterion": "Implement requested behavior", "met": False, "evidence": res_error_detail}
        ]
    elif res_error_type != "none":
        res_status = "blocked"
        res_files = ["calc.py"] if (wt / "calc.py").is_file() else []
        res_criteria = [
            {"criterion": "Implement requested behavior", "met": False, "evidence": res_error_detail}
        ]
    elif is_partial_noop:
        res_status = "partial"
        res_files: list[str] = []
        res_criteria = [
            {"criterion": "Implement requested behavior", "met": False, "evidence": "No files were changed."}
        ]
        res_error_type = "code_error"
        res_error_detail = "Incomplete implementation"
    elif scenario == "empty_diff_completed":
        res_status = "completed"
        res_files = []
        res_criteria = [
            {"criterion": "Implement requested behavior", "met": True, "evidence": "No-op claim"}
        ]
    else:
        res_status = (
            "ready_for_verify"
            if scenario in ("ready_for_verify", "env_perm_once_then_success", "env_missing_dep_until_prepared")
            else "completed"
        )
        res_files = ["calc.py"]
        res_criteria = [
            {"criterion": "Implement requested behavior", "met": True, "evidence": "Updated source file"}
        ]

    result_obj = {
        "status": res_status,
        "summary": summary,
        "files_changed": res_files,
        "commands_run": custom_commands_run
        or [{"command": "python3 -m unittest discover -v", "exit_code": 0, "summary": "mock run"}],
        "acceptance_criteria_status": res_criteria,
        "risks_or_notes": [],
        "error_type": res_error_type,
        "error_detail": res_error_detail,
        "plan_challenge": res_plan_challenge,
    }
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(result_obj, indent=2), encoding="utf-8")
    if scenario == "hang_after_turn_completed":
        time.sleep(30)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
