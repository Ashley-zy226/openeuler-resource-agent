"""RC3.4. Model proposes an enum. Local evidence, operator and controller each have a veto."""

import asyncio
import json
import secrets
import sys
import time
from pathlib import Path
from statistics import median
from uuid import uuid4

from agent.lifecycle.simulator import setup
from agent.llm.provider import configure
from agent.llm.tools import ToolBox, choice
from agent.switch_cost.model import check

from . import calibration, core, cpu_screen, learned, objectives
from .loop import Controller
from .sandbox import Sandbox

TARGETS = ("default", *cpu_screen.LOAD)
TTL = 60
MODEL = "deepseek-flash"


def synthetic():
    return setup({"name": "sandbox", "label": "sandbox", "policy": "scx_lavd"})


def evidence(source, ref=None, fairness=None):
    """Only paired CPU2 measurements enter this 15-second decision."""
    if source == "screen":
        data = cpu_screen.capabilities().registry["compare_cpu"]()
        return {p: data["comparisons"]["cpu2/" + p] for p in cpu_screen.LOAD}
    if source == "sandbox":
        ref, _ = synthetic()
    else:
        check(
            source == "training" and ref.provenance["kind"] == "rc2-cpu2" and fairness,
            "Unverified training",
        )
    scores = {}
    for policy, load in cpu_screen.LOAD.items():
        net = [
            100 * (g[policy]["MiB/s"] / g["default"]["MiB/s"] * (1 - load / 15000) - 1)
            for g in ref.profiles.groups.values()
        ]
        violations = {}
        if min(net) < -5:
            violations["cpu_regression"] = True
        if source == "training":
            check(len(fairness[policy]) == len(net), "Missing fairness data")
            if min(fairness[policy]) < 0.8:
                violations["worker_starvation"] = True
        scores[policy] = {
            "net_pct": net,
            "median_net_pct": median(net),
            "hits": sum(v >= 5 for v in net),
            "violations": violations,
        }
    return scores


def eligible(row):
    return (
        not row["violations"]
        and row["median_net_pct"] >= 5
        and 3 * row["hits"] >= 2 * len(row["net_pct"])
        and row.get("verdict", "screen_pass") == "screen_pass"
    )


async def propose(source, provider, ref=None, fairness=None):
    scores = evidence(source, ref, fairness)
    selected = max(
        (p for p, v in scores.items() if eligible(v)),
        key=lambda p: scores[p]["median_net_pct"],
        default="default",
    )
    tools = ToolBox()
    tools.register(
        "propose_policy",
        "只提交建议，禁止执行。",
        {
            "target": choice(*TARGETS),
            "evidence": choice("cpu2_pairs"),
            "reason": choice("no_gain", "risk", "best_net"),
        },
        lambda **kw: kw,
    )
    transport = []
    if provider == "deepseek":
        client = configure(provider, MODEL, None)
        messages = [
            {
                "role": "system",
                "content": "你是 CPU 策略规划器。只调用一次 propose_policy。候选需中位净收益至少5%、至少三分之二区组净增达到5%、无违规。选合格者中最高中位收益，理由 best_net。否则保持 default，理由 no_gain 或 risk。",
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"source": source, "cpu2_pairs": scores}, allow_nan=False
                ),
            },
        ]
        turn = await client.complete(messages, tools.manifest(), 25)
        check(len(turn.calls) == 1, "Expected exactly one policy proposal")
        proposal = tools.validate(turn.calls[0])
        transport = client.transport
    else:
        check(provider == "mock", "Unknown provider")
        proposal = {
            "target": selected,
            "reason": "no_gain" if selected == "default" else "best_net",
            "evidence": "cpu2_pairs",
        }
    target = proposal["target"]
    if target == "default":
        state = "hold"
    elif target != selected or proposal["reason"] != "best_net" or source == "screen":
        state = "veto"
    else:
        state = "pending"
    return {
        "id": uuid4().hex,
        "source": source,
        "provider": provider,
        "proposal": proposal,
        "state": state,
        "scores": scores,
        "allowed": selected,
        "transport": transport,
        "profile": "cpu2",
        "seconds": 15,
        "restore": "default",
        "ttl": TTL,
        "training_sha256": ref.provenance["sha256"] if source == "training" else None,
    }


async def propose_ipc(context, provider, profile, horizon):
    rows, digest = context
    result = objectives.evaluate(rows, profile, horizon)
    allowed = result["allowed"]
    source = "ipc_review" if digest else "ipc_demo"
    ref = profile + "_pairs"
    transport = []
    if provider == "deepseek":
        tools = ToolBox()
        tools.register(
            "propose_ipc",
            "仅建议复测，无执行权限。",
            {
                "target": choice(*TARGETS),
                "evidence": choice(ref),
                "reason": choice("guard", "cost", "no_gain", "best_tail"),
            },
            lambda **kw: kw,
        )
        client = configure(provider, MODEL, None)
        summary = {
            k: {key: value for key, value in score.items() if key != "pairs"}
            for k, score in result["scores"].items()
        }
        turn = await client.complete(
            [
                {
                    "role": "system",
                    "content": "只调用一次 propose_ipc。仅 reasons 为空的候选可入围。按 P99 降幅中位数高、最差超期率低、最低后台保留率高、最大往返成本低排序。选择候选时理由 best_tail，否则 default，理由 guard、cost 或 no_gain。",
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "source": source,
                            "profile": profile,
                            "horizon_s": horizon,
                            "scores": summary,
                        },
                        allow_nan=False,
                    ),
                },
            ],
            tools.manifest(),
            25,
        )
        check(len(turn.calls) == 1, "Expected one IPC proposal")
        proposal = tools.validate(turn.calls[0])
        transport = client.transport
    else:
        check(provider == "mock", "Invalid IPC provider")
        proposal = {
            "target": allowed,
            "evidence": ref,
            "reason": "best_tail" if allowed != "default" else "guard",
        }
    target = proposal["target"]
    state = (
        "hold"
        if target == "default"
        else (
            "recommend"
            if target == allowed and proposal["reason"] == "best_tail"
            else "veto"
        )
    )
    return {
        **result,
        "id": uuid4().hex,
        "source": source,
        "provider": provider,
        "proposal": proposal,
        "state": state,
        "recommendation": target if state == "recommend" else "default",
        "manifest_sha256": digest,
        "transport": transport,
        "execution_enabled": False,
    }


