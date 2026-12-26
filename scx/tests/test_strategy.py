"""No network, R2 subprocess or scheduler is needed for proposal regression tests."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.llm.provider import Call, Turn
from eulerscope import strategy as s
from eulerscope.__main__ import parse
from eulerscope.sandbox import Sandbox


class Planner:
    transport = ()

    def __init__(self, target, **extra):
        self.fields = dict(
            target=target, reason="best_net", evidence="cpu2_pairs", **extra
        )

    async def complete(self, messages, tools, timeout):
        assert [tool["function"]["name"] for tool in tools] == ["propose_policy"]
        return Turn(calls=(Call("sample", "propose_policy", json.dumps(self.fields)),))


class Strategy(unittest.IsolatedAsyncioTestCase):
    async def test_screen_no_load(self):
        plan = await s.propose("screen", "mock")
        self.assertEqual(plan["state"], "hold")
        with self.assertRaises(ValueError):
            s.Ticket(plan).consume(plan, plan["id"])

    async def test_remote_veto(self):
        with patch.object(s, "configure", return_value=Planner("scx_rusty")):
            plan = await s.propose("screen", "deepseek")
        self.assertEqual(plan["state"], "veto")

    async def test_untrusted_args(self):
        for stub in [Planner("shell"), Planner("scx_rusty", apply=True)]:
            with (
                patch.object(s, "configure", return_value=stub),
                self.assertRaises(ValueError),
            ):
                await s.propose("sandbox", "deepseek")

    async def test_expired_mutated_wrong(self):
        for bad in ("expired", "mutated", "wrong"):
            plan = await s.propose("sandbox", "mock")
            ticket = s.Ticket(plan)
            if bad == "expired":
                ticket.expires = 0
            if bad == "mutated":
                plan["seconds"] = 45
            with self.assertRaises(ValueError):
                ticket.consume(plan, "invalid" if bad == "wrong" else plan["id"])

    async def test_receipt_and_replay(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(s, "configure", return_value=Planner("scx_lavd")),
            patch.object(s.learned, "run") as live,
        ):
            plan = await s.propose("sandbox", "deepseek")
            ticket = s.Ticket(plan)
            receipt = await s.execute(plan, ticket, plan["id"], Path(tmp))
            with self.assertRaises(ValueError):
                await s.execute(plan, ticket, plan["id"], Path(tmp))
            self.assertEqual(receipt["final"], "default")
            rows = receipt["events"]
            self.assertEqual(
                [e["target"] for e in rows if e["event"] == "switch_requested"],
                ["scx_lavd", "default"],
            )
            self.assertEqual(rows[-3]["event"], "switch_timeout")
            self.assertEqual(rows[-3]["request_id"], rows[-2]["request_id"])
            live.assert_not_called()

    async def test_opposite_online_target(self):
        fake = Sandbox()
        c = s.Controller(
            *s.synthetic(),
            fake,
            fake.observe,
            lambda: fake.now,
            lambda *args: None,
            apply=True,
            simulated=True,
            approved_target="scx_rusty",
        )
        await c.run(fake.feed)
        self.assertEqual(c.outcome, "proposal_mismatch")
        self.assertFalse(fake.calls)

    async def test_no_training_no_live(self):
        for args in [["--apply"], ["--training", "x", "--apply", "--sha256", "a"]]:
            with self.assertRaises(ValueError):
                s.run(parse(["strategy", *args]))
