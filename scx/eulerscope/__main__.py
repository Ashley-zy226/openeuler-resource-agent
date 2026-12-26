"""EulerScope • offline by default. No implicit fallback from observation to control."""

import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from agent.resourcectl import ResourcectlError
from agent.switch_cost.model import Gate, check

from . import VERSION, calibration, core, extension, learned, live, sandbox
from .report import DESCRIPTIONS, render


def parse(argv):
    cli = argparse.ArgumentParser(prog="python3 -m eulerscope", allow_abbrev=False)
    cli.add_argument("--version", action="version", version=VERSION)
    sub = cli.add_subparsers(dest="command", required=True)
    for name, title in {
        "strategy": "结构化策略提案与单次授权",
        "console": "RC3.4 本机只读诊断控制台",
        "ask": "RC3 只读诊断，默认离线协议演示",
        "doctor": "离线校验模型与两份真机记录",
        "demo": "复算两份真机记录，模拟六种策略场景",
        "replay": "只读 JSONL 复算，文件名 - 表示标准输入",
        "watch": "只读 resourcectl 系统窗口，不产生负载",
        "local": "本机双进程短测，系统指标使用模拟数据",
        "r2": "在固定 default 上启动两个计算进程，采集真实反馈",
        "learned": "两核 R2 学习型闭环，默认只观察，运行双进程计算",
        "learned-demo": "隔离后端演示模型加载、原请求查询与自动恢复",
        "ext": "openEuler eBPF + cgroup v2 扩展管控闭环，默认只观察",
        "ext-demo": "真实子进程演练 eBPF 钩子驱动的 cgroup 限流与四类故障恢复",
        "roundtrip": "显式授权一次 R2 真实规则往返，负载由外部提供",
    }.items():
        cmd = sub.add_parser(name, help=title, description=title, allow_abbrev=False)
        if name == "doctor":
            cmd.add_argument(
                "--r2",
                action="store_true",
                help="附加 R2 指纹与独立内核状态检查，不启动压测",
            )
        if name == "console":
            cmd.add_argument("--ipc-review", type=Path, help="B 面已验收的 IPC 目录")
            cmd.add_argument("--sha256", help="验收目录 SHA256SUMS 文件摘要")
            cmd.add_argument("--port", type=int, default=8765)
            cmd.add_argument("--export", type=Path, help="仅导出独立历史回放网页")
            continue
        if name != "doctor":
            cmd.add_argument("--out", type=Path, help="新建结果目录，不覆盖历史记录")
        if name == "strategy":
            cmd.add_argument("--provider", choices=("mock", "deepseek"), default="mock")
            source = cmd.add_mutually_exclusive_group()
            source.add_argument(
                "--ipc-demo", action="store_true", help="IPC 合成多目标规划"
            )
            source.add_argument(
                "--ipc-review", type=Path, help="B 面已验收的 IPC 目录，需 --sha256"
            )
            cmd.add_argument("--profile", choices=("timer1", "rpc1"))
            cmd.add_argument(
                "--horizon",
                type=int,
                choices=(5, 15, 30, 60),
                help="IPC 预计负载持续秒数",
            )
            source.add_argument("--sandbox", action="store_true", help="合成正收益")
            source.add_argument("--training", type=Path, help="已核验的 cpu2 校准目录")
            cmd.add_argument("--sha256")
            cmd.add_argument(
                "--apply", action="store_true", help="申请交互确认，限一次"
            )
        if name == "ask":
            cmd.add_argument("goal", help="诊断目标")
            cmd.add_argument(
                "--provider",
                choices=("mock", "openai", "deepseek", "ollama", "compatible"),
                default="mock",
            )
            cmd.add_argument("--model")
            cmd.add_argument(
                "--base-url", help="自定义兼容服务的 API 根地址，包含版本前缀"
            )
            cmd.add_argument("--max-rounds", type=int, default=7)
            cmd.add_argument("--max-calls", type=int, default=10)
            cmd.add_argument("--budget", type=int, default=60, help="规划预算秒数")
            source = cmd.add_mutually_exclusive_group()
            source.add_argument(
                "--cpu-screen",
                action="store_true",
                help="仅开放校时后18轮 CPU 初筛的五个只读工具",
            )
            source.add_argument(
                "--fixture",
                action="store_true",
                help="仅开放虚构切换耗时工具，用于模型联通测试",
            )
            source.add_argument(
                "--r2-status",
                action="store_true",
                help="预检本机 R2，允许模型查询策略与状态",
            )
        if name == "replay":
            cmd.add_argument("file")
            cmd.add_argument("--track", help="多段日志中指定一段，如 five")
        if name == "watch":
            cmd.add_argument("--resourcectl", type=Path, required=True)
        if name in ("watch", "local", "r2", "ext"):
            cmd.add_argument("--windows", type=int, default=5)
        if name == "ext":
            cmd.add_argument(
                "--group", default="eulerscope-bg", help="eulerscope-* 受控 cgroup 名"
            )
            cmd.add_argument(
                "--apply",
                action="store_true",
                help="允许受控修改并恢复 cpu.weight/cpu.max",
            )
        if name == "learned":
            cmd.add_argument(
                "--seconds",
                type=int,
                default=20,
                choices=range(15, 61),
                metavar="15..60",
            )
            cmd.add_argument(
                "--apply", action="store_true", help="允许一次学习型加载与恢复"
            )
            cmd.add_argument("--training", type=Path, help="新采集的固定策略训练目录")
            cmd.add_argument("--sha256", help="经独立校验的训练目录摘要")
        if name == "roundtrip":
            cmd.add_argument(
                "--apply",
                action="store_true",
                required=True,
                help="允许对真实调度器进行一次受控往返",
            )
            cmd.add_argument("--timeout", type=int, default=90)
    args = cli.parse_args(argv)
    if (
        not 1 <= getattr(args, "windows", 1) <= 3000
        or not 15 <= getattr(args, "timeout", 90) <= 300
    ):
        cli.error("windows 1..3000, timeout 15..300")
    if args.command == "learned" and ((args.training is None) != (args.sha256 is None)):
        cli.error("--training and --sha256 must be used together")
    return args


