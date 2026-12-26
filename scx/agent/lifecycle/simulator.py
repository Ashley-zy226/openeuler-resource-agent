"""Deterministic virtual time and synthetic data only. No subprocess, R2 or real switches."""

from dataclasses import asdict, replace

from agent.learned.model import fit
from agent.shadow.engine import Engine
from agent.shadow.reference import demo_event, synthetic
from agent.switch_cost.model import POLICIES, Gate, check, ms

from .machine import DEFAULT, Lifecycle, Limits

RUSTY, LAVD = POLICIES
COST = {RUSTY: (210, 106), LAVD: (431, 1493)}
KINDS = ("cpu", "idle", "mixed", "latency", "slower", "missing", "outside", "foreign")


def scenarios():
    """All cases start independently. Durations are prior phases, not future test lengths."""

    def case(name, label, steps, **options):
        return dict(
            name=name,
            label=label,
            segments=[{"kind": kind, "windows": n} for kind, n in steps],
            **options,
        )

    return [
        case(
            "defer", "暂缓后重新评估", [("cpu", 14), ("idle", 8)], history_ms=[6000] * 3 + [19000] * 6
        ),
        case("burst", "短暂突发", [("idle", 2), ("cpu", 3), ("idle", 4)]),
        case("long", "持续计算", [("cpu", 18), ("idle", 9)]),
        case("alternating", "高频负载交替", [("cpu", 2), ("idle", 2)] * 6),
        case("latency", "前台延迟告警", [("cpu", 8), ("latency", 4), ("idle", 7)]),
        case("mixed", "切入混合负载", [("cpu", 8), ("mixed", 5), ("idle", 6)]),
        case("loss", "收益消失后恢复", [("cpu", 8), ("slower", 4), ("idle", 7)]),
        case("missing", "反馈中断", [("cpu", 8), ("missing", 2), ("idle", 8)]),
        case("outside", "超出训练范围", [("outside", 8), ("idle", 4)]),
        case("slow", "LAVD 恢复软超时", [("cpu", 11), ("idle", 10)], policy=LAVD, restore_ms=1649),
        case("failed", "加载失败已恢复", [("cpu", 6), ("idle", 6)], fault="load_failed"),
        case("timeout", "请求状态始终未知", [("cpu", 10), ("idle", 4)], fault="lost"),
        case("ownership", "托管归属改变", [("cpu", 7), ("foreign", 4)]),
        case("repeat", "冷却后第二个阶段", [("cpu", 8), ("idle", 3), ("cpu", 13), ("idle", 8)]),
        case("cold", "缺少持续时间证据", [("cpu", 10), ("idle", 3)], history_ms=[]),
        case("inflight", "加载期间出现告警", [("cpu", 4), ("latency", 2), ("idle", 7)], load_ms=2600),
    ]


def setup(case):
    check(
        set(case)
        <= {"name", "label", "segments", "policy", "history_ms", "load_ms", "restore_ms", "fault"},
        "Unexpected scenario field",
    )
    check(
        isinstance(case["name"], str)
        and case["name"].isascii()
        and case["name"].replace("-", "").isalnum()
        and isinstance(case["label"], str)
        and case["label"],
        "Invalid name or label",
    )
    ref = synthetic()
    policy = case.get("policy", RUSTY)
    check(
        policy in POLICIES and case.get("fault") in (None, "lost", "load_failed", "restore_failed"),
        "Invalid mock policy or fault",
    )
    if policy == LAVD:
        # Fit a separate synthetic teacher for the second candidate. Never alter a frozen model.
        for group in ref.profiles.groups.values():
            group[RUSTY], group[LAVD] = group[LAVD], group[RUSTY]
        ref = replace(ref, model=fit(ref.profiles, ref.rules))
    gate = Gate(ref.rules)
    for p, (load, restore) in COST.items():
        for i in range(6):
            gate.costs.observe(p, f"seed-{p}-{i}-load", load, f"seed-{p}-{i}-restore", restore)
    for i, t in enumerate(case.get("history_ms", [30000] * 6)):
        gate.durations.observe(f"phase-{i}", "cpu", policy, t, t)
    check(all(ms(case.get(k, 0)) for k in ("load_ms", "restore_ms")), "Invalid virtual delay")
    return ref, gate


