"""Keep the original two-policy table and chart for previously archived trials."""

import csv
from statistics import median


def write_report(runs, split, out):
    rows = []
    chart = []
    lines = [f"# 固定调度器对照 · {split}", "",
             "各组列为中位数 [最小值, 最大值]。改善率取逐轮配对改善率的中位数，正值代表改善。",
             "试跑和训练数据只用于校准。评测样本仍需检查波动及复现性。", "",
             "| 场景 | 指标 | 配对数 | default | scx_rusty | 改善率 |",
             "|---|---|---:|---|---|---:|"]
    for scene in sorted({k[0] for k in runs}):
        blocks = sorted({k[1] for k in runs if k[0] == scene})
        if split == "eval" and len(blocks) < 5:
            raise ValueError("Need at least five pairs per evaluation scene")
        pairs = []
        for block in blocks:
            group = [runs.get((scene, block, policy)) for policy in ("default", "scx_rusty")]
            if not all(group):
                raise ValueError(f"Unpaired trial: {scene} block {block}")
            pairs.append(group)
        for metric in pairs[0][0]:
            base, alt, changes = [], [], []
            for block, (d, r) in zip(blocks, pairs):
                a, b = d[metric], r[metric]
                delta = 100 * (b - a) / a * (1 if metric == "MiB/s" else -1)
                base.append(a)
                alt.append(b)
                changes.append(delta)
                rows.append([split, scene, block, metric, a, b, delta])

            def summary(v):
                return f"{median(v):.2f} [{min(v):.2f}, {max(v):.2f}]"

            chart.append((scene, metric, median(changes)))
            lines.append(f"| {scene} | {metric} | {len(blocks)} | {summary(base)} | "
                         f"{summary(alt)} | {median(changes):+.2f}% |")
    out.mkdir(parents=True, exist_ok=False)
    with (out / "pairs.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["split", "scene", "block", "metric", "default", "scx_rusty", "improvement_pct"])
        writer.writerows(rows)
    draw(out / "changes.svg", chart, split)
    lines.extend(["", "![逐轮配对改善率中位数](changes.svg)"])
    (out / "report.md").write_text("\n".join(lines) + "\n")
    print(out / "report.md")


def draw(path, chart, split):
    height = 100 + 48 * len(chart)
    scale = 180 / max(1, max(abs(value) for _, _, value in chart))
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="760" height="{height}" '
        'font-family="sans-serif" font-size="15" fill="#17304a">',
        '<rect width="100%" height="100%" fill="#fafbfe"/>',
        f'<text x="22" y="30" font-weight="bold">scx_rusty vs default · {split} · median paired change</text>',
        '<text x="240" y="60">Regression</text><text x="530" y="60">Improvement</text>',
        f'<path d="M420 65 V{height-18}" stroke="#6f8192"/>']
    for i, (scene, metric, value) in enumerate(chart):
        y = 82 + 48 * i
        delta = value * scale
        color = "#147a66" if value >= 0 else "#b24332"
        parts.extend([f'<text x="22" y="{y+5}">{scene} · {metric}</text>',
                      f'<rect x="{420+min(0,delta)}" y="{y-10}" width="{abs(delta)}" '
                      f'height="20" rx="3" fill="{color}"/>',
                      f'<text x="730" text-anchor="end" y="{y+5}" fill="{color}">{value:+.2f}%</text>'])
    path.write_text("\n".join(parts + ["</svg>"]))
