"""Comprehensive Mock Codex test suite for Codex Dev orchestrator."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "src"))

from codex_dev.codex_runner import build_codex_prompt
from codex_dev.config import DEFAULT_CONFIG, load_config, resolve_codex_timeouts
from codex_dev.contract import normalize_target_path, parse_plan_markdown
from codex_dev.models import InvalidModelError
from codex_dev.orchestrator import Orchestrator
from codex_dev.verifier import detect_prepare_commands, detect_skipped_tests
from codex_dev.state import (
    STATE_BLOCKED,
    STATE_COMPLETED,
    STATE_EXECUTING,
    STATE_FAILED,
    STATE_PLANNED,
    STATE_REVIEWING,
    STATE_REVISING,
    STATE_VERIFYING,
    StateTransitionError,
    TaskLockError,
    atomic_write_json,
)

MOCK_CODEX_CMD = f"{sys.executable} {ROOT_DIR / 'tests' / 'mock_codex.py'}"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _create_python_repo(base_dir: Path) -> Path:
    repo = base_dir / "sample_py_repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "import unittest\n"
        "from calc import add, multiply\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n"
        "    def test_multiply(self):\n"
        "        self.assertEqual(multiply(3, 4), 12)\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _create_node_repo(base_dir: Path) -> Path:
    repo = base_dir / "sample_node_repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "package.json").write_text(
        json.dumps(
            {
                "name": "sample-node",
                "version": "1.0.0",
                "type": "module",
                "scripts": {"test": "node test.mjs"},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (repo / "math.mjs").write_text("export function sum(a, b) { return a + b; }\n", encoding="utf-8")
    (repo / "test.mjs").write_text(
        "import assert from 'node:assert/strict';\n"
        "import { sum, square } from './math.mjs';\n"
        "assert.equal(sum(2, 3), 5);\n"
        "assert.equal(square(5), 25);\n"
        "console.log('node tests ok');\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial node commit")
    return repo


PLAN_PY = """# Plan: Add multiply()

## Goal
Add `multiply(a, b)` to `calc.py`.

## Target Files
- `calc.py`

## Acceptance Criteria
- `multiply(3, 4)` returns `12`
- Existing `add()` remains intact

## Verification Commands
- `python3 -m unittest discover -v`
"""


class TestCodexDevOrchestrator(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="codex_dev_test_")
        self.tmp_path = Path(self._tmp.name)
        self.home_dir = self.tmp_path / "codex_dev_home"
        self.home_dir.mkdir(parents=True)
        # Seed isolated global config with verified mock models and mock codex binary
        cfg = {
            "version": 1,
            "codex_binary": MOCK_CODEX_CMD,
            "sandbox_mode": "workspace-write",
            "max_repair_rounds": 3,
            "codex_timeout_sec": 30,
            "verify_timeout_sec": 30,
            "builder": {
                "preflight_connectivity": False,
            },
            "model_policy": {
                "mode": "auto",
                "locked": False,
                "allow_escalation": True,
                "default_model": "gpt-6-luna",
                "authorized_models": ["gpt-6-luna", "gpt-6.2-sol", "gpt-6.1-terra"],
                "complexity_routing": {
                    "low": "gpt-6-luna",
                    "medium": "gpt-6-luna",
                    "high": "gpt-6.2-sol",
                },
                "escalation_order": ["gpt-6-luna", "gpt-6.2-sol"],
                "reasoning_effort": "low",
            },
            "reviewer": {
                "mode": "inherit_session",
                "routing_supported": False,
                "model": None,
            },
        }
        atomic_write_json(self.home_dir / "config.json", cfg)
        self.orch = Orchestrator(home_dir=self.home_dir)
        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        os.environ.pop("MOCK_CODEX_RECORD_FILE", None)

    def tearDown(self) -> None:
        os.environ.pop("MOCK_CODEX_SCENARIO", None)
        os.environ.pop("MOCK_CODEX_RECORD_FILE", None)
        os.environ.pop("MOCK_CODEX_APP_SERVER_SCENARIO", None)
        os.environ.pop("MOCK_CODEX_APP_SERVER_RECORD_FILE", None)
        os.environ.pop("MOCK_CODEX_APP_SERVER_COUNT_FILE", None)
        os.environ.pop("MOCK_CODEX_MODELS_JSON", None)
        self._tmp.cleanup()

    def test_01_normal_execution_persistence_worktree_and_deliver(self) -> None:
        repo = _create_python_repo(self.tmp_path)
        # Add uncommitted dirty change in main repo to verify isolation!
        (repo / "dirty_user_file.txt").write_text("user uncommitted work\n", encoding="utf-8")
        (repo / "calc.py").write_text("# user local dirty edit\ndef add(a, b): return a + b\n", encoding="utf-8")

        init_res = self.orch.init_task(name="Implement multiply", repo_path=repo, complexity="low")
        tid = init_res["task"]["task_id"]
        self.assertEqual(init_res["state"]["status"], "CREATED")
        self.assertTrue(init_res["task"]["main_repo_dirty_at_init"])

        plan_res = self.orch.save_plan(tid, PLAN_PY)
        self.assertEqual(plan_res["state"]["status"], STATE_PLANNED)

        rr = self.orch.run_round(tid)
        self.assertTrue(rr["ok"])
        self.assertEqual(rr["next_action"], "review_required")
        self.assertEqual(rr["state"]["status"], STATE_REVIEWING)
        self.assertEqual(rr["state"]["token_usage"]["total_tokens"], 1550)

        # Verify both newly added file and modified file appear in cumulative diff (committed as checkpoint)
        diff = self.orch.get_diff(tid)
        self.assertIn("calc.py", diff["modified"])
        self.assertIn("notes.txt", diff["added"])
        self.assertEqual(diff["files_changed_count"], 2)

        # Verify main repo uncommitted work was NEVER touched or overwritten
        self.assertTrue((repo / "dirty_user_file.txt").is_file())
        self.assertIn("# user local dirty edit", (repo / "calc.py").read_text(encoding="utf-8"))

        # Semantic Code Review approval -> COMPLETED with clean committed worktree (no manual delivery gate)
        rev = self.orch.record_review(tid, verdict="approve", summary="Clean implementation, all criteria met.")
        self.assertTrue(rev["ok"])
        self.assertEqual(rev["next_action"], "completed")
        self.assertTrue(rev["worktree_clean"])
        self.assertEqual(rev["state"]["status"], STATE_COMPLETED)
        self.assertTrue(rev["state"]["delivery"]["committed"])
        self.assertTrue(rev["state"]["delivery"]["clean"])

        # Verify all persistent task artifacts exist (including versioned contract + checkpoints.json)
        tdir = self.orch.store.task_dir(tid)
        for fname in (
            "task.json",
            "PLAN.md",
            "PLAN.v1.md",
            "contract.json",
            "contract.v1.json",
            "checkpoints.json",
            "EXECUTION_LOG.md",
            "RESULT.json",
            "state.json",
            "events.jsonl",
            "verification.json",
            "reviews.json",
        ):
            self.assertTrue((tdir / fname).is_file(), f"Missing persisted artifact: {fname}")

        # deliver_task is now a read-only completion summary; manual confirmation gate is removed
        deliv_summary = self.orch.deliver_task(tid)
        self.assertTrue(deliv_summary["completed"])
        self.assertTrue(deliv_summary["committed"])
        self.assertFalse(deliv_summary["requires_confirmation"])
        self.assertTrue(deliv_summary["worktree_clean"])
        wt_status = _git(Path(init_res["task"]["worktree_path"]), "status", "--porcelain=v1")
        self.assertEqual(wt_status, "")
        wt_log = _git(Path(init_res["task"]["worktree_path"]), "log", "-1", "--pretty=%s")
        self.assertIn("codex-dev(cp-001/post_build)", wt_log)
        # Main repo HEAD still at initial commit
        self.assertEqual(_git(repo, "log", "-1", "--pretty=%s"), "initial commit")

    def test_02_auto_repair_and_model_escalation(self) -> None:
        repo = _create_python_repo(self.tmp_path)
        rec = self.tmp_path / "record.json"
        os.environ["MOCK_CODEX_SCENARIO"] = "fix_on_round_2"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec)

        tid = self.orch.init_task(name="Auto repair test", repo_path=repo, complexity="low")["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        # Round 0: Codex introduces bug -> independent verification catches test_failure -> REVISING (verify_repair #1)
        r0 = self.orch.run_round(tid)
        self.assertFalse(r0["ok"])
        self.assertEqual(r0["next_action"], "repair_available")
        self.assertEqual(r0["state"]["status"], STATE_REVISING)
        self.assertEqual(r0["state"]["failure_category"], "test_failure")
        self.assertEqual(r0["state"]["repair_round"], 1)
        self.assertEqual(r0["state"]["next_execution_mode"], "verify_repair")
        self.assertTrue((self.orch.store.task_dir(tid) / "FEEDBACK.md").is_file())

        # Round 1 (Verification Repair #1): Resumes same session with same model & effort to maximize prompt cache hit
        r1 = self.orch.run_round(tid)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["state"]["status"], STATE_REVIEWING)

        calls = json.loads(rec.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["subcommand"], "exec")
        self.assertEqual(calls[0]["model"], "gpt-6-luna")
        self.assertEqual(calls[1]["subcommand"], "resume")
        self.assertEqual(calls[1]["session_id"], "mock-thread-001")
        self.assertEqual(calls[1]["model"], "gpt-6-luna")
        self.assertTrue(calls[1]["has_feedback"])
        self.assertFalse(calls[1]["has_full_plan"])

        # Now test review request_changes -> fresh-session Review Repair -> approve
        rev1 = self.orch.record_review(
            tid,
            verdict="request_changes",
            summary="Needs docstring",
            issues=["Add clear docstring"],
        )
        self.assertFalse(rev1["ok"])
        self.assertEqual(rev1["state"]["status"], STATE_REVISING)
        self.assertEqual(rev1["state"]["failure_category"], "review_failure")
        self.assertEqual(rev1["state"]["repair_round"], 2)
        self.assertEqual(rev1["state"]["next_execution_mode"], "review_repair")

        os.environ["MOCK_CODEX_SCENARIO"] = "review_repair_then_pass"
        r2 = self.orch.run_round(tid)
        self.assertTrue(r2["ok"])
        rev2 = self.orch.record_review(tid, verdict="approve", summary="Approved after fix.")
        self.assertEqual(rev2["state"]["status"], STATE_COMPLETED)
        self.assertTrue(rev2["worktree_clean"])

    def test_03_retry_limit_exceeded_blocks_task(self) -> None:
        repo = _create_python_repo(self.tmp_path)
        os.environ["MOCK_CODEX_SCENARIO"] = "always_fail_test"

        tid = self.orch.init_task(name="Retry cap test", repo_path=repo, max_repair_rounds=3)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        # Round 0 -> repair 1, Round 1 -> repair 2, Round 2 -> repair 3, Round 3 -> BLOCKED
        for expected_round in (1, 2, 3):
            res = self.orch.run_round(tid)
            self.assertFalse(res["ok"])
            self.assertEqual(res["state"]["status"], STATE_REVISING)
            self.assertEqual(res["state"]["repair_round"], expected_round)

        final_res = self.orch.run_round(tid)
        self.assertFalse(final_res["ok"])
        self.assertEqual(final_res["next_action"], "blocked_retry_limit")
        self.assertEqual(final_res["state"]["status"], STATE_BLOCKED)
        self.assertEqual(final_res["state"]["failure_category"], "retry_limit_exceeded")

    def test_04_timeout_and_abnormal_crash_and_recovery(self) -> None:
        repo = _create_python_repo(self.tmp_path)

        # 4A: Timeout
        os.environ["MOCK_CODEX_SCENARIO"] = "timeout"
        tid_to = self.orch.init_task(name="Timeout test", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid_to, PLAN_PY)
        res_to = self.orch.execute_round(tid_to, timeout_sec=1)
        self.assertFalse(res_to["ok"])
        self.assertEqual(res_to["state"]["status"], STATE_FAILED)
        self.assertEqual(res_to["state"]["failure_category"], "timeout")

        # 4B: Abnormal crash
        os.environ["MOCK_CODEX_SCENARIO"] = "crash"
        tid_cr = self.orch.init_task(name="Crash test", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid_cr, PLAN_PY)
        res_cr = self.orch.execute_round(tid_cr)
        self.assertFalse(res_cr["ok"])
        self.assertEqual(res_cr["state"]["status"], STATE_FAILED)
        self.assertEqual(res_cr["state"]["failure_category"], "execution_failure")

        # 4C: Interrupted task recovery (simulated dead PID in EXECUTING state)
        tid_rec = self.orch.init_task(name="Recover test", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid_rec, PLAN_PY)
        st = self.orch.store.load_state(tid_rec)
        st["status"] = STATE_EXECUTING
        self.orch.store.save_state(tid_rec, st)
        self.orch.store.write_run_pid(tid_rec, 999999, 999999)
        rec_out = self.orch.recover_task(tid_rec)
        self.assertTrue(rec_out["recovered"])
        self.assertEqual(rec_out["state"]["status"], STATE_FAILED)

    def test_05_model_locking_and_invalid_model_rejection(self) -> None:
        repo = _create_python_repo(self.tmp_path)
        rec = self.tmp_path / "lock_record.json"
        os.environ["MOCK_CODEX_SCENARIO"] = "fix_on_round_2"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec)

        # Invalid/unverified model must be rejected immediately
        with self.assertRaises(InvalidModelError):
            self.orch.init_task(name="Bad model", repo_path=repo, model_mode="manual", model="nonexistent-model-999")

        # Manual locked model must NOT escalate on repair rounds
        tid = self.orch.init_task(
            name="Locked model test",
            repo_path=repo,
            model_mode="manual",
            model="gpt-6-luna",
            lock_model=True,
        )["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        self.orch.run_round(tid)  # fails round 0
        self.orch.run_round(tid)  # repairs round 1 — MUST stay on gpt-6-luna!

        calls = json.loads(rec.read_text(encoding="utf-8"))
        self.assertEqual([c["model"] for c in calls], ["gpt-6-luna", "gpt-6-luna"])

        # Attempting to override a locked model must fail cleanly
        self.orch.record_review(tid, verdict="request_changes", summary="Try model swap")
        with self.assertRaises(InvalidModelError):
            self.orch.execute_round(tid, override_model="gpt-6.2-sol")

    def test_06_immutable_contract_tamper_and_test_weakening_audit(self) -> None:
        repo = _create_python_repo(self.tmp_path)

        # 6A: Test weakening detection (@unittest.skip)
        os.environ["MOCK_CODEX_SCENARIO"] = "tamper_test"
        tid = self.orch.init_task(name="Weakening audit", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        res = self.orch.run_round(tid)
        self.assertFalse(res["ok"])
        self.assertEqual(res["state"]["status"], STATE_REVISING)
        self.assertGreater(res["state"]["verification_summary"]["blocking_audit_issues"], 0)

        # 6B: Immutable PLAN.md contract tampering rejected before Builder runs
        plan_path = self.orch.store.task_dir(tid) / "PLAN.md"
        plan_path.write_text("# Tampered plan\n", encoding="utf-8")
        exec_res = self.orch.execute_round(tid)
        self.assertFalse(exec_res["ok"])
        self.assertEqual(exec_res["state"]["status"], STATE_FAILED)
        self.assertEqual(exec_res["state"]["failure_category"], "contract_violation")

    def test_07_concurrent_writer_lock_and_live_cancel(self) -> None:
        repo = _create_python_repo(self.tmp_path)
        tid = self.orch.init_task(name="Lock & cancel", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        # Exclusive lock prevents concurrent writer on the same task
        with self.orch.store.acquire_write_lock(tid):
            with self.assertRaises(TaskLockError):
                with self.orch.store.acquire_write_lock(tid):
                    pass

        # Live cancel stops a running long Codex process cleanly
        os.environ["MOCK_CODEX_SCENARIO"] = "timeout"
        result_box: dict = {}

        def _worker() -> None:
            result_box["res"] = self.orch.execute_round(tid, timeout_sec=30)

        t = threading.Thread(target=_worker)
        t.start()
        time.sleep(0.5)
        cancel_out = self.orch.cancel_task(tid, reason="Stopped from chat")
        t.join(timeout=10)
        self.assertTrue(cancel_out["cancelled"])
        st = self.orch.store.load_state(tid)
        self.assertEqual(st["status"], STATE_BLOCKED)
        self.assertEqual(st["failure_category"], "cancelled")

    def test_08_stack_agnostic_node_verification(self) -> None:
        repo = _create_node_repo(self.tmp_path)
        os.environ["MOCK_CODEX_SCENARIO"] = "node_success"
        tid = self.orch.init_task(name="Node square feature", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(
            tid,
            "# Plan\n\n## Acceptance Criteria\n- `square(5)` returns `25`\n",
        )
        rr = self.orch.run_round(tid)
        self.assertTrue(rr["ok"])
        self.assertEqual(rr["verification"]["report"]["command_source"], "auto_detected")
        self.assertEqual(rr["verification"]["report"]["checks"][0]["name"], "npm:test")
        self.assertEqual(rr["state"]["status"], STATE_REVIEWING)

    def test_09_dotfile_target_paths_preserved_without_false_unexpected_files(self) -> None:
        self.assertEqual(normalize_target_path(".gitignore"), ".gitignore")
        self.assertEqual(normalize_target_path("./.gitignore"), ".gitignore")
        self.assertEqual(normalize_target_path("././.env.example"), ".env.example")
        self.assertEqual(normalize_target_path(".dockerignore"), ".dockerignore")
        self.assertEqual(normalize_target_path("./.github/workflows/ci.yml"), ".github/workflows/ci.yml")
        self.assertEqual(normalize_target_path("/src/app.py"), "src/app.py")

        plan_with_dotfiles = """# Plan: Dotfiles

## Target Files
- `.gitignore`
- `./.env.example`
- `.dockerignore`
- `.github/workflows/ci.yml`
- ./calc.py

## Acceptance Criteria
- Dotfiles and calc.py updated cleanly