def replay(lines, ref, emit, track=None):
    stream = None
    pipeline = core.Pipeline(ref, "replay")
    total = 0
    for line in lines:
        if not line.strip():
            continue
        check(len(line) <= 262144, "Replay input limit exceeded")
        event = json.loads(line)
        check(isinstance(event, dict), "Expected JSON object")
        if "track" in event and "kind" in event:
            if track is not None and event["track"] != track:
                continue
            key = (event.get("run_id"), event["track"])
            check(stream is None or key == stream, "Select one session with --track")
            stream = key
            kind = event["kind"]
            event = event["data"]
            if kind != "window" and event.get("event") != "sample":
                continue
        else:
            check(track is None and stream in (None, "raw"), "Expected one raw stream")
            stream = "raw"
        total += 1
        check(total <= 3000, "Session exceeds 3000 windows")
        sample = event.get("sample", event)
        raw = {
            "sample": sample,
            "application": event.get("application"),
            "activity": event.get("activity"),
        }
        check(isinstance(sample, dict), "Expected a system sample")
        emit("replay", "window", pipeline.step(raw))
    check(total, "Empty replay input")


def dispatch(args, ref, emit, gate=None):
    mode = args.command
    if mode == "demo":
        core.demo(ref, emit)
    elif mode == "learned-demo":
        asyncio.run(sandbox.demo(emit))
    elif mode == "ext-demo":
        asyncio.run(extension.demo(emit))
    elif mode == "ext":
        asyncio.run(
            extension.live_ext(
                args.group,
                args.windows,
                emit,
                apply=args.apply,
            )
        )
    elif mode == "learned":
        asyncio.run(
            learned.run(ref, gate, emit, seconds=args.seconds, apply=args.apply)
        )
    elif mode == "replay":
        if args.file == "-":
            replay(sys.stdin, ref, emit, args.track)
        else:
            with open(args.file, encoding="utf-8-sig") as f:
                replay(f, ref, emit, args.track)
    elif mode == "watch":
        asyncio.run(
            live.watch(args.resourcectl.resolve(strict=True), args.windows, ref, emit)
        )
    elif mode in ("local", "r2"):
        asyncio.run(live.probe(mode, args.windows, ref, emit))
    elif mode == "roundtrip" and args.apply:
        asyncio.run(live.roundtrip(emit, args.timeout))
    else:
        raise ValueError("Unknown mode")


