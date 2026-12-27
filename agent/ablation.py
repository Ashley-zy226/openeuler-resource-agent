"""Full-information, paired offline replay. No online model, scheduler or writes."""

import argparse
import json
import math
from itertools import permutations
from statistics import mean, median

from .planner import ROOT
from .risk import (
    MAX_REGRESSION_PCT,
    MIN_PAIRS,
    RPC_MIN_DROP_PCT,
    check_inputs,
    compare_v4,
    v4_guards,
    validate_history,
)

METHODS = {
    "base": "固定基线",
    "always": "固定候选",
    "last": "上一组改善即选",
    "mean": "历史平均改善即选",
    "support_only": "仅保留样本门槛",
    "no_support": "去掉样本门槛",
    "no_benefit": "去掉收益要求",
    "no_tail": "去掉退化限制",
    "no_budget": "去掉吞吐预算",
    "no_deadline": "去掉超期限制",
    "full": "完整风险选择",
}
SCENES = {
    "block": ("双核正式", "equal", "V4", "高压", 8),
    "integration": ("双核联调", "equal", "V4", "低压", 4),
    "rpc6": ("六核 RPC", "default", "LAVD", "全程", 5),
}
OUTPUT = ROOT / "results/ablation.json"


def load_pairs(scene):
    if scene != "rpc6":
        return compare_v4(scene)["pairs"]
    formal = json.loads((ROOT / "results/multicore.json").read_bytes())["formal"]
    pairs = []
    for row in formal:
        a, b = row["default"], row["candidate"]
        if not (
            a["requests"] == b["requests"] == 12000
            and a["policy"] == "default"
            and b["policy"] == "scx_lavd"
            and a["duration_s"] == b["duration_s"] == 15
        ):
            raise ValueError("incompatible RPC pair")
        pairs.append(
            {
                "block": row["block"],
                "base_ms": a["p99_ms"],
                "candidate_ms": b["p99_ms"],
                "p99_drop": 100 * (1 - b["p99_ms"] / a["p99_ms"]),
                "loss": 100 * (1 - b["bg_mib_s"] / a["bg_mib_s"]),
                "misses": b["misses_5ms"] - a["misses_5ms"],
                "cost": b["load_ms"] + b["restore_ms"],
            }
        )
    return pairs


def choose(history, scene, budget, method="full"):
    """The API deliberately receives no current observation, future rewards or batch summary."""
    if scene not in SCENES or method not in METHODS:
        raise ValueError("unknown experiment or budget")
    validate_history(history, budget)
    if method in ("always", "base"):
        return method == "always", []
    if not history:
        return False, ["cold"]
    drops = [p["p99_drop"] for p in history]
    if method in ("last", "mean"):
        positive = (drops[-1] if method == "last" else mean(drops)) > 0
        return positive, [] if positive else ["nonpositive"]
    if method == "support_only":
        return len(history) >= MIN_PAIRS, [] if len(history) >= MIN_PAIRS else [
            "support"
        ]
    if scene == "rpc6":
        # Preserve the six-core all-pairs 15% review threshold. Add explicit safety checks.
        guards = {
            "support": len(history) < MIN_PAIRS,
            "benefit": min(drops) < RPC_MIN_DROP_PCT,
            "tail": min(drops) < -MAX_REGRESSION_PCT,
            "budget": max(x["loss"] for x in history) > budget,
            "deadline": any(x["misses"] is None or x["misses"] > 0 for x in history),
        }
        blocked = [k for k, v in guards.items() if v]
    else:
        blocked = list(v4_guards(history, budget))
    blocked = [k for k in blocked if method != "no_" + k]
    return not blocked, blocked


