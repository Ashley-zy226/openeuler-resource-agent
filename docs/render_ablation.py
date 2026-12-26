"""Draw figures 11–13 with the report's shared typography, after offline verification."""

import json
import subprocess
import sys
from pathlib import Path

from render_final import (
    BLUE,
    GREEN,
    GRID,
    INK,
    MUTED,
    ORANGE,
    PALE,
    RED,
    heading,
    label,
    line,
    rect,
    save,
    start,
)

ROOT = Path(__file__).resolve().parents[1]
COLS = ("full", "no_support")
NAMES = {"full": "完整规则", "no_support": "去掉样本门槛"}


def pct(x):
    return f"{x:.2f}%".replace("-", "−")


def dot(x, y, color, radius=7):
    rect(x - radius, y - radius, 2 * radius, 2 * radius, color, r=radius)


def choices(batch):
    data = batch["budgets"]["5"]
    start(
        11,
        "等待五组证据，牺牲了多少延迟收益？",
        "双核正式批  ·  高压 P99 对比等权分组  ·  后台吞吐损失上限 5%  ·  按原区组顺序离线复盘",
        700,
    )
    label(36, 183, "选择方案", 23, MUTED, "l")
    label(423, 183, "各组采用的策略", 23, MUTED)
    label(714, 183, "采用 V4", 22, MUTED)
    label(985, 183, "八组 P99 降幅均值", 23, MUTED)
    for i, pair in enumerate(batch["pairs"]):
        label(239 + i * 53, 228, str(pair["block"]), 22, MUTED)
    bar = 794
    for v in range(0, 31, 10):
        x = bar + v * 8.5
        label(x, 228, str(v) + "%", 19, MUTED)
        line([(x, 255), (x, 535)], GRID, 1)
    for j, (key, name) in enumerate(
        [
            ("always", "始终采用 V4"),
            ("last", "上一组改善即选"),
            ("no_support", NAMES["no_support"]),
            ("full", NAMES["full"]),
            ("base", "始终等权"),
        ]
    ):
        r = data[key]
        y = 282 + 57 * j
        color = GREEN if key == "full" else BLUE if key != "base" else MUTED
        label(36, y, name, 22, INK, "l", key == "full", 170)
        for i, item in enumerate(r["trace"]):
            x = 239 + i * 53
            rect(x - 23, y - 18, 46, 36, color if item["take"] else PALE[INK], r=6)
            label(
                x,
                y,
                "V4" if item["take"] else "等",
                18,
                "white" if item["take"] else MUTED,
                bold=item["take"],
            )
        label(714, y, f"{r['taken']}/8", 23, color, bold=True)
        if r["mean_drop"] > 0:
            rect(bar, y - 10, r["mean_drop"] * 8.5, 20, color, r=3)
        else:
            dot(bar, y, color, 4)
        label(1163, y, pct(r["mean_drop"]), 24, color, "r", True)
    line([(32, 556), (1168, 556)])
    rect(32, 581, 1136, 86, PALE[GREEN])
    delta = data["no_support"]["mean_drop"] - data["full"]["mean_drop"]
    extra = [
        p["block"]
        for p, q in zip(data["no_support"]["trace"], data["full"]["trace"], strict=True)
        if p["take"] and not q["take"]
    ]
    assert extra == [5]
    label(
        56,
        609,
        f"去掉样本门槛后，仅第 5 组改用 V4，八组平均降幅增加 {delta:.2f} 个百分点。",
        24,
        GREEN,
        "l",
        True,
        1086,
    )
    label(
        56,
        644,
        "“等”表示保持等权，该组降幅按 0% 计入均值。色块表示策略选择，不表示该组一定获益。",
        21,
        MUTED,
        "l",
        width=1086,
    )
    save("ablation-choices")