class Simulator:
    """The teacher sees one window at a time. The fake backend sees only the pending ticket."""

    def __init__(self, case, limits=None):
        self.case = case
        ref, gate = setup(case)
        self.engine = Engine(ref, "synthetic")
        self.machine = Lifecycle(gate, case["name"], limits or Limits())
        self.windows = []

    def advance(self, end):
        m = self.machine
        while m.pending and m.due is not None:
            req = m.pending
            load = req.action == "load"
            policy = req.target if load else req.previous
            delay = self.case.get(req.action + "_ms", COST[policy][int(not load)])
            finish = req.start + delay
            fault = self.case.get("fault")
            # After the first soft timeout, only a query can supply the final snapshot.
            if delay < m.limits.soft_ms and fault != "lost":
                if finish > end:
                    break
                at = finish
            else:
                if m.due > end:
                    break
                at = m.due
                m.tick(at)
                if m.state == "blocked" or fault == "lost" or finish > at:
                    continue
            ok = fault != req.action + "_failed"
            active = req.target if ok else req.previous
            m.receipt(
                at,
                req.id,
                req.previous,
                active,
                ok=ok,
                owner=req.id if load and ok else None,
                elapsed_ms=delay,
            )

    def frame(self, i, kind):
        check(kind in KINDS, "Unknown segment")
        self.advance(i * 1000)
        m = self.machine
        sample = demo_event(
            i,
            cpu=0.04 if kind == "idle" else 1.0,
            ctxt=2500 if kind == "outside" else 44,
            policy=m.active,
            mixed=kind in ("mixed", "latency"),
            bad=kind == "latency",
        )
        if kind == "idle":
            sample["sample"]["workload_features"]["runq_len_avg"] = 0
            sample["application"]["throughput_mib_s"] = 0
        elif kind == "missing":
            sample["application"] = None
        elif m.active != DEFAULT:
            sample["application"]["throughput_mib_s"] = 2550 if kind == "slower" else 3600
        row = self.engine.step(**sample)
        self.windows.append(row)
        event = m.window(row, owner=m.owner if kind != "foreign" else "other-owner")
        # A V3 suggestion generated inside cooldown was never used. Require fresh
        # confirmation after cooldown, retaining the safety latch and recognizer.
        if m.state == "cooldown":
            self.engine.router = None
        return event

    def run(self):
        index = 0
        for segment in self.case["segments"]:
            n = segment["windows"]
            check(
                set(segment) == {"kind", "windows"} and ms(n) and 0 < n <= 3000 - index,
                "Invalid segment length",
            )
            for _ in range(n):
                index += 1
                self.frame(index, segment["kind"])
        check(index, "Empty trace")
        # Finish outstanding simulated RPCs, but never invent an idle tail or restoration.
        self.advance(index * 1000 + self.machine.limits.hard_ms)
        return report(self.machine, index)


def report(machine, count):
    events = machine.events

    def total(action):
        return sum(e["action"] == action for e in events)

    return {
        "name": machine.name,
        "windows": count,
        "execution": False,
        "loads": total("load"),
        "restores": total("restore"),
        "queries": total("query"),
        "rechecks": sum(bool(e.get("recheck")) for e in events),
        "last_state": machine.state,
        "last_verified": machine.active,
        "needs_review": machine.state == "blocked"
        or machine.pending is not None
        or machine.active != DEFAULT,
        "pending_id": machine.pending.id if machine.pending else None,
        "limits": asdict(machine.limits),
        "events": events,
    }
