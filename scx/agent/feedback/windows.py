"""Join worker records to nominal v1.1 sample intervals, with explicit gaps."""
import asyncio
import json
from collections import deque

from baseline.workload import BLOCK, PERIOD_NS
from .worker import CHUNK_MS, PERIOD_MS


class Timeline:
    def __init__(self, reader, role, start_ms):
        self.reader = reader
        self.role = role
        self.next_ms = start_ms
        self.chunks = deque()

    async def read(self, start, end):
        if start < (self.chunks[0][0] if self.chunks else self.next_ms) or end <= start:
            raise ValueError("Window starts outside workload coverage")
        step = PERIOD_MS if self.role == "periodic" else 1
        while self.next_ms < end:
            line = await self.reader.readline()
            if not line:
                raise RuntimeError(f"{self.role} worker stopped before completing window")
            tick, values = json.loads(line)
            if (tick != self.next_ms or len(values) != CHUNK_MS // step or
                    any(type(v) is not int or v < 0 for v in values)):
                raise ValueError("Non-contiguous or invalid worker data")
            self.chunks.append((tick, values))
            self.next_ms += CHUNK_MS
        while self.chunks[0][0] + CHUNK_MS <= start:
            self.chunks.popleft()
        selected = []
        for tick, values in self.chunks:
            lo = max(0, (start - tick + step - 1) // step)
            hi = (end - tick + step - 1) // step
            selected.extend(values[lo:hi])
        return selected


async def aggregate(sample, end_ms, timelines, scene, workers):
    width = sample["window_ms"]
    start = end_ms - width
    if width != 1000:
        raise ValueError("Expected a one-second window")
    roles = ([] if scene == "periodic" else ["cpu"] * workers) + ([] if scene == "cpu" else ["periodic"])
    if [t.role for t in timelines] != roles:
        raise ValueError("Unexpected workload composition")
    rows = await asyncio.gather(*(t.read(start, end_ms) for t in timelines))
    app = dict(sample_id=sample["sample_id"], active_policy=sample["active_policy"],
               scene=scene, workers=workers, window_ms=width)
    raw = dict(start_ms=start, end_ms=end_ms)
    if scene != "periodic":
        counts = [sum(row) for row in rows[:workers]]
        raw["worker_blocks"] = counts
        app["throughput_mib_s"] = sum(counts) * len(BLOCK) / (2**20 * (width / 1000))
    if scene != "cpu":
        latency = rows[-1]
        if len(latency) != width // PERIOD_MS:
            raise ValueError("Missing periodic releases")
        raw["latency_ns"] = latency
        app.update(tasks=len(latency), misses=sum(x > PERIOD_NS for x in latency),
                   p99_us=sorted(latency)[(99 * len(latency) + 99) // 100 - 1] / 1000)
    return app, raw