## Verification Commands
- `python3 -m unittest discover -v`
"""
        parsed = parse_plan_markdown(plan_with_dotfiles)
        self.assertEqual(
            parsed["target_files"],
            [".gitignore", ".env.example", ".dockerignore", ".github/workflows/ci.yml", "calc.py"],
        )

        repo = _create_python_repo(self.tmp_path)
        os.environ["MOCK_CODEX_SCENARIO"] = "dotfiles_success"
        tid = self.orch.init_task(name="Dotfile scope audit", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, plan_with_dotfiles)
        rr = self.orch.run_round(tid)
        self.assertTrue(rr["ok"])
        audit = rr["verification"]["report"]["diff_audit"]
        self.assertEqual(audit["unexpected_files"], [])
        self.assertEqual(audit["warnings"], [])

    def test_10_dynamic_timeout_idle_timeout_and_attempt_log_preservation(self) -> None:
        # Dynamic timeout scales up for high reasoning_effort / complexity
        t_low, i_low = resolve_codex_timeouts(DEFAULT_CONFIG, complexity="low", reasoning_effort="low")
        t_high_eff, i_high_eff = resolve_codex_timeouts(DEFAULT_CONFIG, complexity="medium", reasoning_effort="high")
        t_high_comp, _ = resolve_codex_timeouts(DEFAULT_CONFIG, complexity="high", reasoning_effort="low")
        t_explicit, i_explicit = resolve_codex_timeouts(
            DEFAULT_CONFIG, explicit_timeout_sec=45, complexity="high", reasoning_effort="high"
        )
        self.assertEqual(t_low, 600)
        self.assertEqual(i_low, 300)
        self.assertEqual(t_high_eff, 1200)
        self.assertEqual(i_high_eff, 300)
        self.assertEqual(t_high_comp, 1200)
        self.assertEqual(t_explicit, 45)
        self.assertEqual(i_explicit, 45)

        repo = _create_python_repo(self.tmp_path)
        tid = self.orch.init_task(name="Timeout & attempt logs", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        tdir = self.orch.store.task_dir(tid)

        # Attempt 1: stalled process hits idle timeout (1s) well before wall-clock limit (10s)
        os.environ["MOCK_CODEX_SCENARIO"] = "timeout"
        res1 = self.orch.execute_round(tid, timeout_sec=10, idle_timeout_sec=1)
        self.assertFalse(res1["ok"])
        self.assertEqual(res1["state"]["status"], STATE_FAILED)
        self.assertEqual(res1["state"]["failure_category"], "timeout")
        self.assertEqual(res1["outcome"]["timeout_reason"], "idle")
        self.assertEqual(res1["outcome"]["attempt"], 1)
        attempt1_log = tdir / "codex_round_0_attempt_1.jsonl"
        self.assertTrue(attempt1_log.is_file())
        attempt1_content = attempt1_log.read_text(encoding="utf-8")
        self.assertIn("sleep 60", attempt1_content)

        # Attempt 2: active streaming keeps alive past 1s idle timeout and succeeds; attempt 1 log is NOT overwritten!
        os.environ["MOCK_CODEX_SCENARIO"] = "active_then_success"
        res2 = self.orch.execute_round(tid, timeout_sec=10, idle_timeout_sec=1)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["outcome"]["attempt"], 2)
        attempt2_log = tdir / "codex_round_0_attempt_2.jsonl"
        self.assertTrue(attempt2_log.is_file())
        self.assertEqual(attempt1_log.read_text(encoding="utf-8"), attempt1_content)
        self.assertIn("Progress step 4", attempt2_log.read_text(encoding="utf-8"))

    def test_11_sandbox_prompt_guidance(self) -> None:
        prompt = build_codex_prompt(
            task_name="Demo",
            plan_text=PLAN_PY,
            feedback_text=None,
            repair_round=0,
            worktree_path=Path("/tmp/wt"),
            writable_dirs=["/tmp/wt", "/tmp/cache"],
            builder_checks=["python3 -m unittest discover -v"],
            builder_network_access=False,
        )
        self.assertIn("workspace-write", prompt)
        self.assertIn("`/tmp/wt`, `/tmp/cache`", prompt)
        self.assertIn("disabled (offline)", prompt)
        self.assertIn("Prepared upstream", prompt)
        self.assertIn("permission_denied", prompt)
        self.assertIn("missing_dependency", prompt)
        # Historical language/tool-specific sandbox prompt patches must be absent
        for legacy_patch in ("docker info", "rm -f", "GOPROXY=off", "httptest.NewServer", "miniredis"):
            self.assertNotIn(legacy_patch, prompt)

    def test_12_verify_from_failed_guarded_transition(self) -> None:
        repo = _create_python_repo(self.tmp_path)

        # 12A: Crash failure (non-timeout) must be rejected even with from_failed=True
        os.environ["MOCK_CODEX_SCENARIO"] = "crash"
        tid_crash = self.orch.init_task(name="Verify from crash rejected", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid_crash, PLAN_PY)
        self.orch.execute_round(tid_crash)
        with self.assertRaises(StateTransitionError):
            self.orch.verify_task(tid_crash, from_failed=True)

        # 12B: Timeout with NO worktree changes must be rejected even with from_failed=True
        os.environ["MOCK_CODEX_SCENARIO"] = "timeout"
        tid_empty = self.orch.init_task(name="Verify from empty timeout rejected", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid_empty, PLAN_PY)
        self.orch.execute_round(tid_empty, timeout_sec=1)
        with self.assertRaises(StateTransitionError):
            self.orch.verify_task(tid_empty, from_failed=True)

        # 12C: Timeout AFTER writing valid files: default verify_task fails, --from-failed succeeds!
        os.environ["MOCK_CODEX_SCENARIO"] = "timeout_after_write"
        tid_ok = self.orch.init_task(name="Verify from timeout artifacts", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid_ok, PLAN_PY)
        exec_res = self.orch.execute_round(tid_ok, timeout_sec=1)
        self.assertFalse(exec_res["ok"])
        self.assertEqual(exec_res["state"]["status"], STATE_FAILED)
        self.assertEqual(exec_res["state"]["failure_category"], "timeout")

        # Default (from_failed=False) must still forbid FAILED -> VERIFYING
        with self.assertRaises(StateTransitionError):
            self.orch.verify_task(tid_ok, from_failed=False)

        # Explicit Architect override (from_failed=True) verifies worktree artifacts cleanly -> REVIEWING
        ver_res = self.orch.verify_task(tid_ok, from_failed=True)
        self.assertTrue(ver_res["ok"])
        self.assertEqual(ver_res["next_action"], "review_required")
        self.assertEqual(ver_res["state"]["status"], STATE_REVIEWING)

    def test_13_builder_gocache_add_dir_and_model_refresh_noise_suppression(self) -> None:
        repo = _create_python_repo(self.tmp_path)
        rec = self.tmp_path / "builder_flags.json"
        os.environ["MOCK_CODEX_SCENARIO"] = "stderr_noise_success"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec)

        tid = self.orch.init_task(name="GoCache & stderr noise", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        res = self.orch.execute_round(tid)
        self.assertTrue(res["ok"])

        tdir = self.orch.store.task_dir(tid)
        expected_gocache = str((tdir / "gocache").resolve())
        expected_gotmp = str((tdir / "gotmp").resolve())
        calls = json.loads(rec.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 1)
        c = calls[0]
        self.assertEqual(c["env_gocache"], expected_gocache)
        self.assertEqual(c["env_gotmpdir"], expected_gotmp)
        self.assertIn(expected_gocache, c["add_dirs"])
        self.assertIn(expected_gotmp, c["add_dirs"])
        self.assertIn("api_key_model_discovery", c["disabled"])
        self.assertTrue(any("check_for_update_on_startup=false" in x for x in c["configs"]))
        self.assertTrue(any("shell_environment_policy.set.GOCACHE=" in x for x in c["configs"]))
        self.assertTrue(any("shell_environment_policy.set.GOTMPDIR=" in x for x in c["configs"]))

        # Repetitive benign model-refresh timeout lines are collapsed while real stderr lines remain
        stderr_tail = res["outcome"]["stderr_tail"]
        self.assertIn("warning: real non-benign notice", stderr_tail)
        self.assertIn("suppressed 5 benign codex model-refresh timeout", stderr_tail)
        self.assertNotIn("codex_models_manager::manager", stderr_tail)

    def test_14_non_sandbox_dependency_prepare_env_and_failure_isolation(self) -> None:
        repo = _create_python_repo(self.tmp_path)
        # Configure verify.env / prepare.env passthrough (e.g. GOPROXY)
        cfg_path = self.home_dir / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["verify"] = {"commands": [], "env": {"GOPROXY": "https://goproxy.cn,direct", "VERIFY_FLAG": "from_verify"}}
        cfg["prepare"] = {
            "enabled": True,
            "auto_go_mod_tidy": True,
            "commands": [],
            "timeout_sec": 60,
            "env": {"PREP_FLAG": "from_prepare"},
        }
        atomic_write_json(cfg_path, cfg)

        # 14A: Auto-detection of go mod tidy when go.mod changed
        os.environ["MOCK_CODEX_SCENARIO"] = "go_mod_change"
        tid_go = self.orch.init_task(name="Go mod auto tidy detection", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid_go, "# Plan\n\n## Target Files\n- `go.mod`\n- `main.go`\n")
        self.orch.execute_round(tid_go)
        meta_go = self.orch.store.load_task_meta(tid_go)
        wt_go = Path(meta_go["worktree_path"])
        diff_go = self.orch.get_diff(tid_go, include_diff=False)
        src, prep_cmds = detect_prepare_commands(wt_go, diff_go, cfg)
        self.assertEqual(src, "auto_detected")
        self.assertEqual(prep_cmds[0]["command"], "go mod tidy")

        # 14B: Explicit prepare command receives GOPROXY + PREP_FLAG, generates go.sum without unexpected_files warning,
        # and verify receives GOPROXY + VERIFY_FLAG
        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        tid_ok = self.orch.init_task(
            name="Prepare env passthrough",
            repo_path=repo,
            prepare_commands=[
                'python3 -c "import os; assert os.environ.get(\'GOPROXY\')==\'https://goproxy.cn,direct\'; '
                'assert os.environ.get(\'PREP_FLAG\')==\'from_prepare\'; open(\'prepared.ok\', \'w\').write(\'ok\')"'
            ],
            verify_commands=[
                'python3 -c "import os, pathlib; assert os.environ.get(\'GOPROXY\')==\'https://goproxy.cn,direct\'; '
                'assert os.environ.get(\'VERIFY_FLAG\')==\'from_verify\'; assert pathlib.Path(\'prepared.ok\').is_file()"',
                "python3 -m unittest discover -v",
            ],
        )["task"]["task_id"]
        self.orch.save_plan(tid_ok, PLAN_PY)
        rr_ok = self.orch.run_round(tid_ok)
        self.assertTrue(rr_ok["ok"])
        self.assertEqual(rr_ok["state"]["status"], STATE_REVIEWING)
        self.assertTrue((self.orch.store.task_dir(tid_ok) / "prepare.json").is_file())

        # 14C: Failing pre-Builder prepare blocks task BEFORE starting Builder without burning a repair_round
        tid_fail = self.orch.init_task(
            name="Prepare failure does not start Builder or burn repair round",
            repo_path=repo,
            prepare_commands=['python3 -c "import sys; sys.stderr.write(\'proxy unreachable\\n\'); sys.exit(1)"'],
        )["task"]["task_id"]
        self.orch.save_plan(tid_fail, PLAN_PY)
        rr_fail = self.orch.run_round(tid_fail)
        self.assertFalse(rr_fail["ok"])
        self.assertEqual(rr_fail["stage"], "prepare")
        self.assertIsNone(rr_fail["execution"])
        self.assertEqual(rr_fail["next_action"], "blocked_dependency_prepare")
        self.assertEqual(rr_fail["state"]["status"], STATE_BLOCKED)
        self.assertEqual(rr_fail["state"]["failure_category"], "dependency_prepare_failure")
        self.assertEqual(rr_fail["state"]["repair_round"], 0)
        self.assertEqual(rr_fail["state"]["execution_attempts"], 0)

    def test_15_diff_summary_only_omits_diff_body(self) -> None:
        repo = _create_python_repo(self.tmp_path)
        os.environ["MOCK_CODEX_SCENARIO"] = "large_diff"
        tid = self.orch.init_task(name="Large diff summary test", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        self.orch.execute_round(tid)

        # Full diff includes diff_excerpt and full_diff (> 10 KB)
        full_d = self.orch.get_diff(tid, include_diff=True)
        self.assertIn("full_diff", full_d)
        self.assertIn("diff_excerpt", full_d)

        # Summary-only omits both full_diff and diff_excerpt completely
        summary_d = self.orch.get_diff(tid, include_diff=False)
        self.assertNotIn("full_diff", summary_d)
        self.assertNotIn("diff_excerpt", summary_d)
        self.assertNotIn("diff_truncated", summary_d)
        self.assertEqual(summary_d["files_changed_count"], 2)
        self.assertLess(len(json.dumps(summary_d)), 2000)

        # Verify via CLI `diff --summary-only` directly too
        cli_proc = subprocess.run(
            [sys.executable, "-m", "codex_dev", "--home", str(self.home_dir), "diff", "--task-id", tid, "--summary-only"],
            cwd=str(ROOT_DIR),
            env={**os.environ, "PYTHONPATH": str(ROOT_DIR / "src")},
            capture_output=True,
            text=True,
            check=True,
        )
        cli_data = json.loads(cli_proc.stdout)
        self.assertNotIn("full_diff", cli_data)
        self.assertNotIn("diff_excerpt", cli_data)
        self.assertLess(len(cli_proc.stdout), 2000)

    def test_16_verifying_clears_stale_error_and_verification_summary(self) -> None:
        repo = _create_python_repo(self.tmp_path)
        os.environ["MOCK_CODEX_SCENARIO"] = "timeout_after_write"
        tid = self.orch.init_task(name="Verify rerun clears stale error", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        tdir = self.orch.store.task_dir(tid)

        # Simulate previous failed state with stale last_error + stale verification.json on disk
        res_to = self.orch.execute_round(tid, timeout_sec=1)
        self.assertEqual(res_to["state"]["status"], STATE_FAILED)
        self.assertIsNotNone(res_to["state"]["last_error"])
        atomic_write_json(
            tdir / "verification.json",
            {"passed": False, "checks": [{"name": "old", "command": "old", "passed": False, "exit_code": 1}]},
        )

        # Run a verify command that inspects state.json and verification.json WHILE verify is in flight
        mid_check_file = self.tmp_path / "mid_verify_snapshot.json"
        probe_cmd = (
            f"python3 -c \"import json, pathlib; "
            f"tdir = pathlib.Path({str(tdir)!r}); "
            f"st = json.loads((tdir / 'state.json').read_text()); "
            f"out = {{'status': st['status'], 'last_error': st['last_error'], "
            f"'failure_category': st['failure_category'], 'verification_summary': st['verification_summary'], "
            f"'ver_file_exists': (tdir / 'verification.json').exists()}}; "
            f"pathlib.Path({str(mid_check_file)!r}).write_text(json.dumps(out))\""
        )
        ver_res = self.orch.verify_task(
            tid,
            verify_commands=[probe_cmd, "python3 -m unittest discover -v"],
            from_failed=True,
        )
        self.assertTrue(ver_res["ok"])
        self.assertEqual(ver_res["state"]["status"], STATE_REVIEWING)

        mid = json.loads(mid_check_file.read_text(encoding="utf-8"))
        self.assertEqual(mid["status"], "VERIFYING")
        self.assertIsNone(mid["last_error"])
        self.assertIsNone(mid["failure_category"])
        self.assertIsNone(mid["verification_summary"])
        self.assertFalse(mid["ver_file_exists"])

    def test_17_repo_overrides_and_local_config_precedence(self) -> None:
        repo_a = _create_python_repo(self.tmp_path / "a")
        repo_b = _create_python_repo(self.tmp_path / "b")

        # Configure global verify.env + repo_overrides scoped strictly to repo_a
        global_cfg = json.loads((self.home_dir / "config.json").read_text(encoding="utf-8"))
        global_cfg["verify"] = {"commands": [], "env": {"GLOBAL_VAR": "from-global", "SHARED_VAR": "global"}}
        global_cfg["repo_overrides"] = {
            str(repo_a): {
                "verify": {
                    "env": {
                        "SHARED_VAR": "repo-override",
                        "TEST_DATABASE_URL": "postgres://localhost:5432/repo_a",
                    }
                }
            }
        }
        atomic_write_json(self.home_dir / "config.json", global_cfg)

        # Shared repo config (lower precedence than repo_overrides)
        atomic_write_json(
            repo_a / ".codex-dev.json",
            {"verify": {"env": {"SHARED_VAR": "repo-shared", "REPO_SHARED_ONLY": "yes"}}},
        )

        cfg_a = load_config(repo_path=repo_a, home_dir=self.home_dir)
        self.assertEqual(cfg_a["verify"]["env"]["GLOBAL_VAR"], "from-global")
        self.assertEqual(cfg_a["verify"]["env"]["REPO_SHARED_ONLY"], "yes")
        self.assertEqual(cfg_a["verify"]["env"]["SHARED_VAR"], "repo-override")
        self.assertEqual(cfg_a["verify"]["env"]["TEST_DATABASE_URL"], "postgres://localhost:5432/repo_a")

        # repo_b must not inherit repo_a's repo_overrides
        cfg_b = load_config(repo_path=repo_b, home_dir=self.home_dir)
        self.assertEqual(cfg_b["verify"]["env"]["SHARED_VAR"], "global")
        self.assertNotIn("TEST_DATABASE_URL", cfg_b["verify"]["env"])

        # Machine-local .codex-dev.local.json overrides repo_overrides
        atomic_write_json(
            repo_a / ".codex-dev.local.json",
            {"verify": {"env": {"SHARED_VAR": "repo-local", "LOCAL_ONLY": "1"}}},
        )
        cfg_a_local = load_config(repo_path=repo_a, home_dir=self.home_dir)
        self.assertEqual(cfg_a_local["verify"]["env"]["SHARED_VAR"], "repo-local")
        self.assertEqual(cfg_a_local["verify"]["env"]["LOCAL_ONLY"], "1")
        self.assertEqual(cfg_a_local["verify"]["env"]["TEST_DATABASE_URL"], "postgres://localhost:5432/repo_a")

        # End-to-end verification subprocess receives the merged repo-level env vars
        (repo_a / ".codex-dev.json").unlink()
        (repo_a / ".codex-dev.local.json").unlink()
        tid = self.orch.init_task(name="Verify repo_overrides env", repo_path=repo_a)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        self.orch.execute_round(tid)
        ver_res = self.orch.verify_task(
            tid,
            verify_commands=[
                "python3 -c \"import os, sys; sys.exit(0 if os.environ.get('TEST_DATABASE_URL') == 'postgres://localhost:5432/repo_a' else 1)\"",
                "python3 -m unittest discover -v",
            ],
        )
        self.assertTrue(ver_res["ok"])
        self.assertEqual(ver_res["state"]["status"], STATE_REVIEWING)

    def test_18_skipped_tests_detection_and_warning(self) -> None:
        # Multi-stack parser checks
        go_out = (
            "=== RUN   TestProjectLifecycle\n"
            "    project_integration_test.go:124: TEST_DATABASE_URL is unset\n"
            "--- SKIP: TestProjectLifecycle (0.00s)\n"
            "=== RUN   TestRepositoryLifecycle\n"
            "--- SKIP: TestRepositoryLifecycle (0.00s)\n"
            "PASS\n"
        )
        go_skips = detect_skipped_tests(go_out)
        self.assertEqual(go_skips["skipped_count"], 2)
        self.assertEqual(go_skips["skipped_tests"], ["TestProjectLifecycle", "TestRepositoryLifecycle"])

        py_out = "test_db (test_app.TestDB) ... skipped 'no db'\n\nRan 3 tests in 0.01s\n\nOK (skipped=2)\n"
        py_skips = detect_skipped_tests("", py_out)
        self.assertEqual(py_skips["skipped_count"], 2)
        self.assertIn("test_db (test_app.TestDB)", py_skips["skipped_tests"])

        pytest_out = "tests/test_db.py::test_insert SKIPPED [ 50%]\n====== 1 passed, 1 skipped in 0.04s ======\n"
        pytest_skips = detect_skipped_tests(pytest_out)
        self.assertEqual(pytest_skips["skipped_count"], 1)
        self.assertEqual(pytest_skips["skipped_tests"], ["tests/test_db.py::test_insert"])

        rust_out = "test db::test_pg ... ignored\ntest result: ok. 4 passed; 0 failed; 1 ignored; 0 measured;\n"
        rust_skips = detect_skipped_tests(rust_out)
        self.assertEqual(rust_skips["skipped_count"], 1)
        self.assertEqual(rust_skips["skipped_tests"], ["db::test_pg"])

        node_out = "# tests 5\n# pass 3\n# skipped 2\n"
        self.assertEqual(detect_skipped_tests(node_out)["skipped_count"], 2)

        jest_out = "Tests:       3 skipped, 10 passed, 13 total\n"
        self.assertEqual(detect_skipped_tests(jest_out)["skipped_count"], 3)

        # Clean run has zero skips
        self.assertEqual(detect_skipped_tests("PASS\nok example 0.01s\n")["skipped_count"], 0)

        # End-to-end verification records skipped_tests_total + non-blocking audit warning
        repo = _create_python_repo(self.tmp_path / "skip_repo")
        tid = self.orch.init_task(name="Detect skipped tests", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        self.orch.execute_round(tid)
        emit_skip_cmd = (
            "python3 -c \"print('--- SKIP: TestProjectLifecycle (0.00s)\\n--- SKIP: TestRepositoryLifecycle (0.00s)\\nPASS')\""
        )
        ver_res = self.orch.verify_task(
            tid,
            verify_commands=[emit_skip_cmd, "python3 -m unittest discover -v"],
        )
        self.assertTrue(ver_res["ok"])
        self.assertEqual(ver_res["state"]["status"], STATE_REVIEWING)
        report = ver_res["report"]
        self.assertEqual(report["skipped_tests_total"], 2)
        self.assertEqual(report["skipped_tests"], ["TestProjectLifecycle", "TestRepositoryLifecycle"])
        self.assertEqual(report["checks"][0]["skipped_count"], 2)
        self.assertEqual(report["checks"][1]["skipped_count"], 0)
        warning_codes = [w["code"] for w in report["diff_audit"]["warnings"]]
        self.assertIn("skipped_tests", warning_codes)

        vs = ver_res["state"]["verification_summary"]
        self.assertEqual(vs["skipped_tests_total"], 2)
        self.assertEqual(vs["skipped_tests"], ["TestProjectLifecycle", "TestRepositoryLifecycle"])
        self.assertEqual(vs["checks"][0]["skipped_count"], 2)
        self.assertGreaterEqual(vs["warnings"], 1)

    def test_19_benign_stderr_does_not_reset_idle_timeout_and_sandbox_prompt(self) -> None:
        from codex_dev.codex_runner import build_codex_prompt

        prompt = build_codex_prompt(
            task_name="Sandbox guidance check",
            plan_text=PLAN_PY,
            feedback_text=None,
            repair_round=0,
            worktree_path=self.tmp_path,
        )
        self.assertIn("workspace-write", prompt)
        self.assertNotIn("docker info", prompt)

        repo = _create_python_repo(self.tmp_path / "benign_hang")
        os.environ["MOCK_CODEX_SCENARIO"] = "benign_stderr_hang"
        tid = self.orch.init_task(name="Benign stderr idle timeout", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        exec_res = self.orch.execute_round(tid, timeout_sec=10, idle_timeout_sec=1)
        self.assertFalse(exec_res["ok"])
        outcome = exec_res["outcome"]
        self.assertTrue(outcome["timed_out"])
        self.assertEqual(outcome["timeout_reason"], "idle")
        self.assertLess(outcome["duration_sec"], 6.0)
        self.assertIn("benign codex model-refresh timeout", outcome["stderr_tail"])

    def test_20_builder_strict_isolation_codex_home_and_flags(self) -> None:
        fake_user_codex = self.tmp_path / "user_codex_home"
        fake_user_codex.mkdir(parents=True, exist_ok=True)
        (fake_user_codex / "auth.json").write_text('{"token":"fake-auth"}\n', encoding="utf-8")
        stale_ts = "2020-01-01T00:00:00.000000Z"
        (fake_user_codex / "models_cache.json").write_text(
            json.dumps({"fetched_at": stale_ts, "models": [{"slug": "gpt-6-luna"}]}) + "\n",
            encoding="utf-8",
        )
        # Pre-seed a legacy symlink in per-task isolated codex_home after init to ensure upgrade never writes through to ~/.codex
        (fake_user_codex / "AGENTS.md").write_text("# Personal instructions\n", encoding="utf-8")
        (fake_user_codex / "skills").mkdir(exist_ok=True)
        (fake_user_codex / "skills" / "custom.md").write_text("personal skill\n", encoding="utf-8")
        orig_codex_home = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(fake_user_codex)
        try:
            repo = _create_python_repo(self.tmp_path / "iso_repo")
            rec_file = self.tmp_path / "iso_record.json"
            os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec_file)

            # 1) Default strict isolation: per-task isolated CODEX_HOME + disabled plugins/apps/hooks/skill_search
            tid = self.orch.init_task(name="Strict isolation test", repo_path=repo)["task"]["task_id"]
            pre_iso = (self.orch.store.task_dir(tid) / "codex_home").resolve()
            pre_iso.mkdir(parents=True, exist_ok=True)
            (pre_iso / "models_cache.json").symlink_to(fake_user_codex / "models_cache.json")
            self.orch.save_plan(tid, PLAN_PY)
            res = self.orch.execute_round(tid)
            self.assertTrue(res["ok"])

            records = json.loads(rec_file.read_text(encoding="utf-8"))
            self.assertEqual(len(records), 1)
            rec = records[0]
            expected_iso = str((self.orch.store.task_dir(tid) / "codex_home").resolve())
            self.assertEqual(rec["env_codex_home"], expected_iso)
            self.assertNotEqual(rec["env_codex_home"], str(fake_user_codex.resolve()))
            self.assertFalse(rec["ephemeral"])
            for feat in ("api_key_model_discovery", "plugins", "apps", "hooks", "skill_search"):
                self.assertIn(feat, rec["disabled"])
            self.assertIn("notify=[]", rec["configs"])

            iso_dir = Path(expected_iso)
            self.assertTrue((iso_dir / "auth.json").is_symlink())
            self.assertFalse((iso_dir / "models_cache.json").is_symlink())
            self.assertTrue((iso_dir / "models_cache.json").is_file())
            iso_cache = json.loads((iso_dir / "models_cache.json").read_text(encoding="utf-8"))
            self.assertEqual(iso_cache["models"], [{"slug": "gpt-6-luna"}])
            self.assertNotEqual(iso_cache["fetched_at"], stale_ts)
            # User's original ~/.codex/models_cache.json must remain untouched
            orig_cache = json.loads((fake_user_codex / "models_cache.json").read_text(encoding="utf-8"))
            self.assertEqual(orig_cache["fetched_at"], stale_ts)
            self.assertEqual((iso_dir / "auth.json").resolve(), (fake_user_codex / "auth.json").resolve())
            self.assertFalse((iso_dir / "AGENTS.md").exists())
            self.assertFalse((iso_dir / "skills").exists())
            cfg_toml = (iso_dir / "config.toml").read_text(encoding="utf-8")
            self.assertIn("plugins = false", cfg_toml)
            self.assertIn("notify = []", cfg_toml)
            # User's original ~/.codex remains completely untouched
            self.assertTrue((fake_user_codex / "AGENTS.md").is_file())
            self.assertTrue((fake_user_codex / "skills" / "custom.md").is_file())

            # 2) Inherit mode via repo override preserves user CODEX_HOME and does not disable plugins
            (repo / ".codex-dev.local.json").write_text(
                json.dumps({"builder_isolation": "inherit"}), encoding="utf-8"
            )
            tid2 = self.orch.init_task(name="Inherit isolation test", repo_path=repo)["task"]["task_id"]
            self.orch.save_plan(tid2, PLAN_PY)
            res2 = self.orch.execute_round(tid2)
            self.assertTrue(res2["ok"])
            records = json.loads(rec_file.read_text(encoding="utf-8"))
            rec2 = records[1]
            self.assertEqual(rec2["env_codex_home"], str(fake_user_codex))
            self.assertNotIn("plugins", rec2["disabled"])
            self.assertIn("api_key_model_discovery", rec2["disabled"])
        finally:
            if orig_codex_home is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = orig_codex_home

    def test_21_sandbox_builder_checks_and_network_access_override(self) -> None:
        repo = _create_python_repo(self.tmp_path / "sandbox_split_repo")
        rec_file = self.tmp_path / "sandbox_split_record.json"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec_file)
        os.environ["MOCK_CODEX_SCENARIO"] = "ready_for_verify"

        plan_with_builder_checks = (
            PLAN_PY
            + "\n## Builder Checks\n"
            + "- `python3 -m py_compile calc.py`\n"
        )
        tid = self.orch.init_task(name="Sandbox split default", repo_path=repo)["task"]["task_id"]
        plan_res = self.orch.save_plan(tid, plan_with_builder_checks)
        self.assertEqual(plan_res["contract"]["builder_checks"], ["python3 -m py_compile calc.py"])

        round_res = self.orch.run_round(tid)
        self.assertTrue(round_res["ok"])
        self.assertEqual(round_res["next_action"], "review_required")
        self.assertEqual(round_res["execution"]["outcome"]["structured_result"]["status"], "ready_for_verify")

        records = json.loads(rec_file.read_text(encoding="utf-8"))
        self.assertTrue(records[0]["has_builder_checks"])
        self.assertNotIn("sandbox_workspace_write.network_access=true", records[0]["configs"])

        # Enable per-repo builder.network_access via repo_overrides
        cfg_path = self.orch.home_dir / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data.setdefault("repo_overrides", {})[str(repo.resolve())] = {
            "builder": {"network_access": True}
        }
        cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

        tid2 = self.orch.init_task(name="Sandbox network override", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid2, plan_with_builder_checks)
        exec_res2 = self.orch.execute_round(tid2)
        self.assertTrue(exec_res2["ok"])
        records = json.loads(rec_file.read_text(encoding="utf-8"))
        self.assertIn("sandbox_workspace_write.network_access=true", records[1]["configs"])

    def test_22_post_turn_completed_graceful_termination(self) -> None:
        cfg_path = self.orch.home_dir / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["codex_post_turn_grace_sec"] = 1
        cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

        repo = _create_python_repo(self.tmp_path / "post_turn_hang_repo")
        os.environ["MOCK_CODEX_SCENARIO"] = "hang_after_turn_completed"
        tid = self.orch.init_task(name="Post turn grace termination", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        round_res = self.orch.run_round(tid, codex_timeout_sec=20)
        self.assertTrue(round_res["ok"])
        self.assertEqual(round_res["next_action"], "review_required")
        outcome = round_res["execution"]["outcome"]
        self.assertTrue(outcome["ok"])
        self.assertEqual(outcome["exit_code"], 0)
        self.assertLess(outcome["duration_sec"], 6.0)
        self.assertEqual(outcome["structured_result"]["status"], "completed")

        result_doc = json.loads((self.orch.store.task_dir(tid) / "RESULT.json").read_text(encoding="utf-8"))
        self.assertTrue(result_doc["graceful_post_turn_exit"])
        events = self.orch.store.read_events(tid)
        self.assertIn("codex_graceful_exit", [e.get("type") for e in events])

    def test_23_task_level_verify_env_injection_and_precedence(self) -> None:
        from codex_dev.verifier import parse_env_assignments

        with self.assertRaises(ValueError):
            parse_env_assignments(["NO_EQUALS_SIGN"])
        with self.assertRaises(ValueError):
            parse_env_assignments(["123BAD=value"])

        repo = _create_python_repo(self.tmp_path / "verify_env_repo")
        (repo / ".codex-dev.local.json").write_text(
            json.dumps({"verify": {"env": {"FROM_CONFIG": "cfg-val", "OVERRIDE_ME": "from-config"}}}),
            encoding="utf-8",
        )
        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        tid = self.orch.init_task(
            name="Task verify env",
            repo_path=repo,
            verify_env=["LIVE_TARGET=/tmp/sample-repo", "OVERRIDE_ME=from-init"],
        )["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY, verify_env=["PLAN_SECRET=s3cr3t-value"])

        check_cmd = (
            "python3 -c \"import hashlib, os; "
            "assert os.environ.get('FROM_CONFIG') == 'cfg-val'; "
            "assert os.environ.get('LIVE_TARGET') == '/tmp/sample-repo'; "
            "assert hashlib.sha256(os.environ.get('PLAN_SECRET', '').encode()).hexdigest() == "
            "'1f3fa74b1208842aad0b685f0cd06053a9e84f0eb7f2c1c94c96ea25cb13cd77'; "
            "assert os.environ.get('OVERRIDE_ME') == 'from-call'; "
            "print('ALL_ENV_OK')\""
        )
        res = self.orch.run_round(
            tid,
            verify_commands=[check_cmd, "python3 -m unittest discover -v"],
            verify_env=["OVERRIDE_ME=from-call"],
        )
        self.assertTrue(res["ok"])
        report = res["verification"]["report"]
        self.assertEqual(report["skipped_tests_total"], 0)
        self.assertEqual(
            report["explicit_env_keys"],
            ["LIVE_TARGET", "OVERRIDE_ME", "PLAN_SECRET"],
        )
        # verification.json records only env key names, never raw secret values
        ver_raw = (self.orch.store.task_dir(tid) / "verification.json").read_text(encoding="utf-8")
        self.assertNotIn("s3cr3t-value", ver_raw)

    def test_24_reasoning_effort_routing_escalation_clamping_and_disallowed_ban(self) -> None:
        from codex_dev.models import resolve_task_model_policy, select_model_for_round

        # 1) max and ultra are permanently banned on explicit requests
        repo = _create_python_repo(self.tmp_path / "effort_repo")
        for forbidden in ("max", "ultra", "MAX", "Ultra"):
            with self.assertRaises(InvalidModelError):
                self.orch.init_task(name="Banned effort", repo_path=repo, reasoning_effort=forbidden)

        # 2) Complexity -> reasoning_effort auto-routing (low/medium/high)
        t_low = self.orch.init_task(name="Low tier", repo_path=repo, complexity="low")["state"]["model_policy"]
        t_med = self.orch.init_task(name="Med tier", repo_path=repo, complexity="medium")["state"]["model_policy"]
        t_high = self.orch.init_task(name="High tier", repo_path=repo, complexity="high")["state"]["model_policy"]
        self.assertEqual(t_low["current_reasoning_effort"], "low")
        self.assertEqual(t_med["current_reasoning_effort"], "medium")
        self.assertEqual(t_high["current_reasoning_effort"], "high")
        self.assertEqual(t_high["max_auto_effort"], "xhigh")

        # 3) Legacy config with max/ultra in auto mode clamps cleanly to <= xhigh and never leaks max/ultra
        cfg = {
            "model_policy": {
                "mode": "auto",
                "authorized_models": ["gpt-6-luna", "gpt-6.2-sol"],
                "complexity_routing": {"low": "gpt-6-luna", "medium": "gpt-6-luna", "high": "gpt-6.2-sol"},
                "escalation_order": ["gpt-6-luna", "gpt-6.2-sol"],
                "reasoning_effort": "ultra",
                "effort_by_complexity": {"low": "low", "medium": "medium", "high": "max"},
                "max_auto_effort": "ultra",
            }
        }
        cached = [
            {"slug": "gpt-6-luna", "supported_efforts": ["low", "medium", "high"]},
            {"slug": "gpt-6.2-sol", "supported_efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]},
        ]
        pol_high = resolve_task_model_policy(cfg, complexity="high", cached_models=cached)
        self.assertEqual(pol_high["current_reasoning_effort"], "xhigh")
        self.assertEqual(pol_high["max_auto_effort"], "xhigh")

        # Capability clamping when model only supports up to high
        pol_clamped = resolve_task_model_policy(
            {
                "model_policy": {
                    "mode": "auto",
                    "authorized_models": ["gpt-6-luna"],
                    "complexity_routing": {"high": "gpt-6-luna"},
                    "effort_by_complexity": {"high": "xhigh"},
                    "max_auto_effort": "xhigh",
                }
            },
            complexity="high",
            cached_models=cached,
        )
        self.assertEqual(pol_clamped["current_reasoning_effort"], "high")

        # 4) Dynamic escalation: test_failure escalates effort high -> xhigh (and stops at xhigh, never max);
        #    targeted review_failure retains current effort!
        pol = resolve_task_model_policy(
            {
                "model_policy": {
                    "mode": "auto",
                    "authorized_models": ["gpt-6.2-sol"],
                    "complexity_routing": {"high": "gpt-6.2-sol"},
                    "escalation_order": ["gpt-6.2-sol"],
                    "effort_by_complexity": {"high": "high"},
                    "max_auto_effort": "xhigh",
                }
            },
            complexity="high",
            cached_models=cached,
        )
        sel_review = select_model_for_round(
            pol,
            cfg,
            repair_round=1,
            escalate=True,
            failure_category="review_failure",
            cached_models=cached,
        )
        self.assertEqual(sel_review.reasoning_effort, "high")
        self.assertIsNone(sel_review.effort_escalated_from)

        sel_test = select_model_for_round(
            pol,
            cfg,
            repair_round=1,
            escalate=True,
            failure_category="test_failure",
            cached_models=cached,
        )
        self.assertEqual(sel_test.reasoning_effort, "xhigh")
        self.assertEqual(sel_test.effort_escalated_from, "high")

        # Already at xhigh -> never escalates to max/ultra
        pol["current_reasoning_effort"] = "xhigh"
        sel_cap = select_model_for_round(
            pol,
            cfg,
            repair_round=2,
            escalate=True,
            failure_category="test_failure",
            cached_models=cached,
        )
        self.assertEqual(sel_cap.reasoning_effort, "xhigh")
        self.assertIsNone(sel_cap.effort_escalated_from)

        # 5) Locked effort prevents escalation and per-round override, and per-round max/ultra is rejected
        tid_locked = self.orch.init_task(
            name="Locked effort",
            repo_path=repo,
            complexity="high",
            reasoning_effort="medium",
            lock_effort=True,
        )["task"]["task_id"]
        self.orch.save_plan(tid_locked, PLAN_PY)
        with self.assertRaises(InvalidModelError):
            self.orch.execute_round(tid_locked, override_effort="high")
        with self.assertRaises(InvalidModelError):
            self.orch.execute_round(tid_locked, override_effort="max")

    def test_25_active_wall_clock_grace_and_token_accounting(self) -> None:
        cfg_path = self.orch.home_dir / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["codex_active_grace_sec"] = 2
        cfg_data["codex_active_grace_window_sec"] = 2
        cfg_data["codex_max_active_extensions"] = 2
        cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

        repo = _create_python_repo(self.tmp_path / "active_grace_repo")

        # 1) Active Builder streaming past soft deadline gets extended and completes cleanly with exact tokens
        os.environ["MOCK_CODEX_SCENARIO"] = "active_past_soft_deadline"
        tid = self.orch.init_task(name="Active soft grace", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        res = self.orch.execute_round(tid, timeout_sec=1, idle_timeout_sec=5)
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(res["outcome"]["active_extensions_used"], 1)
        self.assertGreater(res["outcome"]["effective_timeout_sec"], 1)
        self.assertEqual(res["state"]["token_usage"]["total_tokens"], 1550)
        self.assertEqual(res["state"]["token_usage"]["rounds_with_usage"], 1)
        self.assertEqual(res["state"]["token_usage"]["rounds_missing_usage"], 0)
        self.assertFalse(res["state"]["token_usage"]["partial"])
        ev_types = [e.get("type") for e in self.orch.store.read_events(tid)]
        self.assertIn("codex_timeout_extended", ev_types)

        # 2) Runaway active stream hits hard ceiling after max_active_extensions and records partial/estimated missing usage
        cfg_data["codex_active_grace_sec"] = 1
        cfg_data["codex_max_active_extensions"] = 1
        cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")
        os.environ["MOCK_CODEX_SCENARIO"] = "active_runaway_forever"
        tid2 = self.orch.init_task(name="Runaway hard ceiling", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid2, PLAN_PY)
        res2 = self.orch.execute_round(tid2, timeout_sec=1, idle_timeout_sec=5)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["outcome"]["timeout_reason"], "wall_clock")
        self.assertEqual(res2["outcome"]["active_extensions_used"], 1)
        tok2 = res2["state"]["token_usage"]
        self.assertTrue(tok2["partial"])
        self.assertEqual(tok2["rounds_missing_usage"], 1)
        self.assertEqual(tok2["total_tokens"], 0)
        self.assertGreater(tok2["estimated_missing_tokens"], 0)
        self.assertIsNotNone(res2["state"]["model_history"][0].get("estimated_token_usage"))

        # A new Orchestrator resumes the timed-out Session and reconciles its gap.
        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        restarted = Orchestrator(home_dir=self.home_dir)
        recovered = restarted.execute_round(tid2, timeout_sec=5, idle_timeout_sec=5)
        self.assertTrue(recovered["ok"])
        self.assertEqual(recovered["state"]["session_strategy"], "resume")
        covered = recovered["state"]["token_usage"]
        self.assertEqual(covered["total_tokens"], 1550)
        self.assertEqual(covered["rounds_with_usage"], 2)
        self.assertEqual(covered["rounds_missing_usage"], 0)
        self.assertEqual(covered["estimated_missing_tokens"], 0)
        self.assertFalse(covered["partial"])

        # 3) Cumulative token_count events do not double-count exact totals
        os.environ["MOCK_CODEX_SCENARIO"] = "multi_turn_usage"
        tid3 = self.orch.init_task(name="Cumulative token count", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid3, PLAN_PY)
        res3 = self.orch.execute_round(tid3)
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["outcome"]["token_usage"]["total_tokens"], 1550)
        self.assertEqual(res3["state"]["token_usage"]["total_tokens"], 1550)
        self.assertEqual(res3["state"]["token_usage"]["input_tokens"], 1240)
        self.assertEqual(res3["state"]["token_usage"]["output_tokens"], 310)

    def test_26_immutable_sandbox_security_boundary_never_expands_permissions(self) -> None:
        import importlib.util
        from codex_dev.codex_runner import run_codex_exec
        from codex_dev.config import SandboxSecurityError, validate_sandbox_mode

        # 1) Legacy sandbox_filter module is completely removed
        self.assertIsNone(importlib.util.find_spec("codex_dev.sandbox_filter"))

        # 2) Any attempt to configure or invoke danger-full-access (or non-workspace-write) is rejected immediately
        for forbidden_mode in ("danger-full-access", "full-access", "read-only", ""):
            with self.assertRaises(SandboxSecurityError):
                validate_sandbox_mode(forbidden_mode)

        repo = _create_python_repo(self.tmp_path / "immutable_sandbox_repo")
        (repo / ".codex-dev.local.json").write_text(
            json.dumps({"sandbox_mode": "danger-full-access"}),
            encoding="utf-8",
        )
        with self.assertRaises(SandboxSecurityError):
            self.orch.init_task(name="Reject danger-full-access", repo_path=repo)
        (repo / ".codex-dev.local.json").unlink()

        tid_direct = self.orch.init_task(name="Direct runner check", repo_path=repo)["task"]["task_id"]
        wt_direct = Path(self.orch.store.load_task_meta(tid_direct)["worktree_path"])
        with self.assertRaises(SandboxSecurityError):
            run_codex_exec(
                store=self.orch.store,
                task_id=tid_direct,
                worktree_path=wt_direct,
                codex_binary=MOCK_CODEX_CMD,
                model="gpt-6-luna",
                sandbox_mode="danger-full-access",
                reasoning_effort="low",
                prompt="noop",
                timeout_sec=10,
                repair_round=0,
            )

        # 3) Across code-repair rounds, mid-task config changes CANNOT expand network_access, add_dirs, or weaken strict isolation
        rec_file = self.tmp_path / "perm_lock_rec.json"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec_file)
        os.environ["MOCK_CODEX_SCENARIO"] = "fix_on_round_2"
        tid = self.orch.init_task(name="Retry permission immutability", repo_path=repo, complexity="low")["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        r0 = self.orch.run_round(tid)
        self.assertFalse(r0["ok"])
        self.assertEqual(r0["next_action"], "repair_available")

        # Attempt to sneak expanded permissions into local repo config before Repair Round 1
        sneaky_dir = self.tmp_path / "sneaky_writable_dir"
        sneaky_dir.mkdir(parents=True, exist_ok=True)
        (repo / ".codex-dev.local.json").write_text(
            json.dumps(
                {
                    "builder": {"network_access": True},
                    "builder_add_dirs": [str(sneaky_dir)],
                    "builder_isolation": "inherit",
                }
            ),
            encoding="utf-8",
        )
        r1 = self.orch.run_round(tid)
        self.assertTrue(r1["ok"])

        calls = json.loads(rec_file.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call["sandbox"], "workspace-write")
            self.assertNotIn("sandbox_workspace_write.network_access=true", call["configs"])
            self.assertNotIn(str(sneaky_dir.resolve()), call["add_dirs"])
            self.assertIn("plugins", call["disabled"])

    def test_27_host_verify_no_cache_normalization(self) -> None:
        from codex_dev.verifier import apply_no_cache_verify_command, detect_verification_commands

        # Stack-agnostic no-cache injection
        self.assertEqual(apply_no_cache_verify_command("go test -race -v ./..."), "go test -count=1 -race -v ./...")
        self.assertEqual(apply_no_cache_verify_command("CGO_ENABLED=1 go test ./..."), "CGO_ENABLED=1 go test -count=1 ./...")
        self.assertEqual(apply_no_cache_verify_command("go test -count=2 ./..."), "go test -count=2 ./...")
        self.assertEqual(apply_no_cache_verify_command("npx jest"), "npx jest --no-cache")
        self.assertEqual(apply_no_cache_verify_command("jest --cache"), "jest --cache")
        self.assertEqual(apply_no_cache_verify_command("npx turbo run test"), "npx turbo run test --force")
        self.assertEqual(apply_no_cache_verify_command("python3 -m unittest discover -v"), "python3 -m unittest discover -v")

        # Auto-detected Go repo and plan_contract both receive -count=1 when verify.no_cache is enabled
        go_dir = self.tmp_path / "go_nocache_repo"
        go_dir.mkdir(parents=True)
        (go_dir / "go.mod").write_text("module example.com/demo\n\ngo 1.25\n", encoding="utf-8")
        src_auto, cmds_auto = detect_verification_commands(go_dir, DEFAULT_CONFIG)
        self.assertEqual(src_auto, "auto_detected")
        self.assertEqual(cmds_auto[1]["command"], "go test -count=1 ./...")

        _, cmds_contract = detect_verification_commands(
            go_dir,
            DEFAULT_CONFIG,
            contract={"verify_commands": ["go vet ./...", "go test -race -v ./..."]},
        )
        self.assertEqual(cmds_contract[0]["command"], "go vet ./...")
        self.assertEqual(cmds_contract[1]["command"], "go test -count=1 -race -v ./...")

        # Opt-out via verify.no_cache=False leaves commands verbatim
        cfg_opt_out = {**DEFAULT_CONFIG, "verify": {**DEFAULT_CONFIG["verify"], "no_cache": False}}
        _, cmds_opt_out = detect_verification_commands(
            go_dir,
            cfg_opt_out,
            contract={"verify_commands": ["go test -race -v ./..."]},
        )
        self.assertEqual(cmds_opt_out[0]["command"], "go test -race -v ./...")

    def test_28_post_execution_invariant_guard_rejects_partial_and_empty_diff(self) -> None:
        # 1) status='partial' with zero edits is caught BEFORE verification, writes FEEDBACK.md,
        #    moves EXECUTING -> REVISING (repair_available), and next round auto-escalates and succeeds.
        repo = _create_python_repo(self.tmp_path / "partial_guard_repo")
        os.environ["MOCK_CODEX_SCENARIO"] = "partial_then_success"
        tid = self.orch.init_task(name="Partial guard escalation", repo_path=repo, complexity="medium")["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        r0 = self.orch.run_round(tid)
        self.assertFalse(r0["ok"])
        self.assertEqual(r0["stage"], "execute")
        self.assertEqual(r0["next_action"], "repair_available")
        self.assertIsNone(r0["verification"])
        self.assertEqual(r0["state"]["status"], STATE_REVISING)
        self.assertEqual(r0["state"]["failure_category"], "builder_partial")
        self.assertEqual(r0["state"]["repair_round"], 1)
        self.assertFalse((self.orch.store.task_dir(tid) / "verification.json").exists())
        fb = (self.orch.store.task_dir(tid) / "FEEDBACK.md").read_text(encoding="utf-8")
        self.assertIn("builder_partial", fb)
        self.assertIn("Implement requested behavior", fb)
        ev_types = [e.get("type") for e in self.orch.store.read_events(tid)]
        self.assertIn("execution_invariant_failed", ev_types)

        # Round 1 resumes same session & model cleanly to finish partial work and passes verification
        r1 = self.orch.run_round(tid)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["stage"], "verify")
        self.assertEqual(r1["next_action"], "review_required")
        self.assertEqual(r1["state"]["status"], STATE_REVIEWING)
        self.assertEqual(r1["state"]["session_strategy"], "resume")
        self.assertEqual(r1["state"]["model_policy"]["current_model"], "gpt-6-luna")

        # 2) status='completed' with zero diff trips 'empty_diff', and exhausts retries cleanly
        os.environ["MOCK_CODEX_SCENARIO"] = "empty_diff_completed"
        tid2 = self.orch.init_task(name="Empty diff blocked", repo_path=repo, max_repair_rounds=1)["task"]["task_id"]
        self.orch.save_plan(tid2, PLAN_PY)
        e0 = self.orch.run_round(tid2)
        self.assertFalse(e0["ok"])
        self.assertEqual(e0["stage"], "execute")
        self.assertEqual(e0["next_action"], "repair_available")
        self.assertEqual(e0["state"]["failure_category"], "empty_diff")
        self.assertIsNone(e0["verification"])

        e1 = self.orch.run_round(tid2)
        self.assertFalse(e1["ok"])
        self.assertEqual(e1["stage"], "execute")
        self.assertEqual(e1["next_action"], "blocked_retry_limit")
        self.assertEqual(e1["state"]["status"], STATE_BLOCKED)
        self.assertEqual(e1["state"]["failure_category"], "retry_limit_exceeded")

        # 3) Explicit opt-in builder.allow_empty_diff=True permits zero-diff completion
        (repo / ".codex-dev.local.json").write_text(
            json.dumps({"builder": {"allow_empty_diff": True}}),
            encoding="utf-8",
        )
        tid3 = self.orch.init_task(name="Allowed empty diff", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid3, PLAN_PY)
        exec3 = self.orch.execute_round(tid3)
        self.assertTrue(exec3["ok"])
        self.assertEqual(exec3["state"]["status"], STATE_VERIFYING)

    def test_29_plan_scope_auto_promotion_and_hardened_builder_prompt(self) -> None:
        from codex_dev.models import assess_plan_complexity

        repo = _create_python_repo(self.tmp_path / "scope_promo_repo")
        large_plan = """# Full-stack vertical slice

