"""Balanced 2 x 2 experiment on fixed default. No training or actuator."""
import argparse
import asyncio
from contextlib import aclosing, suppress
import json
import os
from pathlib import Path
import platform
import resource
import signal
from statistics import median
import sys
import tempfile

from agent.decision.models import Objectives
from agent.feedback.live import FixedR2, align, local_samples, monotonic_ms, wall_offset
from agent.feedback.protection import Limits, ShadowMonitor
from agent.feedback.windows import Timeline, aggregate
from agent.resourcectl import Resourcectl
from baseline import r2
from . import status
from .pull import PullTimeline

ROOT = Path(__file__).resolve().parents[2]
ORDERS = ("ABDC", "BCAD", "CDBA", "DACB")
ARMS = {"A": (False, False), "B": (True, False), "C": (False, True), "D": (True, True)}
WINDOWS = 5


def counters():
    result = {}
    for name, who in (("controller", resource.RUSAGE_SELF), ("children", resource.RUSAGE_CHILDREN)):
        u = resource.getrusage(who)
        result[name + "_cs"] = u.ru_nvcsw + u.ru_nivcsw
        result[name + "_ms"] = 1000 * (u.ru_utime + u.ru_stime)
    return result


async def spawn(module, *args, pipe=True):
    return await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", module, *args, cwd=ROOT,
        stdin=asyncio.subprocess.PIPE if pipe else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE)


async def stop(proc):
    if proc.returncode is None:
        with suppress(ProcessLookupError):
            proc.kill()
    await proc.communicate()


def costs(before, after, reaped):
    # Reap the status reader BEFORE after, and the workers AFTER after. This
    # includes cold status startup and avoids charging digest CPU to the agent.
    result = {}
    for unit in ("cs", "ms"):
        child = "children_" + unit
        parent = "controller_" + unit
        result["observer_" + unit] = (after[parent] - before[parent] +
                                     after[child] - before[child]) / WINDOWS
        result["worker_lifecycle_" + unit] = reaped[child] - after[child]
    return result


async def trial(arm, fixed, state, prefix, scene="cpu", local_phase=43):
    pull, resident = ARMS[arm]
    roles = ([] if scene == "periodic" else ["cpu", "cpu"]) + ([] if scene == "cpu" else ["periodic"])
    mock = Resourcectl([sys.executable, "-B", "-m", "agent.mock_resourcectl",
                        "--state", str(state), "--samples", str(state.parent / "unused")])
    query = fixed.check if fixed else mock.status
    initial = await query()
    if not fixed:
        r2.validate(initial, "default", dict(state="disabled", ops=None, pid=None, enable_seq=0, boot="mock"))
    reference = fixed.initial if fixed else (initial, None)
    monitor = ShadowMonitor(Objectives(**json.loads((ROOT / "fixtures/decision/example.json").read_text())), Limits())
    processes, timelines, rows, seen = [], [], [], set()
    offset = wall_offset()
    start = monotonic_ms() + (3000 if fixed else 500)
    helper = previous = None
    try:
        for role in roles:
            proc = await spawn("agent.sensing.pull" if pull else "agent.feedback.worker",
                               role, str(start), pipe=pull)
            processes.append(proc)
            timelines.append(PullTimeline(proc, role, start) if pull else Timeline(proc.stdout, role, start))
        # The default local offset cuts through both the 100 ms and 5 ms grids.
        stream = fixed.samples() if fixed else local_samples(start + local_phase, offset, prefix)
        async with aclosing(stream):
            before = counters()
            if resident:
                helper = await spawn("agent.sensing.status", *(["r2"] if fixed else ["local", str(state)]))
            while len(rows) < WINDOWS:
                sample = await asyncio.wait_for(anext(stream), 3)
                end = align(sample, "default", offset, previous)
                if sample["sample_id"] in seen:
                    raise ValueError("Duplicate sample")
                seen.add(sample["sample_id"])
                if end - 1000 < start:
                    continue
                app, raw = await asyncio.wait_for(aggregate(sample, end, timelines, scene, 2), 1)
                ready = monotonic_ms()
                if resident:
                    current = await asyncio.wait_for(status.request(helper, len(rows) + 1), 1)
                    identity = status.verify(reference, current, bool(fixed))
                elif fixed:
                    identity = await query()
                else:
                    identity = status.verify(reference, await query(), False)
                checked = monotonic_ms()
                activity = {k: sample[k] for k in ("sample_id", "window_ms", "active_policy")}
                activity.update(foreground_releases=len(raw.get("latency_ns", [])), logical_cpus=os.cpu_count())
                result = monitor(sample, app, activity)
                delivery = monotonic_ms() - end
                if (delivery > 1000 or abs(wall_offset() - offset) > 5
                        or any(p.returncode is not None for p in processes)
                        or not result["guard"]["valid_window"] or result["execution"] is not False):
                    raise ValueError("Late or invalid feedback")
                raw.update(delivery_ms=delivery, query_ms=checked-ready, ready_ms=ready-end,
                           gap_ms=None if previous is None else end-previous-1000, offset_ms=offset)
                rows.append(dict(sample=sample, application=app, raw=raw, identity=identity,
                                 mode="shadow", source="r2_fixed" if fixed else "mock_system_real_workload",
                                 activity=activity, **result))
                previous = end
            if helper:
                helper.stdin.close()
                if await asyncio.wait_for(helper.wait(), 1) != 0:
                    raise RuntimeError("Status reader failed")
            after = counters()
            await asyncio.gather(*(stop(p) for p in processes))
            processes.clear()
            reaped = counters()
            metrics = costs(before, after, reaped)
    finally:
        if helper and helper.returncode is None:
            await stop(helper)
        await asyncio.gather(*(stop(p) for p in processes))
        final = await query()
        if not fixed:
            status.verify(reference, final, False)
    for key in ("delivery_ms", "ready_ms", "query_ms"):
        metrics[key] = median(row["raw"][key] for row in rows)
    if scene != "periodic":
        metrics["mib_s"] = median(row["application"]["throughput_mib_s"] for row in rows)
    if fixed:
        metrics["guest_ctxt"] = median(r["sample"]["workload_features"]["ctxt_per_s"] for r in rows[1:])
    return dict(arm=arm, pull=pull, resident=resident, initial=initial, final=final, rows=rows,
                counters=dict(before=before, after=after, reaped=reaped), metrics=metrics)


