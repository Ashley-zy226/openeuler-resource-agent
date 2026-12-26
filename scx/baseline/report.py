"""Rebuild paired comparisons from raw files. Never rank incomparable trials."""

import json
import math
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.resourcectl import decode_sample
from agent.roundtrip import check_status
from . import legacy, r2, summary
from .workload import BLOCK, PERIOD_NS


def read(path, name):
    return json.loads((path / (name + ".json")).read_text())


def metrics(path):
    config = read(path, "manifest")
    env = config["environment"]
    seconds = env["seconds"]
    scene, policy = config["scene"], config["policy"]
    before, after = read(path, "before"), read(path, "after")
    snapshot = before.get("last_switch_result")
    triple = config.get("suite") == r2.SUITE
    if triple:
        if (type(seconds) is not int or not 5 <= seconds <= 300
                or type(env["workers"]) is not int or env["workers"] < 1):
            raise ValueError("Invalid measurement parameters")
        first, last = read(path, "before.kernel"), read(path, "after.kernel")
        r2.validate_pair(before, after, policy, first, last)
        if env["r2"] != r2.DIGESTS or env["boot"] != first["boot"]:
            raise ValueError("Unexpected R2 build or boot")
    else:
        pid = check_status(before, policy, snapshot)
        check_status(after, policy, snapshot, pid)
    phase = read(path, "phase")
    start, end = phase["start_ms"], phase["end_ms"]
    if (end - start != seconds * 1000 or phase["end_ns"] - phase["start_ns"] != seconds * 10**9
            or not before["ts_ms"] <= start < end <= after["ts_ms"] + 5):
        raise ValueError("Inconsistent measurement interval")
    samples = []
    seen = set()
    for line in (path / "samples.jsonl").read_text().splitlines():
        item = json.loads(line)
        sample = decode_sample(json.dumps(item["sample"]))
        if triple and (sample["window_ms"] != 1000 or not before["ts_ms"] <= sample["ts_ms"] <= after["ts_ms"]):
            raise ValueError("Invalid sample time or window")
        if (sample["active_policy"] != policy or sample["sample_id"] in seen
                or not 0 <= item["received_ms"] - sample["ts_ms"] <= 2000
                or samples and not 0 < sample["ts_ms"] - samples[-1]["ts_ms"] <= 2000):
            raise ValueError("Invalid policy or discontinuous sampling")
        seen.add(sample["sample_id"])
        samples.append(sample)
    if not samples or samples[0]["ts_ms"] > start or samples[-1]["ts_ms"] < end - 2000:
        raise ValueError("Insufficient sampling coverage")
    raw = read(path, "workers")
    roles = [] if scene == "periodic" else ["cpu"] * env["workers"]
    if scene != "cpu":
        roles.append("periodic")
    if [r["role"] for r in raw] != roles:
        raise ValueError("Missing workload")
    values = {}
    if "cpu" in roles:
        counts = [r["blocks"] for r in raw if r["role"] == "cpu"]
        if any(type(n) is not int or n <= 0 for n in counts):
            raise ValueError("Invalid throughput")
        values["MiB/s"] = sum(counts) * len(BLOCK) / (2**20 * seconds)
    if "periodic" in roles:
        latency = sorted(raw[-1]["latency_ns"])
        if (len(latency) != seconds * 10**9 // PERIOD_NS
                or any(type(v) is not int or v <= 0 for v in latency)):
            raise ValueError("Invalid latency distribution")
        if triple:
            for q in (50, 95, 99):
                values[f"P{q}_us"] = latency[(q * len(latency) + 99) // 100 - 1] / 1000
            values["max_us"] = latency[-1] / 1000
            values["tasks"] = len(latency)
            values["misses"] = sum(v > PERIOD_NS for v in latency)
            values["miss_pct"] = 100 * values["misses"] / len(latency)
        else:
            values["P99_us"] = latency[math.ceil(.99 * len(latency)) - 1] / 1000
    return values


def unpack(archive, path):
    """Only copy known evidence files, without applying tar paths/permissions."""
    allowed = {"manifest.json", "phase.json", "samples.jsonl", "before.json", "after.json",
               "before.kernel.json", "after.kernel.json", "workers.json", "result.json"}
    path.mkdir()
    root = None
    with tarfile.open(archive, "r:gz") as source:
        for member in source:
            parts = Path(member.name).parts
            if member.isdir() and len(parts) == 1:
                continue
            if (len(parts) != 2 or not member.isfile() or parts[1] not in allowed
                    or member.size > 32 * 1024 * 1024 or root not in (None, parts[0])):
                raise ValueError(f"Incomplete or unexpected archive member in {archive}: {member.name}")
            root = parts[0]
            with (path / parts[1]).open("xb") as output:
                output.write(source.extractfile(member).read())
    return path


def report(paths, out, p99_limit=None, miss_limit=None):
    if not paths:
        raise ValueError("No trials")
    if (p99_limit is None) != (miss_limit is None):
        raise ValueError("Set both P99 and miss-rate limits or neither")
    if p99_limit is not None and not (math.isfinite(p99_limit) and p99_limit > 0 and 0 <= miss_limit <= 100):
        raise ValueError("Invalid limits")
    with TemporaryDirectory() as tmp:
        trials = [p if p.is_dir() else unpack(p, Path(tmp) / str(i)) for i, p in enumerate(paths)]
        compare(trials, out, p99_limit, miss_limit)


def compare(paths, out, p99_limit, miss_limit):
    runs, details, seen = {}, {}, set()
    reference = None
    for path in paths:
        m = read(path, "manifest")
        suite = m.get("suite")
        if suite not in (None, r2.SUITE):
            raise ValueError("Unknown suite")
        triple = suite == r2.SUITE
        if not triple and ("r2" in m["environment"] or (path / "before.kernel.json").exists()):
            raise ValueError("R2 suite marker missing")
        if (m["scene"] not in {"cpu", "periodic", "mixed"} or m["split"] not in {"pilot", "train", "eval"}
                or type(m["block"]) is not int or m["block"] < 1
                or m["policy"] not in (r2.POLICIES if triple else r2.POLICIES[:2])):
            raise ValueError("Unknown experiment type")
        signature = (m["environment"], m["split"], suite)
        if reference is not None and signature != reference:
            raise ValueError("Different environments, build, parameters, splits or suites")
        reference = signature
        key = (m["scene"], m["block"], m["policy"])
        if key in runs or (path / "error.txt").exists() or not (path / "result.json").exists():
            raise ValueError(f"Duplicate or incomplete trial: {path}")
        runs[key] = metrics(path)
        if triple:
            if read(path, "result") != runs[key]:
                raise ValueError(f"Recomputed metrics disagree with saved result: {path}")
            phase = read(path, "phase")
            start, end = phase["start_ns"], phase["end_ns"]
            if not m["run_id"] or m["run_id"] in seen:
                raise ValueError("Duplicate or missing run ID")
            seen.add(m["run_id"])
            details[key] = (start, end, m["run_id"])
    if triple:
        timeline = sorted(details.values())
        if any(a[1] > b[0] for a, b in zip(timeline, timeline[1:])):
            raise ValueError("Overlapping measurement intervals")
        summary.write_report(runs, details, reference[1], out, p99_limit, miss_limit)
    else:
        if p99_limit is not None:
            raise ValueError("Constraints require R2 trials")
        legacy.write_report(runs, reference[1], out)
