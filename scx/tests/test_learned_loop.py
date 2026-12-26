"""RC2 tests use a private state directory or in-memory kernel. No privileged actions."""

import asyncio
import contextlib
import io
import json
import sys
import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from agent.lifecycle.simulator import setup
from agent.resourcectl import Resourcectl, ResourcectlError
from agent.shadow.reference import demo_event
from agent.switch_cost.model import Gate
from baseline import r2
from eulerscope import calibration, core, learned
from eulerscope.__main__ import main, parse
from eulerscope.loop import Controller
from eulerscope.sandbox import Sandbox


def positive(policy="scx_rusty"):
    return setup({"name": "test", "label": "test", "policy": policy})


class ClosedLoop(unittest.IsolatedAsyncioTestCase):
    def controller(self, fake, pair=None, apply=True):
        self.events = []
        return Controller(
            *(pair or positive()),
            fake,
            fake.observe,
            lambda: fake.now,
            lambda k, t, d: self.events.append(d),
            apply=apply,
            simulated=True,
        )

    async def test_frozen_no_rule_fallback(self):
        f = Sandbox()
        ref = core.reference()
        c = self.controller(f, (ref, Gate(ref.rules)))
        await c.run(f.feed)
        self.assertTrue(
            any(
                e.get("decision", {}).get("learned", {}).get("predictions_pct")
                for e in self.events
            )
        )
        self.assertEqual(f.calls, [])

    async def test_no_switch_tool_in_preview(self):
        f = Sandbox()
        c = self.controller(f, apply=False)
        with self.assertRaises(KeyError):
            c.tools["sched.switch"]
        await c.run(f.feed)
        self.assertEqual(c.outcome, "would_load")
        self.assertEqual(f.calls, [])

    async def test_cold_start(self):
        f = Sandbox()
        ref, _ = positive()
        c = self.controller(f, (ref, Gate(ref.rules)))
        await c.run(f.feed)
        self.assertTrue(
            any(
                e.get("lifecycle", {}).get("reason") == "cost_cold_start"
                for e in self.events
            )
        )
        self.assertEqual(f.calls, [])

    async def test_low_budget(self):
        f = Sandbox()
        c = self.controller(f)
        await c.run(partial(f.feed, deadline=4100))
        self.assertEqual(c.outcome, "insufficient_session_time")
        self.assertFalse(f.calls)

    async def test_loss_rollback(self):
        f = Sandbox()
        c = self.controller(f)
        await c.run(partial(f.feed, loss=True))
        self.assertEqual([p for _, p in f.calls], ["scx_rusty", "default"])
        self.assertTrue(any(e.get("reason") == "performance_loss" for e in self.events))
        self.assertEqual(c.machine.state, "cooldown")

    async def test_soft_original_query(self):
        f = Sandbox()
        c = self.controller(f, positive("scx_lavd"))
        await c.run(f.feed)
        self.assertEqual([p for _, p in f.calls], ["scx_lavd", "default"])
        self.assertEqual(
            [e["request_id"] for e in self.events if e.get("action") == "query"],
            [f.calls[-1][0]],
        )
        self.assertEqual(len(set(c.confirmed)), 2)

    async def test_end_session_restore(self):
        f = Sandbox()
        c = self.controller(f)
        await c.run(partial(f.feed, windows=6))
        self.assertEqual([p for _, p in f.calls], ["scx_rusty", "default"])
        self.assertTrue(any(e.get("reason") == "end_of_session" for e in self.events))

    async def test_interrupted_after_load(self):
        f = Sandbox()
        c = self.controller(f)

        async def interrupt(control):
            await f.feed(control, windows=5)
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await c.run(interrupt)
        self.assertEqual([p for _, p in f.calls], ["scx_rusty", "default"])

    async def test_foreign_process(self):
        class Takeover(Sandbox):
            ticks = 123

            def observe(self, status):
                identity = super().observe(status)
                if status["pid"]:
                    identity["start_ticks"] = self.ticks
                    self.ticks += 1
                return identity

        f = Takeover()
        with self.assertRaisesRegex(
            ResourcectlError, "Kernel generation, process identity"
        ):
            await self.controller(f).run(f.feed)
        self.assertEqual(len(f.calls), 1)
        self.assertFalse(any(e.get("reason") == "end_of_session" for e in self.events))
        self.assertTrue(any(e.get("event") == "handoff" for e in self.events))

    async def test_unknown_restore_never_reissued(self):
        class Lost(Sandbox):
            async def switch(self, uid, target, timeout):
                result = await super().switch(uid, target, timeout)
                if target == "default":
                    raise ResourcectlError("lost response")
                return result

        f = Lost()
        with self.assertRaisesRegex(ResourcectlError, "lost response"):
            await self.controller(f).run(f.feed)
        self.assertEqual(len(f.calls), 2)
        self.assertTrue(
            any(e.get("event") == "switch_result_unknown" for e in self.events)
        )
        self.assertTrue(any(e.get("event") == "handoff" for e in self.events))

    async def test_wrong_snapshot(self):
        class Bad(Sandbox):
            async def status(self):
                data = await super().status()
                if self.result:
                    data["last_switch_result"] = dict(self.result, request_id="foreign")
                return data

        f = Bad()
        with self.assertRaises((ValueError, ResourcectlError)):
            await self.controller(f).run(f.feed)
        self.assertEqual(len(f.calls), 1)

    async def test_real_subprocess_cli_and_independent_status(self):
        # The transport and status reads are real subprocesses. Only sysfs is replaced.
        with tempfile.TemporaryDirectory() as folder:
            mock = Resourcectl(
                [
                    sys.executable,
                    "-E",
                    "-s",
                    "-B",
                    "-m",
                    "agent.mock_resourcectl",
                    "--state",
                    folder + "/state",
                    "--samples",
                    folder + "/unused",
                ]
            )
            fake = Sandbox()

            def observe(status):
                fake.policy = status["active_policy"]
                fake.generation = int(status["last_switch_result"] is not None)
                if fake.generation:
                    fake.now += 150
                return fake.observe(status)

            ctrl = Controller(
                *positive(),
                mock,
                observe,
                lambda: fake.now,
                lambda *args: None,
                apply=True,
                simulated=True,
            )
            await ctrl.run(partial(fake.feed, windows=7))
            last = await mock.status()
            self.assertEqual(len(ctrl.confirmed), 2)
            self.assertEqual(last["active_policy"], "default")
            self.assertEqual(
                last["last_switch_result"]["request_id"], ctrl.confirmed[-1]
            )

    async def test_input_clock_guard(self):
        f = Sandbox()
        c = self.controller(f)
        f.now = 2500
        with self.assertRaisesRegex(ValueError, "Stale"):
            await c.step(demo_event(1), 30000)
        self.assertFalse(f.calls)

    async def test_invalid_live_platform(self):
        with (
            patch.object(
                learned, "require_r2", side_effect=ValueError("R2 unavailable")
            ),
            patch.object(learned, "spawn") as spawn,
        ):
            with self.assertRaises(ValueError):
                await learned.run(
                    *positive(), lambda *args: None, seconds=20, apply=True
                )
            spawn.assert_not_called()


