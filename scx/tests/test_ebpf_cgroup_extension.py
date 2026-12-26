"""End-to-end unit and real-subprocess fault-injection tests for eBPF + cgroup v2 extension."""

import asyncio
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from agent.extension import CgroupClient, CgroupRules, CgroupThrottleSkill, ExtensionController
from agent.resourcectl import ResourcectlError
from eulerscope import extension
from eulerscope.__main__ import main, parse


def make_sample(
    idx: int,
    *,
    cpu: float = 0.88,
    wakeups: int = 400,
    p99_us: int | None = 3500,
    samples: int = 400,
    attached: bool = True,
    weight: int = 100,
    quota: str = "max 100000",
    bg_usec: int = 600_000,
    group: str = "eulerscope-bg",
):
    return {
        "schema_version": "1.1",
        "sample_id": f"s:{idx}",
        "ts_ms": idx * 1000,
        "window_ms": 1000,
        "active_policy": "default",
        "workload_features": {
            "cpu_util": cpu,
            "iowait_pct": 0.0,
            "runq_len_avg": 4.0,
            "ctxt_per_s": 1500,
            "voluntary_ctxt_ratio": None,
        },
        "perf_feedback": {
            "cpu_psi_some_pct": 20.0,
            "sched_lat_p99_us": p99_us,
            "sched_lat_samples": samples,
        },
        "cgroup_stats": {
            "group": group,
            "cgroup_id": 77,
            "cpu_weight": weight,
            "cpu_max": quota,
            "tasks": 2,
            "usage_usec_delta": bg_usec,
            "nr_periods_delta": 10,
            "nr_throttled_delta": 4 if weight < 100 else 0,
            "throttled_usec_delta": 300_000 if weight < 100 else 0,
            "ebpf_hook": {
                "attached": attached,
                "source": "ebpf_tracepoint",
                "probes": ["tracepoint:sched:sched_wakeup", "tracepoint:sched:sched_switch"],
                "wakeup_events": wakeups,
                "switch_events": wakeups * 2,
                "runq_lat_p99_us": p99_us,
                "runq_lat_samples": samples,
            },
        },
    }


class SkillGuards(unittest.TestCase):
    def test_small_sample_and_detached_probe_guards(self):
        skill = CgroupThrottleSkill()
        for i in range(1, 5):
            d = skill(make_sample(i, samples=49, p99_us=9000))
            self.assertEqual(d.action, "abstain")
            self.assertEqual(d.reason, "insufficient_ebpf_samples")
        for i in range(5, 8):
            d = skill(make_sample(i, attached=False, samples=500, p99_us=9000))
            self.assertEqual(d.action, "abstain")
            self.assertEqual(d.reason, "ebpf_hook_detached")

    def test_no_self_oscillation_when_p99_drops_under_throttle(self):
        skill = CgroupThrottleSkill()
        self.assertEqual(skill(make_sample(1)).action, "wait")
        self.assertEqual(skill(make_sample(2)).action, "set")
        # Once throttled, P99 drops to 580 us while mixed workload remains active.
        for i in range(3, 7):
            d = skill(make_sample(i, weight=25, quota="60000 100000", p99_us=580))
            self.assertEqual(d.action, "hold")
            self.assertEqual(d.reason, "throttled_healthy")
        # When system becomes idle (low wakeups -> naturally < 50 samples, probe still attached),
        # reset reason must be contention_cleared rather than ebpf_telemetry_lost.
        d7 = skill(make_sample(7, cpu=0.18, wakeups=12, samples=12, p99_us=190, weight=25, quota="60000 100000"))
        self.assertEqual(d7.reason, "observe_before_reset")
        d8 = skill(make_sample(8, cpu=0.16, wakeups=10, samples=10, p99_us=175, weight=25, quota="60000 100000"))
        self.assertEqual(d8.action, "reset")
        self.assertEqual(d8.reason, "contention_cleared")


