"""Compare admissible policies by their conservative paired net gains."""
from baseline.r2 import POLICIES
from .prediction import predict


def forecast(blocks, scene, current, objectives, feedback=None):
    """Report each forecast independently of historical or live SLO vetoes."""
    scores = {}
    for policy in POLICIES:
        cost = 0
        errors = set()
        if current != policy:
            cost = objectives.restore_ms.get(current, 0) + objectives.load_ms.get(policy, 0)
            if current != "default" and policy != "default":
                errors.add("direct_scx_forbidden")
            if cost >= objectives.horizon_ms:
                errors.add("horizon_exhausted")
        elif feedback is not None:
            errors.update("live_" + e for e in objectives.violations(feedback.p99_us, feedback.miss_pct))
        for block in blocks:
            row = block[policy]
            errors.update(objectives.violations(row.get("P99_us"), row.get("miss_pct")))
        scores[policy] = dict(cost_ms=cost, rejected=sorted(errors),
                              **predict(blocks, scene, current, policy, cost, objectives))
    return scores


def select(scores, current, objectives):
    feasible = [p for p in POLICIES if not scores[p]["rejected"]]
    if not feasible:
        return None, "no_feasible_policy"
    # Returning to an admissible default after an SLO failure is a safety path.
    if current not in feasible and "default" in feasible:
        return "default", "meet_slo"
    if scores[current]["confidence"]["blocks"] < objectives.min_blocks:
        return None, "insufficient_blocks"
    candidates = [p for p in feasible if p != current]
    if not candidates:
        return None, "keep_current"
    supported = [p for p in candidates if scores[p]["confidence"]["status"] == "supported"]
    if not supported:
        best = max(scores[p]["net_gain_pct"] for p in candidates)
        if current in feasible and best <= 0:
            return None, "keep_current"
        if best < objectives.min_gain_pct:
            return None, "insufficient_gain"
        return None, "insufficient_confidence"
    best = max(scores[p]["confidence"]["lower_bound_pct"] for p in supported)
    winners = [p for p in supported if scores[p]["confidence"]["lower_bound_pct"] == best]
    if len(winners) > 1:
        return None, "tied_candidates"
    return winners[0], "improve" if current in feasible else "meet_slo"


def evaluate(blocks, current, feedback, objectives):
    scores = forecast(blocks, feedback.scene, current, objectives, feedback)
    candidate, reason = select(scores, current, objectives)
    return candidate, reason, scores
