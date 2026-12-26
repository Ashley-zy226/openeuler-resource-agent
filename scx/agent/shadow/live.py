"""Controlled two-worker observation. Fixed default, pull workers and a resident reader."""

import asyncio
import json
import os
import platform
import signal
import sys
import tempfile
from contextlib import aclosing
from pathlib import Path
from uuid import uuid4

from agent.feedback.live import FixedR2, align, local_samples, monotonic_ms, wall_offset
from agent.feedback.windows import aggregate
from agent.sensing import status
from agent.sensing.__main__ import stop
from agent.sensing.pull import PullTimeline
from baseline import r2

from .reference import ROOT


def verify_anchor(data, env):
    before, kernel = data["status"], data["kernel"]
    r2.validate(before, "default", kernel)
    last = before["last_switch_result"] or {}
    if (
        data.get("passed") is not True
        or data.get("resourcectl") != str(r2.CLI)
        or kernel["boot"] != env["boot"]
        or kernel["enable_seq"] != 68
        or data["sha256"] != r2.DIGESTS
        or env["r2"] != r2.DIGESTS
        or last.get("ok") is not True
        or not last.get("request_id")
        or last.get("active_policy") != "default"
        or last.get("error_code", "missing") is not None
    ):
        raise ValueError("Require the verified post-406 default snapshot")
    return before, kernel


def backend(anchor, env):
    initial = verify_anchor(json.loads(anchor.read_text()), env)
    if (
        platform.system() != "Linux"
        or platform.release() != env["kernel"]
        or platform.machine() != env["arch"]
        or sys.version != env["python"]
        or os.cpu_count() != 2
        or sorted(os.sched_getaffinity(0)) != env["cpus"]
    ):
        raise ValueError("R2 machine differs from the frozen two-vCPU environment")
    r2.fingerprint(r2.CLI)
    fixed = FixedR2("default")
    fixed.initial = initial
    return fixed


async def spawn(module, *args):
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-E",
        "-s",
        "-B",
        "-m",
        module,
        *args,
        cwd=ROOT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )


async def collect(windows, fixed, emit, save):
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            await capture(windows, fixed, emit, save, Path(tmp) / "state")
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


async def capture(windows, fixed, emit, save, state):
    if fixed:
        before = await fixed.check()
        initial = fixed.initial
    else:
        read = status.reader("local", state)
        initial = read(), None
        before = {"status": initial[0]}
    save("before", before)
    processes = []
    timelines = []
    previous = None
    offset = wall_offset()
    start = monotonic_ms() + (3000 if fixed else 800)
    try:
        for _ in range(2):
            proc = await spawn("agent.sensing.pull", "cpu", str(start))
            processes.append(proc)
            timelines.append(PullTimeline(proc, "cpu", start))
        helper = await spawn("agent.sensing.status", *(["r2"] if fixed else ["local", str(state)]))
        processes.append(helper)
        stream = fixed.samples() if fixed else local_samples(start + 43, offset, uuid4().hex)
        async with aclosing(stream):
            n = 0
            seen = set()
            while n < windows:
                sample = await asyncio.wait_for(anext(stream), 3)
                end = align(sample, "default", offset, previous)
                if sample["sample_id"] in seen:
                    raise ValueError("Duplicate system sample")
                seen.add(sample["sample_id"])
                previous = end
                if end - 1000 < start:
                    continue
                if not fixed:
                    sample["workload_features"].update(cpu_util=1.0, ctxt_per_s=44, runq_len_avg=3.0)
                app, raw = await asyncio.wait_for(aggregate(sample, end, timelines, "cpu", 2), 1)
                ready = monotonic_ms()
                current = await asyncio.wait_for(status.request(helper, n + 1), 1)
                identity = status.verify(initial, current, bool(fixed))
                checked = monotonic_ms()
                activity = {k: sample[k] for k in ("sample_id", "active_policy", "window_ms")}
                # Only valid for the two controlled digest workers in this harness.
                activity.update(foreground_releases=0, logical_cpus=2)
                if any(p.returncode is not None for p in processes):
                    raise RuntimeError("Observer or worker exited")
                raw.update(ready_ms=ready - end, query_ms=checked - ready, offset_ms=offset)
                emit(
                    {"sample": sample, "application": app, "activity": activity},
                    raw=raw,
                    identity=identity,
                )
                n += 1
    finally:
        try:
            await asyncio.gather(*(stop(proc) for proc in processes))
        finally:
            if fixed:
                save("after", await fixed.check())
                r2.fingerprint(r2.CLI)
            else:
                save("after", status.verify(initial, read(), False))