def replay(pairs, scene, budget, method):
    """先凭前 k−1 组决策，再用第 k 组计分。保持基线时降幅为零，仍计入均值。"""
    history, trace = [], []
    for block, pair in enumerate(pairs, 1):
        take, reasons = choose(history, scene, budget, method)
        validate_history([pair], budget)
        if pair["block"] != block:
            raise ValueError("invalid pair or order")
        drop, loss = pair["p99_drop"], pair["loss"]
        trace.append(
            {
                "block": block,
                "history": len(history),
                "take": take,
                "blocked": reasons,
                "drop": drop if take else 0.0,
                "loss": loss if take else 0.0,
                "cost_ms": (pair["cost"] if take else 0.0) if scene == "rpc6" else None,
            }
        )
        # Both arms become visible after scoring, even if the rule abstained.
        history.append(pair)
    if not trace:
        raise ValueError("empty experiment")
    drops = [x["drop"] for x in trace]
    return {
        "taken": sum(x["take"] for x in trace),
        "wins": sum(x > 0 for x in drops),
        "regressions": sum(x < -MAX_REGRESSION_PCT for x in drops),
        "over_budget": sum(x["loss"] > budget for x in trace),
        "mean_drop": mean(drops),
        "median_drop": median(drops),
        "worst_drop": min(drops),
        "worst_loss": max(x["loss"] for x in trace),
        "skipped_positive": sum(
            not t["take"] and p["p99_drop"] > 0
            for t, p in zip(trace, pairs, strict=True)
        ),
        "cost_ms": math.fsum(x["cost_ms"] for x in trace) if scene == "rpc6" else None,
        "trace": trace,
    }


def sensitivity(pairs, scene, budget, method):
    """Reorder whole pairs, never their arms. Cache decisions by unordered prefix."""
    if method not in ("full", "no_support") or not 1 <= len(pairs) <= 8:
        raise ValueError("sensitivity requires an order-invariant gate and 1..8 pairs")
    # 两种规则只依赖已见组的集合，可按位掩码缓存。依赖上一组的策略不能这样做。
    validate_history(pairs, budget)
    n = len(pairs)
    choices = {}
    values = []
    unsafe = 0
    for order in permutations(range(n)):
        mask = 0
        drops = []
        violated = False
        for k in order:
            if mask not in choices:
                prior = [p for i, p in enumerate(pairs) if mask & (1 << i)]
                choices[mask] = choose(prior, scene, budget, method)[0]
            if choices[mask]:
                drops.append(pairs[k]["p99_drop"])
                violated |= (
                    pairs[k]["loss"] > budget
                    or pairs[k]["p99_drop"] < -MAX_REGRESSION_PCT
                )
            mask |= 1 << k
        values.append(math.fsum(drops) / n)
        unsafe += violated
    return {
        "orders": len(values),
        "min_mean": min(values),
        "max_mean": max(values),
        "median_mean": median(values),
        "unsafe_orders": unsafe,
    }


def experiment():
    check_inputs()
    batches = {}
    for scene, (label, base, candidate, phase, n) in SCENES.items():
        pairs = load_pairs(scene)
        if len(pairs) != n:
            raise ValueError("incomplete " + scene)
        batches[scene] = {
            "label": label,
            "base": base,
            "candidate": candidate,
            "bg_phase": phase,
            "pairs": pairs,
            "sensitivity": {
                str(b): {
                    m: sensitivity(pairs, scene, b, m) for m in ("full", "no_support")
                }
                for b in (5, 1)
            },
            "budgets": {
                str(b): {m: replay(pairs, scene, b, m) for m in METHODS} for b in (5, 1)
            },
        }
    return {
        "schema": 1,
        "execution": False,
        "protocol": "paired_prefix_full_information",
        "methods": METHODS,
        "scenes": batches,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python3 -m agent ablation",
        allow_abbrev=False,
        description="逐组离线消融，默认只读复核",
    )
    parser.add_argument(
        "--export", action="store_true", help="生成 results/ablation.json"
    )
    args = parser.parse_args(argv)
    result = experiment()
    text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.export:
        OUTPUT.write_text(text, encoding="utf8")
    elif json.loads(OUTPUT.read_bytes()) != result:
        parser.error("结果与复算不一致")
    for scene, data in result["scenes"].items():
        for b, methods in data["budgets"].items():
            print(
                scene,
                b + "%",
                "method | selected | mean drop % | worst drop % | regressions | budget violations",
            )
            for name, x in methods.items():
                print(
                    name,
                    x["taken"],
                    round(x["mean_drop"], 2),
                    round(x["worst_drop"], 2),
                    x["regressions"],
                    x["over_budget"],
                )
    print("PASS · offline only")


if __name__ == "__main__":
    main()
