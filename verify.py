"""Offline submission check. Runs no live scheduler or remote inference."""

import csv
import gzip
import hashlib
import json
import math
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def check(ok, label):
    if not ok:
        raise ValueError(label)


def verify_trials(version, total):
    with (ROOT / f"docs/v{version}.csv").open(encoding="utf-8") as f:
        table = list(csv.DictReader(f))
    check(len(table) == total, version)
    with gzip.open(ROOT / f"results/v{version}-tasks.jsonl.gz", "rt") as stream:
        for n, (line, row) in enumerate(zip(stream, table, strict=True), 1):
            trial = json.loads(line)
            tag = f"v{version} trial {n}"
            check(
                int(row["trial"]) == trial["trial"] == n
                and int(row["block"]) == trial["block"]
                and row["mode"] == trial["mode"],
                tag,
            )
            tasks, counts = trial["tasks"], trial["counts"]
            check(len(tasks) == 3000 and len(counts) == 8, tag)
            check(
                all(
                    i * 5_000_000 == due <= begin <= end
                    for i, (due, begin, end) in enumerate(tasks)
                ),
                tag,
            )
            check(
                all(type(x) is int and x >= 0 for worker in counts for x in worker), tag
            )
            delays = [end - due for due, _, end in tasks]

            def compare(prefix, samples, rate):
                p99 = sorted(samples)[math.ceil(0.99 * len(samples)) - 1] / 1e6
                check(
                    math.isclose(float(row[prefix + "p99_ms"]), p99, abs_tol=1e-6),
                    tag + " P99",
                )
                check(
                    int(row[prefix + "misses"]) == sum(x > 5_000_000 for x in samples),
                    tag + " misses",
                )
                field = prefix + "bg_mib_s" if prefix else "mib_s"
                check(
                    math.isclose(float(row[field]), rate, abs_tol=1e-6),
                    tag + " throughput",
                )

            if version == 302:
                start, length = trial["overload"]
                check(
                    0 <= start < start + length <= 3000
                    and int(row["requests"]) == length,
                    tag,
                )
                compare(
                    "",
                    delays[start : start + length],
                    sum(map(sum, counts)) * 200 / (16 * length),
                )
            else:
                check(all(len(c) == 15 for c in counts), tag)
                high = {3, 4, 5, 9, 10, 11}
                full = set(range(15))
                for name, seconds in (
                    ("all", full),
                    ("high", high),
                    ("low", full - high),
                ):
                    samples = [x for i, x in enumerate(delays) if i // 200 in seconds]
                    rate = sum(c[i] for c in counts for i in seconds) / (
                        16 * len(seconds)
                    )
                    compare(name + "_", samples, rate)
    print(f"V{version} checked {total} trials / {3000 * total} requests", flush=True)


def run(folder, *args):
    subprocess.run([sys.executable, "-EsB", *args], cwd=ROOT / folder, check=True)


if __name__ == "__main__":
    check(sys.version_info >= (3, 11), "Python 3.11+ required")
    for line in (ROOT / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        check(hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == digest, name)
    verify_trials(302, 25)
    verify_trials(402, 32)
    run(".", "docs/review.py")
    run(".", "-m", "agent.recordings")
    run(".", "-m", "agent", "ablation")
    for folder in (".", "live", "scx"):
        run(folder, "-m", "unittest", "discover", "-s", "tests", "-q")
    run(
        "scheduler/r2",
        "-m",
        "unittest",
        "-q",
        "test_mock",
        "check_rejections",
        "check_admission",
    )
    for dataset in ("block", "integration"):
        run(".", "-m", "agent", "loop", "--dataset", dataset)
    print("PASS: offline checks only. Performance targets are reported separately.")
