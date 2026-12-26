"""Recompute V4 decisions from measurements, then compare with A's records."""

import json
from pathlib import Path

from .arbiter import State
from .executor import ForegroundLoop, Simulated
from .observation import FG, Stream


def replay_trial(trial, rows):
    stream = Stream("formal-" + trial, "foreground", FG)
    backend = Simulated(stream)
    loop = ForegroundLoop(backend, start_ns=0)
    changes = []
    if len(rows) != 75:
        raise ValueError("incomplete trial")
    last_verified = 0
    for i, row in enumerate(rows, 1):
        before = backend.read().current
        # No recorded reasons, actions, state flags or receipts enter the loop.
        step = loop.tick(
            index=row["i"],
            end_ns=row["now"],
            busy=row["busy"],
            waits=row["waits"],
            latencies=row["latencies"],
            pending=row["detail"]["pending"],
            terminal=i == 75,
        )
        current = backend.read().current
        if (
            row["before"] is not (before == 1000)
            or row["after"] is not (current == 1000)
            or step.decision.reason != row["reason"]
            or last_verified > row["now"]
        ):
            raise ValueError((trial, i, "decision mismatch", step.decision.reason))
        if step.receipt:
            r = row["receipt"]
            last_verified = r["verified_ns"]
            if last_verified < row["now"] or (r["old"], r["new"], r["reason"]) != (
                before,
                current,
                step.decision.reason,
            ):
                raise ValueError("weight mismatch")
            changes.append(current)
        elif "receipt" in row:
            raise ValueError("unexpected receipt")
    if (
        changes != [1000, 100, 1000, 100]
        or backend.read() != State(stream, 100)
        or loop.executor.arbiter.pending
    ):
        raise ValueError("incomplete cycle")
    loop.close(rows[-1]["now"])
    return changes


def replay():
    records = json.loads(
        Path(__file__).with_name("data").joinpath("v402_windows.json").read_bytes()
    )
    if set(records) != {"2", "7", "9", "16", "17", "24", "27", "30"}:
        raise ValueError("trial set")
    changes = [
        value for trial, rows in records.items() for value in replay_trial(trial, rows)
    ]
    return {
        "mode": "v402_closed_loop_replay",
        "execution": False,
        "trials": len(records),
        "windows": sum(map(len, records.values())),
        "protections": changes.count(1000),
        "restores": changes.count(100),
        "final_weight": changes[-1],
    }


if __name__ == "__main__":
    print(json.dumps(replay()))
