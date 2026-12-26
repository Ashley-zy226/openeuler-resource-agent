"""V3 adapter. Recompute the upstream event before applying a read-only economic veto."""

from math import isfinite

from agent.shadow.engine import Engine

from .model import POLICIES, check


def undo_load(net_pct, load_ms, horizon_ms):
    check(
        type(net_pct) in (float, int)
        and isfinite(net_pct)
        and net_pct >= -100
        and 0 <= load_ms < horizon_ms,
        "Invalid CPU v1 forecast",
    )
    return round(100 * ((1 + net_pct / 100) / (1 - load_ms / horizon_ms) - 1), 10)


def replay(events, reference, gate):
    """The input is an ordered V3 session. No updating duration history from clipped windows."""
    check(reference.rules == gate.rules, "Different rules")
    episode = 0
    seen = set()
    last = None
    start = None
    for event in events:
        sample = event["sample"]
        now = sample["ts_ms"]
        current = event["episode"]
        check(
            type(current) is int and current > 0 and current in (episode, episode + 1),
            "Bad episode order",
        )
        if current != episode:
            episode = current
            engine = Engine(reference, event["source"])
            start = None
        check(
            sample["sample_id"] not in seen and (last is None or now > last), "Repeated or late event"
        )
        seen.add(sample["sample_id"])
        last = now
        actual = engine.step(sample, event.get("application"), event.get("activity"))
        check(
            event["execution"] is False and all(event[k] == v for k, v in actual.items()),
            "V3 replay mismatch",
        )
        dec = actual["decision"]
        if event["source"] == "r2_fixed":
            check("delivery_ms" in event.get("timing", {}), "Missing R2 delivery time")
        lag = event.get("timing", {}).get("delivery_ms", 0)
        check(type(lag) is int and -5 <= lag <= 1000, "Bad delivery age")
        valid = actual["guard"]["valid_window"] and sample["active_policy"] == "default"
        if dec["reset"] or not valid or actual["recognition"]["candidate"] != "cpu":
            start = None
        if start is None and valid and actual["recognition"]["candidate"] == "cpu":
            start = now - sample["window_ms"]
        age = now - start + max(0, lag) if start is not None else None
        decisions = []
        predictions = dec.get("learned", {}).get("predictions_pct", {})
        if age is not None and actual["recognition"]["scene"] == "cpu":
            for policy, net in predictions.items():
                score = dec["scores"][policy]
                check(
                    policy in POLICIES
                    and score["metric"] == "throughput"
                    and score["cost_ms"] == reference.rules.load_ms[policy],
                    "Invalid V3 cost",
                )
                lower = score["confidence"]["lower_bound_pct"]
                # Keep V3's conservative historical bound even when regression predicts more.
                raw = (
                    undo_load(min(net, lower), score["cost_ms"], dec["horizon_ms"])
                    if lower is not None
                    else None
                )
                allowed = (
                    dec["action"] == "recommend"
                    and dec["target"] == policy
                    and not actual["guard"]["block_changes"]
                    and not score["rejected"]
                    and score["confidence"]["status"] == "supported"
                )
                decisions.append(gate.assess("cpu", policy, age, raw, allowed=allowed))
        accepted = next((d["target"] for d in decisions if d["target"]), None)
        yield {
            "sample_id": sample["sample_id"],
            "episode": episode,
            "age_ms": age,
            "v3_reason": dec["reason"],
            "v3_target": dec["target"],
            "target": accepted,
            "execution": False,
            "estimates": decisions,
        }
