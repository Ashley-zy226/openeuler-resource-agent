"""Explore only a single verified loss after upstream economic and confidence gates."""

from dataclasses import dataclass
from math import ceil

from agent.experience.controller import ExperienceLifecycle
from agent.lifecycle.machine import DEFAULT
from agent.switch_cost.model import check, ms


@dataclass(frozen=True)
class ProbeRules:
    interval_ms: int = 60000
    risk_budget_ms: int = 1500
    deadline_ms: int = 3500

    def __post_init__(self):
        check(
            all(ms(x) and x > 0 for x in vars(self).values())
            and self.deadline_ms > 3000
            and self.interval_ms > self.deadline_ms,
            "Invalid exploration limits",
        )


def assess(memory, estimate, evidence, now, rules, available_at):
    """All amounts in ms of equivalent default work, not probabilities or measured losses."""
    result = {"allow": False, "available_at": available_at}
    if not evidence or memory["penalty_id"] != memory["evidence_id"] or evidence.outcome != "loss":
        return {**result, "reason": "technical"}
    if memory["strikes"] != 1:
        return {**result, "reason": "repeated_loss"}
    if now < available_at:
        return {**result, "reason": "budget_spent"}
    # Allow one partial second and two full observation windows. This is a risk
    # estimate using a previous loss, not a hard bound on actual scheduler costs.
    risk = estimate["cost_ms"] + 3000 * abs(evidence.proxy_pct) / 100
    room = max(0, estimate["duration"]["conservative_ms"] - estimate["required_ms"])
    potential = room * memory["adjusted_pct"] / 100
    # Spend between half and three quarters of the original backoff waiting.
    fraction = 0.5 + 0.25 * min(1, risk / rules.risk_budget_ms)
    earliest = evidence.at_ms + ceil((memory["until_ms"] - evidence.at_ms) * fraction)
    result.update(risk_ms=risk, potential_ms=potential, earliest_ms=earliest)
    if memory["adjusted_pct"] < memory["minimum_pct"]:
        return {**result, "reason": "below_floor"}
    if risk > rules.risk_budget_ms or potential < risk:
        return {**result, "reason": "not_economic"}
    if now < earliest:
        return {**result, "reason": "wait"}
    return {**result, "allow": True, "reason": "early_probe"}


class ExplorationLifecycle(ExperienceLifecycle):
    """One session-wide retry budget. Ordinary V3.5 loads never consume it."""

    def __init__(self, gate, name, limits=None, *, rules=None, probe_rules=ProbeRules()):
        super().__init__(gate, name, limits, rules=rules)
        self.probe_rules = probe_rules
        self.available_at = 0
        self.probe_id = None
        self.gains = []

    def _review_memory(self, decision, estimate):
        if decision["veto"] != "memory_backoff":
            return decision
        prior = self.book.lookup(decision["evidence_id"])
        verdict = assess(decision, estimate, prior, self.now, self.probe_rules, self.available_at)
        if self.gate.rules.min_residency_ms > 2000 or self.book.rules.min_windows > 2:
            verdict = {"allow": False, "reason": "incompatible_limits"}
        return {
            **decision,
            "original_veto": decision["veto"],
            "exploration": verdict,
            "veto": None if verdict["allow"] else decision["veto"],
        }

    def _request_load(self, row, policy, reason, **info):
        event = super()._request_load(row, policy, reason, **info)
        probe = event["memory"].get("exploration")
        if probe and probe["allow"]:
            check(event["action"] == "load", "No probe ticket")
            self.probe_id = event["request_id"]
            self.gains = []
            # Charge at proposal, even if the load fails or its result is lost.
            self.available_at = self.now + max(self.probe_rules.interval_ms, self.book.rules.backoff_ms)
            event.update(reason="early_probe", budget_ready_ms=self.available_at)
        return event

    def receipt(self, at, request_id, previous, active, *, ok, owner, elapsed_ms):
        event = super().receipt(
            at, request_id, previous, active, ok=ok, owner=owner, elapsed_ms=elapsed_ms
        )
        if self.probe_id and request_id == self.probe_id and event["reason"] == "load_verified":
            self.due = self.now + self.probe_rules.deadline_ms
            event["probe_deadline_ms"] = self.due
        if event["state"] == "blocked" or event["reason"] == "load_failed_default":
            self.probe_id = None
        return event

    def _propose(self, target, reason, **info):
        if target == DEFAULT and self.probe_id:
            info["probe_id"] = self.probe_id
            self.probe_id = None
        return super()._propose(target, reason, **info)

    def tick(self, at):
        if self.probe_id and not self.pending:
            check(at == self.due, "Unexpected probe deadline")
            self._time(at)
            return self._propose(DEFAULT, "probe_deadline")
        return super().tick(at)

    def _monitor(self, row, info, gap):
        event = super()._monitor(row, info, gap)
        # A recovery already requested by V3.3 always takes precedence.
        if not self.probe_id:
            return event
        event["probe_id"] = self.probe_id
        if gap or self.episode.invalid or info["scene"] != "cpu":
            return self._propose(DEFAULT, "probe_invalid")
        if event["reason"] == "partial_window":
            return event
        self.gains.append(event["observed_change_pct"])
        event["probe_gains_pct"] = list(self.gains)
        if len(self.gains) < 2:
            return event
        if min(self.gains) < self.gate.rules.min_gain_pct:
            return self._propose(DEFAULT, "probe_weak", probe_gains_pct=list(self.gains))
        # Probation passed. Only a later verified episode can reset memory.
        self.probe_id = self.due = None
        event["reason"] = "probe_promoted"
        return event
