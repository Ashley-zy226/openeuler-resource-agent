"""Verified, bounded CPU screening tools. No paths, process identities or live controls."""

import ast
import csv
import hashlib
import io
import json
import re
from collections import Counter
from math import isclose
from pathlib import Path
from statistics import median

if __package__ == "scx.eulerscope":
    from ..agent.llm.tools import ToolBox, choice
    from ..agent.switch_cost.model import check
else:
    from agent.llm.tools import ToolBox, choice
    from agent.switch_cost.model import check

DATA = Path(__file__).resolve().parents[1] / "reports/workload-search-v1/clocked/screen"
PINS = {
    "trials.csv": "f9e500934465cb41030ae4f0a9c29470f59df77da085efb3c5b5e0f156c3e783",
    "pairs.csv": "4274b971e8d13c7e36eabbc95b32943f15034c5c7afef91cece214bc6fc63fef",
    "decisions.csv": "361419867291be83ebce18970b1f277ef867d551069d2bbfa91ee84ebc038964",
}
LOAD = {"scx_rusty": 323, "scx_lavd": 754}
PROFILES = ("cpu2", "cpu4")
BLOCKS = (1, 2, 3)
SOURCE = "post_clock_cpu_screen_18"


def read(name):
    raw = (DATA / name).read_bytes()
    check(
        hashlib.sha256(raw).hexdigest() == PINS[name],
        "Changed CPU screening data: " + name,
    )
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8"))))


def paired(trials, pairs, decisions):
    rows = {(r["profile"], r["policy"], int(r["block"])): r for r in trials}
    expected = {(p, s, b) for p in PROFILES for s in ("default", *LOAD) for b in BLOCKS}
    check(
        len(trials) == 18
        and set(rows) == expected
        and {int(r["trial"]) for r in trials} == set(range(1, 19))
        and all(
            r["seconds"] == "15" and r["phase"] == "screen" and r["stage"] == "cpu"
            for r in trials
        ),
        "Invalid trials",
    )
    stored = {(r["profile"], r["policy"], int(r["block"])): r for r in pairs}
    summaries = {(r["profile"], r["policy"]): r for r in decisions}
    check(
        len(stored) == len(pairs) == 12 and len(summaries) == len(decisions) == 4,
        "Invalid paired table",
    )
    comparisons = {}
    for p in PROFILES:
        for policy, cost in LOAD.items():
            gross, net, violations = [], [], []
            for b in BLOCKS:
                base = rows[p, "default", b]
                row = rows[p, policy, b]
                ratio = float(row["mib_s"]) / float(base["mib_s"])
                raw = 100 * (ratio - 1)
                gain = 100 * (ratio * (1 - cost / 15000) - 1)
                flags = []
                if gain < -5 - 1e-9:
                    flags.append("cpu_regression")
                if float(row["min_over_mean"]) < 0.8:
                    flags.append("worker_starvation")
                pair = stored[p, policy, b]
                check(
                    isclose(gain, float(pair["gain_pct"]), abs_tol=1e-8)
                    and isclose(raw, float(pair["raw_throughput_pct"]), abs_tol=1e-8)
                    and ",".join(flags) == pair["guards"]
                    and str(gain >= 5 - 1e-9) == pair["threshold_met"],
                    "Inconsistent pair",
                )
                net.append(gain)
                gross.append(raw)
                violations.extend(flags)
            hits = sum(g >= 5 - 1e-9 for g in net)
            verdict = "screen_pass" if hits >= 2 and not violations else "failed"
            summary = summaries[p, policy]
            check(
                isclose(median(net), float(summary["median_pct"]), abs_tol=1e-8)
                and verdict == summary["verdict"]
                and int(summary["hits"]) == hits
                and ast.literal_eval(summary["violations"])
                == dict(Counter(violations)),
                "Inconsistent verdict",
            )
            comparisons[p + "/" + policy] = {
                "raw_pct": [round(x, 2) for x in gross],
                "net_pct": [round(x, 2) for x in net],
                "median_net_pct": round(median(net), 2),
                "hits": hits,
                "violations": dict(Counter(violations)),
                "verdict": verdict,
            }
    return rows, comparisons


