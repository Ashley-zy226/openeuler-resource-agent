"""Run a timed CPU workload and collect an independent roundtrip evidence bundle."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from uuid import uuid4

from .resourcectl import Resourcectl, ResourcectlError
from .roundtrip import check_status, now_ms


def write(path, obj):
    path.write_text(json.dumps(obj, indent=2) + "\n")


def status(cli, path):
    proc = subprocess.run([cli, "sched", "status"], stdout=subprocess.PIPE, timeout=3)
    path.write_bytes(proc.stdout)
    return Resourcectl._response(proc.stdout, proc.returncode)


def extract(directory):
    events = []
    with (directory / "samples.jsonl").open("w") as samples:
        for line in (directory / "agent.jsonl").read_text().splitlines():
            event = json.loads(line)
            if event["event"] == "sample":
                print(json.dumps(event["sample"]), file=samples)
            else:
                events.append(event)
    return events


def validate(events, busy, final, start, stop, apply):
    requests = [e for e in events if e["event"] == "switch_requested"]
    if not apply:
        check_status(busy, "default", busy.get("last_switch_result"))
        check_status(final, "default", busy.get("last_switch_result"))
        decisions = [e for e in events if e["event"] == "decision"]
        return (not requests and all(e["dry_run"] for e in decisions)
                and any(e["workload"] == "idle" and e["ts_ms"] < start for e in decisions)
                and any(e["target"] == "scx_rusty" and start <= e["ts_ms"] < stop for e in decisions)
                and any(e["workload"] == "idle" and e["ts_ms"] > stop for e in decisions))
    results = [e["result"] for e in events if e["event"] == "switch_result"]
    if (len(results) != 2 or [e["target"] for e in requests] != ["scx_rusty", "default"]
            or len({e["request_id"] for e in requests}) != 2
            or not any(e["event"] == "roundtrip_completed" for e in events)):
        return False
    for req, result in zip(requests, results):
        if not result["ok"] or req["request_id"] != result["request_id"]:
            return False
    check_status(busy, "scx_rusty", results[0])
    check_status(final, "default", results[1])
    decisions = {e["sample_id"]: e for e in events if e["event"] == "decision"}
    for request, phase, workload in zip(requests, (start, stop), ("cpu_busy", "idle")):
        decision = decisions.get(request["sample_id"])
        if (not decision or decision["workload"] != workload or decision["confirmed_windows"] < 2
                or decision["ts_ms"] < phase or decision["target"] != request["target"]):
            return False
    return start <= requests[0]["event_ts_ms"] < stop <= requests[1]["event_ts_ms"]


def collect(directory, cli, load_cmd, apply, idle=10, midpoint=10, cooldown=8):
    mode = "--apply-roundtrip" if apply else "--dry-run"
    cmd = [sys.executable, "-m", "agent", "--resourcectl", str(cli), mode,
           "--record-samples", "--min-residency-ms", "5000"]
    files = [cli, cli.with_name("request_snapshot.py"), *Path(__file__).parent.glob("*.py")]
    hashes = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files if p.is_file()}
    write(directory / "manifest.json", dict(agent=cmd, workload=load_cmd, sha256=hashes,
                                             python=sys.version, run_id=directory.name))

    def mark(phase):
        ts = now_ms()
        with (directory / "phases.jsonl").open("a") as phases:
            print(json.dumps(dict(phase=phase, ts_ms=ts, run_id=directory.name)), file=phases)
        print(phase, ts, flush=True)
        return ts

    before = status(cli, directory / "before.json")
    check_status(before, "default", before.get("last_switch_result"))
    with (directory / "agent.jsonl").open("w") as out, (directory / "agent.stderr").open("w") as err, \
            (directory / "workload.log").open("w") as load_log:
        agent = subprocess.Popen(cmd, stdout=out, stderr=err, start_new_session=True,
                                 env=dict(os.environ, AGENT_EVIDENCE_RUN_ID=directory.name))
        load = None

        def wait_alive(seconds):
            try:
                agent.wait(timeout=seconds)
            except subprocess.TimeoutExpired:
                return
            raise ResourcectlError("Agent exited before end of phase")

        try:
            mark("idle")
            wait_alive(idle)
            load = subprocess.Popen(load_cmd, stdout=load_log, stderr=subprocess.STDOUT,
                                    start_new_session=True)
            start = mark("load_start")
            wait_alive(midpoint)
            if load.poll() is not None:
                raise ResourcectlError("Workload stopped before busy snapshot")
            busy = status(cli, directory / "busy.json")
            deadline = time.monotonic() + 25
            while load.poll() is None:
                wait_alive(.05)
                if time.monotonic() > deadline:
                    raise ResourcectlError("Workload did not stop")
            stop = mark("load_stop")
            if load.returncode:
                raise ResourcectlError("Workload failed")
            if not apply:
                wait_alive(cooldown)
                agent.send_signal(signal.SIGINT)
            agent.wait(timeout=105 if apply else 8)
        finally:
            if agent.poll() is None:
                agent.terminate()
            if load is not None and load.poll() is None:
                try:
                    os.killpg(load.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    load.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(load.pid, signal.SIGKILL)
                    load.wait(timeout=2)
            agent.wait(timeout=15)
            (directory / "agent.exit").write_text(f"{agent.returncode}\n")
            mark("agent_exit")
            events = extract(directory)
            final = status(cli, directory / "final.json")
    return agent.returncode == (0 if apply else 130) and validate(events, busy, final, start, stop, apply)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--resourcectl", type=Path, required=True)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--apply-roundtrip", action="store_true")
    args = parser.parse_args()
    stress = shutil.which("stress-ng")
    if not stress or not 1 <= args.workers <= (os.cpu_count() or 1):
        parser.error("require stress-ng and a worker count between 1 and the logical CPU count")
    directory = Path("roundtrip-evidence-" + uuid4().hex)
    directory.mkdir(mode=0o700)
    print(directory.resolve(), flush=True)
    passed = False

    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    try:
        passed = collect(directory, args.resourcectl.absolute(),
                         [stress, "--cpu", str(args.workers), "--timeout", "20s"], args.apply_roundtrip)
    except (OSError, ResourcectlError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        print(repr(exc), file=sys.stderr)
        (directory / "error.txt").write_text(repr(exc))
    finally:
        write(directory / "summary.json", dict(passed=passed, apply=args.apply_roundtrip))
        with tarfile.open(str(directory) + ".tar.gz", "w:gz") as archive:
            archive.add(directory)
    print("PASS" if passed else "FAIL: check status and logs before any further action")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
