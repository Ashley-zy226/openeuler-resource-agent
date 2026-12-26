"""Aggregate requested half-open intervals inside each workload process."""
from collections import deque
import json
import select
import sys
import time

from agent.feedback import worker

POLL_MS = 10
HISTORY_MS = 3000


class History:
    def __init__(self, role, start):
        self.step = {"cpu": 1, "periodic": worker.PERIOD_MS}[role]
        self.next_ms = start
        self.blocks = deque(maxlen=HISTORY_MS // POLL_MS)

    def append(self, tick, values):
        if tick != self.next_ms or len(values) * self.step != POLL_MS:
            raise ValueError("Discontinuous worker history")
        self.blocks.append((tick, values))
        self.next_ms += POLL_MS

    def select(self, start, end):
        if (end - start != 1000 or end > self.next_ms or not self.blocks
                or start < self.blocks[0][0]):
            raise ValueError("Requested window not covered")
        values = []
        for tick, row in self.blocks:
            if tick >= end:
                break
            if tick + POLL_MS <= start:
                continue
            lo = max(0, (start - tick + self.step - 1) // self.step)
            hi = (end - tick + self.step - 1) // self.step
            values.extend(row[lo:hi])
        if len(values) * self.step != 1000:
            raise ValueError("Incomplete worker history")
        return [sum(values)] if self.step == 1 else values


def serve(role, start):
    # Isolated subprocess only. Keep the frozen producers' exact digest, release
    # and completion rules. A local poll doesn't write to or wake the controller.
    worker.CHUNK_MS = POLL_MS
    history = History(role, start)
    pending = None
    previous = start
    if time.monotonic_ns() >= start * worker.MS:
        raise ValueError("Worker missed scheduled start")
    for tick, values in {"cpu": worker.cpu, "periodic": worker.periodic}[role](start):
        history.append(tick, values)
        if pending is None and select.select([sys.stdin], [], [], 0)[0]:
            line = sys.stdin.readline()
            if not line:
                return
            lo, hi = json.loads(line)
            if type(lo) is not int or type(hi) is not int or lo < previous or hi != lo + 1000:
                raise ValueError("Bad window request")
            pending = lo, hi
        if pending and history.next_ms >= pending[1]:
            lo, hi = pending
            print(json.dumps([lo, hi, history.select(lo, hi)]), flush=True)
            previous, pending = hi, None


class PullTimeline:
    def __init__(self, proc, role, start):
        self.proc, self.role, self.previous = proc, role, start

    async def read(self, start, end):
        if start < self.previous or end - start != 1000:
            raise ValueError("Repeated or invalid worker window")
        self.proc.stdin.write(json.dumps([start, end]).encode() + b"\n")
        await self.proc.stdin.drain()
        line = await self.proc.stdout.readline()
        if not line:
            raise RuntimeError("Worker ended before reply")
        lo, hi, values = json.loads(line)
        expected = 1 if self.role == "cpu" else 1000 // worker.PERIOD_MS
        if (type(lo) is not int or type(hi) is not int or (lo, hi) != (start, end)
                or not isinstance(values, list) or len(values) != expected
                or any(type(n) is not int or n < 0 for n in values)):
            raise ValueError("Wrong worker reply")
        self.previous = end
        return values


if __name__ == "__main__":
    serve(sys.argv[1], int(sys.argv[2]))
