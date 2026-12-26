"""Deterministic offline protocol demonstration. No language model or network."""

import json

from .provider import Call, Turn


class MockProvider:
    model = "scripted-offline"

    async def complete(self, messages, tools, timeout):
        goal = messages[1]["content"].lower()
        latency = any(w in goal for w in ("ipc", "rpc", "延迟", "p99", "timer"))
        cost = any(w in goal for w in ("开销", "耗时", "成本", "cost"))
        profile = (
            "cpu4" if any(w in goal for w in ("cpu4", "四进程", "4个进程")) else "cpu2"
        )
        status = any(w in goal for w in ("查看状态", "当前状态", "status"))
        rows = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        first = "policy_screen"
        objective = "compare_policies"
        fixture = len(tools) == 2
        if fixture:
            cost, latency, status = True, False, False
        if status:
            first = "scheduler_status"
            objective = "check_status"
        elif latency:
            objective = "diagnose_latency"
            first = "latency_limits"
        elif cost:
            objective = "estimate_cost"
            first = "switch_cost"

        def ask(name, **fields):
            return Turn(
                calls=(Call("mock_" + str(len(rows)), name, json.dumps(fields)),)
            )

        if any(t["function"]["name"] == "compare_cpu" for t in tools):
            if not rows:
                return ask(
                    "plan_task", objective="compare_policies", first="compare_cpu"
                )
            if len(rows) <= 4:
                return ask(
                    ("compare_cpu", "cpu_service", "worker_fairness", "load_costs")[
                        len(rows) - 1
                    ]
                )
            scores = rows[1]["data"]["comparisons"]
            failed = sum(v["verdict"] == "failed" for v in scores.values())
            issue = rows[3]["data"]["violations"][0]
            return Turn(
                f"四种组合中有 {failed} 种未入围 [E1]。可对照 CPU 时间和运行队列等待 [E2]。第 {issue['trial']} 轮触发公平性保护 [E3]。净收益按固定加载成本计算 [E4]。"
            )
        if not rows:
            return ask("plan_task", objective=objective, first=first)
        if len(rows) == 1:
            return ask(
                first, **({"profile": profile} if first == "policy_screen" else {})
            )
        record = rows[1]["data"]
        if latency:
            return Turn(
                "IPC 仍需独立配对测量。目标为 P99 降幅至少 "
                + str(record["drop_pct"])
                + "%，同时检查超期率和后台吞吐 [E1]。"
            )
        if cost:
            return Turn(
                ("虚构往返" if fixture else "历史规则往返")
                + f"加载 {record['load_ms']} ms，恢复 {record['restore_ms']} ms [E1]。该次耗时不能代表所有负载。"
            )
        if status:
            return Turn(
                "状态来源为 "
                + record["source"]
                + "，策略为 "
                + record["policy"]
                + " [E1]。"
            )
        if len(rows) == 2:
            if profile == "cpu2":
                return ask("predict_cpu")
            return ask("switch_cost")
        detail = "，".join(
            f"{p} {v['median_net_pct']:+.2f}%" for p, v in record["policies"].items()
        )
        recommendation = (
            "保留 default"
            if all(v["hits"] == 0 for v in record["policies"].values())
            else "先独立复测"
        )
        second = rows[2]["data"]
        note = (
            "历史五窗回放末窗判断为 " + second["decision"]
            if profile == "cpu2"
            else f"另一次规则往返耗时 {second['load_ms'] + second['restore_ms']} ms，未计入此表"
        )
        return Turn(
            f"{profile} 初筛扣除预设加载成本后的中位净收益为{detail} [E1]。{note} [E2]。建议{recommendation}。"
        )
