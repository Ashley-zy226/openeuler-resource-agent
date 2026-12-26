"""Causal workload changes. Confidence measures evidence for change, never expected gain."""

from collections import deque
from dataclasses import dataclass
from statistics import median

from agent.decision.models import numeric
from agent.switch_cost.model import check

# Correlated indicators support a single vote within each family.
# (family, minimum absolute movement, minimum fraction of baseline)
CHANNELS = {
    "cpu": ("pressure", 0.12, 0),
    "runq_per_cpu": ("pressure", 0.5, 0),
    "psi": ("pressure", 4.3, 0),
    "ctxt_per_cpu": ("activity", 16, 0.20),
    "releases": ("activity", 50, 0.20),
    "mib_s": ("throughput", 1, 0.12),
}
SUPPORT = {1: 1, 3: 3, 6: 4}


@dataclass(frozen=True)
class Rules:
    reference: int = 6
    mad_factor: float = 4.4478
    threshold: float = 0.65

    def __post_init__(self):
        check(
            type(self.reference) is int
            and 3 <= self.reference <= 60
            and numeric(self.mad_factor, 0, 100)
            and numeric(self.threshold, 0.5, 1),
            "Invalid detector limits",
        )


def contrast(history, width, rules):
    """Each scale compares its own disjoint baseline and recent interval. Scales may overlap."""
    recent = history[-width:]
    past = history[-(rules.reference + width) : -width]
    check(width in SUPPORT and len(past) == rules.reference, "Incomplete contrast")
    evidence = {}
    families = {}
    missing = []
    for key, (family, floor, relative) in CHANNELS.items():
        ref = [r.get(key) for r in past]
        now = [r.get(key) for r in recent]
        if None in ref or None in now:
            missing.append(key)
            continue
        center = median(ref)
        mad = median(abs(x - center) for x in ref)
        scale = max(floor, relative * center, rules.mad_factor * mad)
        differences = [x - center for x in now]
        move = median(differences)
        direction = 1 if move > 0 else -1
        support = [direction * x > scale for x in differences]
        hits = sum(support)
        active = hits >= SUPPORT[width] and all(support[-2:]) and abs(move) > scale
        strength = hits / width * min(1, abs(move) / (2 * scale)) if active else 0.0
        evidence[key] = {
            "baseline": center,
            "delta": move,
            "mad": mad,
            "threshold": scale,
            "hits": hits,
            "strength": strength,
        }
        if strength > 0:
            families[family] = max(families.get(family, 0), strength)
    # The second strongest group has more weight. The instantaneous
    # scale may flag a spike but can never make a sustained-change recommendation.
    a, b = sorted([*families.values(), 0.0, 0.0], reverse=True)[:2]
    score = (a + 2 * b) / 3
    if width == 1:
        score /= 3
    return {
        "width": width,
        "families": families,
        "signals": evidence,
        "missing": missing,
        "confidence": score,
        "qualifies": width > 1 and len(families) >= 2 and score >= rules.threshold,
    }


class Detector:
    """One ordered stream. Drop comparisons on gaps, safety barriers or context changes."""

    def __init__(self, rules=Rules()):
        self.rules = rules
        self.history = deque(maxlen=rules.reference + max(SUPPORT))
        self.last = None
        self.context = None
        self.watching = False

    def update(self, ts, values, context, *, block=None, observe_only=False):
        check(
            type(ts) is int and ts >= 0 and (self.last is None or ts > self.last), "Invalid event order"
        )
        gap = self.last is not None and not 1000 <= ts - self.last <= 1500
        context = (context, observe_only)
        changed = self.context is not None and self.context != context
        self.last = ts
        reset = block or ("spacing" if gap else "context" if changed else None)
        if reset:
            self.history.clear()
            self.watching = False
        self.context = context
        event = {
            "version": "3.8",
            "ts_ms": ts,
            "execution": False,
            "target": None,
            "action": "observe",
            "state": "warmup",
            "reset": reset,
            "confidence": None,
            "level": "unknown",
            "scales": [],
            "scale": None,
            "observe_only": observe_only,
            "history_windows": 0,
            "reason": "building_baseline",
        }
        if block:
            return {**event, "action": "abstain", "state": "blocked", "reason": block}
        check(
            values.get("cpu") is not None
            and all(
                v is None or numeric(v, 0, 1 if k == "cpu" else 100 if k == "psi" else 1e15)
                for k, v in values.items()
                if k in CHANNELS
            ),
            "Invalid metric",
        )
        self.history.append({k: values.get(k) for k in CHANNELS})
        event["history_windows"] = len(self.history)
        data = list(self.history)
        scales = [
            contrast(data, w, self.rules) for w in SUPPORT if len(data) >= w + self.rules.reference
        ]
        if not scales:
            return event
        if not any(len({CHANNELS[k][0] for k in s["signals"]}) >= 2 for s in scales):
            self.watching = False
            return {
                **event,
                "scales": scales,
                "state": "insufficient",
                "reason": "low_coverage",
                "action": "abstain",
            }
        best = max(scales, key=lambda r: (r["confidence"], r["width"]))
        score = best["confidence"]
        active = any(s["families"] for s in scales)
        qualified = best["qualifies"]
        if qualified:
            state = "confirmed"
            reason = "sustained_consensus"
            # Fresh baseline required, so a lasting plateau cannot trigger a switch loop.
            self.history.clear()
        elif active:
            state = "watch"
            reason = (
                "instant_only"
                if best["width"] == 1
                else ("single_family" if len(best["families"]) == 1 else "weak_consensus")
            )
        elif self.watching:
            state = "dismissed"
            reason = "support_ended"
        else:
            state = "stable"
            reason = "no_change"
        self.watching = active and not qualified
        return {
            **event,
            "state": state,
            "confidence": score,
            "scales": scales,
            "reason": reason,
            "scale": best["width"] if active else None,
            "level": "high" if qualified and score >= 0.85 else "medium" if qualified else "low",
            "action": "reevaluate" if qualified and not observe_only else "observe",
        }