def summarize(trials):
    expected = [(b, a) for b, order in enumerate(ORDERS, 1) for a in order]
    if [(t["block"], t["arm"]) for t in trials] != expected or any(len(t["rows"]) != WINDOWS for t in trials):
        raise ValueError("Incomplete experiment")
    out = {}
    for key in trials[0]["metrics"]:
        values = {(t["block"], t["arm"]): t["metrics"][key] for t in trials}
        arms = {a: median(values[i, a] for i in range(1, 5)) for a in ARMS}
        paired = {x+"-"+y: [values[i, x]-values[i, y] for i in range(1, 5)]
                  for x, y in ("BA", "DC", "CA", "DB", "DA")}
        out[key] = dict(medians=arms, paired=paired)
    return out


async def run(args, *, expected=None):
    os.umask(0o077)
    os.environ.pop("PYTHONPATH", None)
    fixed = FixedR2("default") if args.mode == "r2" else None
    if expected is not None:
        if not fixed:
            raise ValueError("Prior R2 identity requires real mode")
        fixed.initial = expected["status"], expected["kernel"]
    if fixed and (platform.system() != "Linux" or os.cpu_count() != 2 or len(os.sched_getaffinity(0)) != 2):
        raise ValueError("Requires the two-vCPU Linux guest")
    args.out.mkdir(parents=True, exist_ok=False)
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    summary = dict(ok=False, mode=args.mode, scene=args.scene, execution=False, orders=ORDERS,
                   os=platform.system(), arch=platform.machine(), python=platform.python_version())
    trials = []
    try:
        if fixed:
            summary["hashes"] = r2.fingerprint(r2.CLI)
            summary["initial"] = await fixed.check()
        with tempfile.TemporaryDirectory() as tmp, (args.out/"trials.jsonl").open("x") as log:
            for block, order in enumerate(ORDERS, 1):
                for arm in order:
                    if fixed:
                        await asyncio.sleep(5)
                    t = await trial(arm, fixed, Path(tmp)/"mock", f"{block}-{arm}", args.scene)
                    t["block"] = block
                    trials.append(t)
                    print(json.dumps(t, allow_nan=False), file=log, flush=True)
                    print(block, arm, t["metrics"], flush=True)
        if fixed:
            summary["final"] = await fixed.check()
            summary["final_hashes"] = r2.fingerprint(r2.CLI)
        summary.update(results=summarize(trials), ok=True)
    except BaseException as exc:
        summary.update(completed_trials=len(trials), failure=type(exc).__name__, reason=str(exc))
        raise
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        (args.out/"summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mode", choices=("local", "r2"))
    parser.add_argument("--scene", choices=("cpu", "periodic", "mixed"), default="cpu")
    parser.add_argument("--out", type=Path, required=True)
    asyncio.run(run(parser.parse_args()))
