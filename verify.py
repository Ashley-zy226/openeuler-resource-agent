"""Offline submission check. Runs no live scheduler or remote inference."""

import argparse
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
    """从计划发布时间起算延迟，排队与唤醒等待都计入 P99。每个后台计数代表 64 KiB。"""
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

            # 每秒发布 200 个请求，16 个后台工作块为 1 MiB。V3 只计指定过载段。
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
                # V4 高压段 [3, 6) 与 [9, 12) 秒按原始请求合并，不能平均窗口 P99。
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


def verify_manifest():
    """核对提交清单。仅读取发布文件，允许本地存在新生成的导出报告。"""
    files = (ROOT / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    check(files, "文件清单为空")
    for line in files:
        digest, name = line.split("  ", 1)
        path = ROOT / name
        check(path.is_file(), f"缺少 {name}，请完整解压仓库")
        check(
            hashlib.sha256(path.read_bytes()).hexdigest() == digest,
            f"{name} 与提交清单不一致，请在未修改的副本中复核",
        )
    print(f"文件校验通过 · {len(files)} 项", flush=True)


def walkthrough():
    """Use the same archived inputs and decision code as the offline dashboard."""
    from agent.integration import closed_loop
    from agent.recordings import recordings
    from agent.risk import compare_rpc, compare_v4

    formal = compare_v4("block")
    print(
        f"双核正式批 · V4 对 equal · {formal['wins']}/{formal['n']} 组改善 · "
        f"高压 P99 配对降幅中位数 {formal['median_drop']:.2f}% · "
        f"最差后台吞吐损失 {formal['worst_loss']:.2f}%"
    )
    for name, record in recordings().items():
        decision = record["decision"]
        check(record["execution"] is False and decision["execution"] is False, name)
        print(
            f"{name} · {len(record['evidence'])} 项证据 · {decision['action']} · {decision['rationale']}"
        )

    # 复算全部窗口，触发生成器末尾的中立权重与在途请求检查。
    windows = list(closed_loop("block", 2))
    print(f"正式批第 2 组 · {len(windows)} 窗历史模拟 · 仅列权重变化")
    for row in windows:
        receipt = row["receipt"]
        if receipt["changed"]:
            print(
                f"  第 {row['window']} 窗  {row['intent']['reason']}  {receipt['old']} → {receipt['actual']}"
            )
    rpc = compare_rpc()
    print(
        f"独立六核 RPC · LAVD 对 default · {rpc['hits']}/{rpc['n']} 组 P99 降幅达到 15%"
    )
    print("PASS · 快速离线核验完成。未调用在线模型，未修改内核。")


def main():
    parser = argparse.ArgumentParser(
        description="EulerScope 离线核验", allow_abbrev=False
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="复算两份规划、典型调权和六核结果，跳过完整测试",
    )
    args = parser.parse_args()
    check(sys.version_info >= (3, 11), "Python 3.11+ required")
    verify_manifest()
    if args.quick:
        walkthrough()
        return
    print("[1/4] 逐请求复算与性能目标", flush=True)
    verify_trials(302, 25)
    verify_trials(402, 32)
    run(".", "docs/review.py")
    print("[2/4] DeepSeek 离线证据与策略消融", flush=True)
    run(".", "-m", "agent.recordings")
    run(".", "-m", "agent", "ablation")
    print("[3/4] 主程序、Linux 执行器、scx 及 R2 测试", flush=True)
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
    print("[4/4] 正式与联调批次独立回放", flush=True)
    for dataset in ("block", "integration"):
        run(".", "-m", "agent", "loop", "--dataset", dataset)
    print("PASS: offline checks only. Performance targets are reported separately.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"核验失败 · {exc}")
