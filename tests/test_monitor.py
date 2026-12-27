import json
import tempfile
import unittest
from pathlib import Path

from agent.monitor import follow, history, page


class Monitor(unittest.TestCase):
    def test_demo(self):
        x = history()
        self.assertEqual(sum(map(len, x.values())), 900)
        self.assertEqual(sum(r["changed"] for rows in x.values() for r in rows), 48)
        self.assertNotIn("/*DATA*/null", page(x))
        self.assertNotIn("</script><bad>", page({"a": "</script><bad>"}))

    def test_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp).resolve() / "events.jsonl"
            gen = follow(p)
            self.assertIsNone(next(gen))
            v = dict(
                i=1,
                busy=1.3,
                latencies=[6000000],
                detail=dict(pending=2),
                before=False,
                after=True,
                reason="protect",
            )
            p.write_text(json.dumps(v))
            self.assertIsNone(next(gen))
            with p.open("a") as f:
                print(file=f)
                print(json.dumps(v), file=f)
            x = next(gen)
            self.assertEqual((x["p99"], x["misses"], x["weight"]), (6, 1, 1000))
            with self.assertRaises(ValueError):
                next(gen)

    def test_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp).resolve() / "events.jsonl"
            p.write_text("bad" + chr(10))
            with self.assertRaises(ValueError):
                next(follow(p))
