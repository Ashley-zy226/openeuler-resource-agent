"""Read-only status pipe. No listener, switch verb, policy choice or result cache."""
import json
from pathlib import Path
import sys

from agent.mock_resourcectl import FIXTURES, read_status
from agent.request_snapshot import RequestSnapshot
from baseline import r2


def read_default(runtime, sysfs):
    # A stricter subset of R2. Do not infer default from missing state, even
    # on first boot. A candidate record (including a stale one) aborts the run.
    path = runtime / "state.json"
    before = json.loads(path.read_bytes())
    if before["in_flight_request_id"] is not None:
        raise ValueError("Pending request")
    try:
        (runtime / "candidate.json").lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError("Candidate record present")
    state = (sysfs / "state").read_text().strip()
    if state != "disabled" or before != json.loads(path.read_bytes()):
        raise ValueError("Unstable default state")
    return dict(state=state, last_switch_result=before["last_switch_result"],
                in_flight_request_id=before["in_flight_request_id"])


def reader(mode, state=None):
    if mode == "r2":
        return lambda: read_default(Path("/run/resourcectl"), r2.SYS)
    if mode != "local" or state is None:
        raise ValueError("Unknown status source")
    responses = json.loads((FIXTURES / "responses.json").read_text())
    snapshot = RequestSnapshot(state.with_name(state.name + ".requests.json"))
    return lambda: {**read_status(state, responses), **snapshot.read()}


async def request(proc, number):
    proc.stdin.write(f"{number}\n".encode())
    await proc.stdin.drain()
    line = await proc.stdout.readline()
    if not line:
        raise RuntimeError("Status reader exited")
    seq, result = json.loads(line)
    if type(seq) is not int or seq != number or not isinstance(result, dict):
        raise ValueError("Status reply out of sequence")
    return result


def verify(initial, current, real):
    status, first = initial
    if not real:
        if current != status:
            raise ValueError("Mock status changed")
        return dict(status=current)
    kernel = r2.observe(status)
    r2.validate(status, "default", kernel)
    if (first != kernel or current["in_flight_request_id"] is not None or current["state"] != kernel["state"]
            or current["last_switch_result"] != status["last_switch_result"]):
        raise ValueError("Kernel or request changed")
    return dict(snapshot=current, kernel=kernel)


if __name__ == "__main__":
    read = reader(sys.argv[1], Path(sys.argv[2]) if len(sys.argv) == 3 else None)
    for i, command in enumerate(sys.stdin, 1):
        if command != f"{i}\n":
            raise ValueError("Expected next status sequence")
        print(json.dumps([i, read()], allow_nan=False), flush=True)
