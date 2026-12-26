"""Serialized resource loop. Only this layer submits new arbiter intents."""

from dataclasses import dataclass
from typing import Protocol

from .arbiter import Arbiter, Decision, Intent, Receipt, State
from .observation import FG, PERIOD, TARGETS, Stream, count, foreground
from .v402 import skills


class Backend(Protocol):
    stream: Stream

    def read(self) -> State: ...
    def submit(self, request: Intent) -> Receipt | None: ...
    def query(self, request_id: str) -> Receipt | None: ...


class Simulated:
    """Deterministic, memory-only state and receipt ledger for all three routes."""

    def __init__(self, stream):
        self.stream = stream
        self.state = State(stream, TARGETS[stream.resource][0])
        self.receipts = {}

    def read(self):
        return self.state

    def submit(self, request):
        if request.prior != self.state or request.request_id in self.receipts:
            raise RuntimeError("stale or repeated intent")
        owner = (
            None
            if request.target == TARGETS[self.stream.resource][0]
            else request.request_id
        )
        self.state = State(self.stream, request.target, owner)
        receipt = Receipt(request.request_id, request.issued_ns, self.state, True)
        self.receipts[request.request_id] = receipt
        return receipt

    def query(self, request_id):
        return self.receipts.get(request_id)


@dataclass(frozen=True)
class Step:
    decision: Decision
    receipt: Receipt | None = None
    ack: Decision | None = None


class ResourceExecutor:
    def __init__(self, backend: Backend, *, budget=2):
        self.backend = backend
        self.arbiter = Arbiter(backend.stream, budget=budget)
        self.failed = False

    def step(self, now_ns, obs=None, proposals=(), *, close=False):
        if self.failed:
            raise RuntimeError("executor frozen")
        try:
            state = self.backend.read()
            decision = self.arbiter.decide(now_ns, state, obs, proposals, close=close)
            if decision.action == "blocked":
                raise RuntimeError(decision.reason)
            if decision.action in ("acquire", "restore"):
                try:
                    receipt = self.backend.submit(decision.intent)
                except TimeoutError:
                    # Keep the original pending request. Never submit it twice.
                    return Step(decision)
            elif decision.action == "query":
                receipt = self.backend.query(decision.intent.request_id)
            else:
                return Step(decision)
            if receipt is None:
                return Step(decision)
            if self.backend.read() != receipt.readback:
                raise RuntimeError("independent readback mismatch")
            ack = self.arbiter.accept(receipt)
            if ack.action != "ack":
                raise RuntimeError(ack.reason)
            return Step(decision, receipt, ack)
        except BaseException:
            self.failed = True
            raise


class ForegroundLoop:
    """The tick contains only measured inputs. Read the current weight separately."""

    def __init__(self, backend, *, start_ns, budget=2):
        self.executor = ResourceExecutor(backend, budget=budget)
        self.skill = skills(backend.stream)["fg.weight.v402"]
        self.start = start_ns
        self.last_index = 0

    def tick(
        self,
        *,
        index,
        end_ns,
        busy,
        waits,
        latencies,
        pending=0,
        terminal=False,
        now_ns=None,
    ):
        ex = self.executor
        now = end_ns if now_ns is None else now_ns
        if not count(index) or index != self.last_index + 1:
            raise ValueError("non-contiguous tick index")
        state = ex.backend.read()
        obs = foreground(
            state.stream,
            {
                "i": index,
                "now": end_ns,
                "before": state.current == 1000,
                "busy": busy,
                "waits": waits,
                "latencies": latencies,
                "detail": {"pending": pending},
            },
            start_ns=self.start,
            scheduler="default",
        )
        self.last_index = index
        self.start = end_ns
        if (
            ex.arbiter.pending
            or ex.arbiter.closing
            or obs.quality != "ok"
            or not count(now)
            or not 0 <= now - end_ns < PERIOD[FG]
        ):
            self.skill.reset(5)
            return ex.step(now, obs)
        proposal = self.skill(obs, terminal=terminal)
        return ex.step(now, obs, [proposal])

    def close(self, now_ns):
        return self.executor.step(now_ns, close=True)
