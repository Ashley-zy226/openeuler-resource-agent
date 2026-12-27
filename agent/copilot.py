"""Unified advisory session. Only registered, read-only evidence tools are exposed."""

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from scx.agent.llm.planner import plan
from scx.agent.llm.provider import Call, ProviderError, Turn, configure
from scx.eulerscope.cpu_screen import capabilities

from .planner import MODEL, evidence
from .risk import check_inputs, compare_rpc, compare_v4, evaluate, intent

REQUIRED = (
    "replay_v4",
    "paired_v4",
    "compare_cpu",
    "load_costs",
    "paired_rpc",
    "risk_gate",
)
PRESETS = (
    ("混合负载", "优化前台 P99，后台吞吐损失不超过 5%", "block", 2),
    ("严格预算", "优化前台 P99，后台吞吐损失不超过 1%", "block", 2),
    ("独立联调", "检查前台延迟与后台吞吐", "integration", 2),
    ("六核 RPC", "六核 pipe_rpc 前台延迟是否稳定", "block", 1),
    ("计算吞吐", "纯计算 CPU4 的后台吞吐是否有收益", "block", 1),
    ("只读审计", "只读检查前台压力与恢复", "block", 1),
)


def toolbox(request, dataset, block):
    """先用同批全部配对计算准入，再把结果交给模型解释。

    block 只选择回放轨迹。模型可以改变查询顺序，不能改变样本集或获得写权限。
    """
    tools = capabilities()
    cpu = tools.registry["compare_cpu"]()
    v4, rpc = compare_v4(dataset), compare_rpc()
    decision = evaluate(request, v4, rpc, cpu)
    tools.register(
        "replay_v4",
        "指定历史组的 75 窗模拟回放及权重变化。",
        {},
        lambda: evidence(dataset, block),
    )
    tools.register(
        "paired_v4",
        "本批 V4 对等权分组，高压 P99 降幅和后台损失百分比。",
        {},
        lambda: v4,
    )
    tools.register(
        "paired_rpc", "独立六核 pipe_rpc 正式五组对照及往返成本。", {}, lambda: rpc
    )
    tools.register(
        "risk_gate",
        "只读查看本地准入结果，禁止覆盖。",
        {},
        lambda: dict(request=request, **decision),
    )
    return tools, decision


class Local:
    """Deterministic offline route through the same tool protocol as the online model."""

    def __init__(self, request):
        first = {"mixed": "replay_v4", "cpu": "compare_cpu", "rpc6": "paired_rpc"}[
            request["scene"]
        ]
        self.route = [first, *(name for name in REQUIRED if name != first)]
        self.objective = {"observe": "check_status", "latency": "diagnose_latency"}.get(
            request["objective"], "compare_policies"
        )

    async def complete(self, messages, tools, timeout):
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        if not results:
            args = json.dumps({"first": self.route[0], "objective": self.objective})
            return Turn(calls=(Call("init", "plan_task", args),))
        if not results[-1]["ok"]:
            raise ProviderError("Offline evidence unavailable")
        n = len(results) - 1
        if n < len(self.route):
            return Turn(
                calls=tuple(
                    Call("step" + str(i), name, "{}")
                    for i, name in enumerate(self.route[n : n + 2], n)
                )
            )
        refs = " ".join("[" + x["id"] + "]" for x in results[1:])
        decision = results[-1]["data"]
        return Turn(
            text=" ".join(
                [decision["rationale"], decision["cpu"], decision["rpc"], refs]
            )
        )


def coverage(cited, answer):
    missing = set(REQUIRED) - {item["tool"] for item in cited}
    if missing:
        return (
            "请补查并分别引用 "
            + ", ".join(sorted(missing))
            + " 的证据，已有结果无需重复调用。"
        )


def matches_metrics(text, expected):
    """Require each headline percentage next to its own label, including its sign."""
    labels = (
        r"(?:P99(?:配对)?降幅中位数|P99中位降幅|V4中位降幅)",
        r"最差后台(?:吞吐量?)?损失",
        r"(?:目标)?预算",
    )
    number = r"(?:为|是|约为|约|[:：=])?([-+]?\d+(?:\.\d+)?)%"
    for label, value in zip(labels, expected, strict=True):
        matches = re.findall(label + number, text)
        if not matches or any(float(x) != float(value[:-1]) for x in matches):
            return False
    return True


def check_summary(cited, answer):
    """Check a bounded set of numeric claims, not arbitrary natural language."""
    missing = coverage(cited, answer)
    if missing:
        return missing
    data = {item["tool"]: item["data"] for item in cited}
    v4 = data["paired_v4"]
    gate = data["risk_gate"]
    values = [
        f"{v4['median_drop']:.2f}%",
        f"{v4['worst_loss']:.2f}%",
        f"{gate['request']['max_loss_pct']:g}%",
    ]
    costs = data["load_costs"]["costs"]
    labels = [
        f"{key} {costs[key]['observed_median_load_ms']:g} ms"
        for key in ("scx_rusty", "scx_lavd")
    ]
    action = "建议模拟" if gate["action"] == "simulate" else "保持原策略"
    compact = re.sub(r"[ *]", "", answer.replace("％", "%").replace("−", "-"))
    block = data["replay_v4"]["block"]
    pair = next(p for p in v4["pairs"] if p["block"] == block)
    allowed = set(values) | {f"{pair[k]:.2f}%" for k in ("p99_drop", "loss")}
    observed = {float(x) for x in re.findall(r"([-+]?\d+(?:\.\d+)?)%", compact)}
    valid = {float(x[:-1]) for x in allowed} | {15.0}
    if (
        not matches_metrics(compact, values)
        or not observed <= valid
        or not all(x.replace(" ", "") in compact for x in labels)
        or not compact.lstrip("「【#\n").startswith(action)
        or "净增" in compact
        or "网络净" in compact
    ):
        return (
            f"请重写简短结论，以「{action}」开头，分别列出 P99 配对降幅中位数、最差后台吞吐损失、"
            + "预算 "
            + "、".join(values)
            + "。实测加载中位数请原样写 "
            + "、".join(labels)
            + "。不要讨论净增目标或预设成本。不要列出其它百分比。"
            "保留六项工具结果的六个独立证据编号和只读边界，必须覆盖 CPU 和六核 RPC，不重复查工具。"
        )


