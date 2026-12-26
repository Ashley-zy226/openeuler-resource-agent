"""eBPF + cgroup v2 extension demo (4 real-subprocess scenarios) and Linux live adapter."""

import asyncio
import json
import signal
import sys
import tempfile
from contextlib import aclosing
from pathlib import Path

from agent.extension import CgroupClient, CgroupRules, ExtensionController
from agent.extension.probe import capture
from agent.switch_cost.model import check

EXT_CLI = Path(__file__).resolve().parents[1] / "backend/cgroup_ebpf/resourcectl_ext"
GROUP = "eulerscope-bg"


def make_cgroup_tree(root: Path, group: str = GROUP) -> Path:
    slice_dir = root / "eulerscope.slice"
    cg = slice_dir / group
    cg.mkdir(parents=True)
    (cg / "cpu.weight").write_text("100\n", encoding="utf-8")
    (cg / "cpu.max").write_text("max 100000\n", encoding="utf-8")
    (cg / "cpu.stat").write_text(
        "usage_usec 1200000\nnr_periods 20\nnr_throttled 0\nthrottled_usec 0\n",
        encoding="utf-8",
    )
    (cg / "cgroup.procs").write_text("4101\n4102\n", encoding="utf-8")
    return slice_dir


def _row(
    idx: int,
    *,
    cpu: float,
    throttled_cpu: float | None = None,
    wakeups: int,
    p99_us: int | None,
    throttled_p99_us: int | None = None,
    samples: int | None = None,
    attached: bool = True,
    bg_usec: int = 920_000,
    throttled_bg_usec: int = 560_000,
):
    return {
        "ts_ms": idx * 1000,
        "system": {
            "cpu_util": cpu,
            "throttled_cpu_util": throttled_cpu if throttled_cpu is not None else cpu,
            "runq_len_avg": 4.0 if cpu >= 0.75 else 1.0,
            "ctxt_per_s": 1650 if wakeups >= 100 else 140,
            "cpu_psi_some_pct": 24.5 if cpu >= 0.75 else 0.8,
            "throttled_psi_pct": 6.2 if cpu >= 0.75 else 0.5,
        },
        "sim_stat_delta": {
            "usage_usec": bg_usec,
            "throttled_usage_usec": throttled_bg_usec,
            "nr_throttled_when_capped": 5 if cpu >= 0.75 else 0,
            "throttled_usec_when_capped": 360_000 if cpu >= 0.75 else 0,
        },
        "ebpf_hook": {
            "attached": attached,
            "source": "ebpf_tracepoint",
            "wakeup_events": wakeups,
            "switch_events": wakeups * 2 + 120,
            "runq_lat_p99_us": p99_us,
            "throttled_runq_lat_p99_us": (
                throttled_p99_us if throttled_p99_us is not None else p99_us
            ),
            "runq_lat_samples": wakeups if samples is None else samples,
        },
    }


def traces():
    return {
        # 1. Small-sample guard -> 2-window eBPF contention confirm -> cgroup.set -> P99 drops
        #    without self-oscillation -> contention ends -> cgroup.reset
        "ext_loop": [
            _row(1, cpu=0.82, wakeups=35, p99_us=3600, samples=22),
            _row(2, cpu=0.88, throttled_cpu=0.78, wakeups=380, p99_us=3420, throttled_p99_us=640),
            _row(3, cpu=0.90, throttled_cpu=0.79, wakeups=410, p99_us=3580, throttled_p99_us=610),
            _row(4, cpu=0.89, throttled_cpu=0.77, wakeups=405, p99_us=3510, throttled_p99_us=620),
            _row(5, cpu=0.87, throttled_cpu=0.76, wakeups=395, p99_us=3480, throttled_p99_us=590),
            _row(6, cpu=0.86, throttled_cpu=0.76, wakeups=390, p99_us=3440, throttled_p99_us=605),
            _row(7, cpu=0.22, throttled_cpu=0.20, wakeups=18, p99_us=210, throttled_p99_us=195, bg_usec=180_000, throttled_bg_usec=180_000),
            _row(8, cpu=0.18, throttled_cpu=0.18, wakeups=14, p99_us=180, throttled_p99_us=180, bg_usec=150_000, throttled_bg_usec=150_000),
        ],
        # 2. Background throughput/CPU drops below 25% SLA floor after throttling -> auto-reset
        "ext_starve": [
            _row(1, cpu=0.91, wakeups=420, p99_us=3750, throttled_p99_us=680),
            _row(2, cpu=0.92, wakeups=435, p99_us=3890, throttled_p99_us=650),
            _row(3, cpu=0.85, throttled_cpu=0.68, wakeups=410, p99_us=3600, throttled_p99_us=630, throttled_bg_usec=180_000),
            _row(4, cpu=0.84, throttled_cpu=0.66, wakeups=400, p99_us=3550, throttled_p99_us=625, throttled_bg_usec=165_000),
        ],
        # 3. Backend cpu.max write fails mid-update -> atomic rollback to 100/max + verified receipt
        "ext_fault": [
            _row(1, cpu=0.89, wakeups=390, p99_us=3350),
            _row(2, cpu=0.91, wakeups=415, p99_us=3620),
            _row(3, cpu=0.90, wakeups=400, p99_us=3500),
        ],
        # 4. Soft-timeout original-request query during reset after eBPF hook loss
        "ext_timeout": [
            _row(1, cpu=0.88, wakeups=370, p99_us=3280, throttled_p99_us=610),
            _row(2, cpu=0.90, wakeups=395, p99_us=3490, throttled_p99_us=595),
            _row(3, cpu=0.87, throttled_cpu=0.77, wakeups=385, p99_us=3400, throttled_p99_us=600),
            _row(4, cpu=0.86, throttled_cpu=0.76, wakeups=0, p99_us=None, samples=0, attached=False),
            _row(5, cpu=0.85, throttled_cpu=0.75, wakeups=0, p99_us=None, samples=0, attached=False),
        ],
    }