def budget(batch):
    start(
        12,
        "收紧吞吐预算后，第 7 组仍然超限",
        "双核正式批  ·  每组均比较 V4 与等权分组的高压后台吞吐  ·  正值表示损失，负值表示吞吐增加",
        759,
    )
    heading(181, "候选 V4 的实际吞吐损失", "柱形包含未被规则选中的配对测量", INK)

    def xcol(i):
        return 265 + 116 * i

    def yval(v):
        return 314 - v * 34

    for v in (2, 0, -2, -4, -6):
        y = yval(v)
        line([(207, y), (1140, y)], MUTED if v == 0 else GRID, 2 if v == 0 else 1)
        label(182, y, f"{v}%".replace("-", "−"), 20, MUTED, "r")
    y = yval(1)
    for x in range(207, 1133, 16):
        line([(x, y), (x + 9, y)], ORANGE, 2)
    label(182, y, "上限 1%", 21, ORANGE, "r", True)
    for i, pair in enumerate(batch["pairs"]):
        loss = pair["loss"]
        x = xcol(i)
        color = RED if loss > 1 else BLUE
        rect(x - 29, min(yval(loss), yval(0)), 58, abs(loss) * 34, color, r=1)
        label_y = yval(loss) + (-19 if loss >= 0 else 19)
        rect(x - 44, label_y - 13, 88, 26, "white", r=2)
        label(x, label_y, pct(loss), 21, color, bold=True)
        label(x, 550, f"第 {i + 1} 组", 19, MUTED)
    for j, (method, name) in enumerate(
        [("no_budget", "去掉预算限制"), ("full", "完整规则")]
    ):
        y = 593 + 50 * j
        label(36, y, name, 22, INK, "l", True)
        for i, item in enumerate(batch["budgets"]["1"][method]["trace"]):
            color = RED if item["loss"] > 1 else GREEN if item["take"] else INK
            rect(xcol(i) - 54, y - 20, 108, 40, PALE[color], r=7)
            caption = (
                "V4 超限" if item["loss"] > 1 else "V4" if item["take"] else "等权"
            )
            label(
                xcol(i),
                y,
                caption,
                20,
                color if item["take"] else MUTED,
                bold=item["take"],
            )
    line([(32, 687), (1168, 687)])
    label(
        34,
        719,
        "前六组没有越过 1% 上限。第 7 组结果揭示后，完整规则才在第 8 组改选等权。",
        23,
        INK,
        "l",
        True,
        1130,
    )
    save("ablation-budget")


def sensitivity(scenes):
    start(
        13,
        "改变区组顺序，样本门槛的作用有多大？",
        "保持每组内两种策略的配对关系，枚举组间顺序。所有排列均复用历史记录。",
        855,
    )
    heading(
        183,
        "双核正式批的 P99 降幅均值",
        "5% 预算  ·  横线为最小至最大值，圆点为中位数",
        INK,
    )

    def xpos(v):
        return 271 + v * 27

    for v in range(0, 31, 5):
        x = xpos(v)
        line([(x, 218), (x, 364)], GRID, 1)
        label(x, 389, f"{v}%", 19, MUTED)
    for j, method in enumerate(COLS):
        r = scenes["block"]["sensitivity"]["5"][method]
        c = (GREEN, BLUE)[j]
        y = 249 + j * 85
        label(36, y, NAMES[method], 23, c, "l", True)
        lo, mid, hi = [r[k] for k in ("min_mean", "median_mean", "max_mean")]
        a, b = xpos(lo), xpos(hi)
        line([(a, y), (b, y)], c, 5)
        for x in (a, b):
            line([(x, y - 9), (x, y + 9)], c, 3)
        label(a - 11, y, pct(lo), 20, MUTED, "r")
        label(b + 11, y, pct(hi), 20, MUTED, "l")
        dot(xpos(mid), y, c, 9)
        label(xpos(mid), y - 25, pct(mid), 21, c, bold=True)
    line([(32, 425), (1168, 425)])
    heading(
        466, "发生风险事件的排列占比", "每种排列至多计一次  ·  分母为该批全部排列", INK
    )
    for i, (scene, budget, title) in enumerate(
        [
            ("block", "1", "双核正式批  ·  1% 预算"),
            ("rpc6", "5", "六核 RPC  ·  5% 预算"),
        ]
    ):
        x = 32 + i * 577
        rect(x, 506, 559, 218, "#F6F9FC", r=12)
        label(x + 22, 540, title, 24, INK, "l", True)
        for j, method in enumerate(COLS):
            r = scenes[scene]["sensitivity"][budget][method]
            c = (GREEN, BLUE)[j]
            y = 586 + 66 * j
            count, total = r["unsafe_orders"], r["orders"]
            label(x + 22, y, NAMES[method], 20, c, "l", True)
            label(x + 399, y, f"{count:,} / {total:,}", 20, MUTED, "r")
            label(x + 536, y, pct(100 * count / total), 23, c, "r", True)
            rect(x + 22, y + 19, 514, 12, "#DBE5ED", r=5)
            if count:
                rect(x + 22, y + 19, 514 * count / total, 12, c, r=5)
    label(
        34,
        767,
        "风险事件指至少一组 P99 退化超过 5% 或后台吞吐损失超预算。上、下两图使用的预算见各自标注。",
        21,
        INK,
        "l",
        width=1136,
    )
    label(
        34,
        808,
        "双核共 40,320 种排列，六核共 120 种排列。占比描述顺序敏感性，不能推算线上失效概率。",
        21,
        MUTED,
        "l",
        width=1136,
    )
    save("ablation-order")


if __name__ == "__main__":
    subprocess.run(
        [sys.executable, "-EsB", "-m", "agent", "ablation"],
        cwd=ROOT,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    data = json.loads((ROOT / "results/ablation.json").read_bytes())["scenes"]
    choices(data["block"])
    budget(data["block"])
    sensitivity(data)
