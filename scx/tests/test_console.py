"""Exercise console HTTP and evidence verification without remote inference."""

import asyncio
import json
import os
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from agent.llm.mock import MockProvider
from agent.llm.provider import ProviderError
from eulerscope import console


class ConsoleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.http = console.server(0, Path(cls.tmp.name))
        cls.thread = threading.Thread(target=cls.http.serve_forever)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.thread.join()
        cls.http.server_close()
        cls.tmp.cleanup()

    def post(self, headers=None, path="/diagnose", **fields):
        client = HTTPConnection(self.http.host, timeout=5)
        body = json.dumps(
            {"goal": "比较收益", "provider": "mock", **fields}
            if path == "/diagnose"
            else fields
        )
        client.request(
            "POST",
            path,
            body,
            {
                "Content-Type": "application/json",
                "Origin": "http://" + self.http.host,
                "X-Session": self.http.token,
                **(headers or {}),
            },
        )
        response = client.getresponse()
        payload = response.read()
        client.close()
        if response.status != 200:
            return response.status
        return [json.loads(line) for line in payload.splitlines()]

    def test_archived_session(self):
        data = asyncio.run(console.archive())
        self.assertEqual(len(data["citations"]), 6)
        self.assertEqual(len(data["transport"]), 7)
        self.assertEqual(sum(e["event"] == "retry" for e in data["events"]), 2)

    def test_static_export(self):
        with patch.dict(os.environ, DEEPSEEK_API_KEY="never-export-this"):
            data = console.page()
            self.assertNotIn(b"never-export-this", data)
            self.assertNotIn(self.http.token.encode(), data)
            self.assertIn(b'"ready": false', data)

    def test_mock_stream(self):
        rows = self.post()
        self.assertEqual(rows[0]["event"], "model")
        self.assertEqual(rows[-1]["event"], "done")
        self.assertEqual(rows[-1]["audit"]["matched"], 4)
        saved = self.http.runs / rows[-1]["folder"] / "result.json"
        self.assertFalse(json.loads(saved.read_text())["execution_enabled"])

    def test_origin_and_session(self):
        for header in ["Host", "Origin", "X-Session"]:
            self.assertEqual(self.post({header: "untrusted"}), 403)

    def test_reject_additional_options(self):
        for fields in [
            {"apply": True},
            {"provider": "compatible"},
            {"goal": "--help"},
            {"goal": " "},
            {"goal": "x" * 2001},
            {"out": "/tmp"},
        ]:
            self.assertEqual(self.post(**fields), 400)

    def test_exclusive(self):
        with self.http.busy:
            self.assertEqual(self.post(), 409)

    def test_missing_key(self):
        with patch.dict(os.environ, DEEPSEEK_API_KEY=""):
            self.assertEqual(self.post(provider="deepseek"), 400)

    def test_remote_route_without_network(self):
        with (
            patch.dict(os.environ, DEEPSEEK_API_KEY="local-test"),
            patch.object(
                console.advisor, "configure", return_value=MockProvider()
            ) as configure,
        ):
            self.assertEqual(self.post(provider="deepseek")[-1]["event"], "done")
            configure.assert_called_once_with("deepseek", "deepseek-flash", None)

    def test_stop_without_fallback(self):
        with patch.object(
            console.advisor, "configure", side_effect=ProviderError("failed")
        ):
            self.assertEqual(self.post()[-1]["event"], "stop")

    def test_web_approval_once(self):
        self.assertEqual(
            self.post(path="/propose", source="training", provider="mock"), 400
        )
        plan = self.post(path="/propose", source="sandbox", provider="mock")[0]["plan"]
        self.assertEqual(self.post(path="/approve", id=plan["id"], apply=True), 400)
        result = self.post(path="/approve", id=plan["id"])[0]
        self.assertTrue(result["simulated"] and result["complete"])
        self.assertEqual(self.post(path="/approve", id=plan["id"]), 400)

    def test_ipc_only_read_only(self):
        body = {"profile": "timer1", "horizon": 15, "provider": "mock"}
        plan = self.post(path="/propose", **body)[0]["plan"]
        self.assertEqual(plan["state"], "recommend")
        self.assertEqual(self.post(path="/approve", id=plan["id"]), 400)
        self.assertEqual(self.post(path="/propose", **body, apply=True), 400)
        self.assertEqual(self.post(path="/propose", **body, folder="/tmp"), 400)
