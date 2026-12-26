"""Synthetic services. All workers share the same absolute measurement interval."""

import hashlib
import json
import sys
import time

BLOCK = bytes(65536)
PERIOD_NS = 5_000_000


def digest():
    return hashlib.sha256(BLOCK).digest()


def worker(role, start, end):
    clock = time.monotonic_ns
    if clock() >= start:
        raise RuntimeError("missed warmup")
    if role == "cpu":
        while clock() < start:
            digest()
        count = 0
        while clock() < end:
            digest()
            if clock() <= end:
                count += 1
        return dict(role=role, blocks=count)
    # An overdue release counts its queueing delay. Never drop a slow request.
    due = start - PERIOD_NS
    while due - PERIOD_NS > clock():
        due -= PERIOD_NS
    latencies = []
    while due < end:
        delay = due - clock()
        if delay > 0:
            time.sleep(delay / 1e9)
        digest()
        if due >= start:
            latencies.append(clock() - due)
        due += PERIOD_NS
    return dict(role=role, latency_ns=latencies)


if __name__ == "__main__":
    print(json.dumps(worker(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))))
