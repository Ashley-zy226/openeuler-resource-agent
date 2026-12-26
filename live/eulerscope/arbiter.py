"""Single-stream shadow arbitration. No backend, command or live capability."""

from dataclasses import dataclass
from uuid import uuid4

from .observation import (
    BG,
    CPU,
    FG,
    MS,
    PERIOD,
    TARGETS,
    Observation,
    Stream,
    allowed,
    count,
)

VERSIONS = {CPU: "cpu.rc2", FG: "v4.0.2", BG: "extension.v1"}


@dataclass(frozen=True)
class Proposal:
    evidence: Observation
    policy_version: str
    target: object  # None means hold
    reason: str
    expires_ns: int


def propose(obs, target, reason):
    r = obs.stream.resource
    return Proposal(obs, VERSIONS[r], target, reason, obs.end_ns + PERIOD[r])


def cpu_event(obs, event):
    action = event["action"]
    target = event.get("target")
    if obs.stream.resource != CPU or not (
        action in ("hold", "abstain", "wait")
        or (action == "load" and target in TARGETS[CPU][1:])
        or (action == "restore" and target == "default")
    ):
        raise ValueError("unsupported CPU lifecycle event")
    return propose(
        obs, target if action in ("load", "restore") else None, event["reason"]
    )


def background_event(obs, decision):
    if obs.stream.resource != BG or decision.group != "eulerscope-bg":
        raise ValueError("wrong background group")
    key = (decision.action, decision.target_weight, decision.target_max)
    if key == ("set", 25, "60000:100000"):
        target = TARGETS[BG][1]
    elif key == ("reset", 100, "max"):
        target = TARGETS[BG][0]
    elif decision.action in ("hold", "wait", "abstain"):
        target = None
    else:
        raise ValueError("unsupported quota")
    return propose(obs, target, decision.reason)


@dataclass(frozen=True)
class State:
    stream: Stream
    current: object
    owner: str | None = None  # shadow acquisition ID, never a PID


@dataclass(frozen=True)
class Intent:
    request_id: str
    prior: State
    target: object
    issued_ns: int
    window_id: str | None


@dataclass(frozen=True)
class Receipt:
    request_id: str
    verified_ns: int
    readback: State
    ok: bool


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    intent: Intent | None = None
    shadowed: int = 0

    @property
    def execution(self):
        return False