def capabilities():
    rows, comparisons = paired(*(read(name) for name in PINS))

    def series():
        for p in PROFILES:
            for policy in ("default", *LOAD):
                yield p + "/" + policy, [rows[p, policy, b] for b in BLOCKS]

    def compare_cpu():
        return {
            "source": SOURCE,
            "trials": 18,
            "pairs": 12,
            "vcpus": 2,
            "workers": {"cpu2": 2, "cpu4": 4},
            "block_order": [1, 2, 3],
            "seconds": 15,
            "preset_load_ms": LOAD,
            "net_formula": "100*(candidate/default*(1-preset_load_ms/15000)-1); excludes restore",
            "pass_rule": "net>=5% in >=2/3 blocks; all net>=-5%, min/mean blocks>=0.8",
            "comparisons": comparisons,
        }

    def service():
        return {
            "source": SOURCE,
            "order": "block 1,2,3",
            "unit": "worker totals per 15s trial, not per-core traces",
            "series": {
                name: {
                    label: [round(float(r[field]), 3) for r in group]
                    for label, field in [
                        ("cpu_s", "background_cpu_s"),
                        ("runqueue_wait_ms", "runqueue_wait_ms"),
                        ("median_busy_pct", "median_busy_pct"),
                        ("blocks_per_cpu_s", "blocks_per_cpu_s"),
                        ("involuntary_switches", "involuntary"),
                    ]
                }
                for name, group in series()
            },
        }

    def fairness():
        return {
            "source": SOURCE,
            "metric": "min/mean completed blocks across workers, threshold 0.80",
            "block_order": [1, 2, 3],
            "ratios": {
                n: [round(float(r["min_over_mean"]), 4) for r in g] for n, g in series()
            },
            "violations": [
                {
                    "trial": int(r["trial"]),
                    "profile": r["profile"],
                    "policy": r["policy"],
                    "block": int(r["block"]),
                    "worker_cpu_s": [
                        round(v, 3) for v in json.loads(r["cpu_s_per_worker"])
                    ],
                }
                for r in rows.values()
                if float(r["min_over_mean"]) < 0.80
            ],
        }

    def costs():
        stats = {}
        for policy, load in LOAD.items():
            subset = [r for r in rows.values() if r["policy"] == policy]
            stats[policy] = {
                "n": len(subset),
                "observed_median_load_ms": median(int(r["load_ms"]) for r in subset),
                "observed_median_restore_ms": median(
                    int(r["restore_ms"]) for r in subset
                ),
                "preset_load_ms": load,
                "raw_pct_required_for_5pct_net": round(
                    100 * (1.05 / (1 - load / 15000) - 1), 3
                ),
            }
        return {
            "source": SOURCE,
            "horizon_s": 15,
            "costs": stats,
            "note": "observed time does not replace frozen cost in screening",
        }

    def trials(profile):
        return {
            "source": SOURCE,
            "profile": profile,
            "trials": [
                {
                    "trial": int(r["trial"]),
                    "block": int(r["block"]),
                    "policy": r["policy"],
                    "mib_s": round(float(r["mib_s"]), 3),
                    "worker_cpu_s": [
                        round(v, 3) for v in json.loads(r["cpu_s_per_worker"])
                    ],
                }
                for r in sorted(rows.values(), key=lambda x: int(x["trial"]))
                if r["profile"] == profile
            ],
        }

    tools = ToolBox()
    tools.register(
        "compare_cpu",
        "复算全部18轮固定策略、12对同组原始与估算净吞吐变化及筛选判定。",
        {},
        compare_cpu,
    )
    tools.register(
        "cpu_service",
        "三策略逐组 CPU 秒、运行队列累计等待、系统忙碌率、单位 CPU 秒产出与非自愿切换。",
        {},
        service,
    )
    tools.register(
        "worker_fairness",
        "查询各组最慢进程与平均完成量之比及违规轮的各进程 CPU 时间。",
        {},
        fairness,
    )
    tools.register(
        "load_costs",
        "查询真实加载与恢复耗时中位数，以及预设成本下净增 5% 所需的原始增益。",
        {},
        costs,
    )
    tools.register(
        "trial_metrics",
        "查询指定场景九轮吞吐 MiB/s 与各进程 CPU 时间。",
        {"profile": choice(*PROFILES)},
        trials,
    )
    return tools


def check_evidence(cited, answer):
    """Reject missing coverage and known topology or verdict mix-ups. Not a general fact checker."""
    names = {item["tool"] for item in cited}
    if "compare_cpu" not in names or len(names) < 2:
        return "请查询并引用 compare_cpu 的全量配对结果，再引用至少一个其他诊断工具的结果。每份证据单独使用 [E数字]。不要重复调用已经取得的证据。"
    if re.search(
        r"(?:四|4)\s*(?:核|v?cpus?\b|cores?\b)|唯一(?:的)?(?:失败|硬性|判据|原因)|\bIVS\b",
        answer,
        re.I,
    ):
        return (
            "复核未通过。实验始终只有 2 vCPU，cpu2 和 cpu4 分别指两进程、四进程。"
            "请统一用 cpu2 和 cpu4 表示组别。即便忽略公平性，0/3 也未达到至少 2/3 的要求。"
            "不要使用证据中没有的指标或断言因果。请用已有证据重写完整答案，保留四个中位数和关键观察，"
            "最后区分验证假设与正式入围，注意逐项引用 [E数字]。无需再查工具。"
        )
    return None