async def _run_case(name: str, rows: list[dict], emit, *, fault="none", delay_ms=0, soft_s=1.5):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        slice_dir = make_cgroup_tree(root)
        runtime_dir = root / "runtime"
        feed_path = root / "ebpf.jsonl"
        feed_path.write_text(
            "".join(json.dumps(r, allow_nan=False) + "\n" for r in rows),
            encoding="utf-8",
        )
        cmd = [
            sys.executable,
            "-E",
            "-s",
            "-B",
            str(EXT_CLI),
            "--cgroup-root",
            str(slice_dir),
            "--runtime-dir",
            str(runtime_dir),
            "--fault",
            fault,
            "--delay-ms",
            str(delay_ms),
        ]
        client = CgroupClient(cmd)
        clock = [0]
        ctrl = ExtensionController(
            client,
            emit,
            rules=CgroupRules(group=GROUP),
            track=name,
            apply=True,
            simulated=True,
            soft_s=soft_s,
            poll_s=0.04,
            hard_s=3.0,
            now=lambda: clock[0],
        )

        async def produce(session: ExtensionController):
            async with aclosing(
                session.tools["cgroup.sample"](
                    1000, GROUP, ebpf_events=feed_path, sync_stdin=True
                )
            ) as stream:
                async for sample in stream:
                    clock[0] = sample["ts_ms"]
                    if not await session.step(sample):
                        break

        await ctrl.run(produce)
        return ctrl


async def demo(emit):
    all_traces = traces()
    c1 = await _run_case("ext_loop", all_traces["ext_loop"], emit)
    check(len(c1.confirmed) == 2 and c1.outcome == "cgroup_restored", "ext_loop incomplete")

    c2 = await _run_case("ext_starve", all_traces["ext_starve"], emit)
    check(len(c2.confirmed) == 2 and c2.outcome == "cgroup_restored", "ext_starve incomplete")

    c3 = await _run_case("ext_fault", all_traces["ext_fault"], emit, fault="max_write_fail")
    check(c3.outcome == "fault_recovered_default" and c3.confirmed == [], "ext_fault rollback failed")

    c4 = await _run_case(
        "ext_timeout", all_traces["ext_timeout"], emit, delay_ms=140, soft_s=0.05
    )
    check(
        len(c4.confirmed) == 2 and c4.soft_timeouts >= 1 and c4.outcome == "cgroup_restored",
        "ext_timeout query failed",
    )


async def live_ext(group: str, windows: int, emit, *, apply: bool):
    check(sys.platform == "linux", "Live cgroup/eBPF mode requires openEuler / Linux cgroup v2")
    cmd = [sys.executable, "-E", "-s", "-B", str(EXT_CLI)]
    client = CgroupClient(cmd)
    track = "ext" if apply else "ext_preview"
    ctrl = ExtensionController(
        client,
        emit,
        rules=CgroupRules(group=group),
        track=track,
        apply=apply,
        simulated=False,
    )
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()

    def cancel_once():
        if not task.cancelling():
            task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, cancel_once)
    try:

        async def produce(session: ExtensionController):
            seen = 0
            while seen < windows:
                before_owner = session.owner
                async with aclosing(capture(session, group, windows-seen)) as stream:
                    async for sample in stream:
                        seen += 1
                        if not await session.step(sample):
                            return
                        if seen >= windows or session.owner != before_owner:
                            break

        await ctrl.run(produce)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
