"""Causal history of verified round trips and independent benefit spells. Times are ms."""

from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from fractions import Fraction
from math import ceil, isfinite
from statistics import median

POLICIES = ("scx_rusty", "scx_lavd")
MIN_SUPPORT = 5
COST_HISTORY = 12
PHASE_HISTORY = 12


def check(ok, message):
    if not ok:
        raise ValueError(message)


def ms(value):
    return type(value) is int and value >= 0


def key(profile, policy):
    check(isinstance(profile, str) and profile.strip() and policy in POLICIES, "Invalid profile or SCX")
    return profile, policy


def ratio(raw_pct):
    check(type(raw_pct) in (int, float) and isfinite(raw_pct) and raw_pct >= -100, "Invalid raw gain")
    return 1 + Fraction(str(raw_pct)) / 100


def requirements(raw_pct, cost_ms, age_ms, target_pct, residency_ms):
    """Smallest remaining times meeting break-even and the whole-phase service objective."""
    check(all(ms(x) for x in (age_ms, cost_ms, residency_ms)), "Invalid timing")
    r = ratio(raw_pct)
    target = ratio(target_pct) - 1
    check(target > 0, "Positive target required")
    breakeven = ceil(r * cost_ms / (r - 1)) if r > 1 else None
    required = None
    if r > 1 + target:
        required = max(cost_ms + residency_ms, ceil((r * cost_ms + target * age_ms) / (r - 1 - target)))
    return breakeven, required


def projected(raw_pct, cost_ms, age_ms, remaining_ms):
    """Percent vs staying on default. Only time within the comparison horizon is charged."""
    check(
        all(ms(x) for x in (age_ms, cost_ms, remaining_ms)) and age_ms + remaining_ms > 0,
        "Invalid horizon",
    )
    useful = max(0, remaining_ms - cost_ms)
    return float(100 * (ratio(raw_pct) * useful - remaining_ms) / (age_ms + remaining_ms))


@dataclass(frozen=True)
class Cost:
    n: int
    median_ms: float
    budget_ms: int
    source: str


class Costs:
    """Consume only verified completed round trips. A soft timeout query is not a second trip."""

    def __init__(self, rules):
        self.rules = rules
        self._seen = set()
        self._trips = {p: deque(maxlen=COST_HISTORY) for p in POLICIES}

    def observe(self, policy, load_id, load_ms, restore_id, restore_ms):
        check(policy in self._trips and ms(load_ms) and ms(restore_ms), "Bad trip")
        ids = (load_id, restore_id)
        check(
            all(isinstance(i, str) and i.strip() and i not in self._seen for i in ids)
            and load_id != restore_id,
            "Missing or duplicate transition ID",
        )
        self._seen.update(ids)
        self._trips[policy].append((load_ms, restore_ms))

    def estimate(self, policy):
        check(policy in self._trips, "Unknown policy")
        rows = self._trips[policy]

        def leg(index, fallback):
            values = [r[index] for r in rows]
            n = len(values)
            if n < MIN_SUPPORT:
                return Cost(n, fallback, max([fallback, *values]), "prior")
            p90 = sorted(values)[ceil(9 * n / 10) - 1]
            # React immediately to a new high cost, without a hard cap at the CLI soft timeout.
            return Cost(n, median(values), max(p90, values[-1]), "recent")

        return leg(0, self.rules.load_ms[policy]), leg(1, self.rules.restore_ms[policy])


@dataclass(frozen=True)
class Spell:
    phase_ms: int
    benefit_ms: int
    censored: bool


class Durations:
    """Each prior phase contributes one observation per candidate, never one per sliding window."""

    def __init__(self):
        self._seen = set()
        self._history = defaultdict(lambda: deque(maxlen=PHASE_HISTORY))

    def observe(self, phase_id, profile, policy, phase_ms, benefit_ms, censored=False):
        group = key(profile, policy)
        check(
            isinstance(phase_id, str) and phase_id.strip() and (phase_id, policy) not in self._seen,
            "Repeated phase or missing ID",
        )
        check(
            ms(phase_ms)
            and phase_ms > 0
            and ms(benefit_ms)
            and benefit_ms <= phase_ms
            and type(censored) is bool,
            "Invalid benefit interval",
        )
        self._seen.add((phase_id, policy))
        self._history[group].append(Spell(phase_ms, benefit_ms, censored))

    def estimate(self, profile, policy, age_ms, required_ms):
        check(ms(age_ms) and (required_ms is None or ms(required_ms)), "Invalid age or threshold")
        rows = self._history.get(key(profile, policy), ())
        # Condition on phase survival, NOT on still being profitable. If logging stopped
        # before the current age, retain this uncertainty as zero guaranteed time.
        eligible = [row for row in rows if row.phase_ms > age_ms or row.censored]
        times = sorted(max(0, r.benefit_ms - age_ms) for r in eligible)
        n = len(times)
        complete = sum(not r.censored for r in eligible)
        supported = complete >= MIN_SUPPORT
        # One abruptly shorter episode should veto a stale optimistic history.
        # Even an episode shorter than age can signal regime change.
        recent = max(0, rows[-1].benefit_ms - age_ms) if rows else None
        floor = times[n // 5] if supported else None
        return {
            "n": n,
            "complete": complete,
            "censored": n - complete,
            "median_ms": median(times) if supported else None,
            # At least 80% of these observations meet or exceed this duration.
            "history_ms": floor,
            "recent_ms": recent,
            "conservative_ms": min(floor, recent) if supported else None,
            "hit_fraction": sum(t >= required_ms for t in times) / n
            if supported and required_ms is not None
            else None,
        }


class Gate:
    """Filter an upstream CPU recommendation. No execution interface or fallback switch."""

    def __init__(self, rules):
        self.costs = Costs(rules)
        self.durations = Durations()
        self.rules = rules

    def assess(self, profile, policy, age_ms, raw_pct, *, allowed, objective="throughput"):
        key(profile, policy)
        check(ms(age_ms) and type(allowed) is bool, "Invalid decision context")
        load, restore = self.costs.estimate(policy)
        budget = load.budget_ms + restore.budget_ms
        result = {
            "execution": False,
            "target": None,
            "profile": profile,
            "candidate": policy,
            "age_ms": age_ms,
            "load": asdict(load),
            "restore": asdict(restore),
            "cost_ms": budget,
            "raw_pct": None,
            "break_even_ms": None,
            "required_ms": None,
            "duration": None,
            "net_pct": None,
        }
        if objective != "throughput":
            return {**result, "reason": "unsupported_objective"}
        if raw_pct is None:
            return {**result, "reason": "no_gain_estimate"}
        even, required = requirements(
            raw_pct, budget, age_ms, self.rules.min_gain_pct, self.rules.min_residency_ms
        )
        duration = self.durations.estimate(profile, policy, age_ms, required)
        remaining = duration["conservative_ms"]
        result.update(raw_pct=raw_pct, break_even_ms=even, required_ms=required, duration=duration)
        if remaining is not None and remaining + age_ms > 0:
            result["net_pct"] = projected(raw_pct, budget, age_ms, remaining)
        if not allowed:
            reason = "upstream_veto"
        elif required is None:
            reason = "insufficient_raw_gain"
        elif load.source == "prior":
            reason = "cost_cold_start"
        elif remaining is None:
            reason = "duration_cold_start"
        elif remaining < required:
            reason = "too_short"
        else:
            reason = "worthwhile"
            result["target"] = policy
        return {**result, "reason": reason}
