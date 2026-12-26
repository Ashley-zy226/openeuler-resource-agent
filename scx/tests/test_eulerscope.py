"""Portable RC acceptance. All scheduler writes go to an in-memory double."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent.resourcectl import ResourcectlError
from agent.shadow.reference import demo_event
from baseline import r2
from eulerscope import core, live
from eulerscope.__main__ import main, replay
from eulerscope.report import project


class Release(unittest.TestCase):
    def setUp(self):
        self.ref = core.reference()

    def test_reference(self):
        self.assertEqual(len(self.ref.profiles.groups), 12)
        checks = core.evaluate(self.ref)
        self.assertEqual([v["chosen"] for v in checks], ["default"] * 6)
        self.assertAlmostEqual(
            sum(r["net"]["scx_rusty"] for r in checks) / 6, -8.11, places=2
        )
        self.assertEqual(len(list(core.five_windows(self.ref))), 5)

    def test_tampering(self):
        with patch.dict(core.PINS, cpu="0" * 64), self.assertRaises(ValueError):
            core.reference()

    def test_no_inferred_application_from_cpu(self):
        pipe = core.Pipeline(self.ref, "stream")
        for n in range(1, 9):
            row = pipe.step({"sample": demo_event(n)["sample"]})
            self.assertIsNone(row["target"])
            self.assertTrue(row["guard"]["block_changes"])
        self.assertEqual(row["rule"]["target"], "scx_rusty")
        self.assertEqual(row["lifecycle"]["action"], "hold")

    def test_replay_checks(self):
        seen = []
        original = core.load("five")[0]
        original["decision"]["target"] = "scx_lavd"
        original["execution"] = True
        line = json.dumps(original)
        with self.assertRaises(ValueError):
            replay([line, line], self.ref, lambda k, t, v: seen.append(v))
        self.assertFalse(seen[0]["execution"])
        self.assertIsNone(seen[0]["target"])
        self.assertEqual(len(seen), 1)

    def test_roundtrip_log_selection(self):
        log = []
        core.demo(
            self.ref,
            lambda track, kind, data: log.append(
                json.dumps({"track": track, "kind": kind, "data": data})
            ),
        )
        rows = []
        replay(log, self.ref, lambda key, kind, data: rows.append(data), track="five")
        self.assertEqual(
            [r["decision"] for r in rows],
            [r["decision"] for r in core.five_windows(self.ref)],
        )
        with self.assertRaises(ValueError):
            replay(log, self.ref, lambda *args: None)

    def test_no_implicit_apply(self):
        for cmd in (
            ["roundtrip"],
            ["watch", "--resourcectl", "/example", "--apply"],
            ["demo", "--apply"],
            ["roundtrip", "--app"],
        ):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(cmd)

    def test_no_browser_injection(self):
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()):
            src = Path(d) / "x"
            raw = demo_event(1)["sample"]
            raw["sample_id"] = "</script><script>alert(1)</script>"
            src.write_text(json.dumps(raw))
            main(["replay", str(src), "--out", d + "/out"])
            self.assertNotIn(raw["sample_id"], (Path(d) / "out/index.html").read_text())

    def test_simulation_boundaries(self):
        with (
            tempfile.TemporaryDirectory() as d,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
            patch.object(
                live.Resourcectl, "switch", side_effect=AssertionError("real switch")
            ),
        ):
            args = ["demo", "--out", d + "/show"]
            self.assertEqual(main(args), 0)
            dest = Path(d) / "show"
            log = (dest / "events.jsonl").read_bytes()
            self.assertEqual(main(args), 1)
            self.assertEqual(log, (dest / "events.jsonl").read_bytes())
            tracks = project([json.loads(s) for s in log.splitlines()])
            self.assertEqual(len(tracks), 8)
            self.assertEqual(len(tracks["roundtrip"]["windows"]), 36)
            self.assertEqual(
                [
                    a["result"]["elapsed_ms"]
                    for n, a in tracks["roundtrip"]["actions"]
                    if "result" in a
                ],
                [323, 102],
            )
            self.assertIn(
                "performance_loss", [e["reason"] for _, e in tracks["loss"]["actions"]]
            )
            self.assertEqual(
                tracks["timeout"]["actions"][-1][1]["reason"], "unresolved_request"
            )
            self.assertEqual(tracks["cold"]["actions"], [])
            self.assertEqual(
                sum(e["action"] == "restore" for _, e in tracks["slow"]["actions"]), 1
            )
            self.assertTrue((dest / "index.html").exists())

    def test_failure_evidence(self):
        with (
            tempfile.TemporaryDirectory() as d,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            src = Path(d) / "bad"
            src.write_text("{}")
            self.assertEqual(main(["replay", str(src), "--out", d + "/out"]), 1)
            self.assertFalse(
                json.loads((Path(d) / "out/result.json").read_text())["complete"]
            )
            self.assertFalse((Path(d) / "out/index.html").exists())


class FakeR2:
    def __init__(self, fault=None):
        self.fault = fault
        self.now = 0
        self.active = "default"
        self.calls = []
        self.result = None
        self.ticks = 50

    def observe(self, status):
        k = {
            "state": status["sched_ext_state"],
            "enable_seq": int(bool(self.calls)),
            "ops": None,
            "pid": status["pid"],
            "boot": "unit",
        }
        if status["pid"]:
            path = r2.PROGRAMS[self.active]
            k.update(
                ops=r2.OPS[self.active], exe=path, argv=[path], start_ticks=self.ticks
            )
        return k

    async def status(self):
        busy = self.active != "default"
        return {
            "schema_version": "1.1",
            "ok": True,
            "ts_ms": self.now,
            "active_policy": self.active,
            "sched_ext_state": "enabled" if busy else "disabled",
            "pid": 123 if busy else None,
            "managed_by_agent": busy,
            "in_flight_request_id": None,
            "last_switch_result": self.result,
            "error_code": None,
        }

    async def sample(self, interval):
        for i in range(1, 22):
            self.now = i * interval
            if self.calls and self.fault == "eof":
                return
            if self.calls and self.fault == "takeover":
                self.ticks += 1
            yield demo_event(
                i, cpu=1.0 if not self.calls else 0.05, policy=self.active
            )["sample"]

    async def switch(self, uid, target, timeout):
        self.calls.append((uid, target))
        if target == "default" and self.fault == "restore":
            raise ResourcectlError("Unknown restore status")
        self.result = {
            "schema_version": "1.1",
            "request_id": uid,
            "active_policy": target,
            "previous_policy": self.active,
            "ok": True,
            "elapsed_ms": 120,
            "error_code": None,
            "recovery": "not_needed",
        }
        self.active = target
        if self.fault == "soft":
            raise TimeoutError
        return self.result

    async def finish(self, timeout):
        pass


class Control(unittest.IsolatedAsyncioTestCase):
    async def drive(self, fake):
        events = []
        with (
            patch.object(r2, "observe", fake.observe),
            patch("agent.roundtrip.now_ms", side_effect=lambda: fake.now),
        ):
            await live.roundtrip(lambda k, t, e: events.append(e), 90, backend=fake)
        return events

    async def test_preflight_has_no_write_path(self):
        fake = FakeR2()
        with (
            patch.object(live, "require_r2", return_value=r2.DIGESTS),
            patch.object(live, "FixedR2") as fixed,
            patch.object(live.os, "cpu_count", return_value=2),
            patch.object(
                live.os, "sched_getaffinity", create=True, return_value={0, 1}
            ),
        ):
            fixed.return_value.check = fake.status
            receipt = await live.preflight()
            self.assertFalse(receipt["start_authorized"])
            self.assertEqual(receipt["before"]["active_policy"], "default")
            fixed.return_value.samples.assert_not_called()

    async def test_watch_no_switch(self):
        fake = FakeR2()
        rows = []
        with (
            patch.object(live, "Resourcectl", return_value=fake),
            patch.object(live, "align", return_value=1),
        ):
            await live.watch(
                Path("unused"), 4, core.reference(), lambda t, k, v: rows.append(v)
            )
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(r["target"] is None for r in rows[:-1]))
        self.assertFalse(fake.calls)

    async def test_plain(self):
        fake = FakeR2()
        log = await self.drive(fake)
        self.assertEqual([target for _, target in fake.calls], ["scx_rusty", "default"])
        handoff = next(e for e in log if e["event"] == "handoff")
        self.assertEqual(handoff["status"]["active_policy"], "default")
        self.assertEqual(log[-1]["identity"]["state"], "disabled")
        self.assertEqual(len({uid for uid, _ in fake.calls}), 2)

    async def test_timeout_tracks_only_original(self):
        fake = FakeR2("soft")
        log = await self.drive(fake)
        self.assertEqual(
            [e["request_id"] for e in log if e["event"] == "status_checked"],
            [uid for uid, _ in fake.calls],
        )
        self.assertEqual(len(fake.calls), 2)

    async def test_eof_recovers_owned_load_but_fails_session(self):
        fake = FakeR2("eof")
        with self.assertRaises(ValueError):
            await self.drive(fake)
        self.assertEqual([p for _, p in fake.calls], ["scx_rusty", "default"])

    async def test_no_retry_after_uncertain_restore(self):
        fake = FakeR2("restore")
        with self.assertRaises(ResourcectlError):
            await self.drive(fake)
        self.assertEqual(len(fake.calls), 2)

    async def test_no_touch_after_takeover(self):
        fake = FakeR2("takeover")
        with self.assertRaises(ResourcectlError):
            await self.drive(fake)
        self.assertEqual(len(fake.calls), 1)


if __name__ == "__main__":
    unittest.main()
