"""Short-lived, session-local observations. No training data, future outcomes or wall clock."""

from collections import deque
from dataclasses import asdict, dataclass
from statistics import median

from agent.decision.models import numeric
from agent.switch_cost.model import POLICIES, check, ms


@dataclass(frozen=True)
class Rules:
    capacity: int = 64
    ttl_ms: int = 120000
    backoff_ms: int = 12000
    max_backoff_ms: int = 60000
    half_life_ms: int = 12000
    loss_pct: float = 3.0
    penalty_cap_pp: float = 16.0
    min_windows: int = 2

    def __post_init__(self):
        check(
            all(
                ms(n) and n > 0
                for n in (
                    self.capacity,
                    self.ttl_ms,
                    self.backoff_ms,
                    self.max_backoff_ms,
                    self.half_life_ms,
                    self.min_windows,
                )
            )
            and self.min_windows >= 2
            and self.backoff_ms <= self.max_backoff_ms < self.ttl_ms
            and numeric(self.loss_pct, 0.01, 100)
            and numeric(self.penalty_cap_pp, 0.01, 100),
            "Invalid memory rules",
        )


@dataclass(frozen=True)
class Context:
    policy: str
    source: str
    model: str
    scene: str
    cpus: int
    workers: int
    cpu: float
    runq: float
    ctxt: float
    rate: float

    @classmethod
    def capture(cls, row, policy, history):
        rec = row["recognition"]
        r = rec["rolling"]
        useful = [r.get(k + "_median") for k in ("cpu_util", "runq_per_cpu", "ctxt_per_cpu_s")]
        if (
            rec["scene"] != "cpu"
            or rec["consecutive"] < 3
            or r.get("runq_per_cpu_count", 0) < 3
            or r.get("ctxt_per_cpu_s_count", 0) < 3
            or not all(numeric(v) for v in useful)
            or len(history) != 3
            or not all(numeric(v) and v > 0 for v in history)
        ):
            return None
        return cls(
            policy,
            row["source"],
            row["model_source"],
            rec["scene"],
            row["activity"]["logical_cpus"],
            row["application"]["workers"],
            *useful,
            median(history),
        )

    def similar(self, other):
        def close(x, y, absolute, relative):
            return abs(x - y) <= max(absolute, relative * min(x, y))

        return (
            self.policy == other.policy
            and self.source == other.source
            and self.model == other.model
            and self.scene == other.scene
            and self.cpus == other.cpus
            and self.workers == other.workers
            and close(self.cpu, other.cpu, 0.08, 0)
            and close(self.runq, other.runq, 0.25, 0.20)
            and close(self.ctxt, other.ctxt, 5, 0.20)
            and close(self.rate, other.rate, 0, 0.10)
        )


@dataclass(frozen=True)
class Experience:
    context: Context
    at_ms: int
    load_id: str
    restore_id: str | None
    outcome: str
    proxy_pct: float | None


class ExperienceBook:
    """Only the controller commits settled outcomes. Looking up a candidate never creates evidence."""

    def __init__(self, rules=Rules()):
        self.rules = rules
        self._entries = deque(maxlen=rules.capacity)
        self.now = 0

    def _advance(self, now):
        check(ms(now) and now >= self.now, "Out-of-order memory event")
        self.now = now
        while self._entries and self._entries[0].at_ms + self.rules.ttl_ms <= now:
            self._entries.popleft()

    def snapshot(self, now):
        self._advance(now)
        return [asdict(e) for e in self._entries]

    def lookup(self, load_id):
        """Read immutable evidence at the last assessed event time."""
        return next((e for e in reversed(self._entries) if e.load_id == load_id), None)

    def _commit(self, e):
        check(
            e.context.policy in POLICIES
            and e.load_id
            and e.outcome in ("loss", "positive", "load_failed"),
            "Invalid experience",
        )
        check(
            (e.outcome == "load_failed" and e.restore_id is None and e.proxy_pct is None)
            or (
                e.restore_id
                and e.restore_id != e.load_id
                and (
                    (e.outcome == "positive" and numeric(e.proxy_pct) and e.proxy_pct > 0)
                    or (e.outcome == "loss" and numeric(e.proxy_pct, -100, -self.rules.loss_pct))
                )
            ),
            "Inconsistent outcome",
        )
        self._advance(e.at_ms)
        ids = {e.load_id, e.restore_id} - {None}
        check(
            not any(ids.intersection((x.load_id, x.restore_id)) for x in self._entries),
            "Repeated evidence",
        )
        self._entries.append(e)

    def assess(self, context, now, predicted_pct, threshold):
        self._advance(now)
        check(
            numeric(predicted_pct) and numeric(threshold) and predicted_pct >= threshold,
            "Upstream veto",
        )
        matches = []
        for prior in reversed(self._entries):
            if prior.context.similar(context):
                if prior.outcome == "positive":
                    break
                matches.append(prior)
        result = {
            "context": asdict(context),
            "strikes": len(matches),
            "predicted_pct": predicted_pct,
            "penalty_pp": 0.0,
            "adjusted_pct": predicted_pct,
            "minimum_pct": threshold,
            "evidence_id": None,
            "until_ms": None,
            "veto": None,
        }
        if not matches:
            return result
        last = matches[0]
        # A verified load failure imposes a retry delay but is never a throughput observation.
        delay = min(self.rules.max_backoff_ms, self.rules.backoff_ms * 2 ** min(16, len(matches) - 1))
        until = last.at_ms + delay
        loss = next((x for x in matches if x.outcome == "loss"), None)
        penalty = 0.0
        if loss:
            penalty = min(self.rules.penalty_cap_pp, -loss.proxy_pct / 2) * 2 ** (
                -(now - loss.at_ms) / self.rules.half_life_ms
            )
        adjusted = predicted_pct - penalty
        veto = None
        if now < until:
            veto = "memory_backoff"
        elif adjusted < threshold:
            veto = "memory_penalty"
        result.update(
            penalty_pp=penalty,
            adjusted_pct=adjusted,
            evidence_id=last.load_id,
            penalty_id=loss.load_id if loss else None,
            until_ms=until,
            veto=veto,
        )
        return result