## Goal
Add standalone documents with migration, API, and integration tests.

## Target Files
- `migrations/00005_create_documents.sql`
- `internal/config/config.go`
- `internal/domain/document.go`
- `internal/repository/document.go`
- `internal/service/document.go`
- `internal/service/document_test.go`
- `internal/handler/document.go`
- `internal/handler/document_test.go`
- `internal/integration/document_integration_test.go`

## Acceptance Criteria
1. CRUD works for standalone documents.
2. Optimistic concurrency rejects stale versions.

## Verification Commands
- `python3 -m unittest discover -v`
"""
        # 1) assess_plan_complexity detects >= 8 target files and cross-layer migration+source+tests
        comp, reasons = assess_plan_complexity(parse_plan_markdown(large_plan))
        self.assertEqual(comp, "high")
        self.assertGreaterEqual(len(reasons), 2)

        # 2) Auto-mode medium task gets promoted to high (gpt-6-luna -> gpt-6.2-sol, effort medium -> high) on save_plan
        rec_file = self.tmp_path / "scope_promo_rec.json"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec_file)
        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        tid = self.orch.init_task(name="Cross-layer feature", repo_path=repo, complexity="medium")["task"]["task_id"]
        plan_res = self.orch.save_plan(tid, large_plan)
        self.assertTrue(plan_res.get("plan_scope_promotion", {}).get("promoted"))
        mp = plan_res["state"]["model_policy"]
        self.assertEqual(mp["complexity"], "high")
        self.assertEqual(mp["scope_promoted_from"], "medium")
        self.assertEqual(mp["current_model"], "gpt-6.2-sol")
        self.assertEqual(mp["current_reasoning_effort"], "high")
        ev_types = [e.get("type") for e in self.orch.store.read_events(tid)]
        self.assertIn("plan_scope_promoted", ev_types)

        exec_res = self.orch.execute_round(tid)
        self.assertTrue(exec_res["ok"])
        rec = json.loads(rec_file.read_text(encoding="utf-8"))[0]
        self.assertEqual(rec["model"], "gpt-6.2-sol")
        # Slimmed Builder prompt prohibits early partial / zero-diff exits without legacy bloat
        self.assertIn("Complete the FULL implementation", rec["prompt"])
        self.assertIn("do NOT expand task scope or exit with partial/zero edits", rec["prompt"])

        # 3) Locked manual model is NEVER overridden by plan-scope promotion
        tid_locked = self.orch.init_task(
            name="Locked manual",
            repo_path=repo,
            model_mode="manual",
            model="gpt-6-luna",
            lock_model=True,
            complexity="low",
        )["task"]["task_id"]
        locked_res = self.orch.save_plan(tid_locked, large_plan)
        self.assertNotIn("plan_scope_promotion", locked_res)
        self.assertEqual(locked_res["state"]["model_policy"]["current_model"], "gpt-6-luna")

        # 4) Locked effort stays locked while auto model still promotes
        tid_eff_lock = self.orch.init_task(
            name="Auto model locked effort",
            repo_path=repo,
            complexity="medium",
            reasoning_effort="low",
            lock_effort=True,
        )["task"]["task_id"]
        eff_res = self.orch.save_plan(tid_eff_lock, large_plan)
        self.assertEqual(eff_res["state"]["model_policy"]["current_model"], "gpt-6.2-sol")
        self.assertEqual(eff_res["state"]["model_policy"]["current_reasoning_effort"], "low")

        # 5) Network-enabled sandbox prompt explicitly declares enabled network access and completion status
        net_prompt = build_codex_prompt(
            task_name="Net sandbox",
            plan_text=PLAN_PY,
            feedback_text=None,
            repair_round=0,
            worktree_path=self.tmp_path,
            builder_network_access=True,
        )
        self.assertIn("Network access: enabled", net_prompt)
        self.assertIn("ready_for_verify", net_prompt)

    def test_30_structured_skip_detection_tri_state_observability_and_changed_test_guard(self) -> None:
        from codex_dev.verifier import (
            find_skipped_changed_tests,
            instrument_verify_command,
            parse_go_test_json,
            parse_js_test_json,
            parse_junit_xml,
        )

        # 1) Command instrumentation for Go, pytest, Jest, Vitest, and safe opt-out on shell chains / non-tests
        rdir = self.tmp_path / "struct_reports"
        rdir.mkdir(parents=True)
        go_inst = instrument_verify_command("go test -count=1 -race ./...", rdir, 1)
        self.assertEqual(go_inst["adapter"], "go_json")
        self.assertEqual(go_inst["executed_command"], "go test -json -count=1 -race ./...")
        self.assertTrue(go_inst["is_test_command"])

        go_compile = instrument_verify_command("go test -c ./...", rdir, 1)
        self.assertIsNone(go_compile["adapter"])

        py_inst = instrument_verify_command("python3 -m pytest -q", rdir, 2)
        self.assertEqual(py_inst["adapter"], "junit_xml")
        self.assertIn("--junitxml=", py_inst["executed_command"])

        jest_inst = instrument_verify_command("npx jest --no-cache", rdir, 3)
        self.assertEqual(jest_inst["adapter"], "js_json")
        self.assertIn("--json --outputFile=", jest_inst["executed_command"])

        vitest_inst = instrument_verify_command("npx vitest run", rdir, 4)
        self.assertEqual(vitest_inst["adapter"], "js_json")
        self.assertIn("--reporter=json --outputFile=", vitest_inst["executed_command"])

        chain_inst = instrument_verify_command("go test ./... && echo done", rdir, 5)
        self.assertIsNone(chain_inst["adapter"])
        self.assertTrue(chain_inst["is_test_command"])

        vet_inst = instrument_verify_command("go vet ./...", rdir, 6)
        self.assertIsNone(vet_inst["adapter"])
        self.assertFalse(vet_inst["is_test_command"])

        # 2) Structured parsers: Go -json (catches skips even without -v), JUnit XML, Jest/Vitest JSON
        go_json_out = "\n".join(
            [
                json.dumps({"Action": "run", "Package": "demo/pkg", "Test": "TestFast"}),
                json.dumps({"Action": "pass", "Package": "demo/pkg", "Test": "TestFast"}),
                json.dumps({"Action": "run", "Package": "demo/pkg", "Test": "TestLiveDB"}),
                json.dumps({"Action": "output", "Package": "demo/pkg", "Test": "TestLiveDB", "Output": "    db_test.go:12: TEST_DATABASE_URL is unset\n"}),
                json.dumps({"Action": "skip", "Package": "demo/pkg", "Test": "TestLiveDB"}),
                json.dumps({"Action": "output", "Package": "demo/pkg", "Output": "ok  \tdemo/pkg\t0.01s\n"}),
                json.dumps({"Action": "pass", "Package": "demo/pkg"}),
            ]
        )
        go_parsed = parse_go_test_json(go_json_out)
        self.assertIsNotNone(go_parsed)
        assert go_parsed is not None
        self.assertEqual(go_parsed["skip_detection"], "structured")
        self.assertEqual(go_parsed["skipped_count"], 1)
        self.assertEqual(go_parsed["skipped_tests"], ["TestLiveDB"])
        self.assertIn("TEST_DATABASE_URL is unset", go_parsed["skipped_test_details"][0]["reason"])
        self.assertEqual(go_parsed["executed_tests"], 2)

        junit_file = rdir / "sample.xml"
        junit_file.write_text(
            '<testsuite tests="2" skipped="1">'
            '<testcase classname="tests.test_api" name="test_ok"/>'
            '<testcase classname="tests.test_api" name="test_pg"><skipped message="no postgres"/></testcase>'
            "</testsuite>\n",
            encoding="utf-8",
        )
        junit_parsed = parse_junit_xml(junit_file)
        assert junit_parsed is not None
        self.assertEqual(junit_parsed["skipped_count"], 1)
        self.assertEqual(junit_parsed["skipped_tests"], ["tests.test_api::test_pg"])
        self.assertEqual(junit_parsed["skipped_test_details"][0]["reason"], "no postgres")

        js_file = rdir / "jest.json"
        js_file.write_text(
            json.dumps(
                {
                    "testResults": [
                        {
                            "name": "app.test.ts",
                            "assertionResults": [
                                {"fullName": "app works", "status": "passed"},
                                {"fullName": "app needs redis", "status": "pending"},
                            ],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        js_parsed = parse_js_test_json(js_file)
        assert js_parsed is not None
        self.assertEqual(js_parsed["skipped_count"], 1)
        self.assertEqual(js_parsed["skipped_tests"], ["app needs redis"])

        # 3) Tri-state observability: opaque test command reports unobservable + skipped_tests_total=None (NOT fake 0)
        repo = _create_python_repo(self.tmp_path / "tri_state_repo")
        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        tid = self.orch.init_task(name="Opaque test skip observability", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        self.orch.execute_round(tid)
        ver_unobs = self.orch.verify_task(
            tid,
            verify_commands=["make test || true && python3 -c \"print('opaque ok')\""],
        )
        self.assertTrue(ver_unobs["ok"])
        rep_u = ver_unobs["report"]
        self.assertEqual(rep_u["skip_detection"], "unobservable")
        self.assertIsNone(rep_u["skipped_tests_total"])
        self.assertIsNone(ver_unobs["state"]["verification_summary"]["skipped_tests_total"])
        self.assertEqual(ver_unobs["state"]["verification_summary"]["skip_detection"], "unobservable")
        warn_codes = [w["code"] for w in rep_u["diff_audit"]["warnings"]]
        self.assertIn("unobservable_skips", warn_codes)

        # 4) Changed-test skip guard: skipping a newly modified/added test BLOCKS verification,
        #    while skipping an untouched test only emits a non-blocking warning.
        wt_sample = self.tmp_path / "changed_guard_wt"
        wt_sample.mkdir()
        (wt_sample / "doc_test.go").write_text(
            "package doc\nimport \"testing\"\nfunc TestNewDocFeature(t *testing.T) {}\n",
            encoding="utf-8",
        )
        matched_changed, _ = find_skipped_changed_tests(wt_sample, ["doc_test.go"], ["TestNewDocFeature/sub", "TestOtherUntouched"])
        self.assertEqual(matched_changed, ["TestNewDocFeature/sub"])

        # End-to-end changed-test skip blocking on real repo
        repo_guard = _create_python_repo(self.tmp_path / "changed_skip_repo")
        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        tid_g = self.orch.init_task(name="Changed test skipped guard", repo_path=repo_guard)["task"]["task_id"]
        self.orch.save_plan(tid_g, PLAN_PY)
        self.orch.execute_round(tid_g)
        wt_g = Path(self.orch.store.load_task_meta(tid_g)["worktree_path"])
        # Add a new test file in worktree that skips when MISSING_ENV is unset (without literal @unittest.skip weakening)
        (wt_g / "test_new_feature.py").write_text(
            "import os, unittest\n\n"
            "class TestNewFeature(unittest.TestCase):\n"
            "    def test_requires_env(self):\n"
            "        if not os.environ.get('REQUIRED_ENV_FOR_NEW_TEST'):\n"
            "            raise unittest.SkipTest('missing env')\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        ver_g = self.orch.verify_task(tid_g, verify_commands=["python3 -m unittest discover -v"])
        self.assertFalse(ver_g["ok"])
        self.assertEqual(ver_g["next_action"], "repair_available")
        block_codes = [b["code"] for b in ver_g["report"]["diff_audit"]["blocking_issues"]]
        self.assertIn("changed_tests_skipped", block_codes)

    def test_31_pre_builder_prepare_gate_and_baseline_empty_diff_guard(self) -> None:
        repo = _create_python_repo(self.tmp_path / "pre_prep_gate_repo")
        rec_file = self.tmp_path / "pre_prep_rec.json"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec_file)

        plan_with_env = (
            PLAN_PY
            + "\n## Environment Requirements\n"
            + "- Python 3.11+ standard library (`unittest`)\n"
            + "- Pre-staged marker `env_ready.txt` before Builder starts\n"
            + "\n## Builder Checks\n"
            + "- `pytest -q`\n"
        )
        parsed = parse_plan_markdown(plan_with_env)
        self.assertEqual(len(parsed["environment_requirements"]), 2)
        self.assertIn("Python 3.11+ standard library", parsed["environment_requirements"][0])

        # 1) Missing Codex binary fails pre-Builder readiness gate BEFORE Builder is invoked
        (repo / ".codex-dev.local.json").write_text(
            json.dumps({"codex_binary": "/nonexistent/codex-missing-bin"}),
            encoding="utf-8",
        )
        tid_missing_bin = self.orch.init_task(name="Missing codex bin gate", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid_missing_bin, plan_with_env)
        miss_res = self.orch.run_round(tid_missing_bin)
        self.assertFalse(miss_res["ok"])
        self.assertEqual(miss_res["stage"], "prepare")
        self.assertEqual(miss_res["next_action"], "blocked_dependency_prepare")
        self.assertEqual(miss_res["state"]["execution_attempts"], 0)
        self.assertFalse(rec_file.exists())
        (repo / ".codex-dev.local.json").unlink()

        # 2) Pre-prepare touching files before Builder runs does NOT let a zero-edit Builder sneak past empty_diff
        os.environ["MOCK_CODEX_SCENARIO"] = "empty_diff_completed"
        tid_noop = self.orch.init_task(
            name="Pre-prepare baseline empty diff guard",
            repo_path=repo,
            prepare_commands=["python3 -c \"open('env_ready.txt', 'w').write('ready\\n')\""],
        )["task"]["task_id"]
        plan_res = self.orch.save_plan(tid_noop, plan_with_env)
        self.assertEqual(len(plan_res["contract"]["environment_requirements"]), 2)
        noop_res = self.orch.run_round(tid_noop)
        self.assertFalse(noop_res["ok"])
        self.assertEqual(noop_res["stage"], "execute")
        self.assertEqual(noop_res["next_action"], "repair_available")
        self.assertEqual(noop_res["state"]["failure_category"], "empty_diff")

        # 3) Builder Checks are passed verbatim without any automatic -skip / -k test filtering
        rec = json.loads(rec_file.read_text(encoding="utf-8"))[0]
        self.assertIn("- `pytest -q`", rec["prompt"])
        self.assertNotIn("-k 'not", rec["prompt"])
        self.assertNotIn("OFFLINE SANDBOX DEPENDENCY NOTICE", rec["prompt"])

    def test_32_failed_verify_full_logs_and_failure_context_excerpt(self) -> None:
        from codex_dev.verifier import extract_failure_excerpt

        # 1) Unit test: failure signal buried before huge teardown/cleanup tail is preserved in excerpt
        teardown_noise = "\n".join(f"Container demo-service-{i} Removing" for i in range(250))
        noisy_stderr = (
            "Step 1: boot stack\n"
            "Step 2: check readiness\n"
            "Timed out waiting for readiness with Redis ok\n"
            "GET /readyz returned 503, expected 200\n"
            + teardown_noise
            + "\nNetwork demo_default Removed\n"
        )
        excerpt = extract_failure_excerpt(noisy_stderr, max_chars=1200)
        self.assertIn("Timed out waiting for readiness with Redis ok", excerpt)
        self.assertIn("GET /readyz returned 503, expected 200", excerpt)
        self.assertIn("truncated; see full log file", excerpt)
        self.assertIn("Network demo_default Removed", excerpt)

        # 2) End-to-end verification persists full logs under verify_logs/ and surfaces excerpt + log paths in FEEDBACK.md
        repo = _create_python_repo(self.tmp_path / "verify_logs_repo")
        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        tid = self.orch.init_task(name="Verify failure log persistence", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        self.orch.execute_round(tid)

        noisy_fail_cmd = (
            "python3 -c \""
            "import sys; "
            "print('setup ok'); "
            "print('Timed out waiting for readiness with Redis ok', file=sys.stderr); "
            "print('GET /api/v1/ping returned 503, expected 200', file=sys.stderr); "
            "print('\\n'.join(f'Container e2e-svc-{i} Removing' for i in range(300)), file=sys.stderr); "
            "sys.exit(1)\""
        )
        ver = self.orch.verify_task(tid, verify_commands=[noisy_fail_cmd])
        self.assertFalse(ver["ok"])
        self.assertEqual(ver["next_action"], "repair_available")
        chk = ver["report"]["checks"][0]
        self.assertTrue(chk.get("stderr_log_path"))
        self.assertTrue(chk.get("stdout_log_path"))
        stderr_log = Path(chk["stderr_log_path"])
        stdout_log = Path(chk["stdout_log_path"])
        self.assertTrue(stderr_log.is_file())
        self.assertTrue(stdout_log.is_file())
        self.assertIn("Timed out waiting for readiness with Redis ok", stderr_log.read_text(encoding="utf-8"))
        self.assertIn("Container e2e-svc-299 Removing", stderr_log.read_text(encoding="utf-8"))
        # Summary check exposes log path for failed checks
        sum_chk = ver["state"]["verification_summary"]["checks"][0]
        self.assertEqual(sum_chk.get("stderr_log_path"), str(stderr_log))
        # Auto-generated FEEDBACK.md preserves root cause + points to full log file
        fb = (self.orch.store.task_dir(tid) / "FEEDBACK.md").read_text(encoding="utf-8")
        self.assertIn("Timed out waiting for readiness with Redis ok", fb)
        self.assertIn("GET /api/v1/ping returned 503, expected 200", fb)
        self.assertIn(str(stderr_log), fb)

    def test_33_same_package_companion_audit_and_ack_warning(self) -> None:
        from codex_dev.verifier import audit_diff_integrity

        # 1) Slimmed Builder prompt removes shell `rm -f` / `tempfile` tool-specific special instructions
        prompt = build_codex_prompt(
            task_name="Slimmed prompt check",
            plan_text=PLAN_PY,
            feedback_text=None,
            repair_round=0,
            worktree_path=self.tmp_path,
        )
        self.assertNotIn("rm -f", prompt)
        self.assertNotIn("tempfile.TemporaryDirectory()", prompt)

        # 2) Same-package modified companion source file does not trigger noisy unexpected_files,
        #    while unrelated files, root siblings, new files, and undeclared test/config files still do.
        contract = {
            "target_files": [
                "internal/gitscan/remote_source.go",
                "calc.py",
            ]
        }
        diff_info = {
            "all_changed_files": [
                "internal/gitscan/remote_source.go",
                "internal/gitscan/git.go",           # same-package modified companion -> NOT unexpected
                "internal/gitscan/new_helper.go",    # newly added (not modified) -> still unexpected
                "internal/gitscan/git_test.go",      # undeclared test file -> still unexpected
                "other_root.py",                     # repo-root sibling -> still unexpected
                "internal/other/file.go",            # different package -> still unexpected
            ],
            "modified": [
                "internal/gitscan/remote_source.go",
                "internal/gitscan/git.go",
                "internal/gitscan/git_test.go",
                "other_root.py",
                "internal/other/file.go",
            ],
            "deleted": [],
            "full_diff": "",
        }
        audit = audit_diff_integrity(diff_info, contract)
        self.assertEqual(audit["same_package_companions"], ["internal/gitscan/git.go"])
        self.assertEqual(
            audit["unexpected_files"],
            [
                "internal/gitscan/new_helper.go",
                "internal/gitscan/git_test.go",
                "other_root.py",
                "internal/other/file.go",
            ],
        )

        # 3) Reviewer --ack-warning persists acknowledged warnings across review, state, and execution log
        repo = _create_python_repo(self.tmp_path / "ack_warn_repo")
        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        tid = self.orch.init_task(name="Review ack warning", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        self.orch.run_round(tid)
        ack_msg = "skipped_tests: 4 pre-existing live scanner tests require external repo env vars"
        rev = self.orch.record_review(
            tid,
            verdict="approve",
            summary="Approved with acknowledged pre-existing skips.",
            acknowledged_warnings=[ack_msg],
        )
        self.assertTrue(rev["ok"])
        self.assertEqual(rev["review"]["acknowledged_warnings"], [ack_msg])
        self.assertEqual(rev["state"]["verification_summary"]["acknowledged_warnings"], [ack_msg])
        exec_log = (self.orch.store.task_dir(tid) / "EXECUTION_LOG.md").read_text(encoding="utf-8")
        self.assertIn("Acknowledged Warnings", exec_log)
        self.assertIn(ack_msg, exec_log)

    def test_34_environment_exception_single_retry_escalation_and_antigravity_recovery(self) -> None:
        repo = _create_python_repo(self.tmp_path / "env_retry_repo")

        # 1) Transient sandbox permission error recovers on the 1 automatic env retry:
        #    - NO model escalation (stays gpt-6-luna in auto mode!)
        #    - NO effort escalation (stays low!)
        #    - NO permission expansion (stays workspace-write, network_access=False)
        #    - Worktree edits from Attempt 1 preserved
        #    - First failure concrete error injected into retry prompt
        #    - repair_round remains 0 (code repair quota untouched!)
        rec_a = self.tmp_path / "env_retry_success_rec.json"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec_a)
        os.environ["MOCK_CODEX_SCENARIO"] = "env_perm_once_then_success"
        tid_a = self.orch.init_task(name="Env retry succeeds once", repo_path=repo, complexity="low")["task"]["task_id"]
        self.orch.save_plan(tid_a, PLAN_PY)
        res_a = self.orch.run_round(tid_a)
        self.assertTrue(res_a["ok"])
        self.assertEqual(res_a["next_action"], "review_required")
        st_a = res_a["state"]
        self.assertEqual(st_a["status"], STATE_REVIEWING)
        self.assertEqual(st_a["env_retry_count"], 1)
        self.assertEqual(st_a["repair_round"], 0)
        self.assertEqual(st_a["execution_attempts"], 2)
        self.assertEqual(st_a["model_policy"]["current_model"], "gpt-6-luna")
        self.assertEqual(st_a["model_policy"]["current_reasoning_effort"], "low")

        calls_a = json.loads(rec_a.read_text(encoding="utf-8"))
        self.assertEqual(len(calls_a), 2)
        self.assertEqual([c["model"] for c in calls_a], ["gpt-6-luna", "gpt-6-luna"])
        self.assertEqual([c["sandbox"] for c in calls_a], ["workspace-write", "workspace-write"])
        self.assertFalse(calls_a[0]["has_env_retry"])
        self.assertTrue(calls_a[1]["has_env_retry"])
        self.assertIn("listen tcp 127.0.0.1:0: bind: operation not permitted", calls_a[1]["prompt"])
        self.assertIn("draft_progress.txt", calls_a[1]["prompt"])
        for c in calls_a:
            self.assertNotIn("sandbox_workspace_write.network_access=true", c["configs"])

        # 2) Persistent missing dependency exhausts the 1 env retry -> BLOCKED (blocked_environment),
        #    persists ENVIRONMENT_REPORT.json + both attempt JSONLs + EXECUTION_LOG.md, preserves worktree,
        #    keeps repair_round=0; then Antigravity prepares the dependency and resumes cleanly!
        rec_b = self.tmp_path / "env_retry_blocked_rec.json"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec_b)
        os.environ["MOCK_CODEX_SCENARIO"] = "env_missing_dep_until_prepared"
        tid_b = self.orch.init_task(name="Env retry exhausted then resolved", repo_path=repo, complexity="low")["task"]["task_id"]
        self.orch.save_plan(tid_b, PLAN_PY)
        res_b = self.orch.run_round(tid_b)
        self.assertFalse(res_b["ok"])
        self.assertEqual(res_b["stage"], "execute")
        self.assertEqual(res_b["next_action"], "blocked_environment")
        st_b = res_b["state"]
        self.assertEqual(st_b["status"], STATE_BLOCKED)
        self.assertEqual(st_b["failure_category"], "environment_failure")
        self.assertEqual(st_b["env_retry_count"], 1)
        self.assertEqual(st_b["repair_round"], 0)
        self.assertEqual(st_b["execution_attempts"], 2)

        tdir_b = self.orch.store.task_dir(tid_b)
        wt_b = Path(self.orch.store.load_task_meta(tid_b)["worktree_path"])
        self.assertTrue((wt_b / "calc.py").is_file())
        self.assertTrue((tdir_b / "ENVIRONMENT_REPORT.json").is_file())
        self.assertTrue((tdir_b / "codex_round_0_attempt_1.jsonl").is_file())
        self.assertTrue((tdir_b / "codex_round_0_attempt_2.jsonl").is_file())
        env_rep = json.loads((tdir_b / "ENVIRONMENT_REPORT.json").read_text(encoding="utf-8"))
        self.assertEqual(env_rep["kind"], "missing_dependency")
        self.assertFalse(env_rep["repair_round_consumed"])
        self.assertFalse(env_rep["model_escalated"])
        self.assertFalse(env_rep["permission_expanded"])
        self.assertTrue(env_rep["worktree_preserved"])
        self.assertIn("calc.py", env_rep["files_changed"])
        status_snap = self.orch.get_status(tid_b)
        self.assertIsNotNone(status_snap["environment_report"])

        # Antigravity resolves the missing dependency on host via prepare_task -> unblocks and resets env_retry_count
        prep_fix = self.orch.prepare_task(
            tid_b,
            prepare_commands=["python3 -c \"open('dep_ready.marker', 'w').write('ok\\n')\""],
        )
        self.assertTrue(prep_fix["ok"])
        self.assertEqual(prep_fix["state"]["status"], STATE_PLANNED)
        self.assertEqual(prep_fix["state"]["env_retry_count"], 0)
        self.assertEqual(prep_fix["state"]["repair_round"], 0)

        res_b_resumed = self.orch.run_round(tid_b)
        self.assertTrue(res_b_resumed["ok"])
        self.assertEqual(res_b_resumed["next_action"], "review_required")
        self.assertEqual(res_b_resumed["state"]["repair_round"], 0)

        # 3) Non-zero CLI exit with sandbox-exec EPERM stderr signature also classifies as environment_failure (max 1 retry)
        os.environ["MOCK_CODEX_SCENARIO"] = "env_stderr_eperm_crash"
        tid_c = self.orch.init_task(name="Stderr EPERM signature", repo_path=repo, complexity="low")["task"]["task_id"]
        self.orch.save_plan(tid_c, PLAN_PY)
        res_c = self.orch.run_round(tid_c)
        self.assertFalse(res_c["ok"])
        self.assertEqual(res_c["next_action"], "blocked_environment")
        self.assertEqual(res_c["state"]["failure_category"], "environment_failure")
        self.assertEqual(res_c["state"]["env_retry_count"], 1)
        self.assertEqual(res_c["state"]["repair_round"], 0)
        self.assertEqual(res_c["environment_report"]["kind"], "permission_denied")

    def test_35_vitest_skip_detection_ts_changed_test_guard_and_node_lockfiles(self) -> None:
        from codex_dev.verifier import (
            _has_observable_test_summary,
            audit_diff_integrity,
            detect_skipped_tests,
            find_skipped_changed_tests,
        )

        # 1) Vitest passing summary is observable with zero skips (no false unobservable_skips warning)
        vitest_pass = " Test Files  2 passed (2)\n      Tests  21 passed (21)\n"
        self.assertTrue(_has_observable_test_summary(vitest_pass))
        self.assertEqual(detect_skipped_tests(vitest_pass), {"skipped_count": 0, "skipped_tests": []})

        # 2) Vitest skipped output extracts exact skipped test name and count
        vitest_skip = (
            " ✓ src/App.test.tsx (2 tests)\n"
            " ↓ renders search scope [skipped]\n"
            " Test Files  1 passed (1)\n"
            "      Tests  1 passed | 1 skipped (2)\n"
        )
        self.assertTrue(_has_observable_test_summary(vitest_skip))
        parsed = detect_skipped_tests(vitest_skip)
        self.assertEqual(parsed["skipped_count"], 1)
        self.assertEqual(parsed["skipped_tests"], ["renders search scope"])

        # 3) Changed JS/TS test extraction catches skipped modified frontend tests
        ts_wt = self.tmp_path / "ts_skip_wt"
        (ts_wt / "web" / "src").mkdir(parents=True)
        (ts_wt / "web" / "src" / "search.test.tsx").write_text(
            "import { it } from 'vitest'\n"
            "it.skip('renders search scope', () => {})\n"
            "test('loads projects', () => {})\n",
            encoding="utf-8",
        )
        matched, changed_files = find_skipped_changed_tests(
            ts_wt,
            ["web/src/search.test.tsx"],
            parsed["skipped_tests"],
        )
        self.assertEqual(matched, ["renders search scope"])
        self.assertEqual(changed_files, ["web/src/search.test.tsx"])

        # 4) Node sibling lockfiles are automatically allowed when package.json is targeted
        audit = audit_diff_integrity(
            {
                "all_changed_files": ["web/package.json", "web/package-lock.json", "package.json", "pnpm-lock.yaml"],
                "modified": ["web/package.json", "web/package-lock.json", "package.json", "pnpm-lock.yaml"],
                "deleted": [],
                "full_diff": "",
            },
            {"target_files": ["web/package.json", "package.json"]},
        )
        self.assertEqual(audit["unexpected_files"], [])

    def test_36_review_structured_evidence_persistence_and_cli(self) -> None:
        from codex_dev.cli import main as cli_main

        repo = _create_python_repo(self.tmp_path / "evidence_repo")
        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        tid = self.orch.init_task(name="Review evidence test", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)
        res = self.orch.run_round(tid)
        self.assertEqual(res["next_action"], "review_required")

        ev1 = "Browser E2E @ http://localhost:5173: 10/10 flows passed, 0 console errors."
        ev2 = "/tmp/screenshots/final_home.png"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                [
                    "--home",
                    str(self.home_dir),
                    "review",
                    "--task-id",
                    tid,
                    "--verdict",
                    "approve",
                    "--summary",
                    "Approved with browser E2E evidence.",
                    "--evidence",
                    ev1,
                    "--evidence",
                    ev2,
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["review"]["evidence"], [ev1, ev2])
        self.assertEqual(payload["state"]["latest_review"]["evidence"], [ev1, ev2])

        reviews_doc = json.loads((self.orch.store.task_dir(tid) / "reviews.json").read_text(encoding="utf-8"))
        self.assertEqual(reviews_doc[-1]["evidence"], [ev1, ev2])
        exec_log = (self.orch.store.task_dir(tid) / "EXECUTION_LOG.md").read_text(encoding="utf-8")
        self.assertIn("- Evidence:", exec_log)
        self.assertIn(ev1, exec_log)
        self.assertIn(ev2, exec_log)

    def test_37_upstream_connectivity_preflight_and_transport_fail_fast(self) -> None:
        import http.server
        import socket
        from codex_dev.codex_runner import (
            _has_fake_ip,
            is_upstream_transport_error,
            resolve_preflight_target_url,
        )

        # Unit check helper precedence and Fake-IP TUN detection
        self.assertTrue(_has_fake_ip(["198.18.0.55"]))
        self.assertFalse(_has_fake_ip(["127.0.0.1", "1.1.1.1"]))
        self.assertTrue(is_upstream_transport_error("Reconnecting... 2/5 (workspace routing discovery failed)"))
        self.assertFalse(is_upstream_transport_error("AssertionError: expected 12 got 7"))
        self.assertEqual(
            resolve_preflight_target_url({"preflight_url": "https://custom.example"}, {"OPENAI_BASE_URL": "https://env.example"}),
            "https://custom.example",
        )
        self.assertEqual(
            resolve_preflight_target_url({}, {"OPENAI_BASE_URL": "https://env.example/v1"}),
            "https://env.example/v1",
        )

        # Find an unused local TCP port (connection refused -> instant fail-fast)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            closed_port = s.getsockname()[1]

        repo = _create_python_repo(self.tmp_path / "preflight_repo")
        cfg_path = self.home_dir / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["builder"] = {
            "network_access": False,
            "allow_empty_diff": False,
            "preflight_connectivity": True,
            "preflight_timeout_sec": 2,
            "preflight_url": f"http://127.0.0.1:{closed_port}",
            "max_consecutive_transport_errors": 3,
        }
        atomic_write_json(cfg_path, cfg)

        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        tid = self.orch.init_task(name="Preflight connectivity test", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        # 1. Round 0 preflight fails fast before Builder ever spawns
        t0 = time.monotonic()
        res_fail = self.orch.run_round(tid)
        elapsed_fail = time.monotonic() - t0
        self.assertLess(elapsed_fail, 3.0)
        self.assertFalse(res_fail["ok"])
        self.assertEqual(res_fail["stage"], "preflight")
        self.assertEqual(res_fail["next_action"], "blocked_connectivity")
        self.assertIsNone(res_fail["execution"])
        self.assertEqual(res_fail["state"]["status"], STATE_BLOCKED)
        self.assertEqual(res_fail["state"]["failure_category"], "upstream_connectivity_failure")
        self.assertTrue(res_fail["state"]["env_prepared"])
        self.assertEqual(res_fail["state"]["execution_attempts"], 0)
        self.assertEqual(res_fail["state"]["repair_round"], 0)
        self.assertEqual(res_fail["state"]["env_retry_count"], 0)

        status_blocked = self.orch.get_status(tid)
        self.assertIsNotNone(status_blocked["preflight_report"])
        self.assertFalse(status_blocked["preflight_report"]["ok"])
        self.assertEqual(status_blocked["preflight_report"]["port"], closed_port)

        # 2. Bring up a reachable local HTTP server -> resume succeeds without model escalation
        class _QuietHandler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self) -> None:
                self.send_response(200)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        srv_port = server.server_address[1]
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        try:
            cfg["builder"]["preflight_url"] = f"http://127.0.0.1:{srv_port}"
            atomic_write_json(cfg_path, cfg)

            res_ok = self.orch.run_round(tid)
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["next_action"], "review_required")
            self.assertEqual(res_ok["state"]["execution_attempts"], 1)
            self.assertEqual(res_ok["state"]["repair_round"], 0)
            self.assertEqual(res_ok["state"]["model_policy"]["current_model"], "gpt-6-luna")

            # 3. Trigger Repair Round 1 while env_prepared is already True, then drop connectivity -> preflight catches it again!
            rev = self.orch.record_review(
                tid,
                verdict="request_changes",
                summary="Simulate mid-task connectivity drop before repair round 1.",
                issues=["Re-verify connectivity preflight on repair round"],
            )
            self.assertEqual(rev["next_action"], "repair_available")
            self.assertEqual(rev["state"]["repair_round"], 1)
        finally:
            server.shutdown()
            server.server_close()
            srv_thread.join(timeout=2)

        res_repair_blocked = self.orch.run_round(tid)
        self.assertFalse(res_repair_blocked["ok"])
        self.assertEqual(res_repair_blocked["stage"], "preflight")
        self.assertEqual(res_repair_blocked["next_action"], "blocked_connectivity")
        self.assertEqual(res_repair_blocked["state"]["status"], STATE_BLOCKED)
        self.assertEqual(res_repair_blocked["state"]["failure_category"], "upstream_connectivity_failure")
        self.assertEqual(res_repair_blocked["state"]["execution_attempts"], 1)
        self.assertEqual(res_repair_blocked["state"]["repair_round"], 1)
        self.assertTrue(res_repair_blocked["state"]["env_prepared"])

        # 4. JSONL stream fail-fast guard: preflight passes, but Builder hits repeated upstream reconnect loop
        server2 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        srv2_port = server2.server_address[1]
        srv2_thread = threading.Thread(target=server2.serve_forever, daemon=True)
        srv2_thread.start()
        try:
            cfg["builder"]["preflight_url"] = f"http://127.0.0.1:{srv2_port}"
            atomic_write_json(cfg_path, cfg)

            os.environ["MOCK_CODEX_SCENARIO"] = "upstream_routing_loop"
            tid2 = self.orch.init_task(name="Stream transport fail-fast test", repo_path=repo)["task"]["task_id"]
            self.orch.save_plan(tid2, PLAN_PY)

            t1 = time.monotonic()
            res_stream = self.orch.run_round(tid2)
            elapsed_stream = time.monotonic() - t1
            self.assertLess(elapsed_stream, 5.0)
            self.assertFalse(res_stream["ok"])
            self.assertEqual(res_stream["stage"], "execute")
            self.assertEqual(res_stream["next_action"], "blocked_connectivity")
            self.assertEqual(res_stream["state"]["status"], STATE_BLOCKED)
            self.assertEqual(res_stream["state"]["failure_category"], "upstream_connectivity_failure")
            self.assertEqual(res_stream["state"]["repair_round"], 0)
            self.assertEqual(res_stream["state"]["env_retry_count"], 0)
        finally:
            server2.shutdown()
            server2.server_close()
            srv2_thread.join(timeout=2)

    def test_38_fine_grained_checkpoints_versioned_contract_and_controlled_rollback(self) -> None:
        repo = _create_python_repo(self.tmp_path / "cp_repo")
        (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        _git(repo, "add", ".gitignore")
        _git(repo, "commit", "-m", "add gitignore")

        os.environ["MOCK_CODEX_SCENARIO"] = "success"
        tid = self.orch.init_task(
            name="Checkpoints and rollback",
            repo_path=repo,
            prepare_commands=["python3 -c \"from pathlib import Path; Path('prepared.lock').write_text('lock\\n')\""],
        )["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        # Simulate ignored dependency cache directory in worktree that MUST survive rollback (`git clean -fd`, never `-fdx`)
        wt = Path(self.orch.store.load_task_meta(tid)["worktree_path"])
        (wt / "node_modules").mkdir(parents=True, exist_ok=True)
        (wt / "node_modules" / "pkg.txt").write_text("cached dep\n", encoding="utf-8")

        rr = self.orch.run_round(tid)
        self.assertTrue(rr["ok"])
        self.assertEqual(rr["state"]["status"], STATE_REVIEWING)

        cp_info = self.orch.list_checkpoints(tid)
        cps = cp_info["checkpoints"]
        self.assertEqual(len(cps), 2)
        self.assertEqual(cps[0]["checkpoint_id"], "cp-001")
        self.assertEqual(cps[0]["stage"], "post_prepare")
        self.assertEqual(cps[0]["verification_status"], "not_applicable")
        self.assertEqual(cps[1]["checkpoint_id"], "cp-002")
        self.assertEqual(cps[1]["stage"], "post_build")
        self.assertEqual(cps[1]["plan_version"], 1)
        self.assertEqual(cps[1]["verification_status"], "passed")
        self.assertTrue(cp_info["worktree_clean"])
        self.assertEqual(len(cp_info["plan_versions"]), 1)

        # Delta diff relative to cp-001 excludes prepare artifact and shows only Builder edits
        delta = self.orch.get_diff(tid, from_ref="cp-001", include_diff=False)
        self.assertNotIn("prepared.lock", delta["all_changed_files"])
        self.assertIn("calc.py", delta["all_changed_files"])

        # Add stray untracked non-ignored file, then roll back to cp-001
        (wt / "stray.tmp").write_text("junk\n", encoding="utf-8")
        rb = self.orch.rollback_task(tid, target_ref="cp-001", reason="Discard post_build edits")
        self.assertTrue(rb["ok"])
        self.assertTrue(rb["clean"])
        self.assertEqual(rb["rolled_back_checkpoints"], ["cp-002"])
        self.assertEqual(rb["current_head"], cps[0]["commit_sha"])
        # Stray file removed, prepared.lock preserved, ignored node_modules preserved!
        self.assertFalse((wt / "stray.tmp").exists())
        self.assertTrue((wt / "prepared.lock").is_file())
        self.assertTrue((wt / "node_modules" / "pkg.txt").is_file())
        cps_after = self.orch.list_checkpoints(tid)["checkpoints"]
        self.assertEqual(cps_after[0]["status"], "active")
        self.assertEqual(cps_after[1]["status"], "rolled_back")

    def test_build_commits_layers_and_rolls_back_only_api(self) -> None:
        repo = _create_python_repo(self.tmp_path)
        os.environ["MOCK_CODEX_SCENARIO"] = "layered_build"
        record = self.tmp_path / "calls.json"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(record)
        tid = self.orch.init_task(name="Layered multiply", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY.replace("- `calc.py`", "- `data.py`\n- `service.py`\n- `calc.py`"))

        result = self.orch.run_round(tid)
        self.assertEqual(result["next_action"], "review_required")
        self.assertEqual(result["state"]["repair_round"], 0)
        usage = result["state"]["token_usage"]
        self.assertEqual(usage["total_tokens"], 3166)
        self.assertEqual(usage["cached_input_tokens"], 900)
        self.assertEqual(usage["session_high_water"]["mock-thread-001"]["total_tokens"], 3166)
        self.assertEqual(
            [entry["token_usage"]["total_tokens"] for entry in result["state"]["model_history"]],
            [1550, 200, 1416],
        )
        calls = json.loads(record.read_text(encoding="utf-8"))
        self.assertIn("build_checkpoint", calls[0]["prompt"])
        self.assertEqual([c["subcommand"] for c in calls], ["exec", "resume", "resume"])
        cps = self.orch.list_checkpoints(tid)["checkpoints"]
        self.assertEqual([cp["stage"] for cp in cps], ["build_unit", "build_unit", "post_build"])
        self.assertEqual([cp["verification_status"] for cp in cps], ["unverified", "unverified", "passed"])
        wt = Path(self.orch.store.load_task_meta(tid)["worktree_path"])
        parent = _git(repo, "rev-parse", "HEAD")
        for cp, file in zip(cps, ["data.py", "service.py", "calc.py"]):
            self.assertEqual(cp["parent_sha"], parent)
            self.assertEqual(_git(wt, "diff", "--name-only", parent, cp["commit_sha"]), file)
            parent = cp["commit_sha"]
        rb = self.orch.rollback_task(tid, target_ref=cps[1]["checkpoint_id"])
        self.assertTrue(rb["clean"])
        self.assertEqual(rb["rolled_back_checkpoints"], [cps[2]["checkpoint_id"]])
        self.assertTrue((wt / "data.py").exists())
        self.assertTrue((wt / "service.py").exists())
        self.assertEqual((wt / "calc.py").read_bytes(), (repo / "calc.py").read_bytes())
        self.assertEqual(rb["state"]["status"], STATE_REVISING)
        self.assertEqual(rb["state"]["phases"]["verify"], "pending")
        self.assertIsNone(self.orch.get_status(tid)["verification"])
        rebuilt = self.orch.run_round(tid)
        self.assertEqual(rebuilt["next_action"], "review_required")
        self.assertEqual(rebuilt["execution"]["checkpoint"]["parent_sha"], cps[1]["commit_sha"])
        self.assertEqual(rebuilt["execution"]["checkpoint"]["files_changed"], ["calc.py"])

    def test_build_keeps_completed_unit_on_failed_or_empty_continuation(self) -> None:
        for scenario in ("layered_build_crash", "layered_build_empty", "layered_build_missing_result"):
            with self.subTest(scenario=scenario):
                repo = _create_python_repo(self.tmp_path / scenario)
                os.environ["MOCK_CODEX_SCENARIO"] = scenario
                tid = self.orch.init_task(name="Interrupted build", repo_path=repo)["task"]["task_id"]
                self.orch.save_plan(tid, PLAN_PY)
                result = self.orch.run_round(tid)
                self.assertFalse(result["ok"])
                self.assertIsNone(result["verification"])
                cps = self.orch.list_checkpoints(tid)["checkpoints"]
                self.assertEqual([cp["files_changed"] for cp in cps], [["data.py"]])
                self.assertEqual(cps[0]["verification_status"], "unverified")
                if scenario == "layered_build_missing_result":
                    self.assertEqual(result["state"]["failure_category"], "invalid_builder_result")
                    self.assertEqual(result["state"]["quotas"]["verify_repair_count"], 0)

    def test_39_verify_repair_2_round_resume_then_escalate_new_session(self) -> None:
        repo = _create_python_repo(self.tmp_path / "vr_3round_repo")
        rec = self.tmp_path / "vr_3round_record.json"
        os.environ["MOCK_CODEX_SCENARIO"] = "verify_repair_3_rounds"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec)

        tid = self.orch.init_task(
            name="Verify repair 3 rounds",
            repo_path=repo,
            complexity="low",  # initial: gpt-6-luna, effort=low
            max_verify_repairs=4,
        )["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        # Round 0 (Build): new session, gpt-6-luna, effort=low -> verify fails
        r0 = self.orch.run_round(tid)
        self.assertFalse(r0["ok"])
        self.assertEqual(r0["next_action"], "repair_available")
        self.assertEqual(r0["state"]["next_execution_mode"], "verify_repair")
        self.assertEqual(r0["state"]["verify_repair_streak"], 1)

        # Round 1 (Verify Repair #1): RESUME explicit SESSION_ID, SAME model, SAME effort (low)
        r1 = self.orch.run_round(tid)
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["state"]["verify_repair_streak"], 2)

        # Round 2 (Verify Repair #2): RESUME explicit SESSION_ID, SAME model, ESCALATED effort (low -> medium)
        r2 = self.orch.run_round(tid)
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["state"]["verify_repair_streak"], 3)

        # Round 3 (Verify Repair #3): FRESH session ('exec') + ESCALATED model (gpt-6-luna -> gpt-6.2-sol) -> passes!
        r3 = self.orch.run_round(tid)
        self.assertTrue(r3["ok"])
        self.assertEqual(r3["state"]["status"], STATE_REVIEWING)
        self.assertEqual(r3["state"]["verify_repair_streak"], 0)

        calls = json.loads(rec.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 4)
        # Call 0: Build
        self.assertEqual(calls[0]["subcommand"], "exec")
        self.assertEqual(calls[0]["model"], "gpt-6-luna")
        self.assertEqual(calls[0]["reasoning_effort"], "low")
        self.assertTrue(calls[0]["has_full_plan"])
        # Call 1: Verify Repair R1 (resume, same model, same effort, NO full plan, double-locked sandbox!)
        self.assertEqual(calls[1]["subcommand"], "resume")
        self.assertEqual(calls[1]["session_id"], "mock-thread-001")
        self.assertEqual(calls[1]["model"], "gpt-6-luna")
        self.assertEqual(calls[1]["reasoning_effort"], "low")
        self.assertFalse(calls[1]["has_full_plan"])
        self.assertEqual(calls[1]["sandbox"], "workspace-write")
        self.assertIn('sandbox_mode="workspace-write"', calls[1]["configs"])
        self.assertIn("sandbox_workspace_write.network_access=false", calls[1]["configs"])
        # Call 2: Verify Repair R2 (resume, same model, effort escalated low -> medium)
        self.assertEqual(calls[2]["subcommand"], "resume")
        self.assertEqual(calls[2]["session_id"], "mock-thread-001")
        self.assertEqual(calls[2]["model"], "gpt-6-luna")
        self.assertEqual(calls[2]["reasoning_effort"], "medium")
        self.assertFalse(calls[2]["has_full_plan"])
        # Call 3: Verify Repair R3 (new session, model escalated gpt-6-luna -> gpt-6.2-sol, full plan restored)
        self.assertEqual(calls[3]["subcommand"], "exec")
        self.assertIsNone(calls[3]["session_id"])
        self.assertEqual(calls[3]["model"], "gpt-6.2-sol")
        self.assertTrue(calls[3]["has_full_plan"])

    def test_40_resume_startup_failure_deterministic_fallback_to_new_session(self) -> None:
        repo = _create_python_repo(self.tmp_path / "resume_fb_repo")
        rec = self.tmp_path / "resume_fb_record.json"
        os.environ["MOCK_CODEX_SCENARIO"] = "resume_corrupt_fallback"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec)

        tid = self.orch.init_task(name="Resume fallback test", repo_path=repo, complexity="low")["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        r0 = self.orch.run_round(tid)
        self.assertFalse(r0["ok"])

        # Round 1 attempts resume -> mock fails with "session not found" -> Runner falls back to fresh exec cleanly!
        r1 = self.orch.run_round(tid)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["state"]["status"], STATE_REVIEWING)
        self.assertEqual(r1["state"]["session_strategy"], "resume_fallback_new")

        calls = json.loads(rec.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0]["subcommand"], "exec")
        self.assertEqual(calls[1]["subcommand"], "resume")
        self.assertEqual(calls[2]["subcommand"], "exec")
        self.assertTrue(calls[2]["has_full_plan"])
        ev_types = [e.get("type") for e in self.orch.store.read_events(tid)]
        self.assertIn("codex_resume_fallback", ev_types)

    def test_41_review_repair_fresh_session_slim_context_and_clean_completion(self) -> None:
        repo = _create_python_repo(self.tmp_path / "rev_rep_repo")
        rec = self.tmp_path / "rev_rep_record.json"
        os.environ["MOCK_CODEX_SCENARIO"] = "review_repair_then_pass"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec)

        plan_with_oos = PLAN_PY + "\n## Out of Scope\n- Do not modify test_calc.py or README files.\n"
        tid = self.orch.init_task(name="Review repair slim context", repo_path=repo, complexity="medium")["task"]["task_id"]
        self.orch.save_plan(tid, plan_with_oos)

        r0 = self.orch.run_round(tid)
        self.assertTrue(r0["ok"])
        self.assertEqual(r0["state"]["status"], STATE_REVIEWING)

        # Reviewer requests changes with structured pinpointing
        rev_rc = self.orch.record_review(
            tid,
            verdict="request_changes",
            summary="Missing docstring on multiply()",
            issues=["calc.py:multiply — Add concise docstring explaining integer multiplication."],
            feedback="Do not alter add() or test_calc.py.",
        )
        self.assertFalse(rev_rc["ok"])
        self.assertEqual(rev_rc["state"]["next_execution_mode"], "review_repair")
        self.assertIsNone(rev_rc["state"]["active_session"])
        self.assertEqual(rev_rc["state"]["quotas"]["review_repair_count"], 1)

        r1 = self.orch.run_round(tid)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["state"]["status"], STATE_REVIEWING)

        calls = json.loads(rec.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        # Review Repair MUST be a fresh session WITHOUT full PLAN, WITH essential constraints + feedback + pointers!
        rev_call = calls[1]
        self.assertEqual(rev_call["subcommand"], "exec")
        self.assertIsNone(rev_call["session_id"])
        self.assertFalse(rev_call["has_full_plan"])
        self.assertTrue(rev_call["has_review_feedback"])
        self.assertIn("=== ESSENTIAL CONSTRAINTS (SLIM CONTRACT) ===", rev_call["prompt"])
        self.assertIn("Out of Scope", rev_call["prompt"])
        self.assertIn("=== LIGHTWEIGHT POINTERS ===", rev_call["prompt"])
        self.assertIn("cp-001", rev_call["prompt"])
        self.assertIn("Missing docstring on multiply()", rev_call["prompt"])

        # Approve -> COMPLETED with clean worktree and approved checkpoint
        rev_ok = self.orch.record_review(tid, verdict="approve", summary="Docstring added cleanly.")
        self.assertTrue(rev_ok["ok"])
        self.assertEqual(rev_ok["next_action"], "completed")
        self.assertTrue(rev_ok["worktree_clean"])
        cps = self.orch.list_checkpoints(tid)["checkpoints"]
        self.assertEqual(len(cps), 2)
        self.assertEqual(cps[1]["stage"], "post_review_repair")
        self.assertEqual(cps[1]["review_status"], "approved")

    def test_42_plan_challenge_invalid_rejected_and_valid_replan_with_rollback(self) -> None:
        repo = _create_python_repo(self.tmp_path / "replan_repo")
        rec = self.tmp_path / "replan_record.json"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec)

        # 1) Invalid plan_challenge (empty evidence) rejected deterministically without burning Replan quota
        os.environ["MOCK_CODEX_SCENARIO"] = "plan_challenge_no_evidence"
        tid_inv = self.orch.init_task(name="Invalid challenge test", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid_inv, PLAN_PY)
        c0 = self.orch.run_round(tid_inv)
        self.assertFalse(c0["ok"])
        self.assertEqual(c0["next_action"], "challenge_rejected_retry")
        self.assertEqual(c0["state"]["quotas"]["replan_count"], 0)
        c1 = self.orch.run_round(tid_inv)
        self.assertTrue(c1["ok"])
        self.assertEqual(c1["state"]["status"], STATE_REVIEWING)

        # 2) Valid plan_challenge -> Planner rejects (Replan quota stays 0) -> Builder completes
        os.environ["MOCK_CODEX_SCENARIO"] = "plan_challenge_valid"
        tid_rej = self.orch.init_task(name="Reject challenge test", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid_rej, PLAN_PY)
        j0 = self.orch.run_round(tid_rej)
        self.assertFalse(j0["ok"])
        self.assertEqual(j0["next_action"], "plan_challenge_review")
        self.assertEqual(j0["state"]["status"], STATE_BLOCKED)
        self.assertEqual(j0["state"]["failure_category"], "plan_challenge_pending")
        self.assertIsNotNone(j0["plan_challenge"]["pre_replan_checkpoint_id"])

        rej_res = self.orch.resolve_plan_challenge(
            tid_rej,
            decision="reject",
            reason="PLAN already specifies multiply(a, b); implement as written.",
        )
        self.assertTrue(rej_res["ok"])
        self.assertEqual(rej_res["state"]["quotas"]["replan_count"], 0)
        j1 = self.orch.run_round(tid_rej)
        self.assertTrue(j1["ok"])
        self.assertEqual(j1["state"]["status"], STATE_REVIEWING)

        # 3) Valid plan_challenge -> Planner accepts with controlled rollback to base + PLAN v2 -> Replan completes!
        tid_acc = self.orch.init_task(name="Accept replan test", repo_path=repo)["task"]["task_id"]
        self.orch.save_plan(tid_acc, PLAN_PY)
        a0 = self.orch.run_round(tid_acc)
        self.assertEqual(a0["next_action"], "plan_challenge_review")
        wt_acc = Path(self.orch.store.load_task_meta(tid_acc)["worktree_path"])
        self.assertTrue((wt_acc / "draft_before_replan.txt").is_file())

        plan_v2 = PLAN_PY.replace("Implement multiply", "Implement multiply (v2 clarified)")
        acc_res = self.orch.resolve_plan_challenge(
            tid_acc,
            decision="accept",
            reason="Confirmed API alignment in test_calc.py; rolling back draft and locking PLAN v2.",
            plan_text=plan_v2,
            rollback_to="base",
        )
        self.assertTrue(acc_res["ok"])
        self.assertEqual(acc_res["contract"]["plan_version"], 2)
        self.assertEqual(acc_res["state"]["plan_version"], 2)
        self.assertEqual(acc_res["state"]["quotas"]["replan_count"], 1)
        self.assertEqual(acc_res["state"]["next_execution_mode"], "replan")
        self.assertFalse((wt_acc / "draft_before_replan.txt").exists())

        tdir_acc = self.orch.store.task_dir(tid_acc)
        self.assertTrue((tdir_acc / "PLAN.v1.md").is_file())
        self.assertTrue((tdir_acc / "PLAN.v2.md").is_file())
        self.assertTrue((tdir_acc / "contract.v1.json").is_file())
        self.assertTrue((tdir_acc / "contract.v2.json").is_file())

        a1 = self.orch.run_round(tid_acc)
        self.assertTrue(a1["ok"])
        self.assertEqual(a1["state"]["status"], STATE_REVIEWING)
        calls = json.loads(rec.read_text(encoding="utf-8"))
        replan_call = calls[-1]
        self.assertEqual(replan_call["subcommand"], "exec")
        self.assertTrue(replan_call["has_full_plan"])
        self.assertTrue(replan_call["has_retained_work"])
        cps_acc = self.orch.list_checkpoints(tid_acc)["checkpoints"]
        self.assertEqual(cps_acc[0]["status"], "rolled_back")
        self.assertEqual(cps_acc[-1]["plan_version"], 2)
        self.assertEqual(cps_acc[-1]["stage"], "post_replan")
        self.assertEqual(cps_acc[-1]["verification_status"], "passed")

    def test_43_retry_transient_mid_turn_resume_and_separated_quotas(self) -> None:
        repo = _create_python_repo(self.tmp_path / "transient_retry_repo")
        rec = self.tmp_path / "transient_retry_record.json"
        os.environ["MOCK_CODEX_SCENARIO"] = "transient_mid_turn_fail_once"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec)

        tid = self.orch.init_task(name="Transient mid-turn retry", repo_path=repo, complexity="low")["task"]["task_id"]
        self.orch.save_plan(tid, PLAN_PY)

        r0 = self.orch.run_round(tid)
        self.assertFalse(r0["ok"])
        self.assertEqual(r0["state"]["status"], STATE_FAILED)
        self.assertEqual(r0["state"]["next_execution_mode"], "retry")
        self.assertTrue(r0["state"]["next_retry_prefer_resume"])
        self.assertEqual(r0["state"]["quotas"]["verify_repair_count"], 0)
        self.assertEqual(r0["state"]["quotas"]["replan_count"], 0)

        # Retry resumes the interrupted session without escalating model or consuming repair/replan quotas
        r1 = self.orch.run_round(tid)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["state"]["status"], STATE_REVIEWING)
        self.assertEqual(r1["state"]["quotas"]["verify_repair_count"], 0)
        self.assertEqual(r1["state"]["quotas"]["review_repair_count"], 0)
        self.assertEqual(r1["state"]["quotas"]["replan_count"], 0)

        calls = json.loads(rec.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["subcommand"], "exec")
        self.assertEqual(calls[1]["subcommand"], "resume")
        self.assertEqual(calls[1]["session_id"], "mock-thread-001")
        self.assertEqual(calls[1]["model"], "gpt-6-luna")
        self.assertEqual(calls[1]["reasoning_effort"], "low")

    def test_44_cli_checkpoints_rollback_replan_and_diff_from_ref(self) -> None:
        from codex_dev.cli import main as cli_main

        def run_cli(argv: list[str]) -> tuple[int, dict]:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = cli_main(["--home", str(self.orch.home_dir), *argv])
            return code, json.loads(buf.getvalue())

        repo = _create_python_repo(self.tmp_path / "cli_refactor_repo")
        os.environ["MOCK_CODEX_SCENARIO"] = "plan_challenge_valid"

        code, init_out = run_cli(["init", "--name", "CLI refactor test", "--repo", str(repo)])
        self.assertEqual(code, 0)
        tid = init_out["task"]["task_id"]

        code, _ = run_cli(["plan", "--task-id", tid, "--plan-text", PLAN_PY])
        self.assertEqual(code, 0)

        # Builder submits valid plan_challenge -> exit 2 with next_action=plan_challenge_review
        code, rr0 = run_cli(["run-round", "--task-id", tid])
        self.assertEqual(code, 2)
        self.assertEqual(rr0["next_action"], "plan_challenge_review")

        # `codex-dev checkpoints` lists pre_replan checkpoint
        code, cp_out = run_cli(["checkpoints", "--task-id", tid])
        self.assertEqual(code, 0)
        self.assertEqual(len(cp_out["checkpoints"]), 1)
        self.assertEqual(cp_out["checkpoints"][0]["stage"], "pre_replan")

        # `codex-dev replan --decision accept --rollback-to base`
        code, rp_out = run_cli(
            [
                "replan",
                "--task-id",
                tid,
                "--decision",
                "accept",
                "--reason",
                "Updated PLAN v2 via CLI",
                "--rollback-to",
                "base",
                "--plan-text",
                PLAN_PY + "\n<!-- v2 -->\n",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(rp_out["contract"]["plan_version"], 2)

        # Next run-round passes verification and creates post_replan checkpoint
        code, rr1 = run_cli(["run-round", "--task-id", tid])
        self.assertEqual(code, 0)
        self.assertEqual(rr1["next_action"], "review_required")

        # `codex-dev diff --from-ref base --summary-only` works
        code, diff_out = run_cli(["diff", "--task-id", tid, "--from-ref", "base", "--summary-only"])
        self.assertEqual(code, 0)
        self.assertIn("calc.py", diff_out["all_changed_files"])

        # `codex-dev review --verdict approve` completes with clean worktree
        code, rev_out = run_cli(["review", "--task-id", tid, "--verdict", "approve", "--summary", "LGTM"])
        self.assertEqual(code, 0)
        self.assertEqual(rev_out["next_action"], "completed")
        self.assertTrue(rev_out["worktree_clean"])

        # `codex-dev deliver` returns read-only completed summary
        code, deliv_out = run_cli(["deliver", "--task-id", tid])
        self.assertEqual(code, 0)
        self.assertTrue(deliv_out["completed"])
        self.assertFalse(deliv_out["requires_confirmation"])

        # `codex-dev rollback --to base` works deterministically
        code, rb_out = run_cli(["rollback", "--task-id", tid, "--to", "base", "--reason", "CLI rollback check"])
        self.assertEqual(code, 0)
        self.assertTrue(rb_out["clean"])

    def test_45_strict_builder_result_schema_consistency_protocol_retry_and_diff_cross_check(self) -> None:
        from codex_dev.result_schema import validate_builder_result

        # A. Direct unit checks: schema strictness (no defaults filled, no bool-as-int, no additionalProperties)
        valid_base = {
            "status": "completed",
            "summary": "Implemented feature",
            "files_changed": ["calc.py"],
            "commands_run": [{"command": "python3 -m unittest", "exit_code": 0, "summary": "ok"}],
            "acceptance_criteria_status": [{"criterion": "Add multiply", "met": True, "evidence": "passed"}],
            "risks_or_notes": [],
            "error_type": "none",
            "error_detail": "",
            "plan_challenge": None,
        }
        self.assertTrue(validate_builder_result(valid_base)["valid"])

        # Missing required field must fail without mutating input
        missing = dict(valid_base)
        del missing["plan_challenge"]
        res_missing = validate_builder_result(missing)
        self.assertFalse(res_missing["valid"])
        self.assertFalse(res_missing["schema_valid"])
        self.assertNotIn("plan_challenge", missing)

        # Extra property must fail
        extra = {**valid_base, "extra_field": 123}
        self.assertFalse(validate_builder_result(extra)["schema_valid"])

        # bool for integer exit_code must fail
        bool_exit = {
            **valid_base,
            "commands_run": [{"command": "pytest", "exit_code": True, "summary": "bad"}],
        }
        self.assertFalse(validate_builder_result(bool_exit)["schema_valid"])

        # Logical consistency violations on schema-valid payloads
        bad_completed_unmet = {
            **valid_base,
            "acceptance_criteria_status": [{"criterion": "Add multiply", "met": False, "evidence": "not done"}],
        }
        r_unmet = validate_builder_result(bad_completed_unmet)
        self.assertTrue(r_unmet["schema_valid"])
        self.assertFalse(r_unmet["consistency_valid"])

        bad_plan_challenge_null = {
            **valid_base,
            "status": "plan_challenge",
            "error_type": "plan_defect",
            "plan_challenge": None,
        }
        self.assertFalse(validate_builder_result(bad_plan_challenge_null)["consistency_valid"])

        bad_blocked_none = {
            **valid_base,
            "status": "blocked",
            "error_type": "none",
            "error_detail": "blocked",
        }
        self.assertFalse(validate_builder_result(bad_blocked_none)["consistency_valid"])

        # B. CLI exits 0 with missing result file -> 1 automatic protocol retry, then BLOCKED (no repair quota burned)
        repo_miss = _create_python_repo(self.tmp_path / "missing_res_repo")
        rec_miss = self.tmp_path / "missing_res_rec.json"
        os.environ["MOCK_CODEX_SCENARIO"] = "missing_result_exit_zero"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec_miss)

        tid_miss = self.orch.init_task(name="Missing result exit 0", repo_path=repo_miss)["task"]["task_id"]
        self.orch.save_plan(tid_miss, PLAN_PY)
        out_miss = self.orch.run_round(tid_miss)
        self.assertFalse(out_miss["ok"])
        self.assertEqual(out_miss["next_action"], "blocked_invalid_builder_result")
        self.assertIsNone(out_miss["verification"])
        self.assertEqual(out_miss["state"]["status"], STATE_BLOCKED)
        self.assertEqual(out_miss["state"]["failure_category"], "invalid_builder_result")
        self.assertEqual(out_miss["state"]["protocol_retry_count"], 1)
        self.assertEqual(out_miss["state"]["repair_round"], 0)
        self.assertEqual(out_miss["state"]["quotas"]["verify_repair_count"], 0)
        calls_miss = json.loads(rec_miss.read_text(encoding="utf-8"))
        self.assertEqual(len(calls_miss), 2)
        self.assertEqual(calls_miss[0]["model"], calls_miss[1]["model"])
        self.assertEqual(calls_miss[0]["reasoning_effort"], calls_miss[1]["reasoning_effort"])

        # C. Invalid schema on attempt 1 -> automatic protocol retry recovers cleanly without consuming repair quota
        repo_rec = _create_python_repo(self.tmp_path / "invalid_schema_once_repo")
        rec_once = self.tmp_path / "invalid_schema_once_rec.json"
        os.environ["MOCK_CODEX_SCENARIO"] = "invalid_schema_once_then_valid"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec_once)

        tid_once = self.orch.init_task(name="Invalid schema once then valid", repo_path=repo_rec)["task"]["task_id"]
        self.orch.save_plan(tid_once, PLAN_PY)
        out_once = self.orch.run_round(tid_once)
        self.assertTrue(out_once["ok"])
        self.assertEqual(out_once["next_action"], "review_required")
        self.assertEqual(out_once["state"]["protocol_retry_count"], 1)
        self.assertEqual(out_once["state"]["repair_round"], 0)
        self.assertEqual(out_once["state"]["quotas"]["verify_repair_count"], 0)
        calls_once = json.loads(rec_once.read_text(encoding="utf-8"))
        self.assertEqual(len(calls_once), 2)
        self.assertEqual(calls_once[1]["subcommand"], "resume")
        self.assertEqual(calls_once[0]["model"], calls_once[1]["model"])

        # D. Schema-valid but logically inconsistent payload -> rejected as invalid_builder_result after 1 retry
        repo_inc = _create_python_repo(self.tmp_path / "inconsistent_res_repo")
        os.environ["MOCK_CODEX_SCENARIO"] = "inconsistent_result_always"
        os.environ.pop("MOCK_CODEX_RECORD_FILE", None)

        tid_inc = self.orch.init_task(name="Inconsistent result", repo_path=repo_inc)["task"]["task_id"]
        self.orch.save_plan(tid_inc, PLAN_PY)
        out_inc = self.orch.run_round(tid_inc)
        self.assertFalse(out_inc["ok"])
        self.assertEqual(out_inc["next_action"], "blocked_invalid_builder_result")
        self.assertEqual(out_inc["state"]["failure_category"], "invalid_builder_result")
        self.assertEqual(out_inc["protocol_report"]["source_error"], "consistency_violation")
        self.assertEqual(out_inc["state"]["quotas"]["verify_repair_count"], 0)

        # E. Schema-valid payload with dishonest files_changed -> cross-checked against actual Git diff
        repo_xc = _create_python_repo(self.tmp_path / "false_files_repo")
        os.environ["MOCK_CODEX_SCENARIO"] = "false_files_changed_claim"
        tid_xc = self.orch.init_task(name="Cross check files_changed", repo_path=repo_xc)["task"]["task_id"]
        self.orch.save_plan(tid_xc, PLAN_PY)
        out_xc = self.orch.run_round(tid_xc)
        self.assertTrue(out_xc["ok"])
        cross = out_xc["state"]["last_result_cross_check"]
        self.assertTrue(cross["has_discrepancy"])
        self.assertEqual(cross["reported_not_in_diff"], ["phantom.py"])
        self.assertEqual(cross["actual_not_reported"], ["calc.py"])
        res_disk = self.orch.get_status(tid_xc)["result"]
        self.assertEqual(res_disk["diff_cross_check"], cross)
        self.assertTrue(res_disk["result_validation"]["valid"])

    def test_46_incremental_verification_scope_dependencies_fallback_and_final_full_gate(self) -> None:
        from codex_dev.contract import parse_plan_markdown
        from codex_dev.verifier import select_incremental_verification_plan

        # A. Contract parsing supports both fenced JSON block and annotated Markdown bullets
        plan_json_spec = """# Plan
