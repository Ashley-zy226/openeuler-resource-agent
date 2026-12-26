"""IPC screening and read-only multi-objective policy planning."""

import csv
import hashlib
import io
import math
import re
from pathlib import Path
from statistics import median

from agent.llm.provider import strict_json
from agent.switch_cost.model import check

POLICIES = ("scx_rusty", "scx_lavd")
PROFILES = ("timer1", "rpc1")
HORIZONS = (5, 15, 30, 60)
SCHEDULE = Path(__file__).parent / "data/schedule-ipc.csv"
SCHEDULE_SHA = "dba8d4be9661bd40fd9d1386e5722e4716f9d86530d7b9b77aa660a1c8d6f670"
KIT = "b5d9ee8c03c9c4666df59b1fca857d3c35761fc27be89721bdf43f94336478c1"
ANCHOR = "ff0aa6a77a8c45e9dfc4e4060b58068d9590fcc78d9d560a36942d5ea65ba036"
LIMITS = {
    "min_p99_drop_pct": 10,
    "max_p99_us": 5000,
    "max_miss_pct": 1,
    "min_background_pct": 98,
    "min_hits": 2,
    "max_cost_pct": 10,
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def schedule():
    raw = SCHEDULE.read_bytes()
    check(sha(raw) == SCHEDULE_SHA, "Unexpected IPC schedule")
    return [
        {
            k: int(v) if k in ("trial", "seconds", "block", "position") else v
            for k, v in r.items()
        }
        for r in csv.DictReader(io.StringIO(raw.decode()))
    ]


def demo():
    """Deliberate trade-offs, no measured performance claims."""
    rows = schedule()
    for r in rows:
        policy = r["policy"]
        timer = r["profile"] == "timer1"
        i = r["block"] - 1
        p99, miss, bg, load, restore = 1000, 0.5, 1000, 0, 0
        if policy == "scx_rusty":
            p99, miss, bg, load, restore = 850, 0.3, 995, 300, 100
            if not timer and i == 1:
                bg = 970
        elif policy == "scx_lavd":
            p99, miss, bg, load, restore = 710, 0.2, 990, 450, 1400 + i * 100
            if not timer and i == 2:
                p99, miss = 6100, 1.2
        r.update(
            tasks=3000,
            p99_us=p99,
            miss_pct=miss,
            mib_s=bg,
            load_ms=load,
            restore_ms=restore,
        )
    return rows


def validate(rows):
    expected = schedule()
    check(len(rows) == len(expected) == 18, "Expected all 18 IPC trials")
    for row, template in zip(rows, expected):
        check(
            all(row[k] == v and type(row[k]) is type(v) for k, v in template.items())
            and row["tasks"] == 3000,
            "IPC schedule or task count mismatch",
        )
        for k in ("p99_us", "mib_s", "miss_pct", "load_ms", "restore_ms"):
            v = row[k]
            check(
                type(v) in (int, float) and math.isfinite(v) and v >= 0,
                "Invalid IPC metric: " + k,
            )
        check(
            row["mib_s"] > 0 and row["p99_us"] > 0 and row["miss_pct"] <= 100,
            "Metric range",
        )
        check(
            (row["p99_us"] > 5000) == (row["miss_pct"] > 1)
            and math.isclose(
                row["miss_pct"] * 30, round(row["miss_pct"] * 30), abs_tol=1e-7
            ),
            "Inconsistent 3000-task tail",
        )
        check(
            all(
                type(row[k]) is int
                and (row[k] == 0 if row["policy"] == "default" else row[k] > 0)
                for k in ("load_ms", "restore_ms")
            ),
            "Unusable switch cost",
        )


def evaluate(rows, profile, horizon):
    validate(rows)
    check(
        profile in PROFILES and type(horizon) is int and horizon in HORIZONS,
        "Unexpected IPC context",
    )
    data = {(r["block"], r["policy"]): r for r in rows if r["profile"] == profile}
    scores = {}
    for policy in POLICIES:
        pairs = []
        for b in (1, 2, 3):
            base, c = data[b, "default"], data[b, policy]
            drop = 100 * (1 - c["p99_us"] / base["p99_us"])
            ratio = c["mib_s"] / base["mib_s"]
            guards = []
            if c["p99_us"] > LIMITS["max_p99_us"]:
                guards.append("p99")
            if c["miss_pct"] > LIMITS["max_miss_pct"]:
                guards.append("miss_rate")
            if ratio < LIMITS["min_background_pct"] / 100 - 1e-12:
                guards.append("background")
            pairs.append(
                {
                    "block": b,
                    "baseline_trial": base["trial"],
                    "trial": c["trial"],
                    "default_p99_us": base["p99_us"],
                    "p99_us": c["p99_us"],
                    "drop_pct": drop,
                    "hit": drop >= LIMITS["min_p99_drop_pct"] - 1e-9,
                    "miss_pct": c["miss_pct"],
                    "background_pct": 100 * ratio,
                    "load_ms": c["load_ms"],
                    "restore_ms": c["restore_ms"],
                    "guards": guards,
                }
            )
        hits = sum(p["hit"] for p in pairs)
        reasons = sorted({g for p in pairs for g in p["guards"]})
        if hits < LIMITS["min_hits"]:
            reasons.append("hits")
        passed = not reasons
        cost = max(p["load_ms"] + p["restore_ms"] for p in pairs)
        share = 100 * cost / (1000 * horizon)
        if share > LIMITS["max_cost_pct"]:
            reasons.append("cost")
        scores[policy] = {
            "pairs": pairs,
            "hits": hits,
            "screen_pass": passed,
            "median_drop_pct": median(p["drop_pct"] for p in pairs),
            "worst_p99_us": max(p["p99_us"] for p in pairs),
            "worst_miss_pct": max(p["miss_pct"] for p in pairs),
            "min_background_pct": min(p["background_pct"] for p in pairs),
            "max_roundtrip_ms": cost,
            "cost_share_pct": share,
            "reasons": reasons,
        }

    def rank(policy):
        s = scores[policy]
        return (
            -s["median_drop_pct"],
            s["worst_miss_pct"],
            -s["min_background_pct"],
            s["max_roundtrip_ms"],
            policy,
        )

    target = min(
        (p for p in POLICIES if not scores[p]["reasons"]), key=rank, default="default"
    )
    return {
        "profile": profile,
        "horizon_s": horizon,
        "limits": dict(LIMITS),
        "scores": scores,
        "allowed": target,
    }


def load_review(folder, expected):
    """Read two digest-bound files from B's receive output, never execute incoming code."""
    raw = (folder / "SHA256SUMS").read_bytes()
    check(
        expected and sha(raw) == expected,
        "Need independently checked SHA256SUMS digest",
    )
    entries = {}
    for line in raw.decode().splitlines():
        digest, name = line.split("  ", 1)
        check(
            name not in entries and re.fullmatch("[0-9a-f]{64}", digest),
            "Invalid manifest",
        )
        entries[name] = digest

    def load(name):
        file = folder / name
        check(
            not file.is_symlink() and file.stat().st_size <= 4_000_000,
            "Unexpected review file",
        )
        data = file.read_bytes()
        check(sha(data) == entries[name], "Changed " + name)
        return strict_json(data)

    acc, doc = load("acceptance.json"), load("review.json")
    required = {
        "measurement": "PASS",
        "host": "PASS",
        "trials": 18,
        "workers": 45,
        "requests": 24,
        "receipt_files": 55,
        "trial_step_logs": 54,
        "foreground_requests": 54000,
        "start_enable_seq": 80,
        "kit_manifest_sha256": KIT,
        "anchor_sha256": ANCHOR,
    }
    check(
        all(acc[k] == v for k, v in required.items())
        and acc["automatic_scheduling"] is False
        and acc["confirm_authorized"] is False
        and all(
            re.fullmatch("[0-9a-f]{64}", acc[k])
            for k in ("archive_sha256", "host_sha256")
        )
        and [(g["first"], g["last"]) for g in acc["groups"]]
        == [(i, i + 2) for i in range(1, 19, 3)],
        "Missing IPC v1.1 B-side acceptance",
    )
    k = acc["last_kernel"]
    check(
        k["enable_seq"] == 92
        and k["state"] == "disabled"
        and k["pid"] is None
        and k["ops"] is None
        and k["boot"] == doc["environment"]["boot"]
        and all(d["stage"] == "ipc" and d["phase"] == "screen" for d in (acc, doc)),
        "IPC state mismatch",
    )
    rows = doc["trials"]
    verdicts = {(d["profile"], d["policy"]): d for d in doc["decisions"]}
    check(len(verdicts) == len(doc["decisions"]) == 4, "Missing IPC verdicts")
    for profile in PROFILES:
        for policy, s in evaluate(rows, profile, 15)["scores"].items():
            d = verdicts[profile, policy]
            check(
                d["hits"] == s["hits"]
                and d["total"] == 3
                and d["needed"] == 2
                and math.isclose(d["median_pct"], s["median_drop_pct"], abs_tol=1e-9)
                and d["verdict"] == ("screen_pass" if s["screen_pass"] else "failed"),
                "Screen verdict mismatch",
            )
    return rows


def context(folder=None, digest=None):
    check(
        (folder is None) == (digest is None),
        "Use --ipc-review with --sha256 of SHA256SUMS",
    )
    return (load_review(folder, digest) if folder is not None else demo(), digest)
