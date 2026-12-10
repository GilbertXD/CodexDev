import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path

from codex_dev.cli import main
from codex_dev.token_usage import (
    AttemptUsage,
    empty_token_usage,
    extract_usage,
    finish_attempt,
    recover_interrupted_usage,
)


def snapshot(inp, cached, out):
    return {
        "type": "turn.completed",
        "usage": {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out},
    }


def observe(attempt, event):
    return attempt.observe(event, extract_usage(event))


class TestTokenUsage(unittest.TestCase):
    def test_persisted_session_high_water_rejects_duplicate_stale_and_mixed_snapshots(self):
        totals = empty_token_usage()
        observe(AttemptUsage(totals, "a"), snapshot(100, 40, 20))
        persisted = json.loads(json.dumps(totals))

        resumed = AttemptUsage(persisted, "a")
        self.assertFalse(observe(resumed, snapshot(100, 40, 20)))
        self.assertFalse(observe(resumed, snapshot(90, 20, 15)))
        self.assertFalse(observe(resumed, snapshot(140, 39, 30)))
        self.assertEqual(persisted["session_high_water"], totals["session_high_water"])
        self.assertEqual(persisted["total_tokens"], 120)

        self.assertTrue(observe(resumed, snapshot(100, 45, 20)))
        self.assertEqual(resumed.exact["cached_input_tokens"], 5)
        self.assertTrue(observe(resumed, snapshot(150, 70, 33)))
        self.assertFalse(observe(resumed, snapshot(100, 45, 20)))
        self.assertTrue(resumed.complete)
        self.assertEqual(resumed.exact["total_tokens"], 63)
        self.assertEqual(persisted["total_tokens"], 183)
        self.assertEqual(persisted["cached_input_tokens"], 70)

    def test_true_deltas_and_snapshot_can_share_a_stream(self):
        totals = empty_token_usage()
        delta = {
            "type": "token_count",
            "event_id": "request-1",
            "info": {"last_token_usage": {"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 3}},
        }
        observe(AttemptUsage(totals, "a"), delta)
        restarted = AttemptUsage(json.loads(json.dumps(totals)), "a")
        self.assertFalse(observe(restarted, delta))
        observe(restarted, {
            "type": "token_count",
            "info": {
                "last_token_usage": {"input_tokens": 40, "cached_input_tokens": 21, "output_tokens": 9},
                "total_token_usage": {"input_tokens": 50, "cached_input_tokens": 25, "output_tokens": 12},
            },
        })
        observe(restarted, snapshot(50, 25, 12))
        self.assertEqual(restarted.exact["total_tokens"], 49)
        self.assertEqual(restarted.totals["total_tokens"], 62)

    def test_only_advancing_snapshot_of_same_session_covers_missing_usage(self):
        totals = empty_token_usage()
        observe(AttemptUsage(totals, "a"), snapshot(100, 40, 20))
        interrupted = AttemptUsage(totals, "a")
        observe(interrupted, {"type": "turn.started"})
        observe(interrupted, {
            "type": "token_count", "total_token_usage": snapshot(110, 45, 22)["usage"],
        })
        self.assertFalse(interrupted.complete)
        finish_attempt(totals, 2, "a", False, {"total_tokens": 90})
        finish_attempt(totals, 3, "b", False, {"total_tokens": 10})
        finish_attempt(totals, 4, None, False, {"total_tokens": 1})

        observe(AttemptUsage(totals, "a"), snapshot(100, 40, 20))
        observe(AttemptUsage(totals, "a"), snapshot(110, 45, 22))
        observe(AttemptUsage(totals, "a"), {"type": "token_count", "usage": {"input_tokens": 3}})
        self.assertEqual(totals["estimated_missing_tokens"], 101)
        observe(AttemptUsage(totals, "a"), snapshot(130, 50, 25))
        self.assertEqual(totals["total_tokens"], 155)
        self.assertEqual(totals["estimated_missing_tokens"], 11)
        observe(AttemptUsage(totals, "b"), snapshot(11, 0, 3))
        self.assertEqual(totals["total_tokens"], 169)
        self.assertEqual(totals["estimated_missing_tokens"], 1)
        self.assertEqual(totals["rounds_missing_usage"], 1)
        self.assertTrue(totals["partial"])

    def test_crash_recovery_and_read_only_recalculation(self):
        with tempfile.TemporaryDirectory() as tmp:
            task_dir = Path(tmp) / "tasks" / "usage-task"
            task_dir.mkdir(parents=True)
            state_path = task_dir / "state.json"
            log = task_dir / "codex_round_0_attempt_1.jsonl"
            usage = empty_token_usage()
            state = {
                "execution_attempts": 1,
                "token_usage": usage,
                "usage_in_flight": {"attempt": 1, "round": 0, "thread_id": "a", "before": deepcopy(usage)},
            }
            live = AttemptUsage(usage, "a")
            log_lines = [{"type": "thread.started", "thread_id": "a"}, {"type": "turn.started"}]
            # One increment saved before the crash and the final cumulative
            # event written to raw JSONL before its state update.
            delta = {"type": "token_count", "usage": {"input_tokens": 20, "output_tokens": 3}}
            observe(live, delta)
            log_lines += [delta, snapshot(40, 0, 5), snapshot(40, 0, 5)]
            log.write_text("".join(json.dumps(event) + "\n" for event in log_lines), encoding="utf-8")
            state_path.write_text(json.dumps(state), encoding="utf-8")

            restarted = json.loads(state_path.read_text(encoding="utf-8"))
            recover_interrupted_usage(task_dir, restarted)
            recover_interrupted_usage(task_dir, restarted)
            self.assertEqual(restarted["token_usage"]["total_tokens"], 45)
            self.assertEqual(restarted["token_usage"]["rounds_with_usage"], 1)

            restarted["execution_attempts"] = 2
            state_path.write_text(json.dumps(restarted), encoding="utf-8")
            before = {path: path.read_bytes() for path in (state_path, log)}
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = main(["--home", tmp, "recalculate-usage", "--task-id", "usage-task"])
            self.assertEqual(code, 0)
            replayed = json.loads(buf.getvalue())["token_usage"]
            self.assertEqual(replayed["total_tokens"], 45)
            self.assertEqual(replayed["rounds_missing_usage"], 1)  # Attempt 2's raw log is missing.
            self.assertTrue(replayed["partial"])
            self.assertEqual({path: path.read_bytes() for path in before}, before)
