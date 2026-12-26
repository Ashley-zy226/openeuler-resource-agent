"""Causal workload recognition without reading scene labels or latency outcomes."""
import json
from collections import deque
from dataclasses import dataclass
from statistics import median

from agent.decision.models import numeric
from agent.resourcectl import decode_sample
from baseline.r2 import POLICIES


@dataclass(frozen=True)
class Rules:
    busy: float = 0.70
    quiet: float = 0.25
    io_wait_pct: float = 20.0
    min_releases_per_s: float = 100.0
    confirm: int = 2
    history: int = 3

    def __post_init__(self):
        if (not numeric(self.busy, 0, 1) or not numeric(self.quiet, 0, 1)
                or self.quiet >= self.busy or not numeric(self.io_wait_pct, 0, 100)
                or not numeric(self.min_releases_per_s) or not self.min_releases_per_s
                or not self.io_wait_pct or type(self.confirm) is not int
                or type(self.history) is not int or not 1 <= self.confirm <= self.history <= 60):
            raise ValueError("Invalid workload thresholds or history length")


def aligned(row, sample):
    return (isinstance(row, dict) and type(row.get("window_ms")) is int
            and all(k in row and row[k] == sample[k] for k in ("sample_id", "window_ms", "active_policy")))


def features(sample, application=None, activity=None):
    """Only counts of releases, not their completion time or measured success."""
    decode_sample(json.dumps(sample, allow_nan=False))
    fields = sample["workload_features"]
    if not sample["sample_id"]:
        raise ValueError("Empty sample ID")
    cpu = fields["cpu_util"]
    queue, ctxt = fields.get("runq_len_avg"), fields.get("ctxt_per_s")
    voluntary, wait = fields.get("voluntary_ctxt_ratio"), fields.get("iowait_pct")
    if any(value is not None and not numeric(value, 0, limit) for value, limit in (
            (queue, float("inf")), (ctxt, float("inf")), (voluntary, 1), (wait, 100))):
        raise ValueError("Invalid v1.1 behaviour metric")
    releases = cpus = None
    if application is not None:
        if not aligned(application, sample):
            return None, "unaligned_application"
        releases = application.get("tasks")
    if activity is not None:
        if not aligned(activity, sample):
            return None, "unaligned_activity"
        cpus = activity.get("logical_cpus")
        if cpus is not None and (type(cpus) is not int or cpus <= 0):
            return None, "invalid_cpu_count"
        value = activity.get("foreground_releases")
        if value is not None:
            if releases is not None and (type(releases) is not int or releases != value):
                return None, "conflicting_release_counts"
            releases = value
    if releases is not None and (type(releases) is not int or releases < 0):
        return None, "invalid_release_count"
    # The pinned R2 backend emits a zero placeholder. A zero cannot establish
    # absence of I/O. A measured nonzero percentage is in [0, 100].
    return dict(cpu_util=cpu, runq=queue, ctxt_per_s=ctxt, voluntary_ratio=voluntary,
                iowait_pct=wait or None, logical_cpus=cpus,
                runq_per_cpu=queue / cpus if cpus and queue is not None else None,
                ctxt_per_cpu_s=ctxt / cpus if cpus and ctxt is not None else None,
                releases_per_s=1000 * releases / sample["window_ms"] if releases is not None else None), None


def classify(row, rules):
    """Conservative rules for the current benchmark family."""
    cpu, releases = row["cpu_util"], row["releases_per_s"]
    wait = row["iowait_pct"]
    if wait is not None and wait >= rules.io_wait_pct:
        if cpu >= rules.busy or releases:
            return "unknown", "overlapping_io_and_compute_or_foreground"
        return "io_bound", "high_iowait"
    if releases:
        if releases < rules.min_releases_per_s:
            return "unknown", "sparse_foreground"
        if cpu >= rules.busy:
            return "mixed", "foreground_with_busy_cpu"
        if cpu <= rules.quiet:
            return "periodic", "foreground_with_low_cpu"
        return "unknown", "ambiguous_foreground_load"
    if cpu >= rules.busy:
        if releases == 0:
            return "cpu", "busy_without_foreground_releases"
        return "cpu_busy", "foreground_unobserved"
    if cpu <= rules.quiet and row["runq"] is not None and row["runq"] <= 1:
        return "idle", "low_cpu_and_short_queue"
    return "unknown", "insufficient_evidence"


class Recognizer:
    def __init__(self, rules=Rules()):
        self.rules = rules
        self.history = deque(maxlen=rules.history)
        self.seen = set()
        self.last_end = self.context = None

    def reset(self):
        self.history.clear()
        self.context = None

    def __call__(self, sample, application=None, activity=None):
        row, error = features(sample, application, activity)
        uid, end = sample["sample_id"], sample["ts_ms"]
        width, policy = sample["window_ms"], sample["active_policy"]
        result = dict(scene="unknown", candidate="unknown", reason=error,
                      consecutive=0, features=row, rolling={})
        if uid in self.seen or (self.last_end is not None and end <= self.last_end):
            self.reset()
            return dict(result, reason="duplicate_or_out_of_order")
        self.seen.add(uid)
        delta = width if self.last_end is None else end - self.last_end
        self.last_end = end
        if error or policy not in POLICIES or delta < width:
            self.reset()
            return dict(result, reason=error or ("policy_unknown" if policy not in POLICIES else "overlap"))
        key = policy, width, row["logical_cpus"], row["releases_per_s"] is not None
        if self.context != key or delta > width * 1.5:
            self.reset()
        self.context = key
        candidate, reason = classify(row, self.rules)
        self.history.append((candidate, row))
        rolling = {"windows": len(self.history)}
        for name in ("cpu_util", "runq_per_cpu", "ctxt_per_cpu_s", "releases_per_s", "iowait_pct"):
            values = [r[name] for _, r in self.history if r[name] is not None]
            rolling[name+"_median"] = median(values) if values else None
            if name in ("runq_per_cpu", "ctxt_per_cpu_s"):
                rolling[name+"_count"] = len(values)
        rolling["cpu_range"] = max(r["cpu_util"] for _, r in self.history) - min(
            r["cpu_util"] for _, r in self.history)
        count = 0
        for previous, _ in reversed(self.history):
            if previous != candidate:
                break
            count += 1
        confirmed = count >= self.rules.confirm and candidate != "unknown"
        return dict(result, scene=candidate if confirmed else "unknown", candidate=candidate,
                    reason=reason, consecutive=count, rolling=rolling)


def resolve(application, recognition, *, protection=False):
    """Preserve explicit V2 feedback. Require confirmation for inferred routing."""
    if not isinstance(application, dict) or application.get("scene") is not None:
        return application
    scene = recognition["scene"]
    if protection:
        # Validate by available feedback channels even during recognition warmup.
        # These provisional shapes must never select a policy profile.
        if any(application.get(key) is not None for key in ("tasks", "misses", "p99_us")):
            scene = "mixed" if application.get("throughput_mib_s") is not None else "periodic"
        elif (recognition["features"] or {}).get("releases_per_s") == 0:
            scene = "cpu"
    if scene not in ("mixed", "cpu", "periodic"):
        return application
    return dict(application, scene=scene)
