"""Rebuild offline profiles from R2 raw trials. Never train on eval."""
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from baseline import r2
from baseline.report import metrics, read, unpack
from agent.decision.models import SCENES


@dataclass(frozen=True)
class Profiles:
    split: str
    workers: int
    groups: dict
    run_ids: tuple[str, ...]
    intervals: dict = field(default_factory=dict)
    contexts: dict = field(default_factory=dict)
    environment: dict = field(default_factory=dict)

    def block_items(self, scene):
        return [(block, group) for (kind, block), group in sorted(self.groups.items()) if kind == scene]

    def blocks(self, scene):
        return [group for _, group in self.block_items(scene)]

    def missing(self):
        return {f"{scene}:{block}": [p for p in r2.POLICIES if p not in group]
                for (scene, block), group in sorted(self.groups.items())
                if set(group) != set(r2.POLICIES)}


def load_profiles(paths, *, with_context=False):
    return _load(paths, ("train", "pilot"), with_context)


def load_evaluation(paths):
    """Reserved for scoring a frozen training model, never for fitting."""
    return _load(paths, ("eval",), True)


def _load(paths, splits, with_context):
    contexts = {}
    groups, times, ids = {}, [], set()
    reference = None
    intervals = {}
    with TemporaryDirectory() as tmp:
        for i, item in enumerate(paths):
            path = Path(item)
            if not path.is_dir():
                path = unpack(path, Path(tmp) / str(i))
            m = read(path, "manifest")
            scene, block, policy = m["scene"], m["block"], m["policy"]
            if (m.get("suite") != r2.SUITE or m["split"] not in splits
                    or scene not in SCENES or policy not in r2.POLICIES
                    or type(block) is not int or block <= 0 or (path / "error.txt").exists()):
                expected = "eval" if splits == ("eval",) else "pilot or train"
                raise ValueError(f"Expected successful fixed-r2-v1 {expected} trial")
            signature = m["split"], m["environment"]
            if reference is not None and reference != signature:
                raise ValueError("Mixed environments or splits")
            reference = signature
            group = groups.setdefault((scene, block), {})
            run_id = m["run_id"]
            if (policy in group or not isinstance(run_id, str) or not run_id or run_id in ids):
                raise ValueError("Duplicate policy or invalid run ID")
            ids.add(run_id)
            values = metrics(path)
            if values != read(path, "result"):
                raise ValueError("Saved results differ from raw measurements")
            group[policy] = values
            if with_context and policy == "default":
                from agent.workload.audit import trial_windows
                lines = (path / "samples.jsonl").read_text().splitlines()
                # Exactly one predefined prefix per block. No searching for
                # favourable windows, and no features from either SCX trial.
                prefix = list(islice(trial_windows(path, m, lines), 3))
                if len(prefix) == 3:
                    contexts[scene, block] = prefix[-1][-1]
            phase = read(path, "phase")
            times.append((phase["start_ns"], phase["end_ns"]))
            if any(type(v) is not int or v < 0 for v in times[-1]):
                raise ValueError("Invalid monotonic trial times")
            start, end = intervals.get((scene, block), times[-1])
            intervals[scene, block] = min(start, phase["start_ns"]), max(end, phase["end_ns"])
    times.sort()
    if not reference or any(a[1] > b[0] for a, b in zip(times, times[1:])):
        raise ValueError("Missing trials or overlapping measurement periods")
    return Profiles(reference[0], reference[1]["workers"], groups, tuple(sorted(ids)), intervals,
                    contexts, reference[1])
