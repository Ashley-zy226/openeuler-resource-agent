from collections.abc import Iterable
from contextlib import contextmanager
from uuid import uuid4

from .contracts import Intent, Receipt, Skill, WeightPort, Window


@contextmanager
def exclusive(path):
    with open(path, "a+b") as f:
        import os

        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class Executor:
    """One exclusive session, deduplication scoped to this session."""

    def __init__(self, port: WeightPort):
        self.port = port
        self.expected = 100
        self.history = {}

    def execute(self, key: str, intent: Intent) -> Receipt:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("invalid request ID")
        if type(intent.target) is not int or intent.target not in (100, 1000):
            raise ValueError("invalid weight")
        if key in self.history:
            old, receipt = self.history[key]
            if old != intent:
                raise ValueError("request conflict")
            return receipt
        old = self.port.read()
        if old != self.expected:
            raise RuntimeError("unexpected weight")
        if old != intent.target:
            self.port.write(intent.target, intent.reason)
            self.expected = intent.target
        actual = self.port.read()
        if actual != intent.target:
            raise RuntimeError("readback failed")
        receipt = Receipt(key, old, actual, actual != old)
        self.history[key] = (intent, receipt)
        return receipt


class Agent:
    def __init__(self, port: WeightPort, skills: Iterable[Skill]):
        self.executor = Executor(port)
        self.skills = list(skills)
        names = [s.name for s in self.skills]
        if len(set(names)) != len(names):
            raise ValueError("duplicate skill")
        self.index = 0

    def step(self, w: Window) -> tuple[Intent, Receipt]:
        if type(w.i) is not int or w.i != self.index + 1:
            raise ValueError("window order")
        proposals = []
        for skill in self.skills:
            intent = skill.decide(w)
            if intent is not None:
                if intent.source != skill.name:
                    raise ValueError("source mismatch")
                proposals.append(intent)
        # Registration order defines priority. An emergency release always wins.
        chosen = proposals[0] if proposals else Intent("fallback", 100, "idle")
        for proposal in proposals:
            if proposal.source == "safety" and proposal.target == 100:
                chosen = proposal
                break
        receipt = self.executor.execute(uuid4().hex, chosen)
        for skill in self.skills:
            skill.feedback(receipt)
        self.index = w.i
        return chosen, receipt

    def restore(self):
        return self.executor.execute(uuid4().hex, Intent("safety", 100, "session_end"))


@contextmanager
def session(port, skills, path):
    with exclusive(path):
        if port.read() != 100:
            raise RuntimeError("initial weight not neutral")
        a = Agent(port, skills)
        try:
            yield a
        finally:
            a.restore()
