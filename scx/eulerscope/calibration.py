"""Opt-in CPU2 retraining from fixed, paired R2 trials. This module cannot switch."""

import argparse
import asyncio
import hashlib
import json
from contextlib import aclosing
from itertools import takewhile
from pathlib import Path
from uuid import uuid4

from agent.feedback.live import wall_offset
from agent.knowledge.profiles import Profiles
from agent.learned.model import fit
from agent.shadow.reference import Reference
from agent.switch_cost.model import Gate, check, ms
from agent.workload.recognition import Recognizer
from baseline import r2
from baseline.workload import BLOCK

from . import core, learned
from .loop import verify_result


async def point(backend, policy):
    state = await backend.status()
    kernel = r2.observe(state)
    r2.validate(state, policy, kernel)
    return state, kernel


async def collect(policy):
    backend = learned.machine()
    before = await point(backend, policy)
    rows = []
    offset = wall_offset()
    async with (
        learned.workers() as (start, timelines),
        aclosing(learned.frames(backend, policy, start, offset, timelines)) as stream,
    ):
        for _ in range(15):
            frame, raw = await anext(stream)
            rows.append({"sample": frame["sample"], "raw": raw})
    after = await point(backend, policy)
    r2.validate_pair(before[0], after[0], policy, before[1], after[1])
    return {
        "split": "train",
        "suite": "rc2-cpu2",
        "r2": r2.DIGESTS,
        "run_id": uuid4().hex,
        "before": before,
        "after": after,
        "rows": rows,
    }


def checked_trial(data, policy, ids):
    before, first = data["before"]
    after, last = data["after"]
    r2.validate_pair(before, after, policy, first, last)
    check(
        data["split"] == "train"
        and data["suite"] == "rc2-cpu2"
        and data["r2"] == r2.DIGESTS
        and len(data["rows"]) == 15
        and data["run_id"]
        and data["run_id"] not in ids,
        "Invalid training trial",
    )
    ids.add(data["run_id"])
    rec = Recognizer()
    rates = []
    offset = previous = None
    for i, row in enumerate(data["rows"]):
        sample, raw = row["sample"], row["raw"]
        end = raw["end_ms"]
        count = raw["worker_blocks"]
        check(
            ms(end)
            and raw["start_ms"] == end - 1000
            and (previous is None or 1000 <= end - previous <= 1500)
            and sample["active_policy"] == policy
            and sample["window_ms"] == 1000
            and before["ts_ms"]
            <= sample["ts_ms"] - 1000
            < sample["ts_ms"]
            <= after["ts_ms"]
            and len(count) == 2
            and all(ms(c) and c > 0 for c in count),
            "Invalid training window",
        )
        if offset is None:
            offset = sample["ts_ms"] - end
        check(sample["ts_ms"] - end == offset, "Training clock changed")
        previous = end
        activity = {k: sample[k] for k in ("sample_id", "active_policy", "window_ms")}
        context = rec(
            sample, activity=dict(activity, logical_cpus=2, foreground_releases=0)
        )
        check(context["candidate"] == "cpu", "Expected an uninterrupted CPU trial")
        if i == 2:
            prefix = context
        rates.append(sum(count) * len(BLOCK) / 2**20)
    return prefix, rates, first


