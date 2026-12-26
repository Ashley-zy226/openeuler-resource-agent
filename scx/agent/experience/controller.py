"""A one-way veto after V3.2. Restoration and status reconciliation always stay with V3.3."""

from dataclasses import dataclass

from agent.lifecycle.machine import DEFAULT, Lifecycle, Limits
from agent.switch_cost.model import check

from .memory import Context, Experience, ExperienceBook, Rules


@dataclass
class Episode:
    context: Context
    load_id: str
    started: int
    loaded: int | None = None
    restoring: int | None = None
    reason: str | None = None
    windows: int = 0
    rate_sum: float = 0.0
    invalid: bool = False
    idle: bool = False


class ExperienceLifecycle(Lifecycle):
    """One stream, one model and one boot per instance. Monotonic event time only."""

    def __init__(self, gate, name, limits=None, *, rules=None):
        super().__init__(gate, name, limits or Limits())
        self.book = ExperienceBook(rules or Rules())
        self.episode = None

    def _review_memory(self, decision, estimate):
        """V3.5 respects the memory verdict unconditionally."""
        return decision

    def _request_load(self, row, policy, reason, **info):
        ctx = Context.capture(row, policy, self.history)
        if ctx is None:
            decision = {"veto": "memory_context_missing"}
        else:
            decision = self.book.assess(
                ctx, self.now, info["estimate"]["net_pct"], self.gate.rules.min_gain_pct
            )
            decision = self._review_memory(decision, info["estimate"])
        if decision["veto"]:
            # Keep the unspent V3 recommendation. The next review must pass the
            # current recognizer, full V3 confidence checks and V3.2 gate again.
            self.deferred = policy
            self.next_eval = self.now + self.limits.reevaluate_ms
            if decision["veto"] == "memory_backoff":
                self.next_eval = min(self.next_eval, decision["until_ms"])
            return self._event(
                "deferred", decision["veto"], memory=decision, next_eval=self.next_eval, **info
            )
        result = super()._request_load(row, policy, reason, memory=decision, **info)
        self.episode = Episode(ctx, result["request_id"], self.now)
        return result

    def _propose(self, target, reason, **info):
        result = super()._propose(target, reason, **info)
        if target == DEFAULT and self.episode:
            self.episode.restoring = self.now
            self.episode.reason = reason
        return result

    def _monitor(self, row, info, gap):
        result = super()._monitor(row, info, gap)
        ep = self.episode
        if ep is None:
            return result
        if gap or not row["guard"]["valid_window"] or row["guard"]["block_changes"]:
            ep.invalid = True
        if result["reason"] == "partial_window":
            return result
        if info["scene"] == "idle":
            ep.idle = True
        elif "observed_change_pct" in result and not ep.idle:
            ep.windows += 1
            ep.rate_sum += result["throughput"]
        else:
            ep.invalid = True
        return result

    def receipt(self, at, request_id, previous, active, *, ok, owner, elapsed_ms):
        ep = self.episode
        result = super().receipt(
            at, request_id, previous, active, ok=ok, owner=owner, elapsed_ms=elapsed_ms
        )
        if ep is None or result["reason"] == "stale_result":
            return result
        if result["state"] == "blocked":
            self.episode = None
            return result
        if ep.load_id == request_id and ok:
            # A pending alarm can already have issued a restore at this same tick.
            ep.loaded = at
            return result
        if result["action"] != "ack":
            return result
        self.episode = None
        if result["reason"] == "load_failed_default":
            self.book._commit(Experience(ep.context, at, ep.load_id, None, "load_failed", None))
            result["learning"] = {"outcome": "load_failed", "load_id": ep.load_id, "proxy_pct": None}
            return result
        result["learning"] = self._settle(ep, request_id)
        return result

    def _settle(self, ep, restore_id):
        check(ep.loaded is not None and ep.restoring is not None, "Unpaired episode")
        evidence = {
            "load_id": ep.load_id,
            "restore_id": restore_id,
            "reason": ep.reason,
            "windows": ep.windows,
            "outcome": "ignored",
            "proxy_pct": None,
        }
        if ep.reason not in ("performance_loss", "workload_end", "probe_weak"):
            return {**evidence, "skip": "not_comparable"}
        if ep.invalid or ep.windows < self.book.rules.min_windows:
            return {**evidence, "skip": "insufficient_feedback"}
        # Conservative proxy only: no access to unselected rates, future work or evaluator totals.
        cost = (ep.loaded - ep.started) + (self.now - ep.restoring)
        active_ms = ep.windows * 1000
        ratio = ep.rate_sum / ep.windows / ep.context.rate
        proxy = 100 * (ratio * active_ms / (active_ms + cost) - 1)
        evidence.update(
            reference_mib_s=ep.context.rate,
            raw_pct=100 * (ratio - 1),
            confirm_cost_ms=cost,
            proxy_pct=proxy,
        )
        # A slow restore may overlap idle time. Only record a loss if the
        # zero-cost and fully charged estimates agree on the sign and margin.
        if evidence["raw_pct"] <= -self.book.rules.loss_pct:
            outcome = "loss"
        elif ep.reason == "workload_end" and proxy >= self.gate.rules.min_gain_pct:
            outcome = "positive"
        else:
            return {
                **evidence,
                "skip": "cost_sensitive" if proxy <= -self.book.rules.loss_pct else "inconclusive",
            }
        self.book._commit(Experience(ep.context, self.now, ep.load_id, restore_id, outcome, proxy))
        return {**evidence, "outcome": outcome}
