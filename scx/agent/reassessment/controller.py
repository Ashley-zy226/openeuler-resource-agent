"""Combine a one-window V3.8 signal with a deferred V3.5 decision and V3.6 limits."""

from agent.experience.memory import Context
from agent.exploration.controller import ExplorationLifecycle
from agent.lifecycle.machine import DEFAULT
from agent.multiscale import ChangeSkill
from agent.switch_cost.model import check


class ReassessmentLifecycle(ExplorationLifecycle):
    """No change ticket survives its observation window. No new source of recommendations."""

    def __init__(self, gate, name, limits=None, **options):
        super().__init__(gate, name, limits, **options)
        self.detector = ChangeSkill()
        self.default_since = 0
        self.waiting_for = None
        self.signal = None

    def receipt(self, at, request_id, previous, active, *, ok, owner, elapsed_ms):
        event = super().receipt(
            at, request_id, previous, active, ok=ok, owner=owner, elapsed_ms=elapsed_ms
        )
        if event["action"] == "ack" and self.active == DEFAULT:
            self.default_since = at
            self.detector = ChangeSkill()
            self.waiting_for = None
        return event

    def _observe(self, row, owner):
        sample = row["sample"]
        if (
            self.state == "blocked"
            or self.pending
            or owner is not None
            or self.active != DEFAULT
        ):
            reason = "unavailable"
        elif sample["ts_ms"] - sample["window_ms"] < self.default_since:
            reason = "partial_default"
        elif row["recognition"]["candidate"] != "cpu":
            reason = "not_cpu"
        else:
            change = self.detector(row)
            return {
                key: change[key]
                for key in (
                    "state",
                    "level",
                    "confidence",
                    "scale",
                    "reason",
                    "reset",
                    "history_windows",
                )
            } | {
                "families": next(
                    (
                        s["families"]
                        for s in change["scales"]
                        if s["width"] == change["scale"]
                    ),
                    {},
                )
            }
        self.detector = ChangeSkill()
        return {
            "state": "blocked",
            "level": "unknown",
            "reason": reason,
            "confidence": None,
        }

    def _same_loss(self, row, at):
        # Mirror precisely the three samples that Lifecycle will pass to Context.capture.
        if not self.waiting_for or not self.deferred:
            return False
        uid, until = self.waiting_for
        evidence = self.book.lookup(uid)
        dec = row["decision"]
        if (
            at >= until
            or at < self.cool_until
            or dec["reset"]
            or dec["candidate"] != self.deferred
            or dec["reason"] != "already_recommended"
            or evidence is None
            or evidence.outcome != "loss"
        ):
            return False
        rates = [*self.history, row["application"].get("throughput_mib_s")][-3:]
        context = Context.capture(row, self.deferred, rates)
        return context is not None and evidence.context.similar(context)

    def _review_memory(self, decision, estimate):
        reviewed = super()._review_memory(decision, estimate)
        probe = reviewed.get("exploration")
        if not probe or not probe["allow"]:
            return reviewed
        if not self.signal or not self.signal["matched"]:
            reason = "no_matching_change"
        elif self.signal["level"] != "high":
            reason = "review_only"
        elif self.waiting_for[0] != decision["evidence_id"]:
            reason = "evidence_changed"
        else:
            return reviewed
        # Declining a probe must preserve the original veto, penalty and retry budget.
        return {
            **reviewed,
            "exploration": {**probe, "allow": False, "reason": reason},
            "veto": decision["veto"],
        }

    def window(self, row, *, owner=None, delivery_ms=0):
        check(
            row["execution"] is False and row["engine"] == "v3",
            "Expected V3 shadow event",
        )
        signal = self._observe(row, owner)
        at = row["sample"]["ts_ms"] + delivery_ms
        due = self.next_eval
        matched = signal["state"] == "confirmed" and self._same_loss(row, at)
        wake = matched and at < due
        signal.update(matched=matched, original_due_ms=due or None, advanced=wake)
        self.signal = signal
        # A wake can skip the recheck timer only. All routing, cost, ownership,
        # cooldown and memory checks still run in the inherited window method.
        if wake:
            self.next_eval = at
        try:
            event = super().window(row, owner=owner, delivery_ms=delivery_ms)
        finally:
            self.signal = None
        if wake and event["state"] == "deferred":
            self.next_eval = min(self.next_eval, due)
            event["next_eval"] = self.next_eval
        if event["reason"] == "memory_backoff":
            memory = event["memory"]
            self.waiting_for = (memory["evidence_id"], memory["until_ms"])
        elif event["reason"] != "wait_recheck":
            self.waiting_for = None
        event["change"] = {
            **signal,
            "reassessed": matched and bool(event.get("recheck")),
        }
        return event
