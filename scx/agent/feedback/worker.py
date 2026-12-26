"""Independent producers. Count completions for CPU, planned releases for latency."""
import json
import sys
import time

from baseline.workload import digest, PERIOD_NS

MS = 1_000_000
PERIOD_MS = PERIOD_NS // MS
CHUNK_MS = 100


def cpu(start):
    # Attribute a completed 64 KiB block to its monotonic millisecond.
    counts = [0] * CHUNK_MS
    while True:
        digest()
        tick = time.monotonic_ns() // MS
        while tick >= start + CHUNK_MS:
            yield start, counts
            start += CHUNK_MS
            counts = [0] * CHUNK_MS
        if tick >= start:
            counts[tick - start] += 1


def periodic(start):
    while True:
        values = []
        for tick in range(start, start + CHUNK_MS, PERIOD_MS):
            due = tick * MS
            delay = due - time.monotonic_ns()
            if delay > 0:
                time.sleep(delay / 1e9)
            digest()
            values.append(time.monotonic_ns() - due)
        yield start, values
        start += CHUNK_MS


if __name__ == "__main__":
    role, tick = sys.argv[1:]
    start = int(tick)
    if time.monotonic_ns() >= start * MS:
        raise SystemExit("Worker missed scheduled start")
    for row in {"cpu": cpu, "periodic": periodic}[role](start):
        print(json.dumps(row, separators=(",", ":")), flush=True)
