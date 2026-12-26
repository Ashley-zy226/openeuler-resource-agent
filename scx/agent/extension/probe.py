"""Bounded bpftrace telemetry for a dedicated group with fixed membership."""

import asyncio
import contextlib
from pathlib import Path

from agent.switch_cost.model import check

TEMPLATE = Path(__file__).resolve().parents[2] / "backend/cgroup_ebpf/cgroup_hook.bt"


def members(group, inode):
    check(not group.is_symlink() and group.stat().st_ino == inode, "Changed cgroup")
    tids = sorted(set(map(int, (group / "cgroup.threads").read_text().split())))
    check(
        0 < len(tids) <= 64 and all(1 < t < 2**31 for t in tids),
        "Require 1..64 stable workload threads",
    )
    return tuple(tids)


def program(tids):
    init = " ".join(f"@member[(uint64){int(t)}] = 1;" for t in tids)
    return TEMPLATE.read_text().replace("/* MEMBERS */", init)


async def window(reader):
    latencies = []
    wakes = switches = 0
    for _ in range(50001):
        line = await reader.readline()
        if line == b"W\n":
            wakes += 1
        elif line == b"S\n":
            switches += 1
        elif line.startswith(b"L ") and line[2:].strip().isdigit():
            switches += 1
            latencies.append(int(line[2:]))
        elif line.startswith(b"T ") and line[2:].strip().isdigit():
            latencies.sort()
            n = len(latencies)
            return int(line[2:]), {
                "attached": True,
                "source": "bpftrace_live",
                "probes": [
                    "tracepoint:sched:sched_wakeup",
                    "tracepoint:sched:sched_switch",
                ],
                "wakeup_events": wakes,
                "switch_events": switches,
                "runq_lat_samples": n,
                "runq_lat_p99_us": latencies[(99 * n - 1) // 100] if n else None,
            }
        else:
            raise ValueError("Probe stopped or malformed bpftrace output")
    raise ValueError("Excessive probe event volume")


async def capture(session, group, count):
    """Discard the attach interval and prime the cgroup counters on its boundary."""
    directory = Path("/sys/fs/cgroup/eulerscope.slice") / group
    tids = members(directory, session.cgroup_id)
    proc = await asyncio.create_subprocess_exec(
        "bpftrace",
        "-q",
        "-B",
        "line",
        "-e",
        program(tids),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    diagnostic = asyncio.create_task(proc.stderr.readline())
    try:
        async with contextlib.aclosing(
            session.tools["cgroup.sample"](
                1000, group, max_windows=count + 1, sync_stdin=True
            )
        ) as samples:
            previous = last = None
            for i in range(count + 1):
                tick, hook = await asyncio.wait_for(window(proc.stdout), 3 if i else 15)
                sample = await asyncio.wait_for(anext(samples), 1)
                if diagnostic.done() and diagnostic.result():
                    raise ValueError(
                        "bpftrace diagnostic: "
                        + diagnostic.result().decode(errors="replace")[:300]
                    )
                cg = sample["cgroup_stats"]
                check(
                    proc.returncode is None
                    and cg["cgroup_id"] == session.cgroup_id
                    and members(directory, session.cgroup_id) == tids,
                    "Group or probe changed",
                )
                if previous is not None:
                    check(
                        900_000_000 <= tick - previous <= 1_100_000_000
                        and 900 <= sample["ts_ms"] - last <= 1100,
                        "Stale or partial probe interval",
                    )
                    cg["ebpf_hook"] = hook
                    sample["perf_feedback"].update(
                        sched_lat_samples=hook["runq_lat_samples"],
                        sched_lat_p99_us=hook["runq_lat_p99_us"],
                    )
                    yield sample
                previous, last = tick, sample["ts_ms"]
    finally:
        diagnostic.cancel()
        await asyncio.gather(diagnostic, return_exceptions=True)
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
        try:
            await asyncio.wait_for(proc.communicate(), 2)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.communicate()
