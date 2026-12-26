"""Adapters for a passive monitor, a fixed-policy workload and one bounded rule trip."""

import asyncio
import os
import signal
import sys
from contextlib import aclosing
from dataclasses import asdict
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from agent.__main__ import execute_switch
from agent.feedback.live import FixedR2, align, monotonic_ms, wall_offset
from agent.registry import Registry
from agent.resourcectl import Resourcectl, ResourcectlError
from agent.roundtrip import Roundtrip, now_ms
from agent.scheduling import Decision
from agent.shadow.live import collect
from agent.switch_cost.model import check
from baseline import r2

from .core import Pipeline, baseline


async def watch(cli, windows, ref, emit):
    """No stress process or switch Tool. System data alone cannot supply application feedback."""
    backend = Resourcectl([str(cli)])
    tools = Registry()
    tools.register("sample", backend.sample)
    tools.register("status", backend.status)
    initial = await tools["status"]()
    policy = initial.get("active_policy")
    check(
        initial["ok"]
        and policy in r2.POLICIES
        and initial.get("in_flight_request_id", "unknown") is None,
        "Unconfirmed startup policy",
    )
    pipeline = Pipeline(ref, "watch")
    offset, last = wall_offset(), None
    async with aclosing(tools["sample"](1000)) as stream:
        for _ in range(windows):
            sample = await asyncio.wait_for(anext(stream), 4)
            last = align(sample, policy, offset, last)
            emit("watch", "window", pipeline.step({"sample": sample}))
    final = await tools["status"]()
    for key in (
        "ok",
        "active_policy",
        "pid",
        "managed_by_agent",
        "in_flight_request_id",
        "last_switch_result",
        "sched_ext_state",
    ):
        check(initial[key] == final[key], "Policy changed during watch")
    emit("watch", "snapshot", {"before": initial, "after": final})


def require_r2():
    check(sys.platform == "linux", "Requires an openEuler R2 machine")
    return r2.fingerprint(r2.CLI)


async def preflight():
    """Fresh identity check without starting workers or registering any switch tool."""
    hashes = require_r2()
    first = await FixedR2("default").check()
    return {
        "backend": str(r2.CLI),
        "fingerprints": hashes,
        "before": first,
        "two_cpu_profile": os.cpu_count() == 2
        and sorted(os.sched_getaffinity(0)) == [0, 1],
        "has_snapshot": Path("/run/resourcectl/state.json").is_file(),
        "start_authorized": False,
    }


async def probe(mode, windows, ref, emit):
    fixed = None
    if mode == "r2":
        require_r2()
        check(
            os.cpu_count() == 2 and sorted(os.sched_getaffinity(0)) == [0, 1],
            "CPU v1 requires two available guest CPUs",
        )
        # Take a fresh anchor and validate continuity on every observation.
        fixed = FixedR2("default")
    pipeline = Pipeline(ref, mode)

    def observe(row, *, raw, identity):
        age = monotonic_ms() + raw["offset_ms"] - row["sample"]["ts_ms"]
        check(
            -5 <= age <= 1000 and abs(wall_offset() - raw["offset_ms"]) <= 5,
            "Clock drift or stale feedback",
        )
        verdict = pipeline.step(row, max(0, age))
        check(verdict["guard"]["valid_window"], "Incomplete controlled feedback")
        emit(
            mode,
            "window",
            dict(verdict, timing={"delivery_ms": age}, raw=raw, identity=identity),
        )

    await collect(
        windows, fixed, observe, lambda name, data: emit(mode, "snapshot", {name: data})
    )


class VerifiedTrip(Roundtrip):
    """Verify the kernel generation as well as the original CLI snapshot on both legs."""

    point = None
    restoring = False

    def verify(self, status, policy, *, changed=False):
        kernel = r2.observe(status)
        r2.validate(status, policy, kernel)
        if self.point:
            old, prior = self.point
            if changed:
                check(
                    kernel["boot"] == prior["boot"]
                    and kernel["enable_seq"]
                    == prior["enable_seq"] + int(policy != "default"),
                    "Unexpected scheduler generation",
                )
            else:
                r2.validate_pair(old, status, policy, prior, kernel)
        self.point = status, kernel
        self.log("kernel", identity=kernel)

    async def status(self, stage):
        status = await super().status(stage)
        self.verify(
            status,
            "scx_rusty" if stage == "busy" else "default",
            changed=stage in ("busy", "restored"),
        )
        return status

    def guard(self, state):
        super().guard(state)
        self.verify(state, self.policy)
        if self.policy != "default":
            # Fail closed even when the response is lost after sending a restore.
            self.restoring = True

    def accept(self, sample):
        if sample["window_ms"] != 1000 or not sample["sample_id"]:
            raise ResourcectlError("Invalid one-second sample")
        if self.last_ts is not None and sample["ts_ms"] - self.last_ts < 1000:
            raise ResourcectlError("Overlapping system samples")
        return super().accept(sample)

    async def cleanup(self):
        # Only a verified, still-owned load with no restore attempt is eligible.
        if self.step == 1 and not self.restoring:
            self.deadline = asyncio.get_running_loop().time() + 8
            self.log("cleanup_requested")
            await self.transition(
                {"sample_id": "cleanup", "active_policy": self.policy},
                Decision("cleanup", "default", "end_of_session", 0),
            )


async def roundtrip(emit, timeout, backend=None):
    if backend is None:
        require_r2()
        backend = Resourcectl([str(r2.CLI)])
    tools = Registry()
    tools.register("sample", backend.sample)
    tools.register("sched.status", backend.status)
    tools.register("sched.switch", backend.switch)
    args = SimpleNamespace(
        interval_ms=1000, roundtrip_timeout=timeout, switch_timeout=1.5, status_wait=5
    )

    def record(event, **fields):
        emit("apply", "control", {"event": event, "event_ts_ms": now_ms(), **fields})

    def report(sample, decision, dry_run):
        record(
            "decision",
            sample_id=sample["sample_id"],
            ts_ms=sample["ts_ms"],
            active_policy=sample["active_policy"],
            dry_run=dry_run,
            **asdict(decision),
        )

    trip = VerifiedTrip(
        tools, baseline(), args, record, partial(execute_switch, emit=record), report
    )
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, asyncio.current_task().cancel)
    try:
        try:
            code = await trip.run()
        finally:
            try:
                await trip.cleanup()
                await backend.finish(5)
            finally:
                final = await backend.status()
                record("handoff", status=final)
                r2.validate(final, "default", r2.observe(final))
                if trip.step == 2:
                    trip.verify(final, "default")
        check(
            code == 0 and trip.step == 2,
            "Roundtrip incomplete. Check handoff and original request.",
        )
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