class Calibration(unittest.IsolatedAsyncioTestCase):
    async def make(self, directory):
        f = Sandbox()

        async def point():
            status = await f.status()
            return status, f.observe(status)

        for b in range(1, 7):
            for policy in r2.POLICIES:
                stem = f"{b}-{policy}"
                if policy != "default":
                    await f.switch(stem, policy, 10)
                f.now += 1000
                data = {
                    "before": await point(),
                    "run_id": stem,
                    "suite": "rc2-cpu2",
                    "split": "train",
                    "r2": r2.DIGESTS,
                    "rows": [],
                }
                for i in range(1, 16):
                    f.now += 1000
                    sample = demo_event(i, policy=policy)["sample"]
                    sample["ts_ms"] = f.now
                    sample["sample_id"] = f"{stem}:{i}"
                    n = {"default": 24000, "scx_rusty": 28800, "scx_lavd": 21000}[
                        policy
                    ]
                    raw = {
                        "end_ms": f.now,
                        "start_ms": f.now - 1000,
                        "worker_blocks": [n, n],
                    }
                    data["rows"].append({"sample": sample, "raw": raw})
                data["after"] = await point()
                (directory / (stem + ".json")).write_text(json.dumps(data))
                if policy != "default":
                    await f.switch(stem + "-end", "default", 10)
                    (directory / (stem + ".restore.json")).write_text(
                        json.dumps(await point())
                    )

    async def test_strategy_rechecks_training(self):
        from unittest.mock import AsyncMock

        from agent.llm.provider import Call, Turn
        from eulerscope import strategy

        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            await self.make(folder)
            fairness = {}
            ref, _ = calibration.read_training(
                folder, core.reference().rules, fairness=fairness
            )
            stub = AsyncMock()
            stub.transport = []
            stub.complete.return_value = Turn(
                calls=(
                    Call(
                        "a",
                        "propose_policy",
                        json.dumps(
                            {
                                "target": "scx_rusty",
                                "reason": "best_net",
                                "evidence": "cpu2_pairs",
                            }
                        ),
                    ),
                )
            )
            with patch.object(strategy, "configure", return_value=stub):
                plan = await strategy.propose("training", "deepseek", ref, fairness)
            self.assertEqual(plan["state"], "pending")
            with patch.object(learned, "run") as live:
                output = folder / "output"
                output.mkdir()
                await strategy.execute(
                    plan, strategy.Ticket(plan), plan["id"], output, folder
                )
                self.assertEqual(live.await_args.kwargs["approved_target"], "scx_rusty")
                with (folder / "1-default.json").open("a") as changed:
                    changed.write(" ")
                with self.assertRaisesRegex(ValueError, "digest"):
                    await strategy.execute(
                        plan, strategy.Ticket(plan), plan["id"], folder, folder
                    )
                self.assertEqual(live.await_count, 1)

    async def test_refit_raw_counters_to_controller(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            await self.make(folder)
            rules = core.reference().rules
            ref, _ = calibration.read_training(folder, rules)
            pair = calibration.read_training(folder, rules, ref.provenance["sha256"])
            fake = Sandbox()
            ctrl = Controller(
                *pair,
                fake,
                fake.observe,
                lambda: fake.now,
                lambda *args: None,
                apply=True,
                simulated=True,
            )
            await ctrl.run(fake.feed)
            self.assertEqual([p for _, p in fake.calls], ["scx_rusty", "default"])
            with self.assertRaisesRegex(ValueError, "digest"):
                calibration.read_training(folder, rules, "0" * 64)
            path = folder / "1-default.json"
            doc = json.loads(path.read_text())
            doc["split"] = "eval"
            path.write_text(json.dumps(doc))
            with self.assertRaisesRegex(ValueError, "Invalid training"):
                calibration.read_training(folder, rules)

    async def test_missing_receipt_or_weak_prefix(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            await self.make(folder)
            rules = core.reference().rules
            path = folder / "6-scx_rusty.json"
            doc = json.loads(path.read_text())
            doc["rows"][0]["raw"]["worker_blocks"] = [1000, 1000]
            path.write_text(json.dumps(doc))
            _, gate = calibration.read_training(folder, rules)
            self.assertFalse(
                gate.assess("cpu", "scx_rusty", 4000, 20, allowed=True)["target"]
            )
            (folder / "6-scx_rusty.restore.json").unlink()
            with self.assertRaises(ValueError):
                calibration.read_training(folder, rules)

    async def test_same_boot_chronology_guard(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            await self.make(folder)
            rules = core.reference().rules
            ref, gate = calibration.read_training(folder, rules)
            fake = Sandbox()
            fake.now = ref.provenance["end_ms"]
            with (
                patch.object(learned, "machine", return_value=fake),
                patch.object(learned, "require_r2", return_value=r2.DIGESTS),
                patch.object(learned.r2, "observe", fake.observe),
                patch.object(learned, "stream") as stream,
            ):
                with self.assertRaisesRegex(ValueError, "chronological"):
                    await learned.run(
                        ref, gate, lambda *args: None, seconds=20, apply=True
                    )
                stream.assert_not_called()
            self.assertEqual(fake.calls, [])


class Modes(unittest.TestCase):
    def test_cli_isolation(self):
        self.assertFalse(parse(["learned"]).apply)
        for args in (
            ["learned-demo", "--apply"],
            ["learned", "--app"],
            ["learned", "--sha256", "x"],
            ["learned", "--training", "x"],
            ["learned", "--resourcectl", "x"],
            ["learned", "--seconds", "0"],
        ):
            with (
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                parse(args)

    def test_sandbox_label(self):
        with (
            tempfile.TemporaryDirectory() as d,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            out = Path(d) / "run"
            self.assertEqual(main(["learned-demo", "--out", str(out)]), 0)
            result = json.loads((out / "result.json").read_text())
            self.assertEqual(result["model"]["kind"], "synthetic")
            self.assertEqual(result["real_requests"], 0)
            self.assertFalse(result["execution_enabled"])
            self.assertEqual(result["final_policy"], "default")
            self.assertEqual(result["soft_timeouts"], 1)
