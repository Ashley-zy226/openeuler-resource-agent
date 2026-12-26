import asyncio
import unittest
from copy import deepcopy
from unittest.mock import patch

from agent.recordings import recordings, verify_record


class Recordings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch(
            "socket.create_connection", side_effect=AssertionError("offline only")
        ):
            cls.archive = recordings()

    def test_two_decisions(self):
        self.assertEqual(
            [r["decision"]["action"] for r in self.archive.values()],
            ["simulate", "hold"],
        )

    def test_changed_data(self):
        for key in ("answer", "evidence", "transport", "source", "execution", "trace"):
            r = deepcopy(self.archive["DeepSeek · 5%"])
            if key == "answer":
                r[key] = r[key].replace("390.5 ms", "323 ms")
            if key == "evidence":
                r[key]["E1"]["data"]["windows"] = 0
            if key == "transport":
                r[key][0]["status"] = 403
            if key == "source":
                r[key] = "local"
            if key == "execution":
                r[key] = True
            if key == "trace":
                r[key][1]["args"]["first"] = "paired_rpc"
            with self.subTest(field=key), self.assertRaises(ValueError):
                asyncio.run(verify_record(r, 5))