## Verification Commands
```json
{
  "global_paths": ["shared/"],
  "checks": [
    {"id": "core", "command": "python3 -m unittest test_core.py", "paths": ["core/", "test_core.py"]},
    {"id": "api", "command": "python3 -m unittest test_api.py", "paths": ["api/", "test_api.py"], "depends_on": ["core"]},
    {"id": "billing", "command": "python3 -m unittest test_billing.py", "paths": ["billing/", "test_billing.py"]}
  ]
}
```
"""
        parsed_json = parse_plan_markdown(plan_json_spec)
        self.assertEqual(len(parsed_json["verify_specs"]), 3)
        self.assertEqual(parsed_json["verify_global_paths"], ["shared/"])
        self.assertEqual(parsed_json["verify_specs"][1]["depends_on"], ["core"])
        self.assertIsNone(parsed_json["verify_specs_error"])

        # Direct unit check: unmapped changed file falls back conservatively to full verification
        unmapped_plan = select_incremental_verification_plan(
            commands=parsed_json["verify_specs"],
            command_source="plan_contract",
            incremental_enabled=True,
            delta_files=["docs/README.md"],
            delta_base_checkpoint={"checkpoint_id": "cp-001", "commit_sha": "abc"},
            previous_check_outcomes={"core": "passed", "api": "passed", "billing": "passed"},
            global_paths=parsed_json["verify_global_paths"],
        )
        self.assertFalse(unmapped_plan["use_incremental"])
        self.assertIn("unmapped_changed_file:docs/README.md", unmapped_plan["fallback_reason"])

        # B. Full end-to-end 3-module repo test with an external execution-trace log proving exact commands run
        repo = self.tmp_path / "inc_multi_repo"
        repo.mkdir(parents=True, exist_ok=True)
        (repo / "core").mkdir()
        (repo / "api").mkdir()
        (repo / "billing").mkdir()
        (repo / "shared").mkdir()
        (repo / "core" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "api" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "billing" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "shared" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "core" / "util.py").write_text("def factor():\n    return 1\n", encoding="utf-8")
        (repo / "api" / "handler.py").write_text("from core.util import factor\ndef compute(x):\n    return x * factor()\n", encoding="utf-8")
        (repo / "billing" / "invoice.py").write_text("def total(a, b):\n    return a + b\n", encoding="utf-8")
        (repo / "shared" / "settings.py").write_text("FACTOR_MODE = 'default'\n", encoding="utf-8")

        trace_log = self.tmp_path / "verify_exec_trace.log"

        def _write_traced_test(filename: str, tag: str, body: str) -> None:
            (repo / filename).write_text(
                "import os, unittest\n"
                "from pathlib import Path\n"
                f"with Path(os.environ['VERIFY_TRACE_LOG']).open('a', encoding='utf-8') as _f: _f.write('{tag}\\n')\n"
                + body,
                encoding="utf-8",
            )

        _write_traced_test(
            "test_core.py",
            "core",
            "from core.util import factor\nclass TCore(unittest.TestCase):\n    def test_factor(self):\n        self.assertGreaterEqual(factor(), 2)\n",
        )
        _write_traced_test(
            "test_api.py",
            "api",
            "from api.handler import compute\nclass TApi(unittest.TestCase):\n    def test_compute(self):\n        self.assertEqual(compute(5), 10)\n",
        )
        _write_traced_test(
            "test_billing.py",
            "billing",
            "from billing.invoice import total\nclass TBilling(unittest.TestCase):\n    def test_total(self):\n        self.assertEqual(total(2, 3), 5)\n",
        )

        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.name", "Test User")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "initial multi-module repo")

        plan_multi = """# Plan: Multi-Module Incremental Verification

