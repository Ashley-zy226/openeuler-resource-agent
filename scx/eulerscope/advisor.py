"""A separate read-only slow path. No shared execution registry or apply flag."""

import asyncio
import csv
import hashlib
import io
import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from agent.llm.planner import Limits, plan
from agent.llm.provider import ProviderError, configure
from agent.llm.tools import ToolBox, choice

from . import VERSION, core, cpu_screen, live

SCREEN = (
    Path(__file__).resolve().parents[1]
    / "reports/workload-search-v1/clocked/screen/decisions.csv"
)


def screening(profile):
    raw = SCREEN.read_bytes()
    if (
        hashlib.sha256(raw).hexdigest()
        != "361419867291be83ebce18970b1f277ef867d551069d2bbfa91ee84ebc038964"
    ):
        raise ValueError("Unverified screening table")
    rows = csv.DictReader(io.StringIO(raw.decode()))
    return {
        "source": "post_clock_screen",
        "profile": profile,
        "seconds": 15,
        "metric": "estimated_net_throughput_including_preset_load",
        "policies": {
            r["policy"]: {
                "median_net_pct": round(float(r["median_pct"]), 3),
                "hits": int(r["hits"]),
                "total": int(r["total"]),
                "guards": r["violations"],
            }
            for r in rows
            if r["profile"] == profile
        },
    }


def trip():
    legs = [
        e["result"] for e in core.historical_trip() if e["event"] == "switch_result"
    ]
    return {
        "source": "archived_rule_trip",
        "policy": legs[0]["active_policy"],
        "load_ms": legs[0]["elapsed_ms"],
        "restore_ms": legs[1]["elapsed_ms"],
    }


def capabilities(ref, status=None):
    from functools import cache

    @cache
    def last():
        return list(core.five_windows(ref))[-1]

    def metrics():
        row = last()
        return {
            "source": "archived_five_windows",
            "scene": row["recognition"]["scene"],
            "features": row["sample"]["workload_features"],
            "throughput_mib_s": row["application"]["throughput_mib_s"],
        }

    def predict():
        decision = last()["decision"]
        return {
            "source": "archived_five_windows_cpu2",
            "decision": decision["reason"],
            "predicted_net_pct": decision["learned"]["predictions_pct"],
            "target": decision["target"],
            "execution": False,
        }

    def evaluate():
        rows = core.evaluate(ref)
        return {
            "source": "pre_clock_401_406",
            "selected": [r["chosen"] for r in rows],
            "estimated_agent_pct": [r["estimated_agent_pct"] for r in rows],
        }

    def state():
        if status is not None:
            return status
        return {
            "source": "历史五窗末窗（未查询当前系统）",
            "policy": last()["sample"]["active_policy"],
        }

    def limits():
        return {
            "source": "ipc_screen_protocol",
            "drop_pct": 10,
            "p99_limit_us": 5000,
            "max_miss_pct": 1,
            "min_background_ratio": 0.98,
            "measured_ipc_results": False,
        }

    tools = ToolBox()
    tools.register(
        "scheduler_status",
        "查询"
        + (
            "本次启动时 R2 只读快照" if status else "历史五窗末窗策略，无法获取当前状态"
        ),
        {},
        state,
    )
    tools.register(
        "workload_metrics", "历史五窗末窗的 CPU 特征、识别场景与实测吞吐。", {}, metrics
    )
    tools.register(
        "predict_cpu",
        "用冻结岭回归复算历史 CPU 双进程第五窗的净收益预测。",
        {},
        predict,
    )
    tools.register(
        "policy_screen",
        "校时后 CPU 固定策略初筛，cpu2/4 分别为双核上的两进程和四进程。",
        {"profile": choice("cpu2", "cpu4")},
        screening,
    )
    tools.register(
        "holdout_summary", "校时前六组留出评估，仅供历史参考。", {}, evaluate
    )
    tools.register(
        "switch_cost", "历史规则往返真实加载和恢复耗时，非学习模型切换。", {}, trip
    )
    tools.register(
        "latency_limits", "IPC 预设目标与保护阈值，没有实测 IPC 数据。", {}, limits
    )
    return tools


async def consult(args, ref, provider, emit):
    snapshot = None
    if args.r2_status:
        point = (await live.preflight())["before"]
        snapshot = {
            "source": "R2 本次启动快照",
            "policy": point["status"]["active_policy"],
            "state": point["kernel"]["state"],
        }
    if args.cpu_screen:
        tools = cpu_screen.capabilities()
    elif args.fixture:
        tools = ToolBox()
        tools.register(
            "switch_cost",
            "查询虚构的加载和恢复耗时，仅用于协议测试。",
            {},
            lambda: {"source": "synthetic_fixture", "load_ms": 137, "restore_ms": 89},
        )
    else:
        tools = capabilities(ref, snapshot)
    return await plan(
        provider,
        tools,
        args.goal,
        emit,
        Limits(
            args.max_rounds,
            args.max_calls,
            args.budget,
            turn_seconds=40 if args.cpu_screen else 20,
        ),
        evidence_rule=cpu_screen.check_evidence if args.cpu_screen else None,
    )


def run(args, ref, *, observe=None):
    uid = uuid4().hex
    out = args.out or Path("runs") / (
        datetime.now().strftime("%Y%m%d-%H%M%S") + "-ask-" + uid[:6]
    )
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    summary = {
        "mode": "ask",
        "version": VERSION,
        "run_id": uid,
        "provider": args.provider,
        "mock": args.provider == "mock",
        "real_requests": 0,
        "execution_enabled": False,
        "r2_status": args.r2_status,
        "fixture": args.fixture,
        "cpu_screen": args.cpu_screen,
        "model_rounds": 0,
        "complete": False,
    }
    print("EulerScope", VERSION, "只读诊断", args.provider, out.resolve(), flush=True)
    if args.cpu_screen:
        summary["dataset_sha256"] = cpu_screen.PINS
        print("CPU 初筛 · 18 轮固定策略历史数据 · 无真机操作")
    if args.fixture:
        print("协议测试 · 仅提供虚构耗时")
    if summary["mock"]:
        print("Mock 协议演练 · 未调用真实大模型")
    with (out / "events.jsonl").open("x", encoding="utf8") as log:

        def emit(event, **values):
            if event == "model":
                summary["model_rounds"] += 1
            print(
                json.dumps(
                    {"event": event, **values}, ensure_ascii=False, allow_nan=False
                ),
                file=log,
                flush=True,
            )
            if observe:
                observe({"event": event, **values})
            if event in ("plan", "tool"):
                print(
                    event,
                    values["tool"],
                    values["args"],
                    values["result"].get("id", ""),
                    flush=True,
                )
            elif event == "rejected":
                print("拒绝调用", values["tool"], values["error"], flush=True)

        provider = None
        try:
            provider = configure(args.provider, args.model, args.base_url)
            summary["model"] = provider.model
            outcome = asyncio.run(consult(args, ref, provider, emit))
            summary.update(outcome, complete=True)
            print(outcome["answer"])
        except (ProviderError, ValueError) as exc:
            summary["error"] = str(exc)
            raise
        finally:
            if hasattr(provider, "transport"):
                summary["transport"] = provider.transport
            (out / "result.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False)
                + "\n",
                encoding="utf8",
            )
