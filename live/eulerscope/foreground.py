"""Opt-in adapter for A's pre-created Linux agentv4-N.service/{control,fg,bg}."""

import fcntl
import json
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from time import monotonic_ns
from uuid import uuid4

from .arbiter import Receipt, State
from .executor import ForegroundLoop
from .observation import FG, PERIOD, Stream, allowed, count


def require(ok, why):
    if not ok:
        raise RuntimeError(why)


def read(path):
    return path.read_text().strip()


@contextmanager
def _journal(path):
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a+") as log:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        log.seek(0)
        last = None
        for line in log:
            last = json.loads(line)
        require(
            last is None or last["event"] == "closed",
            "unresolved journal, inspect before continuing",
        )
        yield log


class _Weights:
    def __init__(self, root, kernel, proc, pid, log):
        self.root, self.kernel, self.proc, self.pid, self.log = (
            root,
            kernel,
            proc,
            pid,
            log,
        )
        self.fg, self.bg = root / "fg", root / "bg"
        self.identity = self._identity()
        self.birth = self._birth()
        self.stream = Stream(
            uuid4().hex, ":".join(map(str, (*self.identity, pid, self.birth))), FG
        )
        self.state = State(self.stream, 100)
        self.receipts = {}
        self.finishing = False
        self.read()

    def _identity(self):
        return (
            read(self.proc / "sys/kernel/random/boot_id"),
            read(self.kernel / "enable_seq"),
            self.fg.stat().st_ino,
            self.bg.stat().st_ino,
            (self.fg / "cpu.weight").stat().st_ino,
        )

    def _birth(self):
        return read(self.proc / str(self.pid) / "stat").rsplit(")", 1)[1].split()[19]

    def read(self):
        require(
            self._identity() == self.identity
            and read(self.kernel / "state") == "disabled",
            "scope or scheduler drift",
        )
        require(
            read(self.bg / "cpu.weight") == "100"
            and all(read(g / "cpu.max") == "max 100000" for g in (self.fg, self.bg)),
            "background or quota drift",
        )
        members = read(self.fg / "cgroup.procs").split()
        if members or not self.finishing:
            require(
                members == [str(self.pid)] and self._birth() == self.birth,
                "foreground membership changed",
            )
        require(read(self.fg / "cpu.weight") == str(self.state.current), "weight drift")
        return self.state

    def record(self, event, **data):
        self.log.write(
            json.dumps(
                {
                    "event": event,
                    "session": self.stream.session_id,
                    "scope": self.stream.scope_id,
                    "ns": monotonic_ns(),
                    **data,
                }
            )
            + "\n"
        )
        self.log.flush()
        os.fsync(self.log.fileno())

    def submit(self, request):
        prior = self.read()
        target = request.target
        key = request.request_id
        require(
            request.prior == prior
            and key not in self.receipts
            and allowed(FG, target)
            and target != prior.current,
            "invalid weight intent",
        )
        require(not self.finishing or target == 100, "acquisition during cleanup")
        require((prior.owner is None) == (target == 1000), "invalid owner")
        self.record(
            "intent",
            request_id=key,
            old=prior.current,
            new=target,
            window=request.window_id,
        )
        fd = os.open(self.fg / "cpu.weight", os.O_WRONLY | os.O_NOFOLLOW)
        try:
            require(os.fstat(fd).st_ino == self.identity[-1], "weight file replaced")
            self.read()
            if target == 1000:
                require(
                    0 <= monotonic_ns() - request.issued_ns < PERIOD[FG],
                    "expired acquisition",
                )
            data = str(target).encode()
            require(os.write(fd, data) == len(data), "short write")
        finally:
            os.close(fd)
        self.state = State(self.stream, target, key if target == 1000 else None)
        actual = self.read()
        receipt = Receipt(key, monotonic_ns(), actual, True)
        self.record(
            "verified",
            request_id=key,
            weight=actual.current,
            verified_ns=receipt.verified_ns,
        )
        self.receipts[key] = receipt
        return receipt

    def query(self, request_id):
        return self.receipts.get(request_id)


class _Session:
    def __init__(self, loop):
        self.loop = loop
        self.closed = False

    def tick(self, *, index, end_ns, busy, waits, latencies, pending=0, terminal=False):
        require(
            not self.closed and not self.loop.executor.backend.finishing,
            "session closed",
        )
        if terminal:
            self.loop.executor.backend.finishing = True
        return self.loop.tick(
            index=index,
            end_ns=end_ns,
            busy=busy,
            waits=waits,
            latencies=latencies,
            pending=pending,
            terminal=terminal,
            now_ns=monotonic_ns(),
        )

    def heartbeat(self):
        require(not self.closed, "session closed")
        return self.loop.executor.step(monotonic_ns())


@contextmanager
def _managed(backend, start_ns, budget):
    session = _Session(ForegroundLoop(backend, start_ns=start_ns, budget=budget))
    backend.record("opened")
    try:
        yield session
    finally:
        session.closed = True
        backend.finishing = True
        session.loop.close(monotonic_ns())
        require(
            session.loop.executor.arbiter.pending is None
            and backend.read() == State(backend.stream, 100),
            "unresolved cleanup",
        )
        backend.record("closed")


@contextmanager
def live_foreground(*, pid, start_ns, apply=False, budget=2):
    """Local caller owns the supplied child and the live sensor loop."""
    if apply is not True:
        raise PermissionError("explicit apply=True required")
    require(
        sys.platform == "linux" and count(pid) and pid > 1 and count(start_ns),
        "invalid Linux session",
    )
    proc = Path("/proc")
    match = re.fullmatch(
        r"0::/(agentv4-[1-8]\.service)/control", read(proc / "self/cgroup")
    )
    require(match is not None, "outside V4 control group")
    root = Path("/sys/fs/cgroup") / match[1]
    with _journal(Path("/run/eulerscope-v402.jsonl")) as log:
        backend = _Weights(root, Path("/sys/kernel/sched_ext"), proc, pid, log)
        with _managed(backend, start_ns, budget) as session:
            yield session