class Arbiter:
    """One serialized event loop per session. Caller supplies independent readbacks."""

    def __init__(self, stream: Stream, *, cooldown_ms=1000, budget=2):
        if not count(cooldown_ms) or not count(budget):
            raise ValueError("invalid limits")
        self.stream = stream
        self.base = TARGETS[stream.resource][0]
        self.state = State(stream, self.base)
        self.budget = budget
        self.cooldown = cooldown_ms * MS
        self.cool_until = 0
        self.pending = None
        self.blocked = None
        self.clock = 0
        self.last_end = 0
        self.seen = set()
        self.closing = False

    def _stop(self, reason):
        self.blocked = self.blocked or reason
        return Decision("blocked", self.blocked)

    def _advance(self, now):
        if self.blocked or not count(now) or now < self.clock:
            return self._stop("clock_regression")
        self.clock = now
        if self.pending and now - self.pending.issued_ns >= 5000 * MS:
            return self._stop("hard_timeout")

    def _matches(self, actual, expected):
        return (
            isinstance(actual, State)
            and actual == expected
            and allowed(self.stream.resource, actual.current)
        )

    def accept(self, receipt: Receipt):
        if not count(receipt.verified_ns) or (
            self.pending and receipt.verified_ns < self.pending.issued_ns
        ):
            return self._stop("invalid_receipt_time")
        # A status query may return a snapshot verified before the query.
        failure = self._advance(max(self.clock, receipt.verified_ns))
        if failure:
            return failure
        req = self.pending
        if not req or req.request_id != receipt.request_id or receipt.ok is not True:
            return self._stop("unverified_receipt")
        owner = None if req.target == self.base else req.request_id
        expected = State(self.stream, req.target, owner)
        if not self._matches(receipt.readback, expected):
            return self._stop("readback_mismatch")
        self.state = expected
        self.pending = None
        if owner is None:
            self.cool_until = self.clock + self.cooldown
        return Decision("ack", "verified", req)

    def decide(self, now_ns, state, obs=None, proposals=(), *, close=False):
        failure = self._advance(now_ns)
        if failure:
            return failure
        self.closing |= close
        if self.pending:
            req = self.pending
            expected = State(
                self.stream,
                req.target,
                None if req.target == self.base else req.request_id,
            )
            if not (self._matches(state, req.prior) or self._matches(state, expected)):
                return self._stop("scope_changed")
            if self.clock - self.pending.issued_ns >= 1500 * MS:
                return Decision("query", "soft_timeout", self.pending)
            return Decision("wait", "in_flight", self.pending)
        if not self._matches(state, self.state):
            return self._stop("ownership_or_state_changed")
        owned = self.state.owner is not None
        r = self.stream.resource
        period = PERIOD[r]

        def issue(target, reason, shadowed=0):
            if target != self.base:
                self.budget -= 1
            self.pending = Intent(
                uuid4().hex,
                self.state,
                target,
                self.clock,
                obs.window_id if obs else None,
            )
            return Decision(
                "restore" if target == self.base else "acquire",
                reason,
                self.pending,
                shadowed,
            )

        def safe(reason):
            return issue(self.base, reason) if owned else Decision("hold", reason)

        if obs is not None:
            if obs.stream != self.stream:
                return self._stop("foreign_observation")
            if not allowed(r, obs.current) or (r != CPU and obs.scheduler != "default"):
                return self._stop("unknown_state")
            if obs.current != state.current:
                return self._stop("observation_drift")
        if self.closing:
            return safe("closed")
        if owned and self.clock - self.last_end > 2 * period:
            return safe("telemetry_lost")
        if obs is None:
            return Decision("hold", "no_window")
        if (
            not count(obs.start_ns)
            or not count(obs.end_ns)
            or not isinstance(obs.window_id, str)
        ):
            return safe("invalid_window")
        if (
            obs.window_id in self.seen
            or obs.start_ns < self.last_end
            or not 0 <= self.clock - obs.end_ns < period
        ):
            return Decision("hold", "stale_or_duplicate")
        self.seen.add(obs.window_id)
        self.last_end = obs.end_ns
        if obs.quality != "ok":
            return safe(obs.quality)
        choices = {}
        shadowed = 0
        for p in proposals:
            if p.evidence.stream.resource != r:
                shadowed += 1
                continue
            if (
                p.evidence != obs
                or p.evidence.quality != "ok"
                or p.policy_version != VERSIONS[r]
                or not isinstance(p.reason, str)
                or not p.reason.strip()
                or not count(p.expires_ns)
                or not self.clock < p.expires_ns <= obs.end_ns + period
                or (p.target is not None and not allowed(r, p.target))
            ):
                return safe("invalid_proposal")
            choices.setdefault(p.target, set()).add(p.reason)
        if owned and not choices:
            return safe("missing_policy")
        if owned and self.base in choices:
            return issue(self.base, min(choices[self.base]), shadowed)
        if len(choices) > 1:
            return Decision("hold", "conflict", shadowed=shadowed)
        target = next(iter(choices), None)
        if target is None or target == state.current:
            return Decision(
                "hold",
                min(choices[target]) if choices else "no_proposal",
                shadowed=shadowed,
            )
        if owned:
            return Decision("hold", "release_first", shadowed=shadowed)
        if self.clock < self.cool_until:
            return Decision("hold", "cooldown", shadowed=shadowed)
        if not self.budget:
            return Decision("hold", "budget", shadowed=shadowed)
        return issue(target, min(choices[target]), shadowed)
