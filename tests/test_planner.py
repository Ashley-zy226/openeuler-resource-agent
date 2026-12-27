import json
import unittest
from unittest.mock import patch

from agent.planner import evidence, local, plan


@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-only"})
class Planner(unittest.TestCase):
    def test_history(self):
        for name, n in [("block", 8), ("integration", 4)]:
            for i in range(1, n + 1):
                e = evidence(name, i)
                self.assertEqual(
                    [v["weight"] for v in e["changes"]], [1000, 100, 1000, 100]
                )

    def test_local(self):
        with patch("agent.planner.remote") as call:
            self.assertEqual(plan("前台延迟与后台吞吐", {})["objective"], "balanced")
            call.assert_not_called()

    def test_unknown(self):
        self.assertEqual(local("sudo 修改系统"), "observe")

    def test_no_key(self):
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}):
            self.assertEqual(plan("响应", {}, True)["source"], "local")

    def test_network(self):
        with patch("agent.planner.remote", side_effect=TimeoutError):
            self.assertEqual(plan("吞吐", {}, True)["objective"], "throughput")

    def test_invalid(self):
        for value in [
            None,
            {},
            dict(objective="shell", explanation="bad"),
            dict(objective="latency", explanation="ok", command="bad"),
        ]:
            with patch("agent.planner.remote", return_value=value):
                self.assertEqual(plan("延迟", {}, True)["source"], "local")

    def test_readonly(self):
        with patch(
            "agent.planner.remote",
            return_value=dict(objective="latency", explanation="bad"),
        ):
            self.assertEqual(plan("只读观察前台", {}, True)["objective"], "observe")

    def test_api(self):
        with patch("agent.planner.http.client.HTTPSConnection") as conn:
            reply = conn.return_value.getresponse.return_value
            reply.status = 200
            reply.read.return_value = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    dict(objective="latency", explanation="保护前台")
                                )
                            }
                        }
                    ]
                }
            ).encode()
            result = plan("优先前台", {}, True)
            self.assertFalse(result["execution"])
            self.assertEqual(result["source"], "deepseek-flash")
            self.assertNotIn("test-only", str(result))
