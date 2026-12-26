"""Map disjoint evidence sources to a common chart, preserving the original event log."""

import json
from pathlib import Path

DESCRIPTIONS = {
    "sandbox": (
        "合成模拟",
        "学习闭环演练",
        "合成训练与虚拟 R2。使用同一执行控制器，模拟 LAVD 恢复超时，全程零真实请求。",
    ),
    "preview": (
        "实时采集",
        "学习闭环预演",
        "双核受控计算。仅观察，到首次可执行建议时停止，不调用切换。",
    ),
    "learned": (
        "真机联测",
        "学习型执行",
        "仅在模型与成本检查全部通过时加载。切换以独立内核核验后的回执为准。",
    ),
    "roundtrip": (
        "真机记录",
        "规则自动往返",
        "openEuler · 双核 CPU 压测。两次切换均由规则触发，时间线来自历史日志。",
    ),
    "five": (
        "真机记录",
        "模型五窗复算",
        "固定 default · 重新拟合冻结模型并逐窗对照归档预测。未接执行器。",
    ),
    "long": (
        "合成模拟",
        "持续计算",
        "以合成训练数据和模拟成本演示加载、观察、恢复、冷却。",
    ),
    "loss": ("合成模拟", "吞吐下降", "在切换后注入连续低吞吐，观察执行保护与恢复。"),
    "latency": (
        "合成模拟",
        "前台延迟告警",
        "在 CPU 场景叠加前台任务，观察尾延迟和连续告警。",
    ),
    "slow": (
        "合成模拟",
        "恢复超过软超时",
        "模拟 LAVD 卸载需要 1649 ms，检查原请求，避免重复切换。",
    ),
    "cold": (
        "合成模拟",
        "持续时间证据不足",
        "即便预测为正，缺少可比的阶段历史仍会暂缓切换。",
    ),
    "timeout": (
        "合成模拟",
        "请求状态未知",
        "模拟执行回执丢失，触发查询和阻断。模拟状态不代表系统当前状态。",
    ),
    "local": (
        "本机试跑",
        "应用反馈",
        "两进程真实计算 · 系统采样为模拟数据，禁止用于真机收益声明。",
    ),
    "r2": (
        "实时采集",
        "R2 双进程影子决策",
        "固定 default · 真实应用反馈和真实系统采样，全程观察。",
    ),
    "watch": ("实时采集", "系统监视", "只读系统窗口 · 缺少应用反馈时仅显示规则意见。"),
    "replay": (
        "输入回放",
        "外部数据复算",
        "仅读取系统、应用和活动字段，忽略已有建议。源数据由用户提供。",
    ),
    "apply": (
        "执行记录",
        "受控规则往返",
        "仅允许 default → scx_rusty → default。完成以独立状态核验为准。",
    ),
    "ext": (
        "真机扩展",
        "eBPF + cgroup 闭环执行",
        "仅管控 eulerscope-* 白名单 cgroup，写入前后核验 cpu.weight / cpu.max 并在退出时恢复默认。",
    ),
    "ext_preview": (
        "实时采集",
        "eBPF + cgroup 只读预演",
        "读取 cgroup v2 与 eBPF 钩子窗口，到首次限流建议时停止，不注册写入 Tool。",
    ),
    "ext_loop": (
        "合成模拟",
        "eBPF 驱动 cgroup 闭环",
        "模拟钩子与临时目录。小样本拒识 → 连续唤醒争用确认 → 模拟限流后 P99 下降 → 负载结束恢复默认。",
    ),
    "ext_starve": (
        "合成模拟",
        "后台下限保护回退",
        "限流后后台 cgroup 算力跌破 25% 保底下限，连续两窗确认后自动 reset 恢复默认配额。",
    ),
    "ext_fault": (
        "合成模拟",
        "写入故障回滚",
        "注入 cpu.max 写入失败，验证后端回滚 cpu.weight=100、回报 restored_default 并经独立 status 核验。",
    ),
    "ext_timeout": (
        "合成模拟",
        "探针中断与软超时恢复",
        "模拟 eBPF 钩子中断触发安全恢复，且 reset 超过软超时后按原 request_id 查证完成，零重复写入。",
    ),
}


def project(records):
    tracks = {}
    for entry in records:
        key, kind, data = entry["track"], entry["kind"], entry["data"]
        track = tracks.setdefault(
            key, {"labels": DESCRIPTIONS[key], "windows": [], "actions": []}
        )
        windows = track["windows"]
        if kind in ("control", "history"):
            event = data["event"]
            if event in ("decision", "window_reset"):
                windows[-1]["rule"] = data
                continue
            if event in (
                "veto",
                "shadow_only",
                "switch_requested",
                "switch_result",
                "switch_timeout",
                "switch_result_unknown",
                "roundtrip_aborted",
                "roundtrip_completed",
                "cleanup_requested",
                "cgroup_requested",
                "cgroup_result",
                "cgroup_timeout",
                "cgroup_result_unknown",
                "cgroup_fault_recovered",
                "cgroup_fault_blocked",
            ):
                track["actions"].append([len(windows), data])
            if event != "sample":
                continue
        elif kind == "supervisor":
            track["actions"].append([len(windows), data])
            continue
        elif kind == "snapshot":
            continue
        row = {
            k: data[k]
            for k in (
                "sample",
                "rule",
                "application",
                "recognition",
                "guard",
                "decision",
                "lifecycle",
                "extension",
            )
            if k in data
        }
        windows.append(row)
        state = data.get("lifecycle", {})
        if state.get("action", "hold") != "hold":
            track["actions"].append([len(windows), state])
    return tracks


def render(out, records, summary):
    chart = project(records)
    payload = json.dumps(
        {"summary": summary, "tracks": chart},
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    template = Path(__file__).with_name("view.html").read_text(encoding="utf8")
    (out / "index.html").write_text(
        template.replace("__PAYLOAD__", payload.replace("<", r"\u003c")),
        encoding="utf-8",
    )
