"""Paired net-gain predictions with a one-sided order-statistic bound."""
from fractions import Fraction
from functools import lru_cache
from statistics import median

from baseline.r2 import POLICIES
from .models import numeric


@lru_cache(maxsize=256)
def bound_rank(n, level):
    """Largest one-based k with P(Binomial(n, 1/2) < k) <= family alpha / 2.

    For independent blocks with a common median, at least half the probability
    mass is at or below that median. Allocate error to both possible alternatives
    before looking at their gains. No independence between policies is required.
    """
    if type(n) is not int or n <= 0 or not numeric(level) or not 0.5 < level < 1:
        raise ValueError("Expected positive block count and 0.5 < confidence_level < 1")
    alpha = (1 - Fraction(str(level))) / (len(POLICIES) - 1)
    minimum = 1
    while alpha * (1 << minimum) < 1:
        minimum += 1
    budget = int(alpha * (1 << n))
    rank = 0
    term = 1
    while term <= budget:
        budget -= term
        rank += 1
        term = term * (n - rank + 1) // rank
    return rank, minimum


def paired_ratios(blocks, scene, current, policy):
    if not blocks or any(set(group) != set(POLICIES) for group in blocks):
        raise ValueError("Require complete paired blocks")
    if scene == "periodic":
        metric, numerator, denominator = "P99_us", current, policy
    elif scene in ("cpu", "mixed"):
        metric, numerator, denominator = "MiB/s", policy, current
    else:
        raise ValueError("Unknown workload scene")
    ratios = []
    for group in blocks:
        top, bottom = group[numerator][metric], group[denominator][metric]
        if not numeric(top) or not numeric(bottom) or top <= 0 or bottom <= 0:
            raise ValueError("Invalid paired measurement")
        ratios.append(top / bottom)
    return ratios


def predict(blocks, scene, current, policy, cost_ms, objectives):
    """One sample per block. The chosen cost and holding time are fixed scenarios."""
    ratios = paired_ratios(blocks, scene, current, policy)
    retained = max(0, 1 - cost_ms / objectives.horizon_ms)
    gains = [round(100 * (ratio * retained - 1), 10) for ratio in ratios]
    rank, minimum = bound_rank(len(gains), objectives.confidence_level)
    lower = sorted(gains)[rank - 1] if rank else None
    required = max(minimum, objectives.min_blocks)
    threshold = objectives.min_gain_pct
    if policy == current:
        status, lower = "reference", 0.0
    elif len(gains) < required:
        status = "insufficient_blocks"
    elif lower > 0 and lower >= threshold:
        status = "supported"
    elif median(gains) > 0 and median(gains) >= threshold:
        status = "uncertain"
    else:
        status = "below_threshold"
    return dict(
        metric="inverse_p99" if scene == "periodic" else "throughput",
        raw_gain_pct=round(100 * (median(ratios) - 1), 10),
        net_gain_pct=median(gains), block_gains_pct=gains,
        confidence=dict(status=status, level=objectives.confidence_level,
                        blocks=len(gains), required_blocks=required,
                        positive_blocks=sum(v > 0 for v in gains),
                        qualifying_blocks=sum(v > 0 and v >= threshold for v in gains),
                        mixed_signs=min(gains) < 0 < max(gains),
                        lower_bound_pct=lower, rank=rank or None))
