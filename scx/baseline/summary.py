"""Matched three-policy results with optional, explicit application constraints."""

import csv
from statistics import median

from .r2 import POLICIES

METRICS = ("MiB/s", "P50_us", "P95_us", "P99_us", "max_us", "miss_pct")
NAMES = {"MiB/s": "后台吞吐 MiB/s ↑", "P50_us": "P50 µs ↓", "P95_us": "P95 µs ↓",
         "P99_us": "P99 µs ↓", "max_us": "最大延迟 µs ↓", "miss_pct": "超期率 % ↓"}


def improvement(metric, base, value):
    if metric == "miss_pct":
        return base - value
    return 100 * (value - base) / base * (1 if metric == "MiB/s" else -1)


def assess(group, p99_limit, miss_limit):
    """Keep infeasible and tied cases explicit. No policy is applied here."""
    base = group["default"]
    if p99_limit is None or "P99_us" not in base:
        return None, "未筛选"
    passed = [p for p, row in group.items()
              if row["P99_us"] <= p99_limit and row["miss_pct"] <= miss_limit]
    if not passed:
        return passed, "全部未达标"
    if "MiB/s" not in base:
        return passed, "仅检查延迟"
    best = max(group[p]["MiB/s"] for p in passed)
    return passed, " / ".join(p for p in passed if group[p]["MiB/s"] == best)


def table(path, headers, rows):
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(rows)


def write_report(runs, details, split, out, p99_limit, miss_limit):
    rows, paired, chart, decisions = [], [], [], []
    lines = [f"# 三调度器固定策略对照 · {split}", "",
             "原值显示中位数 [最小值, 最大值]。改善取每个区组内相对 default 变化的中位数，正数有利。"
             "超期率改善按百分点计算，严格超过 5 ms 计为超期。",
             "pilot 和 train 仅用于校准。单轮结果不能证明稳定增益。", "",
             "![各场景的实测中位数](comparison.svg)", ""]
    for scene in sorted({key[0] for key in runs}):
        blocks = sorted({key[1] for key in runs if key[0] == scene})
        if split == "eval" and len(blocks) < 5:
            raise ValueError(f"{scene}: eval requires five complete blocks or more")
        groups = []
        for block in blocks:
            missing = [p for p in POLICIES if (scene, block, p) not in runs]
            if missing:
                raise ValueError(f"{scene} block {block} missing {', '.join(missing)}")
            order = sorted(POLICIES, key=lambda p: details[scene, block, p][0])
            group = {p: runs[scene, block, p] for p in POLICIES}
            groups.append(group)
            passed, best = assess(group, p99_limit, miss_limit)
            decisions.append([scene, block, " → ".join(order),
                              "未筛选" if passed is None else " / ".join(passed) or "无", best])
            for position, p in enumerate(order, 1):
                row = group[p]
                rows.append([split, scene, block, position, p, details[scene, block, p][2],
                             *(row.get(m) for m in METRICS), row.get("misses"), row.get("tasks"),
                             None if passed is None else p in passed])
        lines.extend([f"## {scene} · {len(blocks)} 个完整区组", "",
                      "| 指标 | default | scx_rusty | scx_lavd | rusty 改善 | lavd 改善 |",
                      "|---|---:|---:|---:|---:|---:|"])
        for metric in METRICS:
            if metric not in groups[0]["default"]:
                continue
            values = [[group[p][metric] for group in groups] for p in POLICIES]
            unit = "pp" if metric == "miss_pct" else "%"
            changes = []
            for p, series in zip(POLICIES[1:], values[1:]):
                deltas = []
                for block, d, v in zip(blocks, values[0], series):
                    change = improvement(metric, d, v)
                    paired.append([split, scene, block, metric, p, d, v, change, unit])
                    deltas.append(change)
                changes.append(f"{median(deltas):+.2f} {unit}")
            medians = [median(v) for v in values]
            if metric in ("MiB/s", "P99_us", "miss_pct"):
                chart.append((scene, metric, medians))
            raw = [f"{median(v):.3f} [{min(v):.3f}, {max(v):.3f}]" for v in values]
            lines.append("| " + " | ".join([NAMES[metric], *raw, *changes]) + " |")
        lines.append("")
    lines.extend(["## 执行顺序与约束", ""])
    if p99_limit is None:
        lines.append("未指定应用目标，保留各项原值，不生成策略标签。")
    else:
        lines.append(f"逐区组检查 P99 ≤ {p99_limit:g} µs 且超期率 ≤ {miss_limit:g}%。"
                     "混合负载只在达标者中比较吞吐。纯计算不应用前台约束。")
    lines.extend(["", "| 场景 | 区组 | 执行顺序 | 达标策略 | 达标者中吞吐最高 |",
                  "|---|---|---|---|---|"])
    lines.extend("| " + " | ".join(map(str, row)) + " |" for row in decisions)
    out.mkdir(parents=True, exist_ok=False)
    table(out / "runs.csv", ["split", "scene", "block", "order", "policy", "run_id",
                             *METRICS, "misses", "tasks", "meets_limits"], rows)
    table(out / "pairs.csv", ["split", "scene", "block", "metric", "candidate", "default",
                              "value", "improvement", "unit"], paired)
    draw(out / "comparison.svg", chart, split)
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def draw(path, chart, split):
    height = 98 + len(chart) * 136
    colors = ("#506682", "#b95723", "#007a71")
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 820 {height}" '
             f'width="820" height="{height}" font-family="sans-serif" font-size="15" fill="#18324a">',
             '<rect width="100%" height="100%" fill="#f4f7fa"/>',
             f'<text x="24" y="33" font-size="21" font-weight="bold">调度策略实测中位数 · {split}</text>',
             '<text x="24" y="61">每个指标独立刻度，横条从零开始。↑ 越高越好，↓ 越低越好。</text>']
    for i, (scene, metric, values) in enumerate(chart):
        y = 80 + i * 136
        scale = 470 / (max(values) or 1)
        parts.extend([f'<rect x="14" y="{y}" width="792" height="126" rx="8" fill="white"/>',
                      f'<text x="30" y="{y+24}" font-weight="bold">{scene} · {NAMES[metric]}</text>'])
        for j, (p, value, color) in enumerate(zip(POLICIES, values, colors)):
            top = y + 38 + 28 * j
            parts.extend([f'<text x="30" y="{top+13}">{p}</text>',
                          f'<rect x="160" y="{top}" width="{value*scale:.3f}" height="15" rx="3" fill="{color}"/>',
                          f'<text x="774" y="{top+13}" text-anchor="end">{value:.3f}</text>'])
    path.write_text("\n".join(parts + ["</svg>"]), encoding="utf-8")