class SubprocessExtension(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.slice_dir = extension.make_cgroup_tree(self.root)
        self.runtime_dir = self.root / "runtime"
        self.cg_dir = self.slice_dir / extension.GROUP

    def tearDown(self):
        self.tmp.cleanup()

    def client(self, *, fault="none", delay_ms=0):
        return CgroupClient(
            [
                sys.executable,
                "-E",
                "-s",
                "-B",
                str(extension.EXT_CLI),
                "--cgroup-root",
                str(self.slice_dir),
                "--runtime-dir",
                str(self.runtime_dir),
                "--fault",
                fault,
                "--delay-ms",
                str(delay_ms),
            ]
        )

    async def test_whitelist_and_bounds_enforced(self):
        c = self.client()
        for bad_group in ("system.slice", "../escape", "root", "eulerscope-../x"):
            st = await c.status(bad_group)
            self.assertFalse(st["ok"])
            self.assertEqual(st["error_code"], "INVALID_TARGET")
        res = await c.set_limits("req-bad-w", extension.GROUP, 0, "60000:100000", 2.0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "INVALID_TARGET")
        res2 = await c.set_limits("req-bad-m", extension.GROUP, 50, "200:100000", 2.0)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["error_code"], "INVALID_TARGET")

    async def test_duplicate_request_id_rejected(self):
        c = self.client()
        r1 = await c.set_limits("dup-1", extension.GROUP, 40, "70000:100000", 2.0)
        self.assertTrue(r1["ok"])
        r2 = await c.set_limits("dup-1", extension.GROUP, 50, "70000:100000", 2.0)
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error_code"], "BUSY")
        r3 = await c.reset("dup-reset", extension.GROUP, 2.0)
        self.assertTrue(r3["ok"])

    async def test_preview_registers_no_write_tools(self):
        c = self.client()
        events = []
        ctrl = ExtensionController(c, lambda t, k, d: events.append(d), apply=False, simulated=True)
        for tool_name in ("cgroup.set", "cgroup.reset"):
            with self.assertRaises(KeyError):
                ctrl.tools[tool_name]

        async def feed(session):
            for i in (1, 2, 3):
                if not await session.step(make_sample(i)):
                    break

        await ctrl.run(feed)
        self.assertEqual(ctrl.outcome, "would_throttle")
        self.assertEqual(ctrl.sent, [])
        self.assertEqual((self.cg_dir / "cpu.weight").read_text().strip(), "100")

    async def test_atomic_rollback_on_verify_mismatch(self):
        c = self.client(fault="verify_mismatch")
        events = []
        ctrl = ExtensionController(c, lambda t, k, d: events.append(d), apply=True, simulated=True)

        async def feed(session):
            for i in (1, 2):
                if not await session.step(make_sample(i)):
                    break

        await ctrl.run(feed)
        self.assertEqual(ctrl.outcome, "fault_recovered_default")
        self.assertEqual((self.cg_dir / "cpu.weight").read_text().strip(), "100")
        self.assertEqual((self.cg_dir / "cpu.max").read_text().strip(), "max 100000")
        self.assertTrue(any(e.get("event") == "cgroup_fault_recovered" for e in events))

    async def test_interrupt_after_throttle_auto_resets(self):
        c = self.client()
        events = []
        ctrl = ExtensionController(c, lambda t, k, d: events.append(d), apply=True, simulated=True)

        async def interrupt(session):
            await session.step(make_sample(1))
            await session.step(make_sample(2))
            self.assertEqual((self.cg_dir / "cpu.weight").read_text().strip(), "25")
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await ctrl.run(interrupt)
        self.assertEqual((self.cg_dir / "cpu.weight").read_text().strip(), "100")
        self.assertEqual((self.cg_dir / "cpu.max").read_text().strip(), "max 100000")
        self.assertEqual(len(ctrl.confirmed), 2)
        self.assertTrue(any(e.get("reason") == "end_of_session" for e in events))

    async def test_external_takeover_fails_closed_without_touching_cgroup(self):
        c = self.client()
        events = []
        ctrl = ExtensionController(c, lambda t, k, d: events.append(d), apply=True, simulated=True)

        async def tampered_feed(session):
            await session.step(make_sample(1))
            await session.step(make_sample(2))
            # External operator overwrites cpu.weight directly in cgroupfs.
            (self.cg_dir / "cpu.weight").write_text("88\n", encoding="utf-8")
            await session.step(make_sample(3, weight=88, quota="60000 100000"))

        with self.assertRaises(ResourcectlError):
            await ctrl.run(tampered_feed)
        self.assertEqual(len(ctrl.sent), 1)
        self.assertEqual((self.cg_dir / "cpu.weight").read_text().strip(), "88")
        self.assertFalse(any(e.get("reason") == "end_of_session" for e in events))
        self.assertTrue(any(e.get("event") == "handoff" for e in events))

    def test_cli_ext_demo_and_isolation(self):
        self.assertFalse(parse(["ext"]).apply)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parse(["ext-demo", "--apply"])
        out = self.root / "ext-out"
        with contextlib.redirect_stdout(io.StringIO()):
            rc = main(["ext-demo", "--out", str(out)])
        self.assertEqual(rc, 0)
        summary = json.loads((out / "result.json").read_text())
        self.assertTrue(summary["complete"])
        self.assertEqual(summary["real_requests"], 0)
        self.assertEqual(
            set(summary["windows"]),
            {"ext_loop", "ext_starve", "ext_fault", "ext_timeout"},
        )
        self.assertTrue((out / "index.html").is_file())


if __name__ == "__main__":
    unittest.main()
