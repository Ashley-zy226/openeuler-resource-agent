"""V2 values use application latency in microseconds, rates in percent."""
from dataclasses import dataclass
from math import isfinite

SCENES = ("mixed", "periodic", "cpu")


def numeric(value, lower=0, upper=float("inf")):
    return type(value) in (float, int) and isfinite(value) and lower <= value <= upper


@dataclass(frozen=True)
class Objectives:
    p99_limit_us: float
    miss_limit_pct: float
    horizon_ms: int
    load_ms: dict[str, int]
    restore_ms: dict[str, int]
    min_gain_pct: float = 5.0
    min_blocks: int = 1
    confirm_windows: int = 2
    min_residency_ms: int = 2000
    min_tasks: int = 100
    cpu_busy: float = 0.70
    confidence_level: float = 0.90

    def __post_init__(self):
        if not numeric(self.confidence_level) or not 0.5 < self.confidence_level < 1:
            raise ValueError("Expected 0.5 < confidence_level < 1")
        for value in (self.horizon_ms, self.confirm_windows, self.min_tasks, self.min_blocks):
            if type(value) is not int or value < 1:
                raise ValueError("Expected positive integer horizon and sample counts")
        if (type(self.min_residency_ms) is not int or self.min_residency_ms < 0
                or not numeric(self.cpu_busy, 0, 1) or not numeric(self.min_gain_pct)
                or not numeric(self.p99_limit_us) or not self.p99_limit_us
                or not numeric(self.miss_limit_pct, 0, 100)):
            raise ValueError("Invalid SLO or guard threshold")
        for costs in (self.load_ms, self.restore_ms):
            if (not isinstance(costs, dict) or set(costs) != {"scx_lavd", "scx_rusty"}
                    or any(type(v) is not int or v < 0 for v in costs.values())):
                raise ValueError("Both SCX costs must be given in nonnegative integer ms")

    def violations(self, p99_us, miss_pct):
        errors = []
        if p99_us is not None and p99_us > self.p99_limit_us:
            errors.append("p99")
        if miss_pct is not None and miss_pct > self.miss_limit_pct:
            errors.append("miss_rate")
        return errors


@dataclass(frozen=True)
class PerformanceFeedback:
    """A separate application record, bound to one v1.1 sample."""
    sample_id: str
    active_policy: str
    scene: str
    window_ms: int
    workers: int
    throughput_mib_s: float | None = None
    p99_us: float | None = None
    tasks: int | None = None
    misses: int | None = None

    @property
    def miss_pct(self):
        return 100 * self.misses / self.tasks if self.tasks else None

    def check(self, sample, min_tasks):
        if (self.sample_id != sample["sample_id"] or self.active_policy != sample["active_policy"]
                or type(self.window_ms) is not int or self.window_ms != sample["window_ms"]):
            return "unaligned_feedback"
        if self.scene not in SCENES or type(self.workers) is not int or self.workers < 1:
            return "invalid_context"
        if self.scene == "periodic":
            if self.throughput_mib_s is not None:
                return "unexpected_throughput"
        elif not numeric(self.throughput_mib_s):
            return "invalid_throughput"
        if self.scene == "cpu":
            if any(x is not None for x in (self.tasks, self.misses, self.p99_us)):
                return "unexpected_latency"
        elif (type(self.tasks) is not int or type(self.misses) is not int
              or not 0 <= self.misses <= self.tasks or not numeric(self.p99_us)):
            return "invalid_latency"
        elif self.tasks < min_tasks:
            return "too_few_tasks"
        return None
