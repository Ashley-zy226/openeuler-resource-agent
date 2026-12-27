"""Bridge to the immutable EulerScope Linux runner."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "live"
BLOCKS = {"block": 8, "integration": 4}
WINDOWS = 75
MANIFEST = "1995078c80c4a71964c168c4bb9ad759610c1bb8d3f1c71928178f173e5bca2b"


def verify():
    raw = (LIVE / "SHA256SUMS").read_bytes()
    if hashlib.sha256(raw).hexdigest() != MANIFEST:
        raise ValueError("manifest changed")
    for line in raw.decode().splitlines():
        digest, name = line.split()
        if hashlib.sha256((LIVE / name).read_bytes()).hexdigest() != digest:
            raise ValueError(name)


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate journal field")
    return fields


def _journal_event(raw, line):
    """Reject malformed fields before interpreting the transition or comparing clocks."""
    event = json.loads(raw, object_pairs_hook=_unique_fields)
    if not isinstance(event, dict):
        raise ValueError(f"invalid journal entry at line {line}")
    strings = ["session", "scope", "event"]
    numbers = ["ns"]
    if event.get("event") == "intent":
        strings.append("request_id")
        numbers.extend(("old", "new"))
    elif event.get("event") == "verified":
        strings.append("request_id")
        numbers.extend(("weight", "verified_ns"))
    for key in strings:
        if not isinstance(event.get(key), str) or not event[key].strip():
            raise ValueError(f"invalid {key} at line {line}")
    for key in numbers:
        if type(event.get(key)) is not int or event[key] < 0:
            raise ValueError(f"invalid {key} at line {line}")
    return event


def audit(path):
    """Accept only closed sessions with paired receipts and a neutral final weight."""
    opened = None
    pending = None
    value = 100
    last = -1
    ids = set()
    sessions = set()
    for line, raw in enumerate(path.read_bytes().splitlines(), 1):
        e = _journal_event(raw, line)
        identity = (e["session"], e["scope"])
        kind = e["event"]
        if kind == "opened" and opened is None and identity not in sessions:
            opened = identity
            sessions.add(identity)
            last = -1
        elif opened != identity:
            raise ValueError("session mismatch")
        elif kind == "intent" and pending is None:
            key = e["request_id"]
            if (
                not key
                or key in ids
                or e["old"] != value
                or e["new"] != {100: 1000, 1000: 100}[value]
            ):
                raise ValueError("invalid transition")
            ids.add(key)
            pending = e
        elif kind == "verified" and pending is not None:
            if (
                e["request_id"] != pending["request_id"]
                or e["weight"] != pending["new"]
                or not pending["ns"] <= e["verified_ns"] <= e["ns"]
            ):
                raise ValueError("invalid receipt")
            pending = None
            value = e["weight"]
        elif kind == "closed" and pending is None and value == 100:
            opened = None
        else:
            raise ValueError("journal sequence")
        if e["ns"] < last:
            raise ValueError("clock order")
        last = e["ns"]
    if opened or pending or not sessions:
        raise ValueError("unresolved journal; inspect ownership before recovery")
    return dict(sessions=len(sessions), requests=len(ids), final_weight=value)


def run(stage, apply=False):
    if (
        type(apply) is not bool
        or stage not in ("ready", "pair", "continue", "pack")
        or apply != (stage in ("pair", "continue"))
    ):
        raise ValueError("invalid stage or missing explicit --apply")
    if sys.platform != "linux":
        raise RuntimeError("dedicated Linux guest required")
    verify()
    log = Path("/run/eulerscope-v402.jsonl")
    if apply and log.exists() and log.stat().st_size:
        audit(log)
    subprocess.run(
        ["bash", "run.sh", stage] + (["--apply"] if apply else []), cwd=LIVE, check=True
    )


def closed_loop(dataset, k):
    """Simulate the pinned Linux controller without changing the import search path."""
    if dataset not in BLOCKS or type(k) is not int or not 1 <= k <= BLOCKS[dataset]:
        raise ValueError("dataset or block")
    from live.eulerscope.executor import ForegroundLoop, Simulated
    from live.eulerscope.observation import FG, Stream

    from .registry import Registry

    registry = Registry()
    registry.register("fg.weight", Simulated)
    stream = Stream(f"{dataset}-{k}", "foreground", FG)
    backend = registry["fg.weight"](stream)
    loop = ForegroundLoop(backend, start_ns=0)
    rows = json.loads((LIVE.parent / "data/observations.json").read_bytes())[dataset][
        str(k)
    ]
    if len(rows) != WINDOWS:
        raise ValueError("incomplete trial")
    for i, v in enumerate(rows, 1):
        before = backend.read().current
        step = loop.tick(
            index=v["i"],
            end_ns=v["now"],
            busy=v["busy"],
            waits=v["waits"],
            latencies=v["latencies"],
            pending=v["pending"],
            terminal=i == WINDOWS,
        )
        actual = backend.read().current
        if (before == 1000, actual == 1000, step.decision.reason) != (
            v["before"],
            v["after"],
            v["reason"],
        ):
            raise ValueError((dataset, k, i, "replay mismatch"))
        r = step.receipt
        yield dict(
            schema="5.0.1",
            mode="simulation",
            dataset=dataset,
            block=k,
            window=i,
            busy=v["busy"],
            pending=v["pending"],
            action=step.decision.action,
            intent=dict(
                source="fg.weight.v402", target=actual, reason=step.decision.reason
            ),
            receipt=dict(
                request_id=r.request_id if r else None,
                old=before,
                actual=actual,
                changed=before != actual,
            ),
        )
    if backend.read().current != 100 or loop.executor.arbiter.pending:
        raise ValueError("incomplete replay")
    loop.close(rows[-1]["now"])