## Target Files
- `core/util.py`
- `api/handler.py`
- `billing/invoice.py`
- `shared/settings.py`

## Acceptance Criteria
- core.util.factor() returns 2
- api.handler.compute(5) returns 10
- billing.invoice.total(2, 3) returns 5

## Builder Checks
- `python3 -m unittest test_core.py test_api.py`

## Verification Commands
- global_paths: `shared/`
- `python3 -m unittest test_core.py -v` [id=core; paths=core/,test_core.py]
- `python3 -m unittest test_api.py -v` [id=api; paths=api/,test_api.py; depends_on=core]
- `python3 -m unittest test_billing.py -v` [id=billing; paths=billing/,test_billing.py]
"""
        rec_file = self.tmp_path / "inc_multi_rec.json"
        os.environ["MOCK_CODEX_SCENARIO"] = "incremental_multi_module"
        os.environ["MOCK_CODEX_RECORD_FILE"] = str(rec_file)

        def _drain_trace() -> list[str]:
            if not trace_log.is_file():
                return []
            lines = [ln.strip() for ln in trace_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            trace_log.unlink()
            return lines

        tid = self.orch.init_task(
            name="Incremental multi-module",
            repo_path=repo,
            verify_env=[f"VERIFY_TRACE_LOG={trace_log}"],
            max_verify_repairs=5,
            max_review_repairs=3,
        )["task"]["task_id"]
        self.orch.save_plan(tid, plan_multi)

        # Round 0 (Initial Build): no prior verified checkpoint -> MUST run full verification (all 3 checks)
        r0 = self.orch.run_round(tid)
        self.assertFalse(r0["ok"])
        self.assertEqual(r0["next_action"], "repair_available")
        self.assertEqual(_drain_trace(), ["core", "api", "billing"])
        v0 = r0["verification"]["report"]
        self.assertEqual(v0["verification_mode"], "full")
        self.assertTrue(v0["final_full_verified"])
        self.assertEqual(v0["commands_executed"], 3)
        self.assertEqual(v0["commands_omitted"], 0)
        self.assertEqual(v0["incremental_policy"]["fallback_reason"], "no_prior_verified_checkpoint")

        # Round 1 (Repair 1 — edits only api/handler.py, still fails api):
        # Incremental Phase 1 runs ONLY api; core & billing are omitted_by_scope and MUST NOT execute!
        r1 = self.orch.run_round(tid)
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["next_action"], "repair_available")
        self.assertEqual(_drain_trace(), ["api"])
        v1 = r1["verification"]["report"]
        self.assertEqual(v1["verification_mode"], "incremental_failed")
        self.assertFalse(v1["final_full_verified"])
        self.assertEqual(v1["commands_executed"], 1)
        self.assertEqual(v1["commands_omitted"], 2)
        # Strictly distinguish omitted commands from in-test skipped_tests
        self.assertEqual(v1["skipped_tests_total"], 0)
        self.assertEqual(v1["skipped_tests"], [])
        checks_v1 = {c["name"]: c for c in v1["checks"]}
        self.assertEqual(checks_v1["api"]["selection_status"], "executed")
        self.assertEqual(checks_v1["core"]["selection_status"], "omitted_by_scope")
        self.assertIsNone(checks_v1["core"]["passed"])
        self.assertEqual(checks_v1["billing"]["selection_status"], "omitted_by_scope")
        self.assertIsNone(checks_v1["billing"]["passed"])

        # Round 2 (Repair 2 — fixes api/handler.py):
        # Phase 1 runs api (passes) -> Phase 2 (Option A final full gate) runs omitted core & billing on same commit!
        # Zero duplicate execution of api, 100% full acceptance before REVIEWING!
        r2 = self.orch.run_round(tid)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["next_action"], "review_required")
        self.assertEqual(_drain_trace(), ["api", "core", "billing"])
        v2 = r2["verification"]["report"]
        self.assertEqual(v2["verification_mode"], "incremental_then_full")
        self.assertTrue(v2["final_full_verified"])
        self.assertEqual(v2["commands_executed"], 3)
        self.assertEqual(v2["commands_omitted"], 0)
        checks_v2 = {c["name"]: c for c in v2["checks"]}
        self.assertEqual(checks_v2["api"]["selection_phase"], "incremental")
        self.assertEqual(checks_v2["core"]["selection_phase"], "final_full_gate")
        self.assertEqual(checks_v2["billing"]["selection_phase"], "final_full_gate")

        # Round 3 (Review Repair — edits ONLY core/util.py, breaking api indirectly):
        # Indirect dependency graph (`api` depends_on `core`) MUST select both core AND api, while omitting billing!
        self.orch.record_review(
            tid,
            verdict="request_changes",
            summary="Refactor core factor",
            issues=["core/util.py: adjust factor"],
        )
        r3 = self.orch.run_round(tid)
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["next_action"], "repair_available")
        self.assertEqual(_drain_trace(), ["core", "api"])
        v3 = r3["verification"]["report"]
        self.assertEqual(v3["verification_mode"], "incremental_failed")
        self.assertEqual(v3["commands_executed"], 2)
        self.assertEqual(v3["commands_omitted"], 1)
        checks_v3 = {c["name"]: c for c in v3["checks"]}
        self.assertIn("matched_delta:core/util.py", checks_v3["core"]["selection_reason"])
        self.assertIn("transitive_dependency_of:core", checks_v3["api"]["selection_reason"])
        self.assertEqual(checks_v3["billing"]["selection_status"], "omitted_by_scope")

        # Round 4 (Repair — restores core/util.py AND modifies shared/settings.py in global_paths):
        # Conservative fallback MUST trigger single-pass full verification of all 3 checks!
        r4 = self.orch.run_round(tid)
        self.assertTrue(r4["ok"])
        self.assertEqual(r4["next_action"], "review_required")
        self.assertEqual(_drain_trace(), ["core", "api", "billing"])
        v4 = r4["verification"]["report"]
        self.assertEqual(v4["verification_mode"], "full")
        self.assertTrue(v4["final_full_verified"])
        self.assertEqual(v4["incremental_policy"]["fallback_reason"], "global_or_config_file_changed:shared/settings.py")

    def test_47_dynamic_model_discovery_fallback_lock_enforcement_and_task_isolation(self) -> None:
        from codex_dev.cli import main as cli_main

        def run_cli(argv: list[str]) -> tuple[int, dict]:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = cli_main(["--home", str(self.orch.home_dir), *argv])
            return code, json.loads(buf.getvalue())

        # 1. Paginated isolated app-server discovery + max/ultra filtering + no personal config leakage
        app_rec = self.tmp_path / "app_server_rec.json"
        os.environ["MOCK_CODEX_APP_SERVER_SCENARIO"] = "paginated"
        os.environ["MOCK_CODEX_APP_SERVER_RECORD_FILE"] = str(app_rec)

        code, models_out = run_cli(["models", "--refresh"])
        self.assertEqual(code, 0)
        self.assertEqual(models_out["catalog_source"], "app_server")
        self.assertEqual(models_out["catalog_status"], "ok")
        discovered = {m["id"]: m for m in models_out["models"]}
        self.assertEqual(set(discovered.keys()), {"gpt-6-luna", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-astra"})
        self.assertEqual(discovered["gpt-6-luna"]["supported_efforts"], ["low", "medium", "high", "xhigh"])
        self.assertNotIn("max", discovered["gpt-6-luna"]["supported_efforts"])
        self.assertNotIn("ultra", discovered["gpt-6-luna"]["supported_efforts"])
        self.assertEqual(discovered["gpt-6-astra"]["supported_efforts"], ["low", "medium"])

        # Verify isolated CODEX_HOME used for discovery (no personal skills/mcp/sessions)
        rec_info = json.loads(app_rec.read_text(encoding="utf-8"))
        self.assertTrue(Path(rec_info["codex_home"]).resolve().is_relative_to(self.home_dir.resolve()))
        self.assertNotIn("skills", rec_info["entries"])
        self.assertNotIn("sessions", rec_info["entries"])
        self.assertIn("config.toml", rec_info["entries"])
        self.assertIn("plugins = false", rec_info["config_toml"])
        self.assertIn("skill_search = false", rec_info["config_toml"])

        # 2. Invalid model / unsupported effort / disallowed effort rejected cleanly
        with self.assertRaises(InvalidModelError):
            self.orch.update_model_policy(mode="manual", default_model="nonexistent-model-x")
        with self.assertRaises(InvalidModelError):
            self.orch.update_model_policy(mode="manual", default_model="gpt-6-astra", reasoning_effort="xhigh")
        with self.assertRaises(InvalidModelError):
            self.orch.update_model_policy(mode="manual", default_model="gpt-6-luna", reasoning_effort="max")
        with self.assertRaises(InvalidModelError):
            self.orch.update_model_policy(mode="manual", default_model="gpt-6-luna", reasoning_effort="ultra")

        # 3. Persist manual locked choice via CLI and verify Planner cannot override locks at init_task
        code, pol_out = run_cli(
            [
                "model-policy",
                "--mode",
                "manual",
                "--model",
                "gpt-6.2-sol",
                "--lock-model",
                "--reasoning-effort",
                "high",
                "--lock-effort",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(pol_out["saved_policy"]["mode"], "manual")
        self.assertEqual(pol_out["saved_policy"]["default_model"], "gpt-6.2-sol")
        self.assertTrue(pol_out["saved_policy"]["locked"])
        self.assertTrue(pol_out["saved_policy"]["effort_locked"])

        repo = _create_python_repo(self.tmp_path / "disc_repo")
        # Planner tries to override locked model, effort, or mode -> rejected!
        with self.assertRaises(InvalidModelError):
            self.orch.init_task(name="Override model", repo_path=repo, model="gpt-6-luna")
        with self.assertRaises(InvalidModelError):
            self.orch.init_task(name="Override effort", repo_path=repo, reasoning_effort="low")
        with self.assertRaises(InvalidModelError):
            self.orch.init_task(name="Override mode", repo_path=repo, model_mode="auto")

        # Valid task A freezes locked manual policy
        t_a = self.orch.init_task(name="Task A", repo_path=repo, complexity="low")
        tid_a = t_a["task"]["task_id"]
        self.assertEqual(t_a["state"]["model_policy"]["mode"], "manual")
        self.assertEqual(t_a["state"]["model_policy"]["current_model"], "gpt-6.2-sol")
        self.assertEqual(t_a["state"]["model_policy"]["current_reasoning_effort"], "high")
        self.assertTrue(t_a["state"]["model_policy"]["locked"])
        self.assertTrue(t_a["state"]["model_policy"]["effort_locked"])

        # 4. Global policy change affects ONLY newly created Task B, never Task A
        self.orch.update_model_policy(
            mode="manual",
            default_model="gpt-6-astra",
            locked=True,
            reasoning_effort="low",
            effort_locked=True,
        )
        t_b = self.orch.init_task(name="Task B", repo_path=repo, complexity="high")
        self.assertEqual(t_b["state"]["model_policy"]["current_model"], "gpt-6-astra")
        self.assertEqual(t_b["state"]["model_policy"]["current_reasoning_effort"], "low")
        state_a_after = self.orch.store.load_state(tid_a)
        self.assertEqual(state_a_after["model_policy"]["current_model"], "gpt-6.2-sol")
        self.assertEqual(state_a_after["model_policy"]["current_reasoning_effort"], "high")

        # 5. Delisted locked model -> never silently substituted; surfaces warning and fails loudly at init_task
        os.environ["MOCK_CODEX_APP_SERVER_SCENARIO"] = "ok"
        os.environ["MOCK_CODEX_MODELS_JSON"] = json.dumps(
            [
                {
                    "id": "gpt-6-luna",
                    "displayName": "GPT-6 Luna",
                    "isDefault": True,
                    "defaultReasoningEffort": "medium",
                    "supportedReasoningEfforts": [
                        {"reasoningEffort": "low"},
                        {"reasoningEffort": "medium"},
                        {"reasoningEffort": "high"},
                    ],
                }
            ]
        )
        ref_delisted = self.orch.list_models(refresh=True)
        self.assertTrue(ref_delisted["health"]["locked_model_missing"])
        self.assertTrue(any("gpt-6-astra" in w for w in ref_delisted["health"]["warnings"]))
        with self.assertRaises(InvalidModelError):
            self.orch.init_task(name="Delisted task", repo_path=repo)

        # 6. App-server failure falls back to local models_cache.json; double failure retains stale catalog with stale_error
        os.environ.pop("MOCK_CODEX_MODELS_JSON", None)
        fake_codex_home = self.tmp_path / "fake_personal_codex"
        fake_codex_home.mkdir()
        (fake_codex_home / "models_cache.json").write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "gpt-6-cached",
                            "display_name": "GPT-6 Cached",
                            "visibility": "list",
                            "default_reasoning_level": "medium",
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "max"}],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        os.environ["MOCK_CODEX_APP_SERVER_SCENARIO"] = "rpc_error"
        orig_codex_home = os.environ.get("CODEX_HOME")
        try:
            os.environ["CODEX_HOME"] = str(fake_codex_home)
            fb = self.orch.list_models(refresh=True)
            self.assertEqual(fb["catalog_source"], "local_cache")
            self.assertEqual(fb["catalog_status"], "fallback")
            self.assertEqual([m["id"] for m in fb["models"]], ["gpt-6-cached"])
            self.assertEqual(fb["models"][0]["supported_efforts"], ["low", "medium"])

            # Remove local cache too -> double failure retains previous catalog with stale_error
            (fake_codex_home / "models_cache.json").unlink()
            os.environ["MOCK_CODEX_APP_SERVER_SCENARIO"] = "crash"
            stale = self.orch.list_models(refresh=True)
            self.assertEqual(stale["catalog_status"], "stale_error")
            self.assertEqual([m["id"] for m in stale["models"]], ["gpt-6-cached"])
            self.assertTrue(bool(stale["catalog_last_error"]))
        finally:
            if orig_codex_home is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = orig_codex_home

        # 7. Switch back to Auto, refresh ok, then verify explicit model+effort at init switches THAT task to manual while global stays auto
        os.environ["MOCK_CODEX_APP_SERVER_SCENARIO"] = "ok"
        self.orch.list_models(refresh=True)
        self.orch.update_model_policy(mode="auto", locked=False, effort_locked=False)
        t_manual = self.orch.init_task(
            name="Explicit /codex-dev model",
            repo_path=repo,
            model="gpt-6.2-sol",
            reasoning_effort="xhigh",
            lock_model=True,
            lock_effort=True,
        )
        self.assertEqual(t_manual["state"]["model_policy"]["mode"], "manual")
        self.assertEqual(t_manual["state"]["model_policy"]["current_model"], "gpt-6.2-sol")
        self.assertEqual(t_manual["state"]["model_policy"]["current_reasoning_effort"], "xhigh")
        self.assertTrue(t_manual["state"]["model_policy"]["locked"])
        self.assertTrue(t_manual["state"]["model_policy"]["effort_locked"])
        # Global config remains auto for subsequent tasks
        t_auto = self.orch.init_task(name="Default Auto task", repo_path=repo, complexity="low")
        self.assertEqual(t_auto["state"]["model_policy"]["mode"], "auto")
        self.assertFalse(t_auto["state"]["model_policy"]["locked"])

    def test_48_model_management_hardening_locks_capabilities_cache_and_ipc(self) -> None:
        from codex_dev.models import select_execution_plan, select_model_for_round

        repo = _create_python_repo(self.tmp_path / "hardening_repo")

        # 1) Unified Auto routing: auto_preview MUST match actual init_task across low/medium/high
        #    including when complexity_routing is empty, default_model is set, and max_auto_effort caps high
        self.orch.list_models(refresh=True)
        cfg_path = self.home_dir / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["model_policy"]["complexity_routing"] = {"low": None, "medium": None, "high": None}
        cfg_data["model_policy"]["default_model"] = "gpt-6-luna"
        cfg_data["model_policy"]["max_auto_effort"] = "medium"
        atomic_write_json(cfg_path, cfg_data)

        listed = self.orch.list_models(allow_auto_refresh=False)
        preview = listed["model_config"]["auto_preview"]
        self.assertEqual(preview["high"]["effort"], "medium")  # capped by max_auto_effort
        for tier in ("low", "medium", "high"):
            t = self.orch.init_task(name=f"Auto parity {tier}", repo_path=repo, complexity=tier)
            mp = t["state"]["model_policy"]
            self.assertEqual(mp["current_model"], preview[tier]["model"], f"model mismatch on tier={tier}")
            self.assertEqual(mp["current_reasoning_effort"], preview[tier]["effort"], f"effort mismatch on tier={tier}")

        # 2) 3D independent dimensions: Manual + unlocked (locked=False, effort_locked=False) MUST NOT be re-locked
        self.orch.update_model_policy(
            mode="manual",
            default_model="gpt-6-luna",
            locked=False,
            reasoning_effort="low",
            effort_locked=False,
        )
        t_unlocked = self.orch.init_task(name="Manual unlocked", repo_path=repo, complexity="low")
        mp_u = t_unlocked["state"]["model_policy"]
        self.assertEqual(mp_u["mode"], "manual")
        self.assertFalse(mp_u["locked"])
        self.assertTrue(mp_u["allow_escalation"])
        self.assertFalse(mp_u["effort_locked"])
        # Because Model Lock and Effort Lock are independent of Auto/Manual, repair rounds CAN escalate!
        cfg_loaded = load_config(repo_path=repo, home_dir=self.home_dir)
        catalog_models = listed["models"]
        plan_r2 = select_execution_plan(
            mp_u,
            cfg_loaded,
            execution_mode="verify_repair",
            verify_repair_streak=2,
            max_verify_resume_rounds=2,
            active_session={"thread_id": "thr-1", "model": "gpt-6-luna"},
            cached_models=catalog_models,
        )
        self.assertEqual(plan_r2.selection.reasoning_effort, "medium")  # effort escalated in unlocked Manual mode
        plan_r3 = select_execution_plan(
            mp_u,
            cfg_loaded,
            execution_mode="verify_repair",
            verify_repair_streak=3,
            max_verify_resume_rounds=2,
            active_session={"thread_id": "thr-1", "model": "gpt-6-luna"},
            cached_models=catalog_models,
        )
        self.assertEqual(plan_r3.selection.model, "gpt-6.2-sol")  # model escalated in unlocked Manual mode

        # 3) Locked effort is NEVER auto-adjusted/clamped during execution (even when > max_auto_effort="medium")
        self.orch.update_model_policy(mode="auto", locked=False, effort_locked=False)
        t_elock = self.orch.init_task(
            name="Locked high effort over max_auto_effort",
            repo_path=repo,
            model="gpt-6-luna",
            lock_model=False,  # user explicitly allowed model escalation
            reasoning_effort="high",
            lock_effort=True,  # but locked effort=high (> max_auto_effort="medium")
        )
        mp_el = t_elock["state"]["model_policy"]
        self.assertEqual(mp_el["mode"], "manual")
        self.assertFalse(mp_el["locked"])
        self.assertTrue(mp_el["effort_locked"])
        self.assertEqual(mp_el["current_reasoning_effort"], "high")
        cfg_loaded = load_config(repo_path=repo, home_dir=self.home_dir)
        plan_build = select_execution_plan(mp_el, cfg_loaded, execution_mode="build", cached_models=catalog_models)
        self.assertEqual(plan_build.selection.reasoning_effort, "high")  # NOT clamped down to max_auto_effort="medium"!
        sel_round = select_model_for_round(mp_el, cfg_loaded, repair_round=0, cached_models=catalog_models)
        self.assertEqual(sel_round.reasoning_effort, "high")
        # Explicit override to a model that does NOT support locked effort 'high' (gpt-6-astra only supports low/medium) fails strictly
        with self.assertRaises(InvalidModelError):
            select_execution_plan(
                mp_el,
                cfg_loaded,
                execution_mode="review_repair",
                override_model="gpt-6-astra",
                cached_models=catalog_models,
            )

        # 4) Global human hard lock vs repo .codex-dev.json conflict -> Option A strict block (no silent override)
        self.orch.update_model_policy(
            mode="manual",
            default_model="gpt-6.2-sol",
            locked=True,
            reasoning_effort="high",
            effort_locked=True,
        )
        repo_cfg_file = repo / ".codex-dev.json"
        repo_cfg_file.write_text(
            json.dumps({"model_policy": {"mode": "auto", "locked": False, "default_model": "gpt-6-luna", "effort_locked": False}}),
            encoding="utf-8",
        )
        try:
            merged_cfg = load_config(repo_path=repo, home_dir=self.home_dir)
            self.assertTrue(merged_cfg["model_policy"]["locked"])
            self.assertEqual(merged_cfg["model_policy"]["default_model"], "gpt-6.2-sol")
            self.assertTrue(merged_cfg["model_policy"]["effort_locked"])
            self.assertTrue(len(merged_cfg.get("_model_policy_conflicts") or []) >= 2)
            repo_models = self.orch.list_models(repo_path=repo, allow_auto_refresh=False)
            self.assertFalse(repo_models["health"]["healthy"])
            self.assertTrue(bool(repo_models["health"]["conflicts"]))
            with self.assertRaises(InvalidModelError):
                self.orch.init_task(name="Repo conflict blocked", repo_path=repo)
        finally:
            repo_cfg_file.unlink()
        self.orch.update_model_policy(mode="auto", locked=False, effort_locked=False)

        # 5) 3-state model effort capabilities: known supported vs known none-allowed vs unknown
        os.environ["MOCK_CODEX_APP_SERVER_SCENARIO"] = "ok"
        os.environ["MOCK_CODEX_MODELS_JSON"] = json.dumps(
            [
                {
                    "id": "gpt-6-unknown-eff",
                    "displayName": "Unknown Effort Model",
                    "isDefault": True,
                },
                {
                    "id": "gpt-6-only-max",
                    "displayName": "Only Disallowed Effort Model",
                    "supportedReasoningEfforts": [{"reasoningEffort": "max"}, {"reasoningEffort": "ultra"}],
                },
            ]
        )
        cap_out = self.orch.list_models(refresh=True)
        by_id = {m["id"]: m for m in cap_out["models"]}
        self.assertFalse(by_id["gpt-6-unknown-eff"]["efforts_known"])
        self.assertIsNone(by_id["gpt-6-unknown-eff"]["supported_efforts"])
        self.assertTrue(by_id["gpt-6-only-max"]["efforts_known"])
        self.assertEqual(by_id["gpt-6-only-max"]["supported_efforts"], [])

        # Selecting model with known empty supported_efforts fails loudly
        with self.assertRaises(InvalidModelError):
            self.orch.update_model_policy(mode="manual", default_model="gpt-6-only-max", reasoning_effort="medium")
        # Selecting model with unknown capability succeeds for allowed efforts (with warning) and still bans max/ultra
        self.orch.update_model_policy(mode="manual", default_model="gpt-6-unknown-eff", locked=True, reasoning_effort="high")
        unk_state = self.orch.list_models(allow_auto_refresh=False)
        self.assertTrue(unk_state["health"]["effort_capability_unknown"])
        with self.assertRaises(InvalidModelError):
            self.orch.update_model_policy(mode="manual", default_model="gpt-6-unknown-eff", reasoning_effort="max")
        self.orch.update_model_policy(mode="auto", locked=False, effort_locked=False)

        # 6) Catalog cache: real source_updated_at vs attempted_at, stale_error stays stale, and failure backoff prevents app-server storms
        os.environ.pop("MOCK_CODEX_MODELS_JSON", None)
        count_file = self.tmp_path / "app_server_launches.txt"
        os.environ["MOCK_CODEX_APP_SERVER_COUNT_FILE"] = str(count_file)
        os.environ["MOCK_CODEX_APP_SERVER_SCENARIO"] = "ok"
        ok_cat = self.orch.list_models(refresh=True)
        self.assertEqual(ok_cat["catalog_status"], "ok")
        self.assertFalse(ok_cat["catalog_stale"])
        ok_source_ts = ok_cat["catalog_source_updated_at"]
        self.assertEqual(int(count_file.read_text(encoding="utf-8")), 1)

        # Now app-server fails while an OLDER local models_cache.json exists -> must keep fresher app_server catalog as stale_error!
        fake_codex = self.tmp_path / "old_local_codex"
        fake_codex.mkdir()
        old_ts = "2020-01-01T00:00:00+00:00"
        (fake_codex / "models_cache.json").write_text(
            json.dumps(
                {
                    "fetched_at": old_ts,
                    "models": [{"slug": "gpt-old-cached", "display_name": "Old Cached", "visibility": "list"}],
                }
            ),
            encoding="utf-8",
        )
        os.environ["MOCK_CODEX_APP_SERVER_SCENARIO"] = "rpc_error"
        orig_ch = os.environ.get("CODEX_HOME")
        try:
            os.environ["CODEX_HOME"] = str(fake_codex)
            stale_cat = self.orch.list_models(refresh=True)
            self.assertEqual(stale_cat["catalog_status"], "stale_error")
            self.assertTrue(stale_cat["catalog_stale"])  # stale_error MUST be marked stale even when timestamp is recent!
            self.assertEqual(stale_cat["catalog_source"], "app_server")
            self.assertEqual(stale_cat["catalog_source_updated_at"], ok_source_ts)
            self.assertEqual(int(count_file.read_text(encoding="utf-8")), 2)

            # Automatic discovery within backoff window MUST NOT relaunch app-server!
            cached_again = self.orch.list_models(allow_auto_refresh=True)
            self.assertEqual(cached_again["catalog_status"], "stale_error")
            self.assertEqual(int(count_file.read_text(encoding="utf-8")), 2)

            # Delete catalog file so fallback goes to old local models_cache.json -> source_updated_at MUST remain old_ts (not utc_now)!
            (self.home_dir / "model_catalog.json").unlink()
            fb_cat = self.orch.list_models(refresh=True)
            self.assertEqual(fb_cat["catalog_source"], "local_cache")
            self.assertEqual(fb_cat["catalog_status"], "fallback")
            self.assertEqual(fb_cat["catalog_source_updated_at"], old_ts)
            self.assertNotEqual(fb_cat["catalog_attempted_at"], old_ts)
            self.assertTrue(fb_cat["catalog_stale"])
            self.assertEqual(int(count_file.read_text(encoding="utf-8")), 3)
        finally:
            if orig_ch is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = orig_ch

        # 7) App Server IPC: >128KB stderr flood (no pipe deadlock) + multi-byte UTF-8 split mid-character across chunks
        os.environ["MOCK_CODEX_APP_SERVER_SCENARIO"] = "heavy_stderr_and_multibyte_split"
        ipc_cat = self.orch.list_models(refresh=True)
        self.assertEqual(ipc_cat["catalog_status"], "ok")
        self.assertEqual(len(ipc_cat["models"]), 1)
        self.assertEqual(ipc_cat["models"][0]["id"], "gpt-6-cn")
        self.assertEqual(ipc_cat["models"][0]["display_name"], "中文模型名称 🚀")
        self.assertNotIn("\ufffd", ipc_cat["models"][0]["display_name"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