def run(args):
    if args.command == "strategy":
        from . import strategy

        return strategy.run(args)
    if args.command == "console":
        from . import console

        return console.run(args)
    ref = core.reference()
    if args.command == "ask":
        from . import advisor

        return advisor.run(args, ref)
    if args.command == "doctor":
        evaluation = core.evaluate(ref)
        events = core.historical_trip()
        rows = list(core.five_windows(ref))
        print(
            json.dumps(
                {
                    "offline": "PASS",
                    "r2": asyncio.run(live.preflight()) if args.r2 else None,
                    "eval_blocks": len(evaluation),
                    "version": VERSION,
                    "training_blocks": len(ref.profiles.groups),
                    "five_windows": len(rows),
                    "predictions": sum(
                        bool(row["decision"].get("learned", {}).get("predictions_pct"))
                        for row in rows
                    ),
                    "verified_switches_in_archive": sum(
                        e["event"] == "switch_result" for e in events
                    ),
                    "execution": False,
                },
                ensure_ascii=False,
            )
        )
        return
    gate = Gate(ref.rules)
    if args.command == "learned" and args.training is not None:
        ref, gate = calibration.read_training(args.training, ref.rules, args.sha256)
    uid = uuid4().hex
    out = args.out or Path("runs") / (
        datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + args.command + "-" + uid[:6]
    )
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    records = []
    counts = Counter()
    summary = {
        "version": VERSION,
        "run_id": uid,
        "mode": args.command,
        "complete": False,
        "execution_enabled": getattr(args, "apply", False),
        "model": {"kind": "synthetic"}
        if args.command in ("learned-demo", "ext-demo")
        else ref.provenance,
        "windows": counts,
        "real_requests": 0,
    }
    if args.command == "demo":
        summary["holdout"] = core.evaluate(ref)
    print("EulerScope", VERSION, args.command, out.resolve(), flush=True)
    with (out / "events.jsonl").open("x", encoding="utf8") as file:

        def emit(track, kind, data):
            item = {
                "seq": len(records) + 1,
                "run_id": uid,
                "track": track,
                "kind": kind,
                "data": data,
            }
            print(
                json.dumps(item, ensure_ascii=False, allow_nan=False),
                file=file,
                flush=True,
            )
            records.append(item)
            if kind == "window" or data.get("event") == "sample":
                counts[track] += 1
            if track in ("learned", "preview", "sandbox") and kind in (
                "control",
                "history",
            ):
                if data["event"] == "handoff":
                    summary.update(
                        outcome=data["outcome"],
                        confirmed_ids=data["confirmed"],
                        final_policy=data["status"]["active_policy"],
                    )
                elif data["event"] == "switch_timeout":
                    summary["soft_timeouts"] = summary.get("soft_timeouts", 0) + 1
            if kind == "control" and data["event"] in (
                "switch_requested",
                "cgroup_requested",
            ):
                summary["real_requests"] += 1
            if kind == "control" and data["event"] in (
                "switch_requested",
                "switch_result",
                "cgroup_requested",
                "cgroup_result",
                "cgroup_fault_recovered",
                "handoff",
            ):
                print(
                    data["event"],
                    data.get("request_id", ""),
                    data.get("target", ""),
                    flush=True,
                )
            if args.command != "demo" and kind == "window":
                print(
                    track,
                    counts[track],
                    data["sample"]["active_policy"],
                    data["recognition"]["scene"],
                    data["decision"]["reason"],
                    data["lifecycle"]["reason"],
                    flush=True,
                )

        try:
            dispatch(args, ref, emit, gate)
            summary["complete"] = True
        except BaseException as exc:
            summary["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            (out / "result.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                encoding="utf8",
            )
    render(out, records, summary)
    for name, n in counts.items():
        source, title, _ = DESCRIPTIONS[name]
        print(f"  {source} / {title}    {n} 窗")
    print(
        "本次真实请求",
        summary["real_requests"],
        "· 报告",
        (out / "index.html").resolve(),
    )


def main(argv=None):
    args = parse(argv)
    try:
        run(args)
    except (
        TimeoutError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
        RuntimeError,
        ResourcectlError,
        StopAsyncIteration,
        OverflowError,
        asyncio.CancelledError,
        KeyboardInterrupt,
    ) as exc:
        print(f"STOP · {type(exc).__name__} {exc}", file=sys.stderr)
        if getattr(args, "apply", False):
            print(
                "检查独立 sched status、原请求与进程归属。勿重复发起切换。",
                file=sys.stderr,
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
