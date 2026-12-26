import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from eulerscope.executor import ForegroundLoop, Simulated
from eulerscope.foreground import _journal, _managed, _Weights, live_foreground
from eulerscope.observation import FG, MS, Stream
from eulerscope.unified import replay_trial

W = 200 * MS


class Policy(unittest.TestCase):
    def setUp(self):
        self.backend = Simulated(Stream("session", "fg", FG))
        self.loop = ForegroundLoop(self.backend, start_ns=0)
        self.n = 0

    def step(self, x=1_200_000, busy=1.7, n=40):
        self.n += 1
        return self.loop.tick(
            index=self.n,
            end_ns=self.n * W,
            busy=busy,
            waits=[10000] * n,
            latencies=[x] * n,
        ).decision.reason

    def activate(self):
        self.assertEqual([self.step(), self.step()], ["high", "protect"])
        self.assertEqual(self.backend.read().current, 1000)

    def test_cycles(self):
        for _ in range(2):
            self.activate()
            self.assertEqual(
                [self.step(100_000) for _ in range(3)], ["hold", "hold", "quiet"]
            )
            self.assertEqual([self.step() for _ in range(5)], ["cooldown"] * 5)
        self.assertEqual([self.step(), self.step()], ["high", "budget"])

    def test_sparse(self):
        self.assertEqual(
            [self.step(7 * MS, n=20) for _ in range(5)],
            ["high", "backlog_protect", "hold", "hold", "coverage_timeout"],
        )

    def test_missing(self):
        self.activate()
        self.assertEqual(self.step(n=0), "missing")
        self.assertEqual(self.backend.read().current, 100)

    def test_background(self):
        self.activate()
        self.assertEqual(
            [self.step(busy=0.7) for _ in range(2)], ["hold", "background_floor"]
        )
        self.assertEqual([self.step() for _ in range(10)], ["cooldown"] * 10)

    def test_regression(self):
        self.activate()
        self.assertEqual([self.step(3 * MS) for _ in range(2)], ["hold", "regression"])

    def test_nonfinite(self):
        self.activate()
        self.assertEqual(self.step(busy=float("nan")), "invalid_application")
        self.assertEqual(self.backend.read().current, 100)

    def test_weak_tail(self):
        for i in range(1, 5):
            step = self.loop.tick(
                index=i,
                end_ns=i * W,
                busy=1.8,
                waits=[300000] * 4 + [1] * 36,
                latencies=[MS] * 4 + [150000] * 36,
            )
            self.assertEqual(step.decision.reason, "hold")

    def test_duplicate(self):
        self.step()
        with self.assertRaises(ValueError):
            self.loop.tick(index=1, end_ns=W, busy=1, waits=[], latencies=[])

    def test_no_decision_leak(self):
        rows = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "eulerscope/data/v402_windows.json"
            ).read_bytes()
        )["2"]
        rows[0]["reason"] = "hold"
        with self.assertRaisesRegex(ValueError, "decision mismatch"):
            replay_trial("2", rows)

    def test_timeout_original_only(self):
        self.step()
        submit = self.backend.submit

        def timeout(req):
            submit(req)
            raise TimeoutError()

        with patch.object(self.backend, "submit", side_effect=timeout) as submit_mock:
            self.step()
            ex = self.loop.executor
            self.assertEqual(ex.step(3 * W).decision.action, "wait")
            result = ex.step(10 * W)
            self.assertEqual(result.decision.action, "query")
            self.assertEqual(result.ack.action, "ack")
            submit_mock.assert_called_once()
        self.assertEqual(self.loop.close(11 * W).receipt.readback.current, 100)


class Adapter(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / "audit"
        for name, value in {
            "fg/cpu.weight": "100",
            "bg/cpu.weight": "100",
            "fg/cpu.max": "max 100000",
            "bg/cpu.max": "max 100000",
            "fg/cgroup.procs": "70",
            "70/stat": "70 (child) " + "0 " * 19 + "123",
            "sys/kernel/random/boot_id": "boot",
            "state": "disabled",
            "enable_seq": "17",
        }.items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(value)
        self.now = 0
        clock = patch(
            "eulerscope.foreground.monotonic_ns", side_effect=lambda: self.now
        )
        clock.start()
        self.addCleanup(clock.stop)
        # A regular file, unlike cpu.weight, keeps trailing bytes on a shorter write.
        write = os.write

        def fake_write(fd, data):
            os.ftruncate(fd, 0)
            return write(fd, data)

        fake = patch("eulerscope.foreground.os.write", side_effect=fake_write)
        fake.start()
        self.addCleanup(fake.stop)

    def activate(self, s):
        for i in (1, 2):
            self.now = i * W
            s.tick(
                index=i,
                end_ns=self.now,
                busy=1.7,
                waits=[1] * 40,
                latencies=[2 * MS] * 40,
            )
        self.assertEqual((self.root / "fg/cpu.weight").read_text(), "1000")

    def test_disabled(self):
        with self.assertRaises(PermissionError), live_foreground(pid=70, start_ns=0):
            pass

    def test_cleanup_and_log(self):
        with _journal(self.log) as log:
            with (
                self.assertRaisesRegex(ValueError, "interrupt"),
                _managed(_Weights(self.root, self.root, self.root, 70, log), 0, 2) as s,
            ):
                self.activate(s)
                (self.root / "fg/cgroup.procs").write_text("")
                raise ValueError("interrupt")
            self.assertEqual((self.root / "fg/cpu.weight").read_text(), "100")
        self.assertEqual(
            [json.loads(x)["event"] for x in self.log.read_text().splitlines()],
            ["opened", "intent", "verified", "intent", "verified", "closed"],
        )

    def test_membership_change(self):
        with _journal(self.log) as log:
            with (
                self.assertRaises(RuntimeError),
                _managed(_Weights(self.root, self.root, self.root, 70, log), 0, 2) as s,
            ):
                self.activate(s)
                (self.root / "fg/cgroup.procs").write_text("71")
            self.assertEqual((self.root / "fg/cpu.weight").read_text(), "1000")
        with self.assertRaises(RuntimeError), _journal(self.log):
            pass

    def test_lock(self):
        with _journal(self.log), self.assertRaises(BlockingIOError), _journal(self.log):
            pass

    def test_kernel_drift(self):
        with _journal(self.log) as log:
            backend = _Weights(self.root, self.root, self.root, 70, log)
            (self.root / "enable_seq").write_text("18")
            with self.assertRaises(RuntimeError):
                backend.read()
