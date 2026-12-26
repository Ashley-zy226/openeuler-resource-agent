"""Recompute report tables from per-trial data. No scheduler or network access."""

import csv
import json
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent


def read(name, size):
    with (HERE / name).open(encoding="utf8") as f:
        rows = list(csv.DictReader(f))
    if len(rows) != size:
        raise ValueError(name)
    return rows


def paired(rows, field, policy, blocks):
    index = {(int(r["block"]), r[field]): r for r in rows}
    if len(index) != len(rows) or len(rows) != 3 * blocks:
        raise ValueError("Missing or repeated block/policy")
    return [(index[b, "default"], index[b, policy]) for b in range(1, blocks + 1)]


def screen():
    rows = read("screen.csv", 54)
    for profile in ("cpu2", "cpu4", "timer1", "rpc1", "pairs1", "pairs2"):
        group = [r for r in rows if r["profile"] == profile]
        if any(r["seconds"] != "15" for r in group):
            raise ValueError("Unexpected duration")
        ipc = profile in ("timer1", "rpc1")
        field = "rps" if profile.startswith("pairs") else "mib_s"
        for policy, cost in (("scx_rusty", 323), ("scx_lavd", 754)):
            pairs = paired(group, "policy", policy, 3)
            ratios = [float(c[field]) / float(d[field]) for d, c in pairs]
            if ipc:
                latency = [float(c["p99_us"]) / 1000 for _, c in pairs]
                hits = sum(
                    float(c["p99_us"]) <= 0.9 * float(d["p99_us"]) for d, c in pairs
                )
                print(
                    profile,
                    policy,
                    f"P99 {median(latency):.3f} ms",
                    f"后台最低 {100 * min(ratios):.2f}%",
                    f"主目标 {hits}/3",
                )
            else:
                gains = [100 * (r * (1 - cost / 15000) - 1) for r in ratios]
                print(
                    profile,
                    policy,
                    f"原始 {100 * (median(ratios) - 1):+.2f}%",
                    f"估算净值 {median(gains):+.2f}%",
                    f"主目标 {sum(g >= 5 for g in gains)}/3",
                )


def domain():
    rows = read("domain.csv", 9)
    for r in rows:
        counts = [int(r[f"blocks_{i}"]) for i in range(1, 5)]
        r["rate"] = sum(counts) / 240
        r["fair"] = 400 * min(counts) / sum(counts)
        if (
            abs(r["rate"] - float(r["MiB_s"])) > 1e-6
            or abs(r["fair"] - float(r["min_over_mean_pct"])) > 1e-6
        ):
            raise ValueError(r["trial"])
    for policy in ("rusty_standard", "rusty_one_domain"):
        pairs = paired(rows, "configuration", policy, 3)
        net = [100 * (c["rate"] / d["rate"] * (1 - 323 / 15000) - 1) for d, c in pairs]
        print(
            policy,
            f"估算净值 {median(net):+.2f}%",
            f"最低公平性 {min(c['fair'] for _, c in pairs):.2f}%",
        )


def sensing():
    rows = read("sensing.csv", 16)
    for key in ("guest_ctxt", "observer_ms", "delivery_ms"):
        a, d = (median(float(r[key]) for r in rows if r["arm"] == arm) for arm in "AD")
        print(key, f"{a:.2f} → {d:.2f} ({100 * (d / a - 1):+.2f}%)")


def foreground():
    for batch, size, baseline, candidate, field in (
        ("v302", 25, "shared", "v3", "p99_ms"),
        ("v402", 32, "equal", "v4", "high_p99_ms"),
    ):
        rows = read(batch + ".csv", size)
        by = {(int(r["block"]), r["mode"]): r for r in rows}
        modes = (
            {"v3", "fixed", "equal", "v2", "shared"}
            if size == 25
            else {"v3", "fixed", "equal", "v4"}
        )
        blocks = range(1, size // len(modes) + 1)
        if set(by) != {(b, m) for b in blocks for m in modes}:
            raise ValueError("Missing block or policy")

        def change(b, ref, key):
            return 100 * (float(by[b, candidate][key]) / float(by[b, ref][key]) - 1)

        gains = [-change(b, baseline, field) for b in blocks]
        print(batch, baseline, f"P99 配对降幅中位数 {median(gains):.2f}%")
        if candidate == "v3":
            print(
                f"后台吞吐变化 {median(change(b, baseline, 'mib_s') for b in blocks):+.2f}%"
            )
            continue
        controls = [by[b, candidate] for b in blocks]
        bg = [change(b, "fixed", "low_bg_mib_s") for b in blocks]
        guards = all(
            g >= -10
            and change(b, baseline, "all_bg_mib_s") >= -5
            and int(by[b, candidate]["all_misses"]) - int(by[b, baseline]["all_misses"])
            <= 3
            for b, g in zip(blocks, gains)
        )
        print(
            "stability_pass",
            sum(int(x["cycles"]) for x in controls) >= 7
            and all(x["low_entries"] == x["cleanup"] == "0" for x in controls),
        )
        print("latency_pass", sum(g >= 10 for g in gains) >= 6 and guards)
        print(
            "throughput_pass",
            sum(v > 0 for v in bg) >= 6 and median(bg) >= 1,
            f"低压后台吞吐相对 fixed {median(bg):+.2f}%",
        )
        for ref in ("fixed", "v3"):
            print(
                ref,
                f"高压 P99 降幅 {median(-change(b, ref, field) for b in blocks):+.2f}%",
            )


def multicore():
    """Recalculate paired changes from trial aggregates, not individual replies."""
    data = json.loads((HERE.parent / "results/multicore.json").read_text())
    pairs = data["formal"]
    if [p["block"] for p in pairs] != list(range(1, 6)):
        raise ValueError("Incomplete 6-vCPU pairs")
    changes = {k: [] for k in ("p99_ms", "p95_ms", "bg_mib_s")}
    for pair in pairs:
        ref, alt = pair["default"], pair["candidate"]
        if (ref["policy"], alt["policy"]) != ("default", "scx_lavd"):
            raise ValueError("Wrong policies")
        for row in (ref, alt):
            if not row["clock_ok"] or row["requests"] != 12000 or row["scenario"] != "pipe_rpc":
                raise ValueError("Invalid 6-vCPU trial")
        for key, values in changes.items():
            delta = 100 * (alt[key] / ref[key] - 1)
            values.append(delta if key == "bg_mib_s" else -delta)
    summary = dict(
        blocks=len(pairs),
        positive_blocks=sum(d >= 15 for d in changes["p99_ms"]),
        median_p99_drop_pct=round(median(changes["p99_ms"]), 2),
        median_p95_drop_pct=round(median(changes["p95_ms"]), 2),
        median_bg_change_pct=round(median(changes["bg_mib_s"]), 2),
    )
    if summary != data["summary"]:
        raise ValueError("6-vCPU summary mismatch")
    print("6 vCPU pipe_rpc", summary)
    for policy in ("default", "candidate"):
        misses = sum(p[policy]["misses_5ms"] for p in pairs)
        total = sum(p[policy]["requests"] for p in pairs)
        print(pairs[0][policy]["policy"], f">5 ms: {misses}/{total} ({misses / total:.2%})")


if __name__ == "__main__":
    screen()
    domain()
    sensing()
    foreground()
    multicore()
