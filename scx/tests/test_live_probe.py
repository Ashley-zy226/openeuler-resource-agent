"""No privileges or kernel instrumentation needed for the live-stream contract."""

import asyncio
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent.extension import CgroupClient, probe
from eulerscope.__main__ import parse
from eulerscope.extension import EXT_CLI, GROUP, make_cgroup_tree


class Probe(unittest.IsolatedAsyncioTestCase):
    async def test_percentile_and_interval_reset(self):
        stream = asyncio.StreamReader()
        stream.feed_data(
            b"W\nS\n"
            + b"".join(f"L {i}\n".encode() for i in range(100, 0, -1))
            + b"T 100\nT 200\n"
        )
        stream.feed_eof()
        tick, row = await probe.window(stream)
        self.assertEqual(
            (tick, row["runq_lat_p99_us"], row["switch_events"], row["wakeup_events"]),
            (100, 99, 101, 1),
        )
        self.assertIsNone((await probe.window(stream))[1]["runq_lat_p99_us"])
        with self.assertRaises(ValueError):
            await probe.window(stream)

    async def test_invalid_stream(self):
        for line in [b"L -2\n", b"Lost 1 events\n", b"T x\n"]:
            reader = asyncio.StreamReader()
            reader.feed_data(line)
            with self.assertRaises(ValueError):
                await probe.window(reader)

    def test_membership(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = Path(tmp)
            tids = group / "cgroup.threads"
            tids.write_text("22\n33\n")
            inode = group.stat().st_ino
            body = probe.program(probe.members(group, inode))
            self.assertIn("@member[(uint64)22]", body)
            self.assertNotIn("/* MEMBERS */", body)
            with self.assertRaises(ValueError):
                probe.members(group, inode + 1)
            tids.write_text("")
            with self.assertRaises(ValueError):
                probe.members(group, inode)

    def test_no_file_driven_live_actuation(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parse(["ext", "--apply", "--ebpf-events", "stale.jsonl"])

    async def test_sync_backend_and_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            groups = make_cgroup_tree(root)
            backend = CgroupClient(
                [
                    sys.executable,
                    "-EsB",
                    EXT_CLI,
                    "--cgroup-root",
                    groups,
                    "--runtime-dir",
                    root / "state",
                ]
            )
            session = SimpleNamespace(
                cgroup_id=(groups / GROUP).stat().st_ino,
                tools={"cgroup.sample": backend.sample},
            )
            spawn = asyncio.create_subprocess_exec

            async def launch(*args, **kwargs):
                if args[0] == "bpftrace":
                    args = (
                        sys.executable,
                        "-uc",
                        "import time; print('L 1\\nT 1000000000'); time.sleep(1.05); print('W\\nL 3500\\nT 2000000000'); time.sleep(10)",
                    )
                return await spawn(*args, **kwargs)

            with (
                patch.object(probe, "members", return_value=(42,)),
                patch.object(asyncio, "create_subprocess_exec", launch),
            ):
                records = [r async for r in probe.capture(session, GROUP, 1)]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["perf_feedback"]["sched_lat_p99_us"], 3500)
            self.assertEqual(
                records[0]["cgroup_stats"]["ebpf_hook"]["runq_lat_samples"], 1
            )
