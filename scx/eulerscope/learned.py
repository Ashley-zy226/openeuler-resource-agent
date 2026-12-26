"""Controlled two-vCPU workload. No path from replay input to a live switch."""

import asyncio
import os
import signal
from contextlib import aclosing, asynccontextmanager

from agent.feedback.live import align, monotonic_ms, wall_offset
from agent.feedback.windows import aggregate
from agent.resourcectl import Resourcectl
from agent.sensing import status
from agent.sensing.__main__ import stop
from agent.sensing.pull import PullTimeline
from agent.shadow.live import spawn
from agent.switch_cost.model import check
from baseline import r2

from .live import require_r2
from .loop import Controller


def machine():
    require_r2()
    check(
        os.cpu_count() == 2 and sorted(os.sched_getaffinity(0)) == [0, 1],
        "Requires two available guest CPUs",
    )
    return Resourcectl([str(r2.CLI)])


@asynccontextmanager
async def workers():
    jobs = []
    start = monotonic_ms() + 3000
    try:
        for _ in range(2):
            jobs.append(await spawn("agent.sensing.pull", "cpu", str(start)))
        yield start, [PullTimeline(p, "cpu", start) for p in jobs]
    finally:
        await asyncio.gather(*(stop(job) for job in jobs))


async def frames(backend, policy, start, offset, timelines):
    previous = None
    async with aclosing(backend.sample(1000)) as stream:
        while True:
            sample = await asyncio.wait_for(anext(stream), 3)
            end = align(sample, policy, offset, previous)
            previous = end
            if end - 1000 < start:
                continue
            app, raw = await asyncio.wait_for(
                aggregate(sample, end, timelines, "cpu", 2), 1
            )
            check(all(t.proc.returncode is None for t in timelines), "Worker exited")
            activity = {
                key: sample[key] for key in ("sample_id", "active_policy", "window_ms")
            }
            activity.update(logical_cpus=2, foreground_releases=0)
            check(
                abs(wall_offset() - offset) <= 5 and -5 <= monotonic_ms() - end <= 1000,
                "Clock drift or stale feedback",
            )
            yield {"sample": sample, "application": app, "activity": activity}, raw


async def stream(control, offset, seconds):
    read = status.reader("r2")
    async with workers() as (start, timelines):
        deadline = start + seconds * 1000
        seen = 0
        while monotonic_ms() < deadline:
            policy = control.machine.active
            # New sampler after a load. No mixed transition interval enters the model.
            async with aclosing(
                frames(control.backend, policy, start, offset, timelines)
            ) as samples:
                async for frame, raw in samples:
                    if policy == "default":
                        identity = status.verify(control.point, read(), True)
                    else:
                        state, kernel = await control.verify()
                        identity = {"status": state, "kernel": kernel}
                    seen += 1
                    if not await control.step(
                        frame, deadline + offset, raw=raw, identity=identity
                    ):
                        return
                    if monotonic_ms() >= deadline or policy != control.machine.active:
                        break
        check(seen >= 3, "Insufficient feedback")


async def run(ref, gate, emit, *, seconds, apply, approved_target=None):
    backend = machine()
    offset = wall_offset()
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()

    def cancel_once():
        if not task.cancelling():
            task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, cancel_once)
    try:
        control = Controller(
            ref,
            gate,
            backend,
            r2.observe,
            lambda: monotonic_ms() + offset,
            emit,
            apply=apply,
            approved_target=approved_target,
        )

        async def produce(session):
            if ref.provenance["kind"] == "rc2-cpu2":
                status, kernel = session.point
                check(
                    kernel["boot"] == ref.provenance["boot"]
                    and status["ts_ms"] > ref.provenance["end_ms"],
                    "Training and session must be chronological in the same boot",
                )
            await stream(session, offset, seconds)

        await control.run(produce)
        require_r2()
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)
