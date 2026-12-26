"""Read-only adapter for a V3 shadow event or a raw v1.1 JSONL feedback stream."""

import json

from agent.decision.models import Objectives
from agent.feedback.protection import Limits, ShadowMonitor
from agent.registry import Registry
from agent.shadow.reference import CONFIG
from agent.switch_cost.model import check
from agent.workload.recognition import features

from .detector import Detector, Rules

DEFAULT_RULES = Rules()


class ChangeSkill:
    """Consume a trusted ShadowMonitor output. Never consume a route or predicted reward."""

    def __init__(self, rules=DEFAULT_RULES):
        self.detector = Detector(rules)
        self.seen = set()

    def __call__(self, row):
        check(row.get("execution") is False, "Expected a shadow event")
        sample, app, activity, guard = (
            row["sample"],
            row.get("application"),
            row.get("activity"),
            row["guard"],
        )
        uid = sample["sample_id"]
        check(uid not in self.seen and len(self.seen) < 3000, "Repeated sample or session limit")
        self.seen.add(uid)
        policy = sample["active_policy"]
        f, error = features(sample, app, activity)
        workers = app.get("workers") if app else None
        cpus = f.get("logical_cpus") if f else None
        block = error
        if policy != "default":
            block = "not_default"
        elif sample["window_ms"] != 1000:
            block = "window_width"
        elif (
            not guard["valid_window"]
            or guard["block_changes"]
            or guard["alarm"]
            or guard["recommendation"]
        ):
            block = guard["reason"] or "guard_blocked"
        elif not app or not activity or not cpus or type(workers) is not int or workers < 1:
            block = block or "missing_feedback"
        elif activity.get("foreground_releases") is None or activity["foreground_releases"] != (
            app.get("tasks") or 0
        ):
            block = block or "release_mismatch"
        values = {}
        if not block:
            values = {
                "cpu": f["cpu_util"],
                "runq_per_cpu": f["runq_per_cpu"],
                "ctxt_per_cpu": f["ctxt_per_cpu_s"],
                "psi": sample["perf_feedback"].get("cpu_psi_some_pct"),
                "releases": f["releases_per_s"],
                "mib_s": app.get("throughput_mib_s"),
            }
        context = (row.get("source"), row.get("episode"), policy, cpus, workers)
        event = self.detector.update(sample["ts_ms"], values, context, block=block)
        return {**event, "sample_id": uid, "active_policy": policy, "values": values}


def register(registry, rules=DEFAULT_RULES):
    registry.register("workload.change", ChangeSkill(rules))


class Stream:
    def __init__(self, rules=DEFAULT_RULES):
        self.monitor = ShadowMonitor(Objectives(**json.loads(CONFIG.read_bytes())), Limits())
        self.skills = Registry()
        register(self.skills, rules)

    def step(self, raw):
        check(
            isinstance(raw, dict)
            and "sample" in raw
            and raw.keys() <= {"sample", "activity", "application"},
            "Expected a raw V3 envelope without decisions",
        )
        check(
            all(v is None or isinstance(v, dict) for v in raw.values()) and raw["sample"],
            "Invalid envelope",
        )
        app = raw.get("application")
        if app and "scene" in app:
            app = {k: v for k, v in app.items() if k != "scene"}
        result = self.monitor(raw["sample"], app, raw.get("activity"))
        return self.skills["workload.change"]({**result, **raw})


def stream(lines, out):
    session = Stream()
    for line in lines:
        if line.strip():
            print(
                json.dumps(session.step(json.loads(line)), ensure_ascii=False, allow_nan=False),
                file=out,
                flush=True,
            )