class Ticket:
    """Single-use local approval. Never reconstruct tickets from client objects."""

    def __init__(self, plan):
        self.snapshot = json.dumps(plan, sort_keys=True, allow_nan=False)
        self.expires = time.monotonic() + TTL
        self.used = False

    def consume(self, plan, code):
        check(not self.used and time.monotonic() < self.expires, "Expired or spent")
        self.used = True
        check(
            json.dumps(plan, sort_keys=True, allow_nan=False) == self.snapshot
            and plan["state"] == "pending"
            and code == plan["id"]
            and plan["source"] in ("training", "sandbox")
            and plan["proposal"]["target"] == plan["allowed"] != "default",
            "Approval mismatch",
        )


async def execute(plan, ticket, code, folder, training=None):
    ticket.consume(plan, code)
    target = plan["proposal"]["target"]
    simulated = plan["source"] == "sandbox"
    if not simulated:
        check(
            training is not None and plan["provider"] == "deepseek",
            "Live authorization required",
        )
        fairness = {}
        ref, gate = calibration.read_training(
            training, core.reference().rules, plan["training_sha256"], fairness=fairness
        )
        check(evidence("training", ref, fairness) == plan["scores"], "Training changed")
    receipt = {
        "id": plan["id"],
        "simulated": simulated,
        "events": [],
        "complete": False,
    }
    with (folder / "execution.jsonl").open("x", encoding="utf8") as stream:

        def emit(track, kind, row):
            print(
                json.dumps([track, kind, row], allow_nan=False), file=stream, flush=True
            )
            if kind in ("control", "history"):
                receipt["events"].append(
                    {
                        k: row[k]
                        for k in ("event", "request_id", "target", "outcome", "reason")
                        if k in row
                    }
                )
            if kind == "snapshot" and "after" in row:
                receipt["final"] = row["after"]["active_policy"]

        try:
            if simulated:
                ref, gate = synthetic()
                fake = Sandbox()
                controller = Controller(
                    ref,
                    gate,
                    fake,
                    fake.observe,
                    lambda: fake.now,
                    emit,
                    apply=True,
                    simulated=True,
                    approved_target=target,
                )
                await controller.run(fake.feed)
            else:
                await learned.run(
                    ref, gate, emit, seconds=15, apply=True, approved_target=target
                )
            receipt["complete"] = receipt.get("final") == "default"
        finally:
            save(folder, "receipt", receipt)
    return receipt


def save(folder, name, value):
    with (folder / (name + ".json")).open("x", encoding="utf8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)


def run(args):
    if args.ipc_demo or args.ipc_review:
        check(not args.apply, "IPC planning is read-only")
        context = objectives.context(args.ipc_review, args.sha256)
        folder = args.out or Path("runs/strategy") / uuid4().hex
        folder.mkdir(mode=0o700, parents=True, exist_ok=False)
        plan = asyncio.run(
            propose_ipc(
                context, args.provider, args.profile or "timer1", args.horizon or 15
            )
        )
        save(folder, "plan", plan)
        print(folder, json.dumps(plan, ensure_ascii=False, indent=2))
        return
    check(args.profile is None and args.horizon is None, "Select an IPC source")

    check(
        (args.training is None) == (args.sha256 is None),
        "Provide training and digest together",
    )
    source = "training" if args.training else ("sandbox" if args.sandbox else "screen")
    check(
        not args.apply
        or source == "sandbox"
        or (source == "training" and args.provider == "deepseek"),
        "Live apply requires DeepSeek and independently verified training",
    )
    ref = None
    fairness = {}
    if source == "training":
        ref, _ = calibration.read_training(
            args.training, core.reference().rules, args.sha256, fairness=fairness
        )
    folder = args.out or Path("runs/strategy") / uuid4().hex
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    plan = asyncio.run(propose(source, args.provider, ref, fairness))
    save(folder, "plan", plan)
    print(folder, json.dumps(plan, ensure_ascii=False, indent=2))
    if args.apply and plan["state"] == "pending":
        check(sys.stdin.isatty(), "Interactive confirmation required")
        ticket = Ticket(plan)
        mode = "合成演示" if args.sandbox else "真实 R2 双进程负载与一次调度往返"
        code = input(f"{mode} · 60 秒内输入完整提案 ID 确认，回车取消 > ")
        if not secrets.compare_digest(code.encode(), plan["id"].encode()):
            print("已取消")
            return
        print(asyncio.run(execute(plan, ticket, code, folder, args.training)))
