"""RC3.1 tool contracts, pinned data and evidence gating. Offline only."""

import asyncio
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.llm.planner import plan
from agent.llm.provider import Call, Turn
from eulerscope import advisor, cpu_screen as cpu
from eulerscope.verify_diagnosis import verify
from eulerscope.__main__ import main, parse


class Screening(unittest.TestCase):
    def test_domain_confusion(self):
        refs = [{"tool": name} for name in ("compare_cpu", "worker_fairness")]
        for text in ["四核", "4 vCPUs", "唯一硬性判据"]:
            self.assertTrue(cpu.check_evidence(refs, text))
        self.assertIsNone(cpu.check_evidence(refs, "双核四进程未达标"))

    def test_all_pairs(self):
        rows, report = cpu.paired(*(cpu.read(name) for name in cpu.PINS))
        self.assertEqual(len(rows), 18)
        self.assertEqual(
            [r["median_net_pct"] for r in report.values()],
            [-10.62, -5.27, -1.92, -5.23],
        )
        self.assertTrue(
            all(r["hits"] == 0 and r["verdict"] == "failed" for r in report.values())
        )

    def test_corrupt_input(self):
        with tempfile.TemporaryDirectory() as d, patch.object(cpu, "DATA", Path(d)):
            (Path(d) / "trials.csv").write_text("bad")
            with self.assertRaisesRegex(ValueError, "Changed CPU"):
                cpu.capabilities()

    def test_mismatched_pair(self):
        trials, pairs, decisions = (cpu.read(name) for name in cpu.PINS)
        pairs[0]["gain_pct"] = "50"
        with self.assertRaisesRegex(ValueError, "Inconsistent pair"):
            cpu.paired(trials, pairs, decisions)
        with self.assertRaisesRegex(ValueError, "Invalid trials"):
            cpu.paired(trials[:-1], pairs, decisions)

    def test_cli_exclusion(self):
        for flag in ("--r2-status", "--fixture", "--apply"):
            with (
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                parse(["ask", "why", "--cpu-screen", flag])

    def test_mock_no_other_sources(self):
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(advisor, "capabilities", side_effect=AssertionError),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            path = Path(d) / "r"
            self.assertEqual(
                main(["ask", "cpu4", "--cpu-screen", "--out", str(path)]), 0
            )
            data = json.loads((path / "result.json").read_text())
            self.assertTrue(data["mock"] and data["cpu_screen"])
            self.assertEqual(len(data["citations"]), 4)
            self.assertEqual(asyncio.run(verify(path))["matched"], 4)
            data["evidence"]["E1"]["data"] = {}
            (path / "result.json").write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "Event history"):
                asyncio.run(verify(path))
            self.assertFalse(data["execution_enabled"] or data["real_requests"])


class Diagnostic(unittest.IsolatedAsyncioTestCase):
    async def test_outputs_and_privacy(self):
        tools = cpu.capabilities()
        self.assertEqual(
            set(tools.specs),
            {
                "compare_cpu",
                "cpu_service",
                "worker_fairness",
                "load_costs",
                "trial_metrics",
            },
        )
        for name in tools.specs:
            out = await tools.invoke(
                name, {"profile": "cpu2"} if name == "trial_metrics" else {}
            )
            self.assertEqual(out["source"], cpu.SOURCE)
            for forbidden in (
                "boot_id",
                "request_id",
                "hostname",
                "/Users/",
                "/root/",
                "enable_seq",
                "ts_ms",
            ):
                self.assertNotIn(forbidden, json.dumps(out))
        trial = (await tools.invoke("trial_metrics", {"profile": "cpu4"}))["trials"]
        self.assertEqual(len(trial), 9)
        self.assertEqual(
            next(t for t in trial if t["trial"] == 16)["worker_cpu_s"],
            [5.175, 5.177, 5.178, 13.46],
        )
        fair = await tools.invoke("worker_fairness", {})
        self.assertEqual(fair["ratios"]["cpu4/scx_rusty"][-1], 0.7116)
        self.assertEqual(len(fair["violations"]), 1)
        self.assertEqual(
            (await tools.invoke("load_costs", {}))["costs"]["scx_lavd"][
                "observed_median_restore_ms"
            ],
            1036.5,
        )

    async def test_model_can_choose_order_and_repair_missing_comparison(self):
        turns = iter(
            [
                Turn(
                    calls=(
                        Call(
                            "plan",
                            "plan_task",
                            '{"objective":"compare_policies","first":"cpu_service"}',
                        ),
                    )
                ),
                Turn(calls=(Call("cpu", "cpu_service", "{}"),)),
                Turn("仅时间 [E1]"),
                Turn(calls=(Call("cost", "compare_cpu", "{}"),)),
                Turn("对照 [E1] [E2]"),
            ]
        )

        class Model:
            async def complete(self, *args):
                return next(turns)

        reasons = []
        result = await plan(
            Model(),
            cpu.capabilities(),
            "why",
            lambda kind, **kw: reasons.append(kw.get("reason")),
            evidence_rule=cpu.check_evidence,
        )
        self.assertIn("evidence_check", reasons)
        self.assertEqual(result["citations"], ["E1", "E2"])
