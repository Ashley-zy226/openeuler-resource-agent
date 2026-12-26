"""Read-only R2 observation or a clearly labelled local workload smoke test."""
import asyncio
from contextlib import aclosing, suppress
import os
import signal
import sys
import time
from uuid import uuid4

from agent.resourcectl import Resourcectl, ResourcectlError
from baseline import r2
from .windows import Timeline, aggregate
from .worker import MS


def monotonic_ms():
    return time.monotonic_ns() // MS


def wall_offset():
    return time.time_ns() // MS - monotonic_ms()


async def local_samples(start, offset, prefix):
    """Only the application is real here. Never infer a Mac scheduler state."""
    end = start + 1000
    while True:
        await asyncio.sleep(max(0, (end - monotonic_ms()) / 1000))
        yield dict(schema_version="1.1", ts_ms=end + offset, sample_id=f"{prefix}:{end}",
                   active_policy="default", window_ms=1000, workload_features={"cpu_util": 0.9},
                   perf_feedback={"sched_lat_samples": 0, "sched_lat_p99_us": None})
        end += 1000


class FixedR2:
    def __init__(self, policy):
        self.policy = policy
        self.backend = Resourcectl([str(r2.CLI)])
        self.initial = None

    async def check(self):
        status = await self.backend.status()
        kernel = r2.observe(status)
        r2.validate(status, self.policy, kernel)
        if self.initial is None:
            self.initial = status, kernel
        else:
            r2.validate_pair(self.initial[0], status, self.policy, self.initial[1], kernel)
        return {"status": status, "kernel": kernel}

    def samples(self):
        return self.backend.sample(1000)


def align(sample, policy, offset, previous):
    if sample["active_policy"] != policy or sample["window_ms"] != 1000:
        raise ResourcectlError("Unexpected policy or window size")
    end = sample["ts_ms"] - offset
    if abs(wall_offset() - offset) > 5 or not -5 <= monotonic_ms() - end <= 1000:
        raise ValueError("Clock changed or system sample is stale")
    if previous is not None and not 1000 <= end - previous <= 1500:
        raise ValueError("Overlapping or discontinuous system samples")
    return end


async def collect(args, emit, save):
    fixed = FixedR2(args.policy) if args.command == "run" else None
    if fixed:
        hashes = r2.fingerprint(r2.CLI)
        save("before", dict(sha256=hashes, **await fixed.check()))
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    processes, timelines = [], []
    offset = wall_offset()
    start = monotonic_ms() + 1000
    previous = None
    roles = [] if args.scene == "periodic" else ["cpu"] * args.workers
    if args.scene != "cpu":
        roles.append("periodic")
    try:
        for role in roles:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "agent.feedback.worker", role, str(start),
                stdout=asyncio.subprocess.PIPE)
            processes.append(proc)
            timelines.append(Timeline(proc.stdout, role, start))
        stream = fixed.samples() if fixed else local_samples(start, offset, uuid4().hex)
        async with aclosing(stream):
            accepted = 0
            seen = set()
            while accepted < args.windows:
                sample = await asyncio.wait_for(anext(stream), 3)
                end = align(sample, args.policy, offset, previous)
                if sample["sample_id"] in seen:
                    raise ValueError("Duplicate sample ID")
                seen.add(sample["sample_id"])
                if end - 1000 < start:
                    continue
                app, raw = await asyncio.wait_for(
                    aggregate(sample, end, timelines, args.scene, args.workers), 2)
                identity = await fixed.check() if fixed else None
                if abs(wall_offset() - offset) > 5 or monotonic_ms() - end > 1000:
                    raise ValueError("Feedback stale or clock changed")
                raw.update(offset_ms=offset, gap_ms=None if previous is None else end - previous - 1000,
                           delivery_ms=monotonic_ms() - end)
                # This collector knows all foreground producers in its own benchmark.
                activity = {k: sample[k] for k in ("sample_id", "window_ms", "active_policy")}
                activity.update(foreground_releases=len(raw.get("latency_ns", [])),
                                logical_cpus=os.cpu_count())
                emit(sample, app, activity=activity, raw=raw, identity=identity)
                previous = end
                accepted += 1
    finally:
        for proc in processes:
            with suppress(ProcessLookupError):
                if proc.returncode is None:
                    proc.kill()
        await asyncio.gather(*(p.communicate() for p in processes), return_exceptions=True)
        loop.remove_signal_handler(signal.SIGTERM)
        if fixed:
            save("after", dict(sha256=r2.fingerprint(r2.CLI), **await fixed.check()))
