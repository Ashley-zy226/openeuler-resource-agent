"""Causal controller. All durations in nanoseconds, busy in CPU cores."""

from collections import deque
from math import ceil, isfinite
from statistics import median


def p99(samples):
    return sorted(samples)[ceil(len(samples) * 0.99) - 1] if samples else None


class Controller:
    def __init__(self):
        self.active = False
        self.history = deque(maxlen=5)
        self.reset(0)

    def reset(self, cooldown):
        self.active = False
        self.cooldown = cooldown
        self.high = self.low = self.bad = 0
        self.history.clear()

    def step(self, busy, waits, latency, *, degraded=False):
        if (
            not isfinite(busy)
            or not 0 <= busy <= 2.5
            or (not degraded and (len(waits) < 20 or len(latency) < 38))
            or any(not isfinite(x) or x < 0 for x in waits + latency)
        ):
            self.reset(5)
            return "missing"
        self.history.append(latency)
        # Two slow requests per window or persistent runqueue delay; ignore isolated spikes.
        pressure = (
            sum(x >= 450000 for x in latency) >= 2
            or sum(x >= 200000 for x in waits) >= 2
            or median(latency) >= 250000
        )
        if not self.active:
            if self.cooldown:
                self.cooldown -= 1
                return "cooldown"
            self.high = self.high + 1 if busy >= 1.35 and pressure else 0
            if self.high >= 2:
                self.base = max(450000, p99(sum(list(self.history)[-2:], [])))
                self.active = True
                self.history.clear()
                return "protect"
        else:
            self.low = self.low + 1 if busy < 0.65 else 0
            if len(self.history) == 5:
                self.bad = (
                    self.bad + 1 if p99(sum(self.history, [])) > 1.15 * self.base else 0
                )
            if self.low >= 5 or self.bad >= 2:
                reason = "quiet" if self.low >= 5 else "regression"
                self.reset(5 if reason == "quiet" else 10)
                return reason
        return "hold"
