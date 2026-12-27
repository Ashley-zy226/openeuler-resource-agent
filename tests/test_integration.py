import json
import tempfile
import unittest
from pathlib import Path

from agent.integration import audit, closed_loop, run, verify


class Integration(unittest.TestCase):
    def test_frozen(self):
        verify()

    def test_closed_loop(self):
        for name, n in (("block", 8), ("integration", 4)):
            for k in range(1, n + 1):
                rows = list(closed_loop(name, k))
                self.assertEqual(len(rows), 75)
                self.assertEqual(sum(x["receipt"]["changed"] for x in rows), 4)

    def test_real_receipts(self):
        for i in range(1, 5):
            self.assertEqual(audit(Path(f"tests/journal{i}.jsonl"))["requests"], 4)

    def test_truncated(self):
        rows = Path("tests/journal1.jsonl").read_bytes().splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad"
            for k in (1, 2, 3, 9):
                p.write_bytes(bytes([10]).join(rows[:k]))
                with self.assertRaises(ValueError):
                    audit(p)

    def test_duplicate(self):
        rows = [
            json.loads(x)
            for x in Path("tests/journal1.jsonl").read_bytes().splitlines()
        ]
        rows[3]["request_id"] = rows[1]["request_id"]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad"
            p.write_text(chr(10).join(map(json.dumps, rows)))
            with self.assertRaises(ValueError):
                audit(p)

    def test_authorization(self):
        for stage, flag in [
            ("pair", False),
            ("continue", False),
            ("ready", True),
            ("unknown", True),
        ]:
            with self.assertRaises(ValueError):
                run(stage, flag)
