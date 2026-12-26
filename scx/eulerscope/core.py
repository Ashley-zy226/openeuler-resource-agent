"""Shared decision pipeline. No switch Tool in the shadow pipeline."""

import hashlib
import json
from dataclasses import asdict
from pathlib import Path

from agent.decision.models import Objectives
from agent.decision.scoring import forecast
from agent.experiment import validate
from agent.knowledge.profiles import Profiles
from agent.learned.model import fit, rank
from agent.lifecycle.simulator import Simulator, scenarios
from agent.reassessment import ReassessmentLifecycle
from agent.registry import Registry
from agent.scheduling import SchedulingSkill
from agent.shadow.engine import Engine
from agent.shadow.reference import Reference
from agent.switch_cost.model import Gate, check

DATA = Path(__file__).resolve().parent / "data"
PINS = {
    "evaluation": "e64beda210c72e681436d124642552a6a3646dadd742e2571fac364ea9594a76",
    "cpu": "d634658620f7d2999dbe2ecb7e9a0975b4690360a14a6a7259d62d9c1beaa57c",
    "five": "d788cb51c15bed3bd536bc6724dcff3c475029620aa8d15698eea2eb1754379d",
    "trip": "480704a54eaa7d7f1697fbad631d2df09d4fa4be92b9145c3f1675d62cb324e4",
}


def load(name):
    raw = (DATA / (name + ".json")).read_bytes()
    check(hashlib.sha256(raw).hexdigest() == PINS[name], f"Changed reference: {name}")
    return json.loads(raw)


def reference():
    """Re-fit the frozen ridge model from sufficient input records, without host logs."""
    data = load("cpu")
    model = data["model"]
    rows = {("cpu", item["block"]): item for item in data["training"]}
    rules = Objectives(**model["objectives"])
    profiles = Profiles(
        "train",
        model["workers"],
        {k: v["group"] for k, v in rows.items()},
        tuple(model["run_ids"]),
        {k: v["interval"] for k, v in rows.items()},
        {k: v["context"] for k, v in rows.items()},
        {"cpus": list(range(model["logical_cpus"]))},
    )
    check(fit(profiles, rules) == model, "CPU v1 model does not match training blocks")
    return Reference(profiles, rules, model, data["provenance"])


def baseline():
    return SchedulingSkill(0.70, 0.30, 2, 5000, "scx_rusty")


class Pipeline:
    """One uninterrupted source per instance. Input decisions are never trusted."""

    def __init__(self, ref, source):
        self.skills = Registry()
        self.skills.register("rules", baseline())
        self.skills.register("route", Engine(ref, source).step)
        self.skills.register(
            "supervise", ReassessmentLifecycle(Gate(ref.rules), source).window
        )
        self.last = None

    def step(self, raw, delivery_ms=0):
        sample = raw["sample"]
        check(len(json.dumps(raw, allow_nan=False)) <= 262144, "Oversized input")
        result = self.skills["route"](
            sample, raw.get("application"), raw.get("activity")
        )
        if self.last is not None and sample["ts_ms"] - self.last > 1500:
            self.skills["rules"].reset_confirmation()
        self.last = sample["ts_ms"]
        rule = self.skills["rules"](sample)
        # This shadow machine starts at default and cannot own an external scheduler.
        # Never acknowledge a request using an untrusted row from a replay file.
        event = self.skills["supervise"](result, delivery_ms=delivery_ms)
        return dict(result, rule=asdict(rule), lifecycle=event)


def five_windows(ref):
    pipeline = Pipeline(ref, "archive")
    for original in load("five"):
        raw = {k: original[k] for k in ("sample", "application", "activity")}
        row = pipeline.step(raw)
        check(original["decision"] == row["decision"], "Five-window replay diverged")
        yield row


def historical_trip():
    archive = load("trip")
    check(validate(**archive, apply=True), "Unverified historical roundtrip")
    return archive["events"]


def simulate(case):
    """Drive the real supervisor with a synthetic teacher, cost history and fake clock."""
    sim = Simulator(case)
    sim.machine = ReassessmentLifecycle(sim.machine.gate, case["name"])
    report = sim.run()
    rows = iter(sim.windows)
    for event in report["events"]:
        if "sample_id" in event:
            row = next(rows)
            check(row["sample"]["sample_id"] == event["sample_id"], "Simulation order")
            yield "window", dict(row, lifecycle=event)
        else:
            yield "supervisor", event
    check(next(rows, None) is None, "Lost simulation window")


def demo(ref, emit):
    for entry in historical_trip():
        emit("roundtrip", "history", entry)
    for row in five_windows(ref):
        emit("five", "window", row)
    selected = {s["name"]: s for s in scenarios()}
    for name in ("long", "loss", "latency", "slow", "cold", "timeout"):
        for kind, data in simulate(selected[name]):
            emit(name, kind, data)


def evaluate(ref):
    """Replay six independent CPU blocks from counts. Never pass held-out rates to rank."""
    source = load("evaluation")
    history = forecast(ref.profiles.blocks("cpu"), "cpu", "default", ref.rules)
    ids = set(ref.profiles.run_ids)
    groups = {}
    for t in source["trials"]:
        check(t["run_id"] not in ids, "Duplicate or training trial in evaluation")
        ids.add(t["run_id"])
        group = groups.setdefault(int(t["block"]), {})
        rate = (int(t["blocks_1"]) + int(t["blocks_2"])) / 16 / 15
        check(
            rate == float(t["mib_s"]) and t["policy"] not in group,
            "Trial count mismatch",
        )
        group[t["policy"]] = {"MiB/s": rate}
    check(
        sorted(groups) == list(range(401, 407)) and len(source["trials"]) == 18,
        "Incomplete holdout",
    )
    rows = []
    for item in source["blocks"]:
        b = item["block"]
        decision = rank(
            ref.model["scenes"]["cpu"], item["features"], history, ref.rules
        )
        pred = decision["predictions_pct"]
        check(
            all(abs(pred[k] - v) < 1e-8 for k, v in item["predictions_pct"].items()),
            "Prediction mismatch",
        )
        chosen = decision["candidate"] or "default"
        actual = forecast([groups[b]], "cpu", "default", ref.rules)
        net = {p: v["net_gain_pct"] for p, v in actual.items()}
        check(
            all(net[k] == v for k, v in item["actual_pct"].items()),
            "Paired gain mismatch",
        )
        rows.append(
            {
                "block": b,
                "chosen": chosen,
                "predicted": pred,
                "net": net,
                "estimated_agent_pct": net[chosen],
                "rates": {p: v["MiB/s"] for p, v in groups[b].items()},
            }
        )
    check([r["block"] for r in rows] == sorted(groups), "Held-out block order")
    return rows
