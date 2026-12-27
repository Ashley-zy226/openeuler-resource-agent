"""EulerScope CLI. Only the live subcommand can request a kernel change."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from skills.latency import LatencyProtectionSkill, SafetySkill
from tools.ports import MemoryWeight, status

from .contracts import Window
from .integration import BLOCKS, ROOT, WINDOWS, audit, closed_loop, run, verify
from .runtime import Agent


def replay(k, dataset="block"):
    """Reproduce the recorded Skill decisions on an in-memory weight port."""
    if (
        dataset not in BLOCKS
        or type(k) is not int
        or k not in range(1, BLOCKS[dataset] + 1)
    ):
        raise ValueError("dataset or block")
    agent = Agent(MemoryWeight(), [SafetySkill(), LatencyProtectionSkill()])
    path = ROOT / "data" / f"{dataset}{k}.jsonl"
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    if len(rows) != WINDOWS:
        raise ValueError("incomplete block")
    try:
        for row in rows:
            window = Window(
                row["i"],
                row["busy"],
                tuple(row["waits"]),
                tuple(row["latencies"]),
                observe_only=row["i"] == WINDOWS,
            )
            intent, receipt = agent.step(window)
            observed = (intent.reason, receipt.old == 1000, receipt.actual == 1000)
            if observed != (row["reason"], row["before"], row["after"]):
                raise ValueError((k, window.i, "V4 mismatch"))
            yield dict(
                schema="5.0",
                dataset=dataset,
                mode="replay",
                block=k,
                window=window.i,
                busy=window.busy,
                intent=asdict(intent),
                receipt=asdict(receipt),
            )
    finally:
        agent.restore()


def parser():
    cli = argparse.ArgumentParser(
        prog="python3 -m agent",
        allow_abbrev=False,
        epilog="多工具规划 copilot · 单次目标解析 plan · 离线消融 ablation。各入口支持 --help。",
    )
    commands = cli.add_subparsers(dest="command", required=True)
    for name, help_text in (("replay", "内存回放"), ("loop", "复算历史闭环")):
        sub = commands.add_parser(name, allow_abbrev=False, help=help_text)
        sub.add_argument("--dataset", choices=BLOCKS, default="block")
        sub.add_argument("--block", type=int)
        sub.add_argument("--events", type=Path, help="新建 JSONL 事件记录")
    for name, help_text in (
        ("studio", "本地规划控制台"),
        ("watch", "只读监控实验日志"),
    ):
        sub = commands.add_parser(name, allow_abbrev=False, help=help_text)
        sub.add_argument("--port", type=int, default=8765)
        if name == "watch":
            sub.add_argument("--trial", type=int, required=True, choices=(2, 3, 5, 8))
    commands.add_parser("dashboard", help="生成离线 HTML")
    commands.add_parser("status", help="只读查询调度器")
    journal = commands.add_parser("audit", allow_abbrev=False, help="审计执行回执")
    journal.add_argument("--journal", type=Path, required=True)
    live = commands.add_parser("live", allow_abbrev=False, help="专用 Linux 实验机入口")
    live.add_argument(
        "--stage", required=True, choices=("ready", "pair", "continue", "pack")
    )
    live.add_argument("--apply", action="store_true", help="仅限 pair 或 continue")
    return cli


def run_replay(args):
    if args.command == "loop":
        verify()
    blocks = [args.block] if args.block else range(1, BLOCKS[args.dataset] + 1)
    # Validate all windows before creating an output file.
    rows = []
    for block in blocks:
        if args.command == "loop":
            rows.extend(closed_loop(args.dataset, block))
        else:
            rows.extend(replay(block, args.dataset))
    if args.events:
        with args.events.open("x", encoding="utf8") as stream:
            for row in rows:
                print(json.dumps(row), file=stream)
    changes = sum(row["receipt"]["changed"] for row in rows)
    print(f"V4 parity OK | windows {len(rows)} | simulated changes {changes}")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["ablation"]:
        from .ablation import main as ablation

        return ablation(argv[1:])
    if argv[:1] == ["copilot"]:
        from .copilot import main as copilot

        return copilot(argv[1:])
    if argv[:1] == ["plan"]:
        from .planner import main as plan

        return plan(argv[1:])

    cli = parser()
    args = cli.parse_args(argv)
    if args.command in ("studio", "watch") and not 1 <= args.port <= 65535:
        cli.error("端口范围为 1 至 65535")
    if args.command == "live":
        if args.apply != (args.stage in ("pair", "continue")):
            cli.error("pair 和 continue 必须显式提供 --apply，其他阶段禁止带此参数")
        run(args.stage, args.apply)
    elif args.command == "studio":
        from .studio import serve

        serve(args.port)
    elif args.command == "watch":
        from .monitor import serve

        serve(args.trial, args.port)
    elif args.command == "dashboard":
        from .monitor import history, page

        target = ROOT / "EulerScope.html"
        target.write_bytes(page(history()).encode())
        print(target)
    elif args.command == "audit":
        print(json.dumps(audit(args.journal)))
    elif args.command == "status":
        print(json.dumps(status()))
    else:
        if args.block is not None and not 1 <= args.block <= BLOCKS[args.dataset]:
            cli.error(f"{args.dataset} 区组范围是 1 至 {BLOCKS[args.dataset]}")
        run_replay(args)


if __name__ == "__main__":
    main()
