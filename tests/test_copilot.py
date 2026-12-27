import asyncio
import http.client
import json
import socket
import threading
import unittest
from unittest.mock import patch

from agent.copilot import REQUIRED, Local, coverage, session, toolbox
from agent.monitor import page
from agent.risk import intent
from agent.studio import server
from scx.agent.llm.provider import Call, Turn


def run(*args, **kwargs):
    return asyncio.run(session(*args, **kwargs))


class CopilotTests(unittest.TestCase):
    def test_evidence_and_limits(self):
        with patch("agent.copilot.configure") as configure:
            report = run("前台延迟与后台吞吐损失不超过5%")
            configure.assert_not_called()
        self.assertEqual(report["decision"]["candidate"], "fg.weight.v402")
        self.assertFalse(report["execution"])
        self.assertEqual(
            {x["tool"] for x in report["evidence"].values()}, set(REQUIRED)
        )
        self.assertEqual(set(report["citations"]), set(report["evidence"]))
        values = {x["tool"]: x["data"] for x in report["evidence"].values()}
        self.assertEqual(values["paired_v4"]["median_drop"], 27.06)
        self.assertEqual(values["paired_rpc"]["hits"], 1)
        self.assertEqual(values["compare_cpu"]["pairs"], 12)
        self.assertEqual(values["replay_v4"]["windows"], 75)
        self.assertEqual(values["replay_v4"]["changes"][-1]["weight"], 100)

    def test_strict(self):
        x = run("前台延迟，后台吞吐损失不超过1％", limit=5)
        self.assertIn("最差后台吞吐损失超过目标上限", x["decision"]["blockers"])
        self.assertIsNone(x["decision"]["candidate"])

    def test_independent_batch(self):
        data = run("降低延迟", "integration", 3)
        self.assertEqual(data["decision"]["action"], "hold")
        self.assertEqual(data["evidence"]["E2"]["data"]["median_drop"], -7.38)

    def test_no_extrapolation(self):
        for goal in (
            "只读观察延迟",
            "吞吐",
            "六核前台请求",
            "纯计算降低延迟",
            "sudo",
            "未知",
        ):
            self.assertEqual(run(goal)["decision"]["action"], "hold")

    def test_bad_limits(self):
        for value in (-1, 101, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                intent("延迟", value)
        for goal in ("", "目标 5%", "损失-1%", "延迟" * 300):
            with self.assertRaises(ValueError):
                intent(goal)

    def test_missing_refs(self):
        self.assertIn("risk_gate", coverage([{"tool": "paired_v4"}], ""))

    def test_mock_without_numbers_falls_back(self):
        provider = Local(intent("延迟"))
        with patch("agent.copilot.configure", return_value=provider):
            result = run("只读前台延迟", online=True)
        self.assertEqual(result["source"], "local")
        self.assertTrue(result["online_rejections"])
        self.assertIsNone(result["decision"]["candidate"])
        self.assertFalse(result["execution"])

    def test_disallowed_action(self):
        class Bad:
            async def complete(self, *args):
                return Turn(calls=(Call("attempt", "sched_switch", "{}"),))

        tools, _ = toolbox(intent("延迟"), "block", 1)
        self.assertNotIn("sched_switch", tools.specs)
        with patch("agent.copilot.configure", return_value=Bad()):
            result = run("只读前台延迟", online=True)
        self.assertEqual(result["source"], "local")
        self.assertTrue(result["notice"])
        self.assertEqual(result["decision"]["action"], "hold")

    def test_no_key(self):
        with patch.dict("os.environ", DEEPSEEK_API_KEY=""):
            result = run("降低前台延迟", online=True)
        self.assertEqual(result["source"], "local")
        self.assertIsNotNone(result["notice"])

    def test_escape(self):
        goal = "延迟</script><bad>"
        html = page({}, {"任务": run(goal)})
        self.assertNotIn(goal, html)
        self.assertIn('id="custom" hidden', html)
        self.assertNotIn('id="planner"', page({"trial": 2}))

    def test_studio_boundary(self):
        with server(0) as app:
            t = threading.Thread(target=app.serve_forever, daemon=True)
            t.start()
            try:
                origin = "http://127.0.0.1:" + str(app.server_port)

                def post(source, **extra):
                    conn = http.client.HTTPConnection(
                        "127.0.0.1", app.server_port, timeout=3
                    )
                    body = dict(dataset="block", block=1, goal="前台延迟", **extra)
                    try:
                        conn.request(
                            "POST",
                            "/plan",
                            json.dumps(body),
                            {"Origin": source, "Content-Type": "application/json"},
                        )
                        resp = conn.getresponse()
                        return resp.status, json.loads(resp.read())
                    finally:
                        conn.close()

                self.assertEqual(post("https://invalid.example")[0], 403)
                self.assertEqual(post(origin, online=True)[0], 400)
                self.assertEqual(post(origin, apply=True)[0], 400)
                # Browsers can open an idle connection before issuing a request.
                with socket.create_connection(
                    ("127.0.0.1", app.server_port), timeout=2
                ):
                    self.assertEqual(post(origin)[1]["source"], "local")
            finally:
                app.shutdown()
                t.join()