def read_training(folder, rules, expected=None, *, fairness=None):
    """Hash exactly the bytes parsed. Never deserialize weights or accept decisions."""
    files = sorted(folder.glob("*.json"))
    check(
        25 <= len(files) <= 300 and len(files) % 5 == 0,
        "Expected 5..60 complete training blocks",
    )
    digest = hashlib.sha256()
    records = {}
    for path in files:
        check(
            path.is_file() and not path.is_symlink() and path.stat().st_size <= 262144,
            "Invalid input file",
        )
        raw = path.read_bytes()
        digest.update(path.name.encode() + b"\0" + hashlib.sha256(raw).digest())
        name, policy = path.stem.split("-", 1)
        check(
            name.isascii()
            and name.isdecimal()
            and str(int(name)) == name
            and int(name) > 0,
            "Invalid block",
        )
        records.setdefault(int(name), {})[policy] = json.loads(raw)
    identity = digest.hexdigest()
    check(expected is None or expected == identity, "Training digest mismatch")
    gate = Gate(rules)
    groups, contexts, spans, ids = {}, {}, {}, set()
    end = 0
    boot = None
    for block, trials in sorted(records.items()):
        key = ("cpu", block)
        check(
            set(trials) == set(r2.POLICIES) | {p + ".restore" for p in r2.OPS},
            "Incomplete training block",
        )
        rates = {}
        starts = []
        ends = []
        for policy in r2.POLICIES:
            trial = trials[policy]
            context, rates[policy], kernel = checked_trial(trial, policy, ids)
            if fairness is not None:
                totals = [
                    sum(row["raw"]["worker_blocks"][i] for row in trial["rows"])
                    for i in range(2)
                ]
                fairness.setdefault(policy, []).append(2 * min(totals) / sum(totals))
            boot = boot or kernel["boot"]
            check(boot == kernel["boot"], "Mixed boot IDs")
            starts.append(trial["before"][0]["ts_ms"])
            finish = trial["after"][0]["ts_ms"]
            if policy == "default":
                contexts[key] = context
            else:
                state, after = trials[policy + ".restore"]
                r2.validate(state, "default", after)
                load = trial["before"][0]["last_switch_result"]
                restore = state["last_switch_result"]
                verify_result(load, load["request_id"], "default", policy)
                verify_result(restore, restore["request_id"], policy, "default")
                check(
                    after["boot"] == boot
                    and after["enable_seq"] == kernel["enable_seq"]
                    and state["ts_ms"] >= finish,
                    "Unpaired restore",
                )
                finish = state["ts_ms"]
                gate.costs.observe(
                    policy,
                    load["request_id"],
                    load["elapsed_ms"],
                    restore["request_id"],
                    restore["elapsed_ms"],
                )
            ends.append(finish)
        for start, finish in sorted(zip(starts, ends)):
            check(end < start < finish, "Overlapping or unordered trials")
            end = finish
        spans[key] = (min(starts), end)
        groups[key] = {
            p: {"MiB/s": sum(series) / len(series)} for p, series in rates.items()
        }
        for p in r2.OPS:
            # A later rebound never extends the first continuous beneficial spell.
            paired = zip(rates[p], rates["default"])
            wins = takewhile(
                lambda pair: pair[0] > pair[1] * (1 + rules.min_gain_pct / 100), paired
            )
            gate.durations.observe(
                str(block), "cpu", p, 15000, 1000 * sum(1 for _ in wins)
            )
    profiles = Profiles(
        "train",
        2,
        groups,
        tuple(sorted(ids)),
        spans,
        contexts,
        {"cpus": [0, 1], "boot": boot},
    )
    model = fit(profiles, rules)
    check(not model["scenes"]["cpu"]["excluded"], "Missing training contexts")
    source = {
        "kind": "rc2-cpu2",
        "sha256": identity,
        "blocks": len(groups),
        "boot": boot,
        "end_ms": end,
    }
    return Reference(profiles, rules, model, source), gate


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("mode", choices=["collect", "restore-status", "check"])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--block", type=int)
    parser.add_argument("--policy", choices=r2.POLICIES)
    args = parser.parse_args()
    if args.mode == "check":
        ref, _ = read_training(args.folder, core.reference().rules)
        print(json.dumps(ref.provenance))
        return
    check(
        args.block and args.block > 0 and args.policy,
        "Provide a positive block and policy",
    )
    stem = f"{args.block}-{args.policy}"
    if args.mode == "restore-status":
        check(args.policy in r2.OPS, "Expected an SCX trial")
        stem += ".restore"
    path = args.folder / (stem + ".json")
    args.folder.mkdir(parents=True, exist_ok=True)
    check(not path.exists(), "Trial already exists")
    if args.mode == "collect":
        data = asyncio.run(collect(args.policy))
    else:
        data = asyncio.run(point(learned.machine(), "default"))
    with path.open("x") as out:
        json.dump(data, out, allow_nan=False)
    print(path)


if __name__ == "__main__":
    main()
