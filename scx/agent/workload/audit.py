"""Compare system-only and release-assisted recognition on verified R2 trials."""
from collections import Counter
import csv
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.decision.models import SCENES
from baseline import r2
from baseline.report import metrics, read, unpack
from baseline.workload import PERIOD_NS
from .recognition import Recognizer, Rules


def analyze(folder, rules):
    meta = read(folder, "manifest")
    if (meta.get("suite") != r2.SUITE or meta["scene"] not in SCENES
            or meta["split"] not in ("pilot", "train", "eval") or meta["policy"] not in r2.POLICIES
            or type(meta["block"]) is not int or meta["block"] < 1
            or not isinstance(meta["run_id"], str) or not meta["run_id"]
            or (folder / "error.txt").exists() or metrics(folder) != read(folder, "result")):
        raise ValueError("Expected a completed R2 trial with matching raw metrics")
    info = {k: meta[k] for k in ("run_id", "split", "block", "policy")}
    rows = []
    lines = (folder / "samples.jsonl").read_text().splitlines()
    for sample, offset, base, result in trial_windows(folder, meta, lines, rules):
        rolling = {k: v for k, v in result["rolling"].items() if not k.endswith("_count")}
        rows.append(dict(**info, expected=meta["scene"], sample_id=sample["sample_id"],
                         start_ms=offset, window_ms=sample["window_ms"],
                         system=base["scene"], system_reason=base["reason"],
                         assisted=result["scene"], candidate=result["candidate"],
                         reason=result["reason"], consecutive=result["consecutive"],
                         **result["features"], **rolling))
    if not rows:
        raise ValueError("No fully covered sample windows")
    return dict(**info, expected=meta["scene"], samples=len(lines), windows=len(rows),
                **counts(rows)), rows


def trial_windows(folder, meta, lines, rules=Rules()):
    """Use only windows inside the measurement period, in capture order."""
    phase = read(folder, "phase")
    cpus = meta["environment"].get("cpus")
    releases = sum(len(worker["latency_ns"]) for worker in read(folder, "workers")
                   if worker["role"] == "periodic")
    # Half-open windows by planned release, independent of backlog or completion time.
    def before(t):
        dt = (t - phase["start_ms"]) * 1_000_000
        return min(releases, (dt + PERIOD_NS - 1) // PERIOD_NS)

    system, assisted = Recognizer(rules), Recognizer(rules)
    for line in lines:
        sample = json.loads(line)["sample"]
        end = sample["ts_ms"]
        start = end - sample["window_ms"]
        if start < phase["start_ms"] or end > phase["end_ms"]:
            continue
        activity = {k: sample[k] for k in ("sample_id", "active_policy", "window_ms")}
        activity["logical_cpus"] = len(cpus) if cpus is not None else None
        base = system(sample, activity=activity)
        activity["foreground_releases"] = before(end) - before(start)
        result = assisted(sample, activity=activity)
        yield sample, start-phase["start_ms"], base, result


def counts(rows):
    return {key: dict(Counter(r[key] for r in rows)) for key in ("system", "assisted")}


def audit(paths, rules=Rules(), out=None):
    trials, rows = {}, []
    with TemporaryDirectory() as temp:
        for i, path in enumerate(paths):
            folder = path if path.is_dir() else unpack(path, Path(temp) / str(i))
            trial, windows = analyze(folder, rules)
            if trial["run_id"] in trials:
                raise ValueError("Duplicate run ID")
            trials[trial["run_id"]] = trial
            rows.extend(windows)
    if not rows:
        raise ValueError("No R2 trials")
    by_scene = {s: counts([r for r in rows if r["expected"] == s])
                for s in SCENES if any(r["expected"] == s for r in rows)}
    summary = dict(mode="r2_release_replay", execution=False, rules=asdict(rules),
                   windows=len(rows), by_scene=by_scene, trials=list(trials.values()))
    if out is not None:
        out.mkdir(parents=True, exist_ok=False)
        (out / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
        with (out / "features.csv").open("x", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    return summary
