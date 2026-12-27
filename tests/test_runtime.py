import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent.__main__ import replay
from agent.contracts import Intent, Window
from agent.runtime import Agent, Executor, exclusive, session
from skills.latency import LatencyProtectionSkill, SafetySkill
from tools.ports import DelegatedWeight, MemoryWeight
from tools.weights import WeightTool


def high(i):
    return Window(i, 1.8, (1000,) * 40, (1500000,) * 40)


class Runtime(unittest.TestCase):
    def test_parity(self):
        rows = [r for k in range(1, 9) for r in replay(k)]
        self.assertEqual(len(rows), 600)
        self.assertEqual(sum(r["receipt"]["changed"] for r in rows), 32)

    def test_integration(self):
        rows = [r for k in range(1, 5) for r in replay(k, "integration")]
        self.assertEqual(len(rows), 300)
        self.assertEqual(sum(r["receipt"]["changed"] for r in rows), 16)

    def test_override(self):
        s = SafetySkill()
        a = Agent(MemoryWeight(), [s, LatencyProtectionSkill()])
        a.step(high(1))
        self.assertEqual(a.step(high(2))[1].actual, 1000)
        s.stopped = True
        self.assertEqual(a.step(high(3))[1].actual, 100)
        s.stopped = False
        self.assertEqual(a.step(high(4))[1].actual, 100)

    def test_order(self):
        with self.assertRaises(ValueError):
            Agent(MemoryWeight(), []).step(high(2))

    def test_duplicate(self):
        with self.assertRaises(ValueError):
            Agent(MemoryWeight(), [SafetySkill(), SafetySkill()])

    def test_conflict(self):
        e = Executor(MemoryWeight())
        x = Intent("a", 1000, "protect")
        self.assertIs(e.execute("id", x), e.execute("id", x))
        with self.assertRaises(ValueError):
            e.execute("id", Intent("a", 100, "quiet"))

    def test_drift(self):
        p = MemoryWeight()
        p.value = 999
        with self.assertRaises(RuntimeError):
            Executor(p).execute("a", Intent("s", 100, "restore"))
        self.assertEqual(p.value, 999)

    def test_bounds(self):
        with self.assertRaises(ValueError):
            Executor(MemoryWeight()).execute("a", Intent("s", 999, "bad"))

    def test_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lock"
            cmd = [
                sys.executable,
                "-EsB",
                "-c",
                "from agent.runtime import exclusive; import sys"
                + chr(10)
                + "try:"
                + chr(10)
                + " with exclusive(sys.argv[1]): pass"
                + chr(10)
                + "except OSError: sys.exit(7)",
                str(path),
            ]
            with exclusive(path):
                self.assertEqual(subprocess.run(cmd).returncode, 7)
            self.assertEqual(subprocess.run(cmd).returncode, 0)

    def test_group_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for name in ("fg", "bg"):
                (d / name).mkdir()
                (d / name / "cpu.weight").write_text("100")
            (d / "fg/cgroup.procs").write_text("77")
            port = DelegatedWeight(WeightTool(d / "fg", d / "bg", 77, d))
            with self.assertRaisesRegex(RuntimeError, "injected"):
                with session(port, [LatencyProtectionSkill()], d / "lock") as a:
                    a.step(high(1))
                    a.step(high(2))
                    self.assertEqual(port.read(), 1000)
                    raise RuntimeError("injected")
            self.assertEqual(port.read(), 100)
