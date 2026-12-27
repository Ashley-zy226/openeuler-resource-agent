"""Read-only retrospective comparisons. Never pool topologies or experimental batches."""

import csv
import hashlib
import json
import re
from math import isfinite
from statistics import median

from .planner import ROOT, local

# 规划与消融共用同一组阈值。百分数统一写成 5 而非 0.05。
MIN_PAIRS = 5
MIN_WIN_RATE = 0.75
MIN_MEDIAN_DROP_PCT = 10
MAX_REGRESSION_PCT = 5
RPC_MIN_DROP_PCT = 15


def check_inputs():
    paths = {
        "docs/v402.csv",
        "results/integration.csv",
        "results/multicore.json",
        "data/observations.json",
    }
    for line in (ROOT / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ", 1)
        if name in paths:
            if hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != digest:
                raise ValueError("数据摘要不匹配 " + name)
            paths.remove(name)
    if paths:
        raise ValueError("缺少数据摘要")


def intent(goal, limit=None):
    if not 1 <= len(goal.strip()) <= 500:
        raise ValueError("目标需为 1 至 500 字")
    goal = goal.replace("％", "%")
    # Only an explicit background budget may change the admission threshold.
    # Ambiguous percentages (e.g. a foreground P99 goal) must not relax it.
    specified = re.findall(
        r"后台(?:吞吐量?)?\s*(?:损失|下降|降幅|损耗)\s*(?:不超过|上限|≤|<=|最多|至多)?\s*(\d+(?:\.\d+)?)\s*%",
        goal,
    )
    if goal.count("%") != len(specified):
        raise ValueError("请使用『后台吞吐损失不超过 5%』或 --max-loss 指定约束")
    limits = [float(x) for x in specified] + ([] if limit is None else [limit])
    if not all(type(x) in (int, float) and 0 <= x <= 100 for x in limits):
        raise ValueError("损失上限应在 0 到 100 之间")
    # 六核 RPC 优先于调度器名称，避免把「六核 LAVD」当成双核纯计算。
    if re.search(r"六核|6\s*(?:核|vcpu)|pipe_rpc", goal, re.IGNORECASE):
        scene = "rpc6"
    elif re.search(r"纯计算|CPU\s*密集|cpu[24]|scx|rusty|lavd", goal, re.IGNORECASE):
        scene = "cpu"
    else:
        scene = "mixed"
    return {
        "objective": local(goal),
        "scene": scene,
        "max_loss_pct": min(limits, default=5.0),
    }


def compare_v4(dataset):
    """同一区组内用 equal 作分母。P99 降幅越大越好，吞吐损失越小越好。

    正式批的两项指标均取高压段。联调批只有低压吞吐，不能补作高压结果。
    """
    if dataset not in ("block", "integration"):
        raise ValueError("unknown V4 dataset")
    formal = dataset == "block"
    path = "docs/v402.csv" if formal else "results/integration.csv"
    with (ROOT / path).open(encoding="utf8") as stream:
        rows = list(csv.DictReader(stream))
    pairs = []
    for k in range(1, 9 if formal else 5):
        group = [r for r in rows if int(r["block"]) == k]
        if formal:
            modes = {r["mode"]: r for r in group}
            if len(modes) != len(group) or not {"equal", "v4"} <= modes.keys():
                raise ValueError(f"missing or duplicate policy in block {k}")
            base, candidate = modes["equal"], modes["v4"]
            latency, bg = [
                (float(base[f]), float(candidate[f]))
                for f in ("high_p99_ms", "high_bg_mib_s")
            ]
            misses = int(candidate["high_misses"])
        else:
            (row,) = group
            latency = float(row["equal_p99_ms"]), float(row["v4_p99_ms"])
            bg = float(row["equal_low_mibs"]), float(row["v4_low_mibs"])
            misses = None  # 缺测要保留到准入判断，填 0 会错误放行。
        if not all(isfinite(x) and x > 0 for x in (*latency, *bg)):
            raise ValueError(f"invalid paired measurement in block {k}")
        pairs.append(
            {
                "block": k,
                "p99_drop": 100 * (1 - latency[1] / latency[0]),
                "loss": 100 * (1 - bg[1] / bg[0]),
                "misses": misses,
            }
        )
    return {
        "source": path,
        "baseline": "equal",
        "policy": "V4.0.2",
        "n": len(pairs),
        "throughput_phase": "high" if formal else "low",
        "median_drop": round(median(x["p99_drop"] for x in pairs), 2),
        "wins": sum(x["p99_drop"] > 0 for x in pairs),
        "worst_drop": min(x["p99_drop"] for x in pairs),
        "worst_loss": max(x["loss"] for x in pairs),
        "pairs": pairs,
    }


def compare_rpc():
    rows = json.loads((ROOT / "results/multicore.json").read_bytes())["formal"]
    if [r["block"] for r in rows] != list(range(1, 6)):
        raise ValueError("六核区组不完整")
    pairs = []
    for row in rows:
        a, b = row["default"], row["candidate"]
        drop = 100 * (1 - b["p99_ms"] / a["p99_ms"])
        pairs.append(
            {
                "block": row["block"],
                "default_ms": a["p99_ms"],
                "lavd_ms": b["p99_ms"],
                "drop": round(drop, 2),
                "hit": drop >= RPC_MIN_DROP_PCT,
                "roundtrip_ms": round(b["load_ms"] + b["restore_ms"], 2),
            }
        )
    return {
        "source": "results/multicore.json",
        "baseline": "default",
        "scenario": "6 vCPU pipe_rpc",
        "hits": sum(p["hit"] for p in pairs),
        "n": len(pairs),
        "pairs": pairs,
    }


def validate_history(pairs, budget):
    """拒绝无法比较的输入，避免 NaN 使最差值与预算比较失效。"""
    if type(budget) not in (int, float) or not 0 <= budget <= 100:
        raise ValueError("invalid throughput budget")
    for pair in pairs:
        for key in ("loss", "p99_drop"):
            value = pair.get(key)
            if type(value) not in (int, float) or not isfinite(value):
                raise ValueError(f"invalid pair metric: {key}")
        # RPC 统计相对基线的超期增量，允许负值。缺测用 None 单独处理。
        if "misses" not in pair or (
            pair["misses"] is not None and type(pair["misses"]) is not int
        ):
            raise ValueError("invalid deadline count")


def v4_guards(pairs, budget):
    """按固定顺序返回全部阻断原因。空字典表示通过指标检查，仍需核对用户目标。"""
    validate_history(pairs, budget)
    if not pairs:
        return {"support": f"独立配对少于 {MIN_PAIRS} 组"}
    drops = [p["p99_drop"] for p in pairs]
    blocked = {}
    if len(pairs) < MIN_PAIRS:
        blocked["support"] = f"独立配对少于 {MIN_PAIRS} 组"
    win_rate = sum(x > 0 for x in drops) / len(pairs)
    if win_rate < MIN_WIN_RATE or median(drops) < MIN_MEDIAN_DROP_PCT:
        blocked["benefit"] = (
            f"P99 胜率不足 {MIN_WIN_RATE:.0%} 或中位降幅小于 {MIN_MEDIAN_DROP_PCT}%"
        )
    if min(drops) < -MAX_REGRESSION_PCT:
        blocked["tail"] = f"存在 P99 恶化超过 {MAX_REGRESSION_PCT}% 的区组"
    if max(p["loss"] for p in pairs) > budget:
        blocked["budget"] = "最差后台吞吐损失超过目标上限"
    if any(p["misses"] != 0 for p in pairs):
        blocked["deadline"] = "高压超期数非零或未提供"
    return blocked


def evaluate(request, v4, rpc, cpu):
    # A historical candidate is eligible for simulation only, never kernel writes.
    blockers = list(v4_guards(v4["pairs"], request["max_loss_pct"]).values())
    if (
        request["objective"] not in ("balanced", "latency")
        or request["scene"] != "mixed"
    ):
        blockers.append("目标或场景不适用前台动态调权")
    hits = sum(r["verdict"] == "screen_pass" for r in cpu["comparisons"].values())
    # A positive screen would allow review only. There is no SCX write capability.
    scx_review = (
        (request["scene"] == "cpu" and hits > 0)
        or (
            request["scene"] == "rpc6"
            and rpc["n"] >= MIN_PAIRS
            and rpc["hits"] == rpc["n"]
            and all(p["drop"] >= 0 for p in rpc["pairs"])
        )
    ) and request["objective"] != "observe"
    return {
        "candidate": None if blockers else "fg.weight.v402",
        "blockers": blockers,
        "action": "hold" if blockers else "simulate",
        "execution": False,
        "rationale": "；".join(blockers)
        if blockers
        else "仅建议在同类混合负载下模拟动态保护，保留退化回退。",
        "cpu": f"双核 CPU 初筛 {hits}/4 项入围，净收益扣除预设加载成本，未扣恢复。",
        "rpc": f"六核 LAVD 仅 {rpc['hits']}/{rpc['n']} 组 P99 降幅达到 {RPC_MIN_DROP_PCT}%，禁止外推。",
        "scheduler": "default",
        "scx_action": "review" if scx_review else "hold",
    }
