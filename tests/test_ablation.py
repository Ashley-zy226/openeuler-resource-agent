import math
import unittest
from copy import deepcopy
from itertools import permutations
from unittest.mock import patch

from agent.ablation import METHODS, choose, experiment, load_pairs, replay, sensitivity
from agent.risk import v4_guards


class Ablation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch(
            "socket.create_connection", side_effect=AssertionError("offline only")
        ):
            cls.scenes = experiment()["scenes"]

    def test_current_and_future_unseen(self):
        pairs = load_pairs("block")
        for method in METHODS:
            original = replay(pairs, "block", 5, method)["trace"]
            for i in range(len(pairs)):
                mutated = deepcopy(pairs)
                for row in mutated[i:]:
                    row.update(loss=99, p99_drop=-100, misses=100)
                trace = replay(mutated, "block", 5, method)["trace"]
                self.assertEqual(trace[:i], original[:i])
                self.assertEqual(trace[i]["take"], original[i]["take"])
                self.assertEqual(trace[i]["blocked"], original[i]["blocked"])

    def test_no_history(self):
        for name in METHODS:
            self.assertEqual(choose([], "rpc6", 5, name)[0], name == "always")

    def test_budget_lag(self):
        m = self.scenes["block"]["budgets"]["1"]
        self.assertEqual(m["full"]["over_budget"], 1)
        self.assertEqual(m["no_budget"]["over_budget"], 2)
        self.assertTrue(m["full"]["trace"][6]["take"])
        self.assertIn("budget", m["full"]["trace"][7]["blocked"])

    def test_formal(self):
        m = self.scenes["block"]["budgets"]["5"]
        self.assertEqual(m["full"]["taken"], 3)
        self.assertAlmostEqual(m["full"]["mean_drop"], 6.47, places=2)
        self.assertAlmostEqual(m["always"]["median_drop"], 27.06, places=2)
        self.assertIsNone(m["full"]["cost_ms"])
        self.assertEqual(
            [x["take"] for x in m["full"]["trace"]], [False] * 5 + [True] * 3
        )

    def test_six_core_reversal(self):
        m = self.scenes["rpc6"]["budgets"]["5"]
        self.assertEqual(m["full"]["taken"], 0)
        self.assertEqual(m["no_support"]["regressions"], 1)
        self.assertEqual(m["no_support"]["cost_ms"], 1702.06)
        self.assertAlmostEqual(m["no_support"]["trace"][1]["drop"], -80992, places=2)

    def test_missing_is_not_zero(self):
        pairs = load_pairs("integration")
        self.assertIn("deadline", v4_guards(pairs, 5))
        self.assertEqual(
            self.scenes["integration"]["budgets"]["5"]["no_support"]["taken"], 0
        )

    def test_single_guard(self):
        for guard, field, value in (
            ("benefit", "p99_drop", 8),
            ("tail", "p99_drop", -6),
            ("deadline", "misses", 1),
            ("budget", "loss", 5.01),
        ):
            history = [{"p99_drop": 20, "loss": 5, "misses": 0} for _ in range(5)]
            self.assertTrue(choose(history, "block", 5)[0])
            for row in history if guard == "benefit" else history[:1]:
                row[field] = value
            self.assertEqual(choose(history, "block", 5), (False, [guard]))
            self.assertTrue(choose(history, "block", 5, "no_" + guard)[0])

    def test_reorder_matches_direct(self):
        pairs = load_pairs("rpc6")
        stats = sensitivity(pairs, "rpc6", 5, "no_support")
        direct = [
            replay(
                [dict(p, block=i) for i, p in enumerate(order, 1)],
                "rpc6",
                5,
                "no_support",
            )
            for order in permutations(pairs)
        ]
        self.assertEqual(stats["orders"], math.factorial(5))
        self.assertEqual(
            stats["unsafe_orders"],
            sum(bool(x["regressions"] or x["over_budget"]) for x in direct),
        )
        self.assertAlmostEqual(stats["min_mean"], min(x["mean_drop"] for x in direct))

    def test_order_and_invalid_inputs(self):
        with self.assertRaises(ValueError):
            replay(load_pairs("block")[1:], "block", 5, "full")
        for b in (-1, 101, float("nan")):
            with self.assertRaises(ValueError):
                choose([], "block", b)
