"""Offline CLI stand-in with no OS controls. Only used by learned-demo and tests."""

import asyncio

from agent.lifecycle.simulator import setup
from agent.shadow.reference import demo_event
from agent.switch_cost.model import check
from baseline import r2

from .loop import Controller


class Sandbox:
    def __init__(self):
        self.now = 0
        self.policy = "default"
        self.result = None
        self.generation = 0
        self.calls = []

    def observe(self, status):
        policy = self.policy
        kernel = {
            "boot": "sandbox",
            "enable_seq": self.generation,
            "ops": r2.OPS.get(policy),
            "state": status["sched_ext_state"],
            "pid": status["pid"],
        }
        if policy != "default":
            exe = r2.PROGRAMS[policy]
            kernel.update(exe=exe, argv=[exe], start_ticks=123)
        return kernel

    async def status(self):
        active = self.policy != "default"
        return {
            "schema_version": "1.1",
            "ok": True,
            "ts_ms": self.now,
            "active_policy": self.policy,
            "managed_by_agent": active,
            "pid": 123 if active else None,
            "sched_ext_state": "enabled" if active else "disabled",
            "error_code": None,
            "in_flight_request_id": None,
            "last_switch_result": self.result,
        }

    async def switch(self, uid, target, timeout):
        self.calls.append((uid, target))
        old = self.policy
        self.generation += int(old == "default")
        self.policy = target
        elapsed = 1649 if old == "scx_lavd" else 210
        self.now += elapsed
        self.result = {
            "schema_version": "1.1",
            "request_id": uid,
            "ok": True,
            "previous_policy": old,
            "active_policy": target,
            "elapsed_ms": elapsed,
            "error_code": None,
            "recovery": "not_needed",
        }
        if elapsed >= 1000 * timeout:
            self.pending_switch = asyncio.get_running_loop().create_future()
            self.pending_switch.set_result(self.result)
            raise TimeoutError
        return self.result

    async def feed(self, control, *, loss=False, windows=24, deadline=30000):
        for i in range(1, windows + 1):
            self.now = max(i * 1000, self.now + 1000)
            idle = i > 15
            row = demo_event(i, policy=self.policy, cpu=0.04 if idle else 1.0)
            row["sample"]["ts_ms"] = self.now
            if idle:
                row["sample"]["workload_features"]["runq_len_avg"] = 0
                row["application"]["throughput_mib_s"] = 0
            elif self.policy != "default":
                row["application"]["throughput_mib_s"] = 2400 if loss else 3600
            await control.verify()
            if not await control.step(row, deadline):
                break


async def demo(emit):
    ref, gate = setup({"label": "sandbox", "name": "sandbox", "policy": "scx_lavd"})
    fake = Sandbox()
    control = Controller(
        ref,
        gate,
        fake,
        fake.observe,
        lambda: fake.now,
        emit,
        apply=True,
        simulated=True,
    )
    await control.run(fake.feed)
    check(
        [target for _, target in fake.calls] == ["scx_lavd", "default"],
        "Demo did not round trip",
    )
