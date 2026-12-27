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

    def test_missing_or_duplicate_retry(self):
        for copies in (0, 2):
            record = deepcopy(self.archive["DeepSeek · 5%"])
            record["trace"] = [
                step
                for step in record["trace"]
                for _ in range(copies if step["event"] == "retry" else 1)
            ]
            with (
                self.subTest(copies=copies),
                self.assertRaisesRegex(ValueError, "重答"),
            ):
                asyncio.run(verify_record(record, 5))

    def test_unknown_objective_in_both_copies(self):
        record = deepcopy(self.archive["DeepSeek · 5%"])
        record["trace"][1]["args"]["objective"] = "invalid"
        record["plans"][0]["objective"] = "invalid"
        with self.assertRaisesRegex(ValueError, "计划"):
            asyncio.run(verify_record(record, 5))

    def test_metric_values_must_match_labels_and_signs(self):
        original = self.archive["DeepSeek · 5%"]["answer"]
        swapped = (
            original.replace("27.06%", "TEMP")
            .replace("1.94%", "27.06%")
            .replace("TEMP", "1.94%")
        )
        for answer in (swapped, original.replace("185.5 ms", "−185.5 ms")):
            record = deepcopy(self.archive["DeepSeek · 5%"])
            record["answer"] = answer
            with (
                self.subTest(answer=answer),
                self.assertRaisesRegex(ValueError, "关键数字"),
            ):
                asyncio.run(verify_record(record, 5))