async def session(
    goal, dataset="block", block=1, limit=None, online=False, model=MODEL
):
    request = intent(goal, limit)
    check_inputs()
    if (
        type(block) is not int
        or dataset not in ("block", "integration")
        or not 1 <= block <= (8 if dataset == "block" else 4)
    ):
        raise ValueError("无效历史区组")
    tools, decision = toolbox(request, dataset, block)
    trace = []

    def emit(kind, **event):
        result = event.pop("result", {})
        if not online:
            event.pop("elapsed_ms", None)
        trace.append(dict(event=kind, ref=result.get("id"), **event))

    prompt = (
        f"历史数据 {dataset}-{block}。只读目标参数 {json.dumps(request)}。"
        "请按计划调用并分别引用以下全部工具 "
        + ", ".join(REQUIRED)
        + "。请先取与目标最相关的证据，独立查询可并行。看完各批数据后再调用 risk_gate。"
        "每份证据用独立的 [E数字] 标注。只用中文简短说明建议、关键数据和限制，勿输出命令或内部思考。"
        "正文限 350 字，纯文本。以「建议模拟」或「保持原策略」开头。列出 V4 的 P99 配对降幅中位数、"
        "最差后台吞吐损失（均保留两位小数与百分号，负数表示恶化或负损失）及目标预算（百分数）。"
        "加载耗时只写 observed_median_load_ms，格式 scx_rusty 数值 ms、scx_lavd 数值 ms，"
        "不列预设值、恢复时间或净增目标。"
        "请用独立一行列出两个调度器的加载耗时。"
        "除上述三项百分比之外不列其它百分比，回放仅列出保护和释放次数。"
        "不同场景分开解释，配对表 loss 正数表示后台吞吐损失，结论遵守 risk_gate。用户目标为 "
        + goal
    )
    transport = []
    started = None
    notice = None
    source = "local"
    rejected = []
    if online:
        try:
            provider = configure("deepseek", model, None)
            started = datetime.now(UTC).isoformat(timespec="seconds")
            report = await plan(
                provider, tools, prompt, emit, evidence_rule=check_summary
            )
            transport = getattr(provider, "transport", [])
            source = "deepseek"
        except (ProviderError, ValueError, TimeoutError):
            notice = "在线规划未完成或证据不足，已重新运行本地规则。"
            rejected = [e for e in trace if e["event"] in {"rejected", "retry"}]
            trace.clear()
            online = False
            started = None
    if source == "local":
        report = await plan(Local(request), tools, prompt, emit, evidence_rule=coverage)
    return dict(
        version="5.2.0",
        source=source,
        model=model if source == "deepseek" else None,
        goal=goal,
        request=request,
        dataset=dataset,
        block=block,
        notice=notice,
        online_rejections=rejected,
        transport=transport,
        started_utc=started,
        trace=trace,
        decision=decision,
        execution=False,
        **report,
    )


def presets():
    return {
        name: asyncio.run(session(goal, dataset, block))
        for name, goal, dataset, block in PRESETS
    }


def check_destinations(*paths):
    """Check both exports before starting a potentially paid planning request."""
    seen = set()
    for path in paths:
        if path is None:
            continue
        if path.exists() or path.is_symlink():
            raise ValueError(f"{path} 已存在，请更换输出文件名")
        if not path.parent.is_dir():
            raise ValueError(f"输出目录不存在 {path.parent}")
        if path.resolve() in seen:
            raise ValueError("JSON 和 HTML 需要使用不同的文件名")
        seen.add(path.resolve())


def save_reports(result, text, output, html):
    """Prepare content first and roll back only files this invocation created."""
    reports = []
    if output:
        reports.append((output, text + "\n"))
    if html:
        from .monitor import history, page

        reports.append((html, page(history(), {"本次任务": result})))
    created = []
    try:
        for path, content in reports:
            with path.open("x", encoding="utf8") as stream:
                created.append(path)
                stream.write(content)
    except (OSError, UnicodeError):
        for path in created:
            path.unlink(missing_ok=True)
        raise


def main(argv):
    parser = argparse.ArgumentParser(
        prog="python3 -m agent copilot",
        description="EulerScope 5.2 只读规划与证据回放",
        allow_abbrev=False,
    )
    parser.add_argument("goal")
    parser.add_argument("--online", action="store_true")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--max-loss", type=float)
    parser.add_argument("--dataset", choices=["block", "integration"], default="block")
    parser.add_argument("--block", type=int, default=1)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        check_destinations(args.out, args.html)
        result = asyncio.run(
            session(
                args.goal,
                args.dataset,
                args.block,
                args.max_loss,
                args.online,
                args.model,
            )
        )
        text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
        save_reports(result, text, args.out, args.html)
        print(text)
    except (ValueError, ProviderError, OSError) as exc:
        parser.error(str(exc))
