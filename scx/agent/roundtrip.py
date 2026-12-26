"""Bounded default -> scx_rusty -> default experiment, with no blind retries."""

import asyncio
import time
from contextlib import aclosing
from dataclasses import replace

from .resourcectl import ResourcectlError


def now_ms():
    return time.time_ns() // 1_000_000


def check_status(status, policy, snapshot, pid=None):
    managed = policy == "scx_rusty"
    actual_pid = status.get("pid")
    if (
        status.get("ok") is not True
        or status.get("error_code", "missing") is not None
        or status.get("in_flight_request_id", "missing") is not None
        or status.get("active_policy") != policy
        or status.get("sched_ext_state") != ("enabled" if managed else "disabled")
        or status.get("managed_by_agent") is not managed
        or "pid" not in status
        or (managed and (type(actual_pid) is not int or actual_pid <= 0))
        or (not managed and actual_pid is not None)
        or (pid is not None and actual_pid != pid)
        or status.get("last_switch_result", "missing") != snapshot
    ):
        raise ResourcectlError("Unconfirmed policy, ownership or request snapshot")
    return actual_pid


class Roundtrip:
    def __init__(self, tools, skill, args, log, switch, report):
        self.tools = tools
        self.skill = skill
        self.args = args
        self.log = log
        self.switch = switch
        self.report = report
        self.step = 0
        self.policy = "default"
        self.pid = None
        self.seen = set()
        self.last_ts = None
        self.windows = 0

    async def status(self, stage):
        state = await self.tools["sched.status"]()
        self.log("roundtrip_status", stage=stage, status=state)
        return state

    def guard(self, state):
        self.log("roundtrip_status", stage="before_switch", status=state)
        check_status(state, self.policy, self.snapshot, self.pid)
        if asyncio.get_running_loop().time() >= self.deadline:
            raise asyncio.TimeoutError

    def accept(self, sample):
        ts = sample["ts_ms"]
        key = sample["sample_id"]
        gap = ts - self.last_ts if self.last_ts is not None else None
        age = now_ms() - ts
        if (key in self.seen or (gap is not None and gap <= 0)
                or ts - sample["window_ms"] < self.cutoff or not 0 <= age <= 2500):
            reason = "duplicate_or_stale"
        elif sample["active_policy"] in (None, "unknown"):
            reason = "policy_unknown"
        elif sample["active_policy"] != self.policy:
            raise ResourcectlError("Unexpected active policy")
        else:
            reason = None
        self.seen.add(key)
        if reason or (gap is not None and gap > 2500):
            self.skill.reset_confirmation()
            self.windows = 0
            self.log("window_reset", sample_id=key, reason=reason or "sampling_gap")
        if reason:
            return False
        self.last_ts = ts
        self.windows += 1
        return True

    async def transition(self, sample, decision):
        target = ("scx_rusty", "default")[self.step]
        if decision.target != target:
            raise ResourcectlError("Unexpected target")
        result = await self.switch(self.tools, sample, decision, self.args, guard=self.guard)
        if (not result or result.get("previous_policy") != self.policy
                or result.get("error_code", "missing") is not None
                or type(result.get("elapsed_ms")) is not int or result["elapsed_ms"] < 0
                or result.get("recovery") != "not_needed"):
            raise ResourcectlError("Switch failed or result unconfirmed")
        state = await self.status("busy" if self.step == 0 else "restored")
        self.pid = check_status(state, target, result)
        self.snapshot = result
        self.policy = target
        self.step += 1
        self.cutoff = now_ms()
        self.windows = 0
        self.last_ts = None
        self.skill.reset_confirmation()

    async def observe(self):
        state = await self.status("before")
        self.snapshot = state.get("last_switch_result")
        check_status(state, self.policy, self.snapshot)
        self.cutoff = now_ms()
        async with aclosing(self.tools["sample"](self.args.interval_ms)) as stream:
            async for sample in stream:
                self.log("sample", sample=sample)
                if not self.accept(sample):
                    continue
                decision = self.skill(sample)
                if self.step == 2 or (self.step == 1 and self.windows <= 2):
                    self.skill.reset_confirmation()
                    decision = replace(decision, target=None, confirmed_windows=0,
                                       reason="verify_default" if self.step == 2 else "observe_after_switch")
                self.report(sample, decision, False)
                if self.step == 2 and self.windows >= 3:
                    check_status(await self.status("final"), "default", self.snapshot)
                    return
                if decision.target is not None:
                    await self.transition(sample, decision)
        raise ResourcectlError("Sample stream ended before roundtrip completed")

    async def run(self):
        self.deadline = asyncio.get_running_loop().time() + self.args.roundtrip_timeout
        try:
            await asyncio.wait_for(self.observe(), self.args.roundtrip_timeout)
        except (ResourcectlError, asyncio.TimeoutError, asyncio.CancelledError) as exc:
            self.log("roundtrip_aborted", verified_switches=self.step,
                     reason=str(exc) or type(exc).__name__)
            return 130 if isinstance(exc, asyncio.CancelledError) else 1
        self.log("roundtrip_completed", verified_switches=self.step)
        return 0
