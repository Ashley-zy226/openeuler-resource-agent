"""No model downloads, API tokens or real system calls. A loopback server tests the wire."""

import asyncio
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from agent.llm.planner import Limits, plan
from agent.llm.provider import Call, ProviderError, Turn, configure, decode_turn
from agent.llm.tools import ToolBox
from eulerscope import advisor, core
from eulerscope.__main__ import main, parse


def call(uid, name, **args):
    return Call(uid, name, json.dumps(args))


def declare(first="switch_cost", uid="p"):
    return Turn(calls=(call(uid, "plan_task", objective="estimate_cost", first=first),))


class Script:
    def __init__(self, *turns):
        self.turns = iter(turns)
        self.log = []

    async def complete(self, messages, tools, timeout):
        self.log.append(list(messages))
        return next(self.turns)


class Planning(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tools = advisor.capabilities(core.reference())
        self.events = []

    async def run_script(self, provider, limits=None):
        return await plan(
            provider,
            self.tools,
            "诊断延迟",
            lambda event, **kw: self.events.append((event, kw)),
            limits or Limits(),
        )

    async def test_multi_call_and_reuse(self):
        for _ in range(2):
            script = Script(
                declare(),
                Turn(calls=(call("a", "switch_cost"), call("b", "latency_limits"))),
                Turn("[E1] [E2]"),
            )
            result = await self.run_script(script)
            self.assertEqual(result["evidence"]["E1"]["data"]["load_ms"], 323)
            self.assertEqual(result["calls"], 3)
            self.assertEqual(
                [m["tool_call_id"] for m in script.log[-1][-2:]], ["a", "b"]
            )
            self.assertNotIn("plan_task", self.tools.specs)

    async def test_reject_then_replan(self):
        script = Script(
            declare(),
            Turn(calls=(call("bad", "sched_switch", target="scx_lavd"),)),
            declare("policy_screen", "p2"),
            Turn(calls=(call("c", "policy_screen", profile="cpu4"),)),
            Turn("保持 [E1]"),
        )
        result = await self.run_script(script)
        self.assertEqual(len(result["plans"]), 2)
        self.assertIn("unknown_tool", script.log[2][-1]["content"])
        self.assertEqual(result["evidence"]["E1"]["args"]["profile"], "cpu4")

    async def test_bad_arguments_do_not_dispatch(self):
        calls = tuple(
            Call(f"bad{i}", "policy_screen", s)
            for i, s in enumerate(
                [
                    '{"profile":"cpu2","file":"/tmp/x"}',
                    '{"profile":"cpu4","profile":"cpu4"}',
                    "{}",
                    '{"profile":"../../etc"}',
                    '{"profile":NaN}',
                    "[]",
                    "oops",
                ]
            )
        )
        result = await self.run_script(
            Script(
                declare("policy_screen"),
                Turn(calls=calls),
                Turn(calls=(call("good", "policy_screen", profile="cpu2"),)),
                Turn("ok [E1]"),
            )
        )
        self.assertEqual(sum(k == "rejected" for k, _ in self.events), 7)
        self.assertEqual(len(result["evidence"]), 1)

    async def test_wrong_order_and_duplicate(self):
        await self.run_script(
            Script(
                Turn(calls=(call("1", "switch_cost"),)),
                declare(),
                Turn(calls=(call("2", "latency_limits"),)),
                Turn(calls=(call("3", "switch_cost"), call("4", "switch_cost"))),
                Turn("[E1]"),
            )
        )
        self.assertEqual(
            [v["error"] for k, v in self.events if k == "rejected"],
            ["plan_first", "follow_plan_or_replan", "already_observed"],
        )

    async def test_invented_reference_repaired(self):
        result = await self.run_script(
            Script(
                declare(),
                Turn(calls=(call("1", "switch_cost"),)),
                Turn("[E90]"),
                Turn("[E1]"),
            )
        )
        self.assertEqual(result["rounds"], 4)

    async def test_budgets_and_id_reuse(self):
        for script, limits in [
            (Script(Turn("no evidence")), Limits(rounds=1)),
            (
                Script(declare(), Turn(calls=(call("1", "switch_cost"),))),
                Limits(calls=1),
            ),
            (Script(declare(), Turn(calls=(call("p", "switch_cost"),))), Limits()),
        ]:
            with self.assertRaises(ProviderError):
                await self.run_script(script, limits)

    async def test_timeout(self):
        class Slow:
            async def complete(self, *args):
                await asyncio.sleep(1)

        with self.assertRaisesRegex(ProviderError, "timeout"):
            await self.run_script(Slow(), Limits(turn_seconds=0.01))

    async def test_tool_failure_redacted(self):
        self.tools = ToolBox()

        def faulty():
            raise RuntimeError("hidden details")

        self.tools.register("switch_cost", "test", {}, faulty)
        with self.assertRaisesRegex(ProviderError, "Tool failed") as err:
            await self.run_script(
                Script(declare(), Turn(calls=(call("a", "switch_cost"),)))
            )
        self.assertNotIn("hidden", str(err.exception))

    async def test_all_builtin_tools(self):
        for name in self.tools.specs:
            data = await self.tools.invoke(
                name, {"profile": "cpu2"} if name == "policy_screen" else {}
            )
            self.assertIn("source", data)
        self.assertFalse(
            set(self.tools.specs) & {"sched_switch", "shell", "cgroup_set"}
        )


class Backend(unittest.TestCase):
    def test_configuration(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "", "DEEPSEEK_API_KEY": "test"}):
            with self.assertRaises(ValueError):
                configure("openai", "m", None)
            self.assertTrue(configure("deepseek", "m", None).deepseek)
            self.assertEqual(configure("ollama", "m", None).endpoint.port, 11434)
            for name, base in [
                ("compatible", "http://external.invalid/v1"),
                ("compatible", "https://id:key@example.com"),
                ("deepseek", "https://other.invalid"),
            ]:
                with self.assertRaises(ValueError):
                    configure(name, "m", base)

    def test_parser(self):
        for data in (
            b"garbage",
            b'{"choices":[]}',
            b'{"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"length"}]}',
        ):
            with self.assertRaises(ProviderError):
                decode_turn(data)

    def test_no_apply(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parse(["ask", "q", "--apply"])

    def test_cli_fixture(self):
        with (
            tempfile.TemporaryDirectory() as d,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            for i, goal in enumerate(["cpu2", "cpu4", "rpc", "开销", "当前状态"]):
                path = Path(d) / str(i)
                self.assertEqual(main(["ask", goal, "--out", str(path)]), 0)
                result = json.loads((path / "result.json").read_text())
                self.assertTrue(result["complete"] and result["mock"])
                self.assertEqual(result["real_requests"], 0)
                self.assertFalse(result["execution_enabled"])

    def test_fixture_isolation(self):
        with (
            tempfile.TemporaryDirectory() as d,
            contextlib.redirect_stdout(io.StringIO()),
            patch.object(advisor, "capabilities", side_effect=AssertionError),
        ):
            path = Path(d) / "fixture"
            self.assertEqual(main(["ask", "成本", "--fixture", "--out", str(path)]), 0)
            outcome = json.loads((path / "result.json").read_text())
            self.assertEqual(
                outcome["evidence"]["E1"]["data"]["source"], "synthetic_fixture"
            )
            self.assertEqual(outcome["model_rounds"], 3)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parse(["ask", "cost", "--fixture", "--r2-status"])

    def test_missing_key_no_silent_mock(self):
        with (
            tempfile.TemporaryDirectory() as d,
            patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}),
            contextlib.redirect_stderr(io.StringIO()),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            out = Path(d) / "run"
            self.assertEqual(
                main(
                    [
                        "ask",
                        "cost",
                        "--provider",
                        "deepseek",
                        "--model",
                        "test",
                        "--out",
                        str(out),
                    ]
                ),
                1,
            )
            data = json.loads((out / "result.json").read_text())
            self.assertFalse(data["mock"] or data["complete"])
            self.assertEqual(data["model_rounds"], 0)

    def test_http_multi_round(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                payload = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                requests.append((self.path, self.headers.get("Authorization"), payload))
                msg = {"role": "assistant", "content": None}
                if len(requests) < 3:
                    c = (
                        declare().calls[0]
                        if len(requests) == 1
                        else call("k", "switch_cost")
                    )
                    msg["tool_calls"] = [
                        {
                            "id": c.id,
                            "type": "function",
                            "function": {"name": c.name, "arguments": c.arguments},
                        }
                    ]
                else:
                    msg["content"] = "加载 323 ms [E1]"
                self.send_response(200)
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "choices": [
                                {
                                    "message": msg,
                                    "finish_reason": "tool_calls"
                                    if msg["content"] is None
                                    else "stop",
                                }
                            ]
                        }
                    ).encode()
                )

        with (
            ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server,
            tempfile.TemporaryDirectory() as d,
            patch.dict(os.environ, {"EULERSCOPE_LLM_KEY": "fake-private-token"}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            out = Path(d) / "a"
            try:
                rc = main(
                    [
                        "ask",
                        "切换成本",
                        "--provider",
                        "compatible",
                        "--base-url",
                        f"http://127.0.0.1:{server.server_port}/v1",
                        "--model",
                        "demo",
                        "--out",
                        str(out),
                    ]
                )
            finally:
                server.shutdown()
                worker.join()
            self.assertEqual(rc, 0)
            self.assertEqual(len(requests), 3)
            url, auth, body = requests[-1]
            self.assertEqual(
                (url, auth), ("/v1/chat/completions", "Bearer fake-private-token")
            )
            self.assertEqual(body["messages"][-1]["tool_call_id"], "k")
            self.assertEqual(
                json.loads(body["messages"][-1]["content"])["data"]["restore_ms"], 102
            )
            self.assertNotIn(
                "fake-private-token", "".join(p.read_text() for p in out.iterdir())
            )
            self.assertFalse(json.loads((out / "result.json").read_text())["mock"])
