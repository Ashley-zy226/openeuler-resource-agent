"""Reconstruct the exact CPU v1 reference before reading the first live window."""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from agent.decision.models import Objectives
from agent.knowledge.profiles import Profiles, load_profiles
from agent.learned.model import fit, verified_model
from agent.workload.recognition import Recognizer

ROOT = Path(__file__).resolve().parents[2]
TRAIN = ROOT / "reports/train-301-312"
CONFIG = ROOT / "reports/collection-cpu-v1/objectives.json"
FREEZE = "e3a1bf510a79fc67e5e14bf7ac54ee7e7ecfb9b4ce8a15d29366dd6d774a1c93"
SENSING = "57dd8731b9ae1bdec4fe0da3d76b9bd16ebbec22a3d106f64274b1d594e463f7"


@dataclass(frozen=True)
class Reference:
    profiles: Profiles
    rules: Objectives
    model: dict
    provenance: dict


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def frozen():
    manifest = TRAIN / "frozen.sha256"
    if digest(manifest) != FREEZE:
        raise ValueError("CPU v1 manifest changed")
    paths = []
    for line in manifest.read_text().splitlines():
        path = ROOT / line[66:]
        if digest(path) != line[:64]:
            raise ValueError("Frozen file changed: " + line[66:])
        if path.parent == ROOT / "baseline-run-cpu-v1/train":
            paths.append(path)
    if len(paths) != 36:
        raise ValueError("Expected the 36 frozen CPU v1 trials")
    profiles = load_profiles(paths, with_context=True)
    rules = Objectives(**json.loads(CONFIG.read_text()))
    path = TRAIN / "fitted/model.json"
    model = verified_model(path, profiles, rules)
    return Reference(
        profiles,
        rules,
        model,
        {
            "kind": "cpu-v1",
            "frozen_sha256": FREEZE,
            "model_sha256": digest(path),
            "training_runs": len(paths),
            "training_blocks": model["scenes"]["cpu"]["used"],
        },
    )


def demo_event(i, *, cpu=1.0, ctxt=44, policy="default", mixed=False, bad=False):
    ids = {"sample_id": f"synthetic:{i}", "active_policy": policy, "window_ms": 1000}
    sample = dict(
        **ids,
        schema_version="1.1",
        ts_ms=i * 1000,
        workload_features={"cpu_util": cpu, "runq_len_avg": 3, "ctxt_per_s": ctxt},
        perf_feedback={"sched_lat_samples": 0, "sched_lat_p99_us": None},
    )
    app = dict(**ids, workers=2, throughput_mib_s=3000)
    if mixed:
        app.update(tasks=200, misses=80 if bad else 0, p99_us=22000 if bad else 1000)
    activity = dict(**ids, foreground_releases=200 if mixed else 0, logical_cpus=2)
    return {"sample": sample, "application": app, "activity": activity}


def synthetic():
    """Exercise a confirmed recommendation without changing real forecasts."""
    groups, contexts, times = {}, {}, {}
    for b in range(1, 7):
        key = ("cpu", b)
        groups[key] = {
            p: {"MiB/s": v} for p, v in (("default", 3000), ("scx_rusty", 3600), ("scx_lavd", 2800))
        }
        times[key] = (b * 10000, b * 10000 + 9000)
        recognize = Recognizer()
        for i in range(1, 4):
            contexts[key] = recognize(**demo_event(i, ctxt=40 + b))
    profiles = Profiles("synthetic", 2, groups, (), times, contexts, {"cpus": [0, 1]})
    rules = Objectives(**json.loads(CONFIG.read_text()))
    return Reference(
        profiles,
        rules,
        fit(profiles, rules),
        {"kind": "synthetic", "training_blocks": list(range(1, 7))},
    )


def demo_events():
    for i in range(1, 9):
        yield demo_event(i, ctxt=44 if i <= 5 else 2000)
    for i in range(9, 16):
        yield demo_event(i, mixed=True, bad=i in (11, 12))
