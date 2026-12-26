"""Recalculate the post-clock fixed policy comparisons from the published CSV."""

import csv
import unittest
from pathlib import Path
from statistics import median

BASE = Path(__file__).resolve().parents[1] / "reports/workload-search-v1/clocked/screen"


def rows(name):
    with (BASE / name).open(encoding="utf8") as file:
        return list(csv.DictReader(file))


class Screening(unittest.TestCase):
    def test_post_clock_pairs(self):
        trials = rows("trials.csv")
        pairs = rows("pairs.csv")
        self.assertEqual((len(trials), len(pairs)), (18, 12))
        rates = {
            (r["profile"], r["policy"], r["block"]): float(r["mib_s"]) for r in trials
        }
        self.assertEqual(len(rates), 18)
        gains = {}
        for row in pairs:
            profile, policy, block = row["profile"], row["policy"], row["block"]
            cost = {"scx_rusty": 323, "scx_lavd": 754}[policy]
            ratio = rates[profile, policy, block] / rates[profile, "default", block]
            net = 100 * (ratio * (1 - cost / 15000) - 1)
            self.assertAlmostEqual(100 * (ratio - 1), float(row["raw_throughput_pct"]))
            self.assertAlmostEqual(net, float(row["gain_pct"]))
            self.assertLess(net, 0)
            gains.setdefault((profile, policy), {})[block] = net
        self.assertEqual(len(gains), 4)
        for row in rows("decisions.csv"):
            group = gains[row["profile"], row["policy"]]
            self.assertEqual(set(group), {"1", "2", "3"})
            self.assertAlmostEqual(median(group.values()), float(row["median_pct"]))
            self.assertEqual(row["hits"], "0")
