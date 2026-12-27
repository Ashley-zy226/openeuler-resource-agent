"""Causal policy. No phase, window number or future demand is supplied."""

from math import isfinite
from statistics import median

from .agent_v2 import p99
from .backlog import PERIOD, Backlog


class Adaptive:
    def __init__(self):
        self.reset(0)

    def reset(self, cooldown):
        self.active = False
        self.cooldown = cooldown
        self.high = self.low = self.partial = self.bad = self.starved = 0
        self.previous = []

    def release(self, reason, cooldown=5):
        self.reset(cooldown)
        return reason

    def step(self, busy, waits, lat):
        if (
            not isfinite(busy)
            or not 0 <= busy <= 2.5
            or any(not isfinite(v) or v < 0 for v in waits + lat)
        ):
            return self.release("invalid")
        sparse = len(waits) < 20 or len(lat) < 38
        missed = sum(x > PERIOD for x in lat)
        if sparse and (not waits or len(lat) < 20 or missed < 5):
            return self.release("missing")
        tail = p99(lat)
        if not self.active:
            if self.cooldown:
                self.cooldown -= 1
                return "cooldown"
            slow = sum(x >= 1_000_000 for x in lat)
            delayed = sum(x >= 300_000 for x in waits)
            # A real miss retains the original path. Otherwise require
            # corroboration before accumulating a pressure window.
            pressure = missed > 0 or (
                (slow >= 2 or delayed >= 2)
                and (median(lat) >= 500_000 or slow >= 5 or delayed >= 5)
            )
            if busy < 1.0 or not pressure:
                self.high = 0
                self.previous = []
                return "hold"
            self.high += 1
            if self.high == 1:
                self.previous = lat[:]
                return "high"
            self.base = max(1_000_000, p99(self.previous + lat))
            self.active = True
            return "backlog_protect" if sparse else "protect"
        self.partial = self.partial + 1 if sparse else 0
        self.starved = self.starved + 1 if busy < 0.9 else 0
        self.bad = self.bad + 1 if tail > 1.5 * self.base else 0
        self.low = (
            self.low + 1
            if not sparse and median(lat) < 400_000 and tail < 1_000_000
            else 0
        )
        if self.partial > 2:
            return self.release("coverage_timeout")
        if self.starved >= 2:
            return self.release("background_floor", 10)
        if self.bad >= 2:
            return self.release("regression", 10)
        if self.low >= 3:
            return self.release("quiet")
        return "hold"


class Decision:
    def __init__(self, mode):
        if mode not in ("equal", "fixed", "v3", "v4"):
            raise ValueError(mode)
        self.policy = {"v3": Backlog, "v4": Adaptive}.get(mode, lambda: None)()
        self.active = mode == "fixed"

    def step(self, busy, waits, lat):
        if self.policy is None:
            return "observe"
        reason = self.policy.step(busy, waits, lat)
        self.active = self.policy.active
        return reason
