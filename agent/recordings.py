"""Validate bundled public sessions offline. This checks consistency, not provider signatures."""

import asyncio
import json
import re

from scx.agent.llm.provider import Call, strict_json

from .copilot import check_summary, toolbox
from .planner import ROOT
from .risk import check_inputs, intent


def require(ok, label):
    if not ok:
        raise ValueError("DeepSeek 回放核验失败 · " + label)


def check_round(response, events, *, final):
    """Match each archived response to all events up to the next model request."""
    if final:
        require(response == "answer" and not events, "最终回答")
    elif response == "answer":
        require(events == ["retry"], "缺失或重复的重答记录")
    else:
        require(
            response == "tool_calls"
            and (events == ["plan"] or (events and set(events) == {"tool"})),
            "工具轮次不完整或混入计划",
        )


def verified_calls(r):
    """Validate the transport timeline and yield only the recorded tool requests."""
    require(len(r["transport"]) == r["rounds"] <= 7, "轮数")
    rounds = 0
    meta = None
    events = []
    for step in r["trace"]:
        kind = step["event"]
        if kind == "model":
            if meta is not None:
                check_round(meta["response"], events, final=False)
                events.clear()
            rounds += 1
            require(rounds == step["round"] <= r["rounds"], "轮序")
            meta = r["transport"][rounds - 1]
            usage = meta["usage"]
            require(
                meta["round"] == rounds
                and meta["model_matches_request"] is True
                and meta["status"] == 200
                and meta["elapsed_ms"] > 0
                and usage["total_tokens"]
                == usage["prompt_tokens"] + usage["completion_tokens"],
                "请求统计",
            )
            continue
        require(meta is not None, "缺少模型请求")
        events.append(kind)
        if kind == "retry":
            require(
                meta["response"] == "answer"
                and step["reason"] == "evidence_check"
                and rounds < r["rounds"],
                "重答",
            )
            continue
        require(meta["response"] == "tool_calls", "调用顺序")
        yield step
    require(meta is not None and rounds == r["rounds"], "不完整轮次")
    check_round(meta["response"], events, final=True)


async def verify_record(r, budget):
    require(
        r["source"] == "deepseek"
        and r["model"] == "deepseek-flash"
        and r["execution"] is False
        and not r["notice"]
        and not r["online_rejections"],
        "来源或执行状态",
    )
    request = intent(r["goal"])
    require(
        request == r["request"]
        and request["max_loss_pct"] == budget
        and r["dataset"] == "block"
        and r["block"] == 2,
        "预算或区组",
    )
    tools, decision = toolbox(request, r["dataset"], r["block"])
    require(r["decision"] == decision, "本地准入")
    ids, seen, plans = set(), {}, []
    expected = None
    for step in verified_calls(r):
        kind = step["event"]
        require(
            isinstance(step.get("call_id"), str)
            and step["call_id"].strip()
            and step["call_id"] not in ids,
            "调用顺序",
        )
        ids.add(step["call_id"])
        if kind == "plan":
            require(
                step["tool"] == "plan_task"
                and set(step["args"]) == {"objective", "first"}
                and step["args"]["objective"]
                in (
                    "compare_policies",
                    "diagnose_latency",
                    "check_status",
                    "estimate_cost",
                )
                and step["args"]["first"] in tools.specs,
                "计划",
            )
            plans.append(step["args"])
            expected = step["args"]["first"]
            continue
        name = step["tool"]
        require(kind == "tool" and plans and expected in (None, name), "首个工具")
        expected = None
        call = Call(step["call_id"], name, json.dumps(step["args"]))
        args = tools.validate(call)
        ref = "E" + str(len(seen) + 1)
        require(step["ref"] == ref, "证据顺序")
        seen[ref] = {"tool": name, "args": args, "data": await tools.invoke(name, args)}
    require(
        expected is None and len(ids) == r["calls"] <= 10 and plans == r["plans"],
        "调用计数",
    )
    require(seen == r["evidence"], "工具复算")
    refs = sorted(set(re.findall(r"\[(E\d+)\]", r["answer"])))
    require(
        refs == r["citations"]
        and set(refs) == set(seen)
        and not check_summary(list(seen.values()), r["answer"]),
        "引用与关键数字",
    )


def recordings():
    check_inputs()
    result = {}
    for budget in (5, 1):
        raw = (ROOT / f"results/deepseek-budget-{budget}.json").read_text(
            encoding="utf8"
        )
        require(
            not any(
                s in raw
                for s in (
                    "Authorization",
                    "Bearer ",
                    "DEEPSEEK_API_KEY",
                    "sk-",
                    "/Users/",
                )
            ),
            "脱敏",
        )
        r = strict_json(raw)
        asyncio.run(verify_record(r, budget))
        result[f"DeepSeek · {budget}%"] = r
    return result


if __name__ == "__main__":
    for name, record in recordings().items():
        print(
            name,
            record["rounds"],
            "rounds",
            record["calls"],
            "calls",
            record["decision"]["action"],
            "PASS",
        )
