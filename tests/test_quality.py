"""Regression checks at the CLI, telemetry and execution boundaries. No live writes."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from agent import __main__ as cli
from agent.contracts import Intent, Window
from agent.integration import audit, run
from agent.monitor import event, stopped
from agent.risk import intent
from agent.runtime import Agent, Executor
from skills.latency import LatencyProtectionSkill, SafetySkill
from tools.ports import MemoryWeight


class CommandTests(unittest.TestCase):
    def assert_usage_error(self, *args):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
            cli.main(list(args))
        self.assertEqual(stop.exception.code, 2)

    def test_only_explicit_live_apply(self):
        with patch.object(cli, "run") as dispatch:
            self.assert_usage_error("live", "--stage", "pair", "--app")
            self.assert_usage_error("live", "--stage", "continue")
            self.assert_usage_error("live", "--stage", "ready", "--apply")
            self.assert_usage_error("status", "--apply")
            dispatch.assert_not_called()
            cli.main(["live", "--stage", "pair", "--apply"])
            dispatch.assert_called_once_with("pair", True)

    def test_no_abbreviations_for_network_or_export(self):
        with (
            patch("agent.planner.plan") as plan,
            patch("agent.ablation.experiment") as study,
        ):
            self.assert_usage_error("plan", "优化前台", "--on")
            self.assert_usage_error("ablation", "--exp")
            plan.assert_not_called()
            study.assert_not_called()

    def test_authorization_is_boolean(self):
        with patch("agent.integration.subprocess.run") as runner:
            with self.assertRaises(ValueError):
                run("pair", 1)
            runner.assert_not_called()

    def test_block_bounds_checked_before_replay(self):
        with patch.object(cli, "run_replay") as replay:
            self.assert_usage_error("loop", "--dataset", "integration", "--block", "5")
            self.assert_usage_error("replay", "--block", "0")
            replay.assert_not_called()


class InputTests(unittest.TestCase):
    def test_loss_budget_must_be_explicit(self):
        for goal in (
            "前台 P99 降幅 10%",
            "前台吞吐下降 10%",
            "前台 P99 下降 10%，后台损失上限 2%",
        ):
            with self.subTest(goal=goal), self.assertRaises(ValueError):
                intent(goal)
        self.assertEqual(intent("后台吞吐量损失不超过 3％", 2)["max_loss_pct"], 2)
        with self.assertRaises(ValueError):
            intent("评估策略", True)

    def test_bad_telemetry(self):
        row = dict(
            i=1,
            busy=1,
            pending=0,
            latencies=[1000000],
            before=False,
            after=True,
            reason="protect",
        )
        self.assertEqual(event(row, 1, "test")["p99"], 1.0)
        for key, value in (
            ("i", True),
            ("busy", True),
            ("pending", False),
            ("latencies", [True]),
            ("latencies", [-1]),
            ("after", 1),
        ):
            with self.subTest(field=key), self.assertRaises(ValueError):
                event({**row, key: value}, 1, "test")

    def test_stop_matches_runner_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pair = root / "formal" / "02-v4" / "events.jsonl"
            later = root / "formal" / "03-v4" / "events.jsonl"
            self.assertFalse(stopped(pair, 2))
            (root / "stop-continue.json").touch()
            self.assertFalse(stopped(pair, 2))
            self.assertTrue(stopped(later, 3))
            (root / "stop-pair.json").touch()
            self.assertTrue(stopped(pair, 2))
            (root / "stop-pair.json").unlink()
            (root / "pair.log").write_text("STOP: keep all output, no retries")
            self.assertTrue(stopped(pair, 2))

    def test_duplicate_fields_cannot_hide_a_conflicting_weight(self):
        raw = Path(__file__).with_name("journal1.jsonl").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "journal"
            path.write_text(raw.replace('"new": 1000', '"new": 100, "new": 1000', 1))
            with self.assertRaisesRegex(ValueError, "duplicate"):
                audit(path)

    def test_malformed_journal_fields(self):
        source = Path(__file__).with_name("journal1.jsonl").read_text().splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "journal"
            for index, key, value in (
                (0, "ns", True),
                (0, "session", " "),
                (1, "old", 100.0),
                (2, "weight", 1000.0),
            ):
                rows = source.copy()
                rows[index] = json.dumps({**json.loads(rows[index]), key: value})
                path.write_text("\n".join(rows))
                with self.subTest(field=key), self.assertRaisesRegex(ValueError, key):
                    audit(path)


class ExecutionTests(unittest.TestCase):
    def test_safety_wins_even_when_registered_last(self):
        safety = SafetySkill()
        agent = Agent(MemoryWeight(), [LatencyProtectionSkill(), safety])

        def busy(index):
            return Window(index, 1.8, (1000,) * 40, (1500000,) * 40)

        agent.step(busy(1))
        self.assertEqual(agent.step(busy(2))[1].actual, 1000)
        safety.stopped = True
        proposal, receipt = agent.step(busy(3))
        self.assertEqual((proposal.source, receipt.actual), ("safety", 100))

    def test_deduplication_does_not_bypass_validation(self):
        executor = Executor(MemoryWeight())
        executor.execute("id", Intent("test", 1000, "protect"))
        with self.assertRaises(ValueError):
            executor.execute("id", Intent("test", 1000.0, "protect"))
        with self.assertRaises(ValueError):
            executor.execute(" ", Intent("test", 100, "restore"))
