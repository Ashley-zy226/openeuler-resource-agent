"""Preflight, original A-side oracle, and independent block accounting."""

import json
import subprocess
import sys
import time
from pathlib import Path as P
from statistics import median

from preflight import require, sha, status, verify
from review import check_trial, read, transitions

ORDERS = (("equal", "v4"), ("v4", "equal"), ("v4", "equal"), ("equal", "v4"))
journal = P("/run/eulerscope-v402.jsonl")


def save(path, data):
    with open(path, "x") as f:
        json.dump(data, f, indent=2)
    print(json.dumps(data))


def prepare():
    cli = P("/root/three-cli-r2/resourcectl")
    require(
        sha(cli) == "6ca7c00ef62bb9f3a22c6085e5b4431d37aba1dd8ae934a5484a070a4ed381ed"
        and sha(cli.with_name("request_snapshot.py"))
        == "7c780b8bd7f750034fe0f869b90b7d1f147c28bf1a0ec852eea1478f9f656239",
        "R2 fingerprint",
    )
    original = json.loads(
        subprocess.check_output([str(cli), "sched", "status"], timeout=5)
    )
    save(
        "machine.json",
        {
            "cli": str(cli),
            "boot": P("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "seq": int(P("/sys/kernel/sched_ext/enable_seq").read_text()),
            "request_id": (original["last_switch_result"] or {}).get("request_id"),
        },
    )
    s = status()
    require(
        s["last_switch_result"] == original["last_switch_result"], "unstable snapshot"
    )
    if journal.exists() and journal.stat().st_size:
        require(
            json.loads(journal.read_text().splitlines()[-1])["event"] == "closed",
            "unresolved previous session",
        )
    import probe

    require(probe.lib is not None, "libbpf")
    save(
        "ready.json",
        {
            "checks": "PASS",
            "start_authorized": False,
            "status": s,
            "manifest": sha("SHA256SUMS"),
            "machine": sha("machine.json"),
            "probe": sha("wait.bpf.o"),
        },
    )


def check():
    ready = read(P("ready.json"))
    require(
        ready["manifest"] == sha("SHA256SUMS")
        and ready["machine"] == sha("machine.json")
        and ready["probe"] == sha("wait.bpf.o"),
        "changed files",
    )
    s = status()
    require(
        s["last_switch_result"] == ready["status"]["last_switch_result"],
        "changed snapshot",
    )
    a = time.monotonic_ns()
    b = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
    time.sleep(2)
    mono = time.monotonic_ns() - a
    raw = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW) - b
    ppm = (mono / raw - 1) * 1e6
    require(abs(ppm) <= 1000, "clock drift")
    return {
        "status": s,
        "ppm": ppm,
        "seq": read(P("machine.json"))["seq"],
        "journal_bytes": journal.stat().st_size if journal.exists() else 0,
    }


def inspect(k, rows):
    base = P("formal")
    result = {}
    for n, mode in enumerate(ORDERS[k - 1], 2 * k - 1):
        d = base / f"{n:02}-{mode}"
        r = check_trial(d, n, mode)
        result[mode] = r["metrics"]
        if mode == "v4":
            ticks = read(d / "ticks.json")
            control = transitions(
                [(v["i"], v["reason"]) for v in ticks if v["before"] != v["after"]],
                r["cleanup"],
            )
            writes = (
                [json.loads(x) for x in (d / "weights.jsonl").read_text().splitlines()]
                if (d / "weights.jsonl").exists()
                else []
            )
            require(
                [v["event"] for v in rows]
                == ["opened"] + ["intent", "verified"] * len(writes) + ["closed"],
                "journal sequence",
            )
            require(
                len({v["session"] for v in rows})
                == len({v["scope"] for v in rows})
                == 1,
                "session drift",
            )
            require(
                len({v["request_id"] for v in writes}) == len(writes),
                "duplicate request",
            )
            for a, b, w in zip(rows[1::2], rows[2::2], writes):
                require(
                    a["request_id"] == b["request_id"] == w["request_id"]
                    and a["new"] == b["weight"] == w["new"]
                    and a["old"] == w["old"]
                    and b["verified_ns"] == w["verified_ns"],
                    "receipt mismatch",
                )
    return {
        "block": k,
        "order": ORDERS[k - 1],
        "metrics": result,
        "control": control,
        "high_p99_drop_pct": 100
        * (1 - result["v4"]["high"]["p99_ms"] / result["equal"]["high"]["p99_ms"]),
        "low_bg_change_pct": 100
        * (result["v4"]["low"]["bg_mib_s"] / result["equal"]["low"]["bg_mib_s"] - 1),
        "cycles_ok": bool(control["two_cycles"] and not control["low_entries"]),
    }


def main():
    require(
        sys.flags.optimize == 0 and sys.version_info[:2] == (3, 11),
        "use Python 3.11 without -O",
    )
    verify()
    action = sys.argv[1]
    if action == "ready":
        return prepare()
    k = int(sys.argv[2])
    require(k in range(1, 5), "block")
    if action == "before":
        for j in range(1, k):
            require(read(P(f"result-{j}.json"))["cycles_ok"], "previous block")
        save(f"before-{k}.json", check())
    elif action == "after":
        save(f"after-{k}.json", check())
        require(
            read(P(f"formal/block{k}.json"))["last_switch_result"]
            == read(P("ready.json"))["status"]["last_switch_result"],
            "block snapshot",
        )
        rows = [json.loads(x) for x in P(f"journal-{k}.jsonl").read_text().splitlines()]
        result = inspect(k, rows)
        save(f"result-{k}.json", result)
        require(result["cycles_ok"], "STOP: incomplete protection or recovery")
        if k == 4:
            values = [read(P(f"result-{i}.json")) for i in range(1, 5)]
            save(
                "summary.json",
                {
                    key: median(v[key] for v in values)
                    for key in ("high_p99_drop_pct", "low_bg_change_pct")
                },
            )
    elif action == "collect":
        offset = read(P(f"before-{k}.json"))["journal_bytes"]
        with open(f"journal-{k}.jsonl", "xb") as f:
            if journal.exists():
                f.write(journal.read_bytes()[offset:])
    else:
        raise ValueError(action)


if __name__ == "__main__":
    main()
