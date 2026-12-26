"""Port of A's formal V4.0.2 Adaptive policy. All inputs are causal."""

from math import ceil
from statistics import median

from agent.registry import Registry

from .arbiter import propose
from .observation import FG, MS, Stream


def p99(values):
    return sorted(values)[ceil(0.99 * len(values)) - 1]


class ForegroundSkill:
    """One instance per stream. The observed weight confirms each transition."""

    def __init__(self, stream: Stream):
        if stream.resource != FG:
            raise ValueError("foreground stream required")
        self.stream = stream
        self.seen = set()
        self.last = None
        self.reset()

    def reset(self, cooldown=0):
        self.cooldown = cooldown
        self.previous = ()
        self.base = None
        self.low = self.partial = self.starved = self.bad = 0

    def __call__(self, obs, *, terminal=False):
        if obs.stream != self.stream or obs.quality != "ok":
            raise ValueError("invalid foreground evidence")
        if obs.window_id in self.seen or (
            self.last is not None and obs.start_ns < self.last
        ):
            raise ValueError("duplicate or overlapping window")
        gap = self.last is not None and obs.start_ns - self.last > 50 * MS
        self.last = obs.end_ns
        self.seen.add(obs.window_id)
        active = obs.current == 1000

        def release(reason, cooldown=5):
            self.reset(cooldown)
            return propose(obs, 100 if active else None, reason)

        if terminal:
            return propose(obs, None, "observe")
        if gap or (active and self.base is None):
            return release("discontinuity")
        if not active and self.base is not None:
            # A denied acquisition must not supply a baseline to a later cycle.
            self.reset()
        busy, waits, lat = obs.bg_cores, obs.waits_ns, obs.latencies_ns
        if busy > 2.5:
            return release("invalid")
        sparse = len(waits) < 20 or len(lat) < 38
        missed = sum(v > 5 * MS for v in lat)
        if sparse and (not waits or len(lat) < 20 or missed < 5):
            return release("missing")
        tail = p99(lat)
        if not active:
            if self.cooldown:
                self.cooldown -= 1
                return propose(obs, None, "cooldown")
            slow = sum(v >= MS for v in lat)
            delayed = sum(v >= 300_000 for v in waits)
            pressure = missed or (
                (slow >= 2 or delayed >= 2)
                and (median(lat) >= 500_000 or slow >= 5 or delayed >= 5)
            )
            if busy < 1 or not pressure:
                self.previous = ()
                return propose(obs, None, "hold")
            if not self.previous:
                self.previous = lat
                return propose(obs, None, "high")
            self.base = max(MS, p99(self.previous + lat))
            return propose(obs, 1000, "backlog_protect" if sparse else "protect")
        self.partial = self.partial + 1 if sparse else 0
        self.starved = self.starved + 1 if busy < 0.9 else 0
        self.bad = self.bad + 1 if tail > 1.5 * self.base else 0
        self.low = (
            self.low + 1 if not sparse and median(lat) < 400_000 and tail < MS else 0
        )
        if self.partial > 2:
            return release("coverage_timeout")
        if self.starved >= 2:
            return release("background_floor", 10)
        if self.bad >= 2:
            return release("regression", 10)
        if self.low >= 3:
            return release("quiet")
        return propose(obs, None, "hold")


def skills(stream):
    registry = Registry()
    registry.register("fg.weight.v402", ForegroundSkill(stream))
    return registry
