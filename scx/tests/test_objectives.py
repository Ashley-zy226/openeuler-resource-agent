"""RC3.4 uses only simulated requests and local evidence."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agent.llm.provider import Call, Turn
from eulerscope import objectives as o
from eulerscope import strategy
from eulerscope.__main__ import parse


class MultiObjective(unittest.TestCase):
    def setUp(self):
        self.rows = o.demo()

    def test_horizon_does_not_change_screening(self):
        short, long = [o.evaluate(self.rows, "timer1", t) for t in (15, 30)]
        self.assertEqual(short["allowed"], "scx_rusty")
        self.assertEqual(long["allowed"], "scx_lavd")
        for result in (short, long):
            s = result["scores"]["scx_lavd"]
            self.assertTrue(s["screen_pass"])
            self.assertEqual(s["max_roundtrip_ms"], 2050)
            self.assertAlmostEqual(s["median_drop_pct"], 29)
        self.assertEqual(short["scores"]["scx_lavd"]["reasons"], ["cost"])

    def test_single_bad_block_vetoes(self):
        result = o.evaluate(self.rows, "rpc1", 60)
        self.assertEqual(result["allowed"], "default")
        a, b = result["scores"].values()
        self.assertEqual(a["reasons"], ["background"])
        self.assertEqual(b["reasons"], ["miss_rate", "p99"])
        self.assertEqual(b["hits"], 2)

    def test_equal_limits_and_two_hits(self):
        for r in self.rows:
            if r["profile"] == "timer1" and r["policy"] == "scx_rusty":
                r.update(
                    p99_us=5000 if r["block"] == 2 else 900,
                    miss_pct=1,
                    mib_s=980,
                    restore_ms=1200,
                )
        result = o.evaluate(self.rows, "timer1", 15)
        self.assertEqual(result["allowed"], "scx_rusty")
        self.assertEqual(result["scores"]["scx_rusty"]["hits"], 2)
        self.rows[1]["restore_ms"] += 1
        self.assertEqual(o.evaluate(self.rows, "timer1", 15)["allowed"], "default")

    def test_invalid_metrics(self):
        for key, value in (
            ("p99_us", float("nan")),
            ("mib_s", 0),
            ("miss_pct", -1),
            ("miss_pct", 2),
            ("load_ms", False),
            ("restore_ms", None),
            ("tasks", 2999),
            ("block", 3),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                rows = o.demo()
                rows[1][key] = value
                o.evaluate(rows, "timer1", 15)

    def test_invalid_campaign(self):
        for rows in (self.rows[:-1], self.rows[::-1], [self.rows[0]] * 18):
            with self.assertRaises(ValueError):
                o.evaluate(rows, "rpc1", 30)
        for profile, t in (("cpu2", 5), ("timer1", 0), ("rpc1", 15.0)):
            with self.assertRaises(ValueError):
                o.evaluate(self.rows, profile, t)

    def test_import(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            decisions = []
            for profile in o.PROFILES:
                for p, s in o.evaluate(self.rows, profile, 15)["scores"].items():
                    decisions.append(
                        {
                            "profile": profile,
                            "policy": p,
                            "hits": s["hits"],
                            "total": 3,
                            "needed": 2,
                            "median_pct": s["median_drop_pct"],
                            "verdict": "screen_pass" if s["screen_pass"] else "failed",
                        }
                    )
            doc = {
                "stage": "ipc",
                "phase": "screen",
                "trials": self.rows,
                "decisions": decisions,
                "environment": {"boot": "fake"},
            }
            acc = {
                "stage": "ipc",
                "phase": "screen",
                "measurement": "PASS",
                "host": "PASS",
                "requests": 24,
                "workers": 45,
                "receipt_files": 55,
                "trial_step_logs": 54,
                "trials": 18,
                "foreground_requests": 54000,
                "start_enable_seq": 80,
                "last_kernel": {
                    "boot": "fake",
                    "enable_seq": 92,
                    "state": "disabled",
                    "pid": None,
                    "ops": None,
                },
                "groups": [{"first": i, "last": i + 2} for i in range(1, 19, 3)],
                "archive_sha256": "a" * 64,
                "host_sha256": "b" * 64,
                "kit_manifest_sha256": o.KIT,
                "anchor_sha256": o.ANCHOR,
                "confirm_authorized": False,
                "automatic_scheduling": False,
            }

            def write():
                manifest = ""
                for file, value in (("review.json", doc), ("acceptance.json", acc)):
                    raw = json.dumps(value).encode()
                    (folder / file).write_bytes(raw)
                    manifest += o.sha(raw) + "  " + file + "\n"
                (folder / "SHA256SUMS").write_bytes(manifest.encode())
                return o.sha(manifest.encode())

            pin = write()
            self.assertEqual(o.load_review(folder, pin), self.rows)
            with self.assertRaises(ValueError):
                o.load_review(folder, "0" * 64)
            (folder / "review.json").write_text("{}")
            with self.assertRaises(ValueError):
                o.load_review(folder, pin)
            acc["host"] = "PENDING_HOST"
            with self.assertRaises(ValueError):
                o.load_review(folder, write())
            acc["host"] = "PASS"
            decisions[0]["hits"] = 0
            with self.assertRaises(ValueError):
                o.load_review(folder, write())

    def test_no_execution(self):
        with self.assertRaises(ValueError):
            strategy.run(parse(["strategy", "--ipc-demo", "--apply"]))
        with self.assertRaises(ValueError):
            o.context(Path("."), None)


class ModelGate(unittest.IsolatedAsyncioTestCase):
    async def test_model_cannot_override_cost(self):
        client = AsyncMock()
        client.transport = []
        client.complete.return_value = Turn(
            calls=(
                Call(
                    "id",
                    "propose_ipc",
                    json.dumps(
                        {
                            "target": "scx_lavd",
                            "reason": "best_tail",
                            "evidence": "timer1_pairs",
                        }
                    ),
                ),
            )
        )
        with patch.object(strategy, "configure", return_value=client):
            for t, state in [(15, "veto"), (30, "recommend")]:
                plan = await strategy.propose_ipc(o.context(), "deepseek", "timer1", t)
                self.assertEqual(plan["state"], state)
                self.assertFalse(plan["execution_enabled"])
                with self.assertRaises(ValueError):
                    strategy.Ticket(plan).consume(plan, plan["id"])
            with self.assertRaises(ValueError):
                await strategy.propose_ipc(o.context(), "deepseek", "rpc1", 15)
