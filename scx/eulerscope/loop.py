"""A single learned excursion. The lifecycle proposes, this adapter verifies and acts."""

import asyncio
from uuid import uuid4

from agent.lifecycle.machine import DEFAULT
from agent.reassessment import ReassessmentLifecycle
from agent.registry import Registry
from agent.shadow.engine import Engine
from agent.switch_cost.model import check, ms
from baseline import r2


def verify_result(result, uid, previous, target):
    check(
        result["schema_version"] == "1.1"
        and result["request_id"] == uid
        and result["previous_policy"] == previous
        and result["active_policy"] == target
        and result["ok"] is True
        and result["error_code"] is None
        and result["recovery"] == "not_needed"
        and ms(result["elapsed_ms"]),
        "Failed or mismatched switch receipt",
    )


class Session(ReassessmentLifecycle):
    def close_owned(self, now):
        check(
            self.owner and not self.pending and self.active != DEFAULT, "No owned load"
        )
        self._time(max(now, self.now))
        return self._propose(DEFAULT, "end_of_session")


class Controller:
    def __init__(
        self,
        ref,
        gate,
        backend,
        observe,
        now,
        emit,
        *,
        apply=False,
        simulated=False,
        approved_target=None,
    ):
        self.track = "sandbox" if simulated else ("learned" if apply else "preview")
        self.kind = "history" if simulated else "control"
        self.emit = emit
        self.now = now
        self.observe = observe
        self.approved_target = approved_target
        self.apply = apply
        self.machine = Session(gate, uuid4().hex)
        self.tools = Registry()
        self.tools.register("sched.status", backend.status)
        if apply:
            self.tools.register("sched.switch", backend.switch)
        self.tools.register("route", Engine(ref, self.track).step)
        self.tools.register("supervise", self.machine.window)
        self.backend = backend
        self.point = None
        self.tampered = False
        self.sent = []
        self.confirmed = []
        self.outcome = "hold"

    def record(self, event, **data):
        self.emit(
            self.track, self.kind, dict(event=event, event_ts_ms=self.now(), **data)
        )

    async def verify(self):
        status = await self.tools["sched.status"]()
        kernel = self.observe(status)
        policy = self.machine.active
        if self.point is None:
            r2.validate(status, DEFAULT, kernel)
            self.point = status, kernel
        else:
            old, first = self.point
            try:
                r2.validate_pair(old, status, policy, first, kernel)
            except BaseException:
                self.tampered = True
                raise
        return status, kernel

    async def _settle(self, req):
        """After a soft timeout keep the original subprocess. Never call switch again."""
        m = self.machine
        try:
            result = await self.tools["sched.switch"](
                req.id, req.target, m.limits.soft_ms / 1000
            )
        except TimeoutError:
            self.record("switch_timeout", request_id=req.id, target=req.target)
            result = None
        while True:
            if result is None:
                event = m.tick(m.due)
                self.emit(self.track, "supervisor", event)
                check(event["action"] == "query", "Original request unresolved")
            status = await self.tools["sched.status"]()
            pending = status["in_flight_request_id"]
            if pending is None:
                break
            check(
                result is None
                and pending == req.id
                and status["schema_version"] == "1.1"
                and status["error_code"] in (None, "VERIFY_FAILED"),
                "Foreign or invalid pending request",
            )
            await asyncio.sleep(m.limits.poll_ms / 1000)
        if result is None:
            # Require the original CLI exit code and independent status to agree.
            result = await asyncio.shield(self.backend.pending_switch)
        verify_result(result, req.id, req.previous, req.target)
        kernel = self.observe(status)
        r2.validate(status, req.target, kernel)
        prior = self.point[1]
        check(
            status["last_switch_result"] == result
            and kernel["boot"] == prior["boot"]
            and kernel["enable_seq"] == prior["enable_seq"] + int(req.action == "load"),
            "Snapshot or kernel generation mismatch",
        )
        at = max(self.now(), m.now)
        ack = m.receipt(
            at,
            req.id,
            req.previous,
            req.target,
            ok=True,
            owner=req.id if req.action == "load" else None,
            elapsed_ms=result["elapsed_ms"],
        )
        check(ack["action"] == "ack", "Receipt rejected by lifecycle")
        self.point = status, kernel
        self.confirmed.append(req.id)
        self.outcome = ack["reason"]
        self.record(
            "switch_result",
            request_id=req.id,
            target=req.target,
            result=result,
            status=status,
            kernel=kernel,
            receipt=ack,
        )
        self.emit(self.track, "supervisor", ack)

    async def _transition(self, event, deadline):
        m = self.machine
        req = m.pending
        check(
            self.apply
            and req
            and req.id == event["request_id"]
            and req.target == event["target"]
            and req.action == event["action"]
            and req.previous == m.active,
            "Missing lifecycle ticket",
        )
        await self.verify()
        if req.action == "load":
            if self.approved_target is not None and req.target != self.approved_target:
                self.outcome = "proposal_mismatch"
                self.record("veto", reason=self.outcome, request_id=req.id)
                return
            estimate = event["estimate"]
            check(
                not self.sent
                and req.target in r2.OPS
                and estimate["target"] == req.target
                and estimate["reason"] == "worthwhile",
                "No economic approval",
            )
            if deadline - self.now() < estimate["required_ms"]:
                self.outcome = "insufficient_session_time"
                self.record("veto", reason=self.outcome, request_id=req.id)
                return
            check(0 <= self.now() - req.start <= 1000, "Load proposal expired")
        else:
            check(
                self.sent == self.confirmed == [m.owner]
                and m.owner
                and self.point[0]["last_switch_result"]["request_id"] == m.owner,
                "Refusing restore without exclusive ownership",
            )
        self.sent.append(req.id)
        self.record(
            "switch_requested",
            request_id=req.id,
            target=req.target,
            reason=event["reason"],
        )
        try:
            async with asyncio.timeout(
                (req.start + m.limits.hard_ms - self.now()) / 1000
            ):
                await self._settle(req)
        except BaseException:
            self.record("switch_result_unknown", request_id=req.id, target=req.target)
            raise

    async def transition(self, event, deadline=None):
        # SIGINT/SIGTERM must not detach an outstanding switch from its verifier.
        task = asyncio.create_task(self._transition(event, deadline))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def step(self, raw, deadline, **extra):
        m = self.machine
        row = self.tools["route"](**raw)
        delay = self.now() - raw["sample"]["ts_ms"]
        check(-5 <= delay <= 1000, "Stale window")
        event = self.tools["supervise"](row, owner=m.owner, delivery_ms=max(delay, 0))
        self.emit(
            self.track, "window", dict(row, lifecycle=event, delivery_ms=delay, **extra)
        )
        check(event["action"] != "alert" and m.state != "blocked", "Lifecycle blocked")
        if event["action"] == "hold":
            return True
        if not self.apply:
            self.outcome = "would_load"
            self.record("shadow_only", target=event["target"])
            return False
        await self.transition(event, deadline)
        return self.outcome == "load_verified"

    async def run(self, produce):
        first, kernel = await self.verify()
        self.emit(self.track, "snapshot", {"before": first, "kernel": kernel})
        failed = False
        try:
            await produce(self)
        except BaseException:
            failed = True
            raise
        finally:
            try:
                m = self.machine
                if (
                    not self.tampered
                    and m.owner
                    and not m.pending
                    and m.state != "blocked"
                    and len(self.sent) == 1
                ):
                    await self.verify()
                    event = m.close_owned(self.now())
                    self.emit(self.track, "supervisor", event)
                    await self.transition(event)
            except BaseException:
                if not failed:
                    failed = True
                    raise
            finally:
                status = await self.tools["sched.status"]()
                self.record(
                    "handoff",
                    status=status,
                    confirmed=self.confirmed,
                    outcome=self.outcome,
                )
                current = self.observe(status)
                self.emit(self.track, "snapshot", {"after": status, "kernel": current})
                if not failed:
                    r2.validate_pair(
                        self.point[0], status, DEFAULT, self.point[1], current
                    )
                    check(
                        self.sent == self.confirmed and len(self.sent) in (0, 2),
                        "Incomplete excursion",
                    )
