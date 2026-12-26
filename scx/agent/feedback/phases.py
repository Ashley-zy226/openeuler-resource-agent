"""Causal, bounded-memory observation of sustained foreground latency changes."""
from collections import deque
from dataclasses import dataclass
from statistics import median

from agent.decision.models import numeric


@dataclass(frozen=True)
class PhaseRules:
    history_windows: int = 5
    confirm_windows: int = 3
    p99_factor: float = 2.0
    miss_change_pp: float = 20.0

    def __post_init__(self):
        if (type(self.history_windows) is not int or not 3 <= self.history_windows <= 300
                or type(self.confirm_windows) is not int or not 2 <= self.confirm_windows <= 300
                or not numeric(self.p99_factor) or self.p99_factor <= 1
                or not numeric(self.miss_change_pp, 0, 100) or not self.miss_change_pp):
            raise ValueError("Invalid phase history, confirmation count or change thresholds")


def center(points):
    return dict(p99_us=median(p for p, _ in points), miss_pct=median(m for _, m in points))


class PhaseDetector:
    """Freeze the reference while confirming a candidate. No SLO or actuator state."""
    def __init__(self, rules=PhaseRules()):
        self.rules = rules
        self.history = deque(maxlen=rules.history_windows)
        self.pending = []
        self.reset()

    def reset(self):
        self.history.clear()
        self.pending.clear()
        self.direction = self.context = self.last_end = self.onset = None

    def _direction(self, point, reference):
        p99, miss = point
        diff = miss - reference["miss_pct"]
        if (diff <= -self.rules.miss_change_pp and p99 < reference["p99_us"]
                and p99 * self.rules.p99_factor <= reference["p99_us"]):
            return "improved"
        if (diff >= self.rules.miss_change_pp and p99 > reference["p99_us"]
                and p99 >= reference["p99_us"] * self.rules.p99_factor):
            return "degraded"
        return None

    def update(self, end_ms, width_ms, context, p99_us, miss_pct):
        """Timestamps are window ends in one clock domain. Reset on any data break."""
        if (type(end_ms) is not int or type(width_ms) is not int or width_ms <= 0
                or not numeric(p99_us) or not numeric(miss_pct, 0, 100)):
            self.reset()
            return {"state": "unavailable"}
        key = (context, width_ms)
        if self.context != key:
            self.reset()
        if self.last_end is not None:
            spacing = end_ms - self.last_end
            if spacing < width_ms:
                self.reset()
                return {"state": "unavailable"}
            if spacing > 1.5 * width_ms:
                self.reset()
        self.context, self.last_end = key, end_ms
        point = (p99_us, miss_pct)
        if len(self.history) < self.rules.history_windows:
            self.history.append(point)
            return {"state": "warmup", "windows": len(self.history)}

        reference = center(self.history)
        direction = self._direction(point, reference)
        if not direction:
            # Include unconfirmed outliers in the rolling median, in time order.
            self.history.extend(self.pending)
            self.pending.clear()
            self.direction = None
            self.history.append(point)
            return {"state": "stable"}
        if self.direction != direction:
            self.pending.clear()
            self.onset = end_ms - width_ms
            self.direction = direction
        self.pending.append(point)
        result = dict(state="pending", direction=direction, first_window_start_ms=self.onset,
                      windows=len(self.pending), reference=reference, recent=center(self.pending))
        if len(self.pending) == self.rules.confirm_windows:
            result.update(state="confirmed", confirmed_end_ms=end_ms)
            self.history.clear()
            self.history.extend(self.pending)
            self.pending.clear()
            self.direction = None
        return result
