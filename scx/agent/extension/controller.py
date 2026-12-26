"""Closed-loop supervisor for eBPF hook -> Tool/Skill -> cgroup v2 control and recovery."""

import asyncio
import time
from dataclasses import asdict
from uuid import uuid4

from agent.registry import Registry
from agent.resourcectl import ResourcectlError
from agent.switch_cost.model import check

from .skill import CgroupDecision, CgroupRules, CgroupThrottleSkill


def wall_ms():
    return time.time_ns() // 1_000_000


class ExtensionController:
    """Register cgroup write Tools only when apply=True. Verify ownership on every step."""

    def __init__(
        self,
        backend,
        emit,
        *,
        rules: CgroupRules = CgroupRules(),
        track: str = "ext",
        apply: bool = False,
        simulated: bool = False,
        soft_s: float = 1.5,
        poll_s: float = 0.2,
        hard_s: float = 5.0,
        now=wall_ms,
    ):
        self.backend = backend
        self.emit = emit
        self.rules = rules
        self.track = track
        self.kind = "history" if simulated else "control"
        self.apply = apply
        self.soft_s = soft_s
        self.poll_s = poll_s
        self.hard_s = hard_s
        self.now = now

        self.tools = Registry()
        self.tools.register("cgroup.sample", backend.sample)
        self.tools.register("cgroup.status", backend.status)
        if apply:
            self.tools.register("cgroup.set", backend.set_limits)
            self.tools.register("cgroup.reset", backend.reset)

        self.skills = Registry()
        self.skill = CgroupThrottleSkill(rules)
        self.skills.register("cgroup.protect", self.skill)

        self.cgroup_id = None
        self.owner = None
        self.active_limits = (rules.default_weight, rules.default_max)
        self.tampered = False
        self.reset_attempted = False
        self.sent = []
        self.confirmed = []
        self.soft_timeouts = 0
        self.outcome = "hold"

    def record(self, event: str, **fields):
        self.emit(self.track, self.kind, {"event": event, "event_ts_ms": self.now(), **fields})

    async def verify(self):
        status = await self.tools["cgroup.status"](self.rules.group)
        if not status["ok"] or status["in_flight_request_id"] is not None:
            self.tampered = self.cgroup_id is not None
            raise ResourcectlError(f"Unconfirmed cgroup status: {status.get('error_code')}")
        if self.cgroup_id is None:
            check(
                status["managed_by_agent"] is False
                and (status["cpu_weight"], status["cpu_max"])
                == (self.rules.default_weight, self.rules.default_max),
                "Startup cgroup must be unmanaged at default 100 / max",
            )
            self.cgroup_id = status["cgroup_id"]
        else:
            managed = self.owner is not None
            last_id = (status["last_cgroup_result"] or {}).get("request_id")
            if (
                status["cgroup_id"] != self.cgroup_id
                or status["managed_by_agent"] is not managed
                or (status["cpu_weight"], status["cpu_max"]) != self.active_limits
                or (managed and last_id != self.owner)
            ):
                self.tampered = True
                raise ResourcectlError("External modification or ownership mismatch on cgroup")
        return status

    async def _settle(self, req_id: str, action: str, target_w: int, target_m: str):
        expected_max = self.rules.default_max if target_m == "max" else target_m.replace(":", " ")
        if action == "reset":
            self.reset_attempted = True
        try:
            if action == "set":
                result = await self.tools["cgroup.set"](
                    req_id, self.rules.group, target_w, target_m, self.soft_s
                )
            else:
                result = await self.tools["cgroup.reset"](req_id, self.rules.group, self.soft_s)
        except TimeoutError:
            self.soft_timeouts += 1
            self.record("cgroup_timeout", request_id=req_id, action=action, group=self.rules.group)
            result = None

        while True:
            if result is None:
                self.emit(
                    self.track,
                    "supervisor",
                    {
                        "ts_ms": self.now(),
                        "state": "recovering" if action == "reset" else "applying",
                        "action": "query",
                        "reason": "check_original",
                        "request_id": req_id,
                        "group": self.rules.group,
                    },
                )
            status = await self.tools["cgroup.status"](self.rules.group)
            pending = status.get("in_flight_request_id")
            if pending is None:
                break
            check(
                result is None and pending == req_id,
                "Foreign in-flight cgroup request detected",
            )
            await asyncio.sleep(self.poll_s)

        if result is None:
            result = await asyncio.shield(self.backend.pending_op)

        check(
            result["schema_version"] == "1.1"
            and result["request_id"] == req_id
            and result["group"] == self.rules.group
            and status["last_cgroup_result"] == result,
            "Snapshot mismatch on cgroup receipt",
        )

        if not result["ok"]:
            verified_default = (
                status["ok"] is True
                and status["managed_by_agent"] is False
                and (status["cpu_weight"], status["cpu_max"])
                == (self.rules.default_weight, self.rules.default_max)
            )
            self.outcome = (
                "fault_recovered_default"
                if result["recovery"] == "restored_default" and verified_default
                else "fault_unrecovered"
            )
            self.record(
                "cgroup_fault_recovered" if verified_default else "cgroup_fault_blocked",
                request_id=req_id,
                action=action,
                error_code=result["error_code"],
                recovery=result["recovery"],
                verified_default=verified_default,
                result=result,
                status=status,
            )
            check(verified_default, f"Unrecovered cgroup fault: {result['error_code']}")
            return False

        check(
            status["ok"] is True
            and status["cgroup_id"] == self.cgroup_id
            and (result["cpu_weight"], result["cpu_max"]) == (target_w, expected_max)
            and (status["cpu_weight"], status["cpu_max"]) == (target_w, expected_max)
            and status["managed_by_agent"] is (action == "set"),
            "Kernel cgroup readback failed independent verification",
        )
        self.active_limits = (target_w, expected_max)
        self.owner = req_id if action == "set" else None
        if action == "reset":
            self.reset_attempted = False
        self.confirmed.append(req_id)
        self.outcome = "cgroup_throttled" if action == "set" else "cgroup_restored"
        self.record(
            "cgroup_result",
            request_id=req_id,
            action=action,
            group=self.rules.group,
            target=f"weight={target_w},max={expected_max}",
            result=result,
            status=status,
        )
        return True

    async def _act(self, decision: CgroupDecision):
        await self.verify()
        req_id = f"{self.track}-{len(self.sent) + 1:03d}-{uuid4().hex[:8]}"
        self.sent.append(req_id)
        self.record(
            "cgroup_requested",
            request_id=req_id,
            action=decision.action,
            group=self.rules.group,
            target=f"weight={decision.target_weight},max={decision.target_max}",
            reason=decision.reason,
        )
        try:
            async with asyncio.timeout(self.hard_s):
                return await self._settle(
                    req_id, decision.action, decision.target_weight, decision.target_max
                )
        except BaseException:
            if not self.outcome.startswith("fault_"):
                self.record("cgroup_result_unknown", request_id=req_id, action=decision.action)
            raise

    async def act(self, decision: CgroupDecision):
        task = asyncio.create_task(self._act(decision))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def step(self, sample: dict) -> bool:
        await self.verify()
        decision = self.skills["cgroup.protect"](sample)
        cg = sample["cgroup_stats"]
        hook = cg["ebpf_hook"]
        throttled = self.owner is not None
        window_row = {
            "sample": {
                **sample,
                "active_policy": "cgroup_throttled" if throttled else "default",
            },
            "application": {
                "throughput_mib_s": round(cg["usage_usec_delta"] / 1000.0, 1),
                "p99_us": hook["runq_lat_p99_us"],
                "tasks": hook["wakeup_events"],
                "misses": cg["nr_throttled_delta"],
            },
            "recognition": {
                "scene": decision.scene,
                "candidate": decision.scene,
            },
            "guard": {
                "valid_window": hook["attached"] and decision.usable_p99_us is not None,
                "reason": "healthy" if hook["attached"] else "ebpf_hook_detached",
                "block_changes": not hook["attached"],
                "alarm": decision.reason in ("background_starvation_guard", "ebpf_telemetry_lost"),
            },
            "decision": {
                "target": (
                    f"weight={decision.target_weight},max={decision.target_max}"
                    if decision.target_weight is not None
                    else None
                ),
                "reason": decision.reason,
                "action": decision.action,
                "confirmed_windows": decision.confirmed_windows,
                "learned": {},
            },
            "lifecycle": {
                "state": "throttled" if throttled else "observing",
                "action": decision.action if decision.action in ("set", "reset") else "hold",
                "reason": decision.reason,
                "policy": f"weight={cg['cpu_weight']} / max={cg['cpu_max']}",
            },
            "extension": {
                "decision": asdict(decision),
                "cgroup_stats": cg,
            },
        }
        self.emit(self.track, "window", window_row)

        if decision.action not in ("set", "reset"):
            return True
        if not self.apply:
            self.outcome = "would_throttle"
            self.record(
                "shadow_only",
                group=self.rules.group,
                target=f"weight={decision.target_weight},max={decision.target_max}",
            )
            return False
        ok = await self.act(decision)
        if not ok:
            return False
        if decision.action == "reset":
            self.skill.note_cooldown(sample["ts_ms"])
            return False
        return True

    async def run(self, produce):
        first = await self.verify()
        self.emit(self.track, "snapshot", {"before": first})
        failed = False
        try:
            await produce(self)
        except BaseException:
            failed = True
            raise
        finally:
            try:
                if self.apply and self.owner is not None and not self.tampered and not self.reset_attempted:
                    cleanup = CgroupDecision(
                        self.rules.group,
                        "cleanup",
                        "reset",
                        "end_of_session",
                        self.rules.default_weight,
                        "max",
                        0,
                        None,
                        0,
                        0.0,
                    )
                    self.emit(
                        self.track,
                        "supervisor",
                        {
                            "ts_ms": self.now(),
                            "state": "recovering",
                            "action": "reset",
                            "reason": "end_of_session",
                            "group": self.rules.group,
                        },
                    )
                    await self.act(cleanup)
            except BaseException:
                if not failed:
                    failed = True
                    raise
            finally:
                status = await self.tools["cgroup.status"](self.rules.group)
                self.record(
                    "handoff",
                    group=self.rules.group,
                    status=status,
                    confirmed=self.confirmed,
                    soft_timeouts=self.soft_timeouts,
                    outcome=self.outcome,
                )
                self.emit(self.track, "snapshot", {"after": status})
                if not failed:
                    check(
                        status["ok"] is True
                        and status["managed_by_agent"] is False
                        and (status["cpu_weight"], status["cpu_max"])
                        == (self.rules.default_weight, self.rules.default_max),
                        "Extension session ended without verified default cgroup limits",
                    )
