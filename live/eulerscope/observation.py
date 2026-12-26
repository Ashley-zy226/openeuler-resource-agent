"""Typed window adapters. Times belong to one session's monotonic clock."""

from dataclasses import dataclass
from math import isfinite

from agent.registry import Registry

MS = 1_000_000
CPU, FG, BG = "sched.cpu", "fg.weight", "bg.quota"
# First element is always the only permissible initial and release state.
TARGETS = {
    CPU: ("default", "scx_rusty", "scx_lavd"),
    FG: (100, 1000),
    BG: ((100, "max 100000"), (25, "60000 100000")),
}
PERIOD = {CPU: 1000 * MS, FG: 200 * MS, BG: 1000 * MS}


def number(x, limit=None):
    return (
        type(x) in (float, int)
        and 0 <= x
        and (limit is None or x <= limit)
        and (type(x) is int or isfinite(x))
    )


def count(x):
    return type(x) is int and x >= 0


def allowed(resource, target):
    if resource == BG and (
        type(target) is not tuple or len(target) != 2 or type(target[0]) is not int
    ):
        return False
    return type(target) is type(TARGETS[resource][0]) and target in TARGETS[resource]


@dataclass(frozen=True)
class Stream:
    session_id: str
    scope_id: str  # boot + immutable resource identity, local alias in replay
    resource: str

    def __post_init__(self):
        if self.resource not in TARGETS or not all(
            isinstance(x, str) and x.strip() for x in (self.session_id, self.scope_id)
        ):
            raise ValueError("invalid stream")


@dataclass(frozen=True)
class Observation:
    stream: Stream
    window_id: str
    source: str
    start_ns: int
    end_ns: int
    current: object
    coverage: float = 1.0
    cpu_util: float | None = None
    runq_len_avg: float | None = None
    sched_p99_us: float | None = None
    sched_samples: int = 0
    bg_cores: float | None = None
    waits_ns: tuple = ()
    latencies_ns: tuple = ()
    pending: int = 0
    wakeups: int | None = None
    hook_attached: bool = False
    scheduler: str | None = None

    @property
    def quality(self):
        r = self.stream.resource
        if (
            not isinstance(self.window_id, str)
            or not self.window_id.strip()
            or self.source != {CPU: "r2", FG: "v402", BG: "ebpf"}[r]
        ):
            return "invalid_source"
        if (
            not count(self.start_ns)
            or not count(self.end_ns)
            or not PERIOD[r] * 0.75 <= self.end_ns - self.start_ns <= PERIOD[r] * 1.25
        ):
            return "invalid_interval"
        if not number(self.coverage, 1) or (r != FG and self.coverage < 0.9):
            return "incomplete"
        if not allowed(r, self.current) or (r != CPU and self.scheduler != "default"):
            return "unknown_state"
        if r == FG:
            if (
                not number(self.bg_cores)
                or not count(self.pending)
                or len(self.latencies_ns) > 40
                or self.coverage != min(len(self.latencies_ns), len(self.waits_ns)) / 40
                or not all(count(x) for x in (*self.waits_ns, *self.latencies_ns))
            ):
                return "invalid_application"
        else:
            if (
                not number(self.cpu_util, 1)
                or not number(self.runq_len_avg)
                or not count(self.sched_samples)
            ):
                return "invalid_cpu"
            if self.sched_p99_us is not None and (
                not number(self.sched_p99_us) or not self.sched_samples
            ):
                return "invalid_probe"
            if r == BG and (
                self.hook_attached is not True
                or not count(self.wakeups)
                or not number(self.bg_cores)
                or self.sched_p99_us is None
                or self.sched_samples < 50
            ):
                return "missing_hook"
        return "ok"


def resourcectl(stream, sample, *, end_ns):
    """Use the collector's monotonic endpoint, never the v1.1 wall timestamp."""
    ms = sample["window_ms"]
    if (
        sample["schema_version"] != "1.1"
        or not count(ms)
        or not ms
        or not count(end_ns)
        or stream.resource not in (CPU, BG)
    ):
        raise ValueError("invalid resourcectl window")
    features = sample["workload_features"]
    current = sample["active_policy"]
    f = sample["perf_feedback"]
    extra = {}
    if stream.resource == BG:
        cg = sample["cgroup_stats"]
        if (
            not cg
            or cg["group"] != "eulerscope-bg"
            or not count(cg["cgroup_id"])
            or stream.scope_id != f"eulerscope-bg:{cg['cgroup_id']}"
        ):
            raise ValueError("wrong group")
        current = (cg["cpu_weight"], cg["cpu_max"])
        hook = cg.get("ebpf_hook") or {}
        usage = cg.get("usage_usec_delta")
        extra = {
            "bg_cores": usage / (ms * 1000) if count(usage) else None,
            "wakeups": hook.get("wakeup_events"),
            "hook_attached": hook.get("attached"),
        }
        f = {
            "sched_lat_samples": hook.get("runq_lat_samples", 0),
            "sched_lat_p99_us": hook.get("runq_lat_p99_us"),
        }
    return Observation(
        stream,
        sample["sample_id"],
        "ebpf" if stream.resource == BG else "r2",
        end_ns - ms * MS,
        end_ns,
        current,
        cpu_util=features["cpu_util"],
        runq_len_avg=features["runq_len_avg"],
        sched_p99_us=f.get("sched_lat_p99_us"),
        sched_samples=f.get("sched_lat_samples", 0),
        scheduler=sample["active_policy"],
        **extra,
    )


def foreground(stream, tick, *, start_ns, scheduler):
    if (
        stream.resource != FG
        or type(tick["before"]) is not bool
        or not count(tick["i"])
        or not tick["i"]
    ):
        raise ValueError("invalid V4 tick")
    waits, lat = tuple(tick["waits"]), tuple(tick["latencies"])
    return Observation(
        stream,
        str(tick["i"]),
        "v402",
        start_ns,
        tick["now"],
        1000 if tick["before"] else 100,
        coverage=min(len(waits), len(lat)) / 40,
        bg_cores=tick["busy"],
        waits_ns=waits,
        latencies_ns=lat,
        pending=tick["detail"]["pending"],
        scheduler=scheduler,
    )


def observers():
    registry = Registry()
    for resource in TARGETS:
        registry.register(resource, foreground if resource == FG else resourcectl)
    return registry
