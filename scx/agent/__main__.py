"""Run the scheduling Agent with a Mock or an openEuler resourcectl executable."""

import argparse
import asyncio
import json
import math
import os
import signal
import sys
from contextlib import aclosing
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .registry import Registry
from .roundtrip import Roundtrip, now_ms
from .resourcectl import Resourcectl, ResourcectlError
from .scheduling import SchedulingSkill

DEFAULT_REPLAY = Path(__file__).resolve().parents[1] / "fixtures" / "agent" / "synthetic.jsonl"


RUN_ID = os.environ.get("AGENT_EVIDENCE_RUN_ID") or uuid4().hex


def log(event, **fields):
    print(json.dumps({"event": event, "run_id": RUN_ID, "event_ts_ms": now_ms(), **fields}, ensure_ascii=False, allow_nan=False), flush=True)


async def wait_for_result(status_tool, request_id, budget, context, emit=None):
    emit = emit or log
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    while loop.time() < deadline:
        try:
            status = await asyncio.wait_for(status_tool(), deadline - loop.time())
        except (ResourcectlError, asyncio.TimeoutError) as error:
            emit("status_unavailable", **context, error=str(error))
            return None

        emit("status_checked", **context, status=status)
        if "in_flight_request_id" not in status:
            return None
        pending = status["in_flight_request_id"]
        if pending is None:
            if not status["ok"]:
                return None
            result = status.get("last_switch_result")
            if (
                isinstance(result, dict)
                and result.get("request_id") == request_id
                and result.get("schema_version") == "1.1"
                and type(result.get("ok")) is bool
                and (not result["ok"] or result.get("active_policy") == status.get("active_policy"))
            ):
                return result
            return None
        # During detach the kernel may already be disabled while the managed
        # process is still exiting. Only the original request can be followed.
        if pending != request_id:
            return None
        await asyncio.sleep(min(0.05, max(0, deadline - loop.time())))
    return None


async def execute_switch(tools, sample, decision, args, guard=None, emit=None):
    emit = emit or log
    context = {"sample_id": sample["sample_id"], "target": decision.target}
    try:
        status = await tools["sched.status"]()
    except (ResourcectlError, asyncio.TimeoutError) as error:
        emit("switch_skipped", **context, reason="status_unavailable", error=str(error))
        return
    if (
        not status["ok"]
        or "in_flight_request_id" not in status
        or "last_switch_result" not in status
        or status["in_flight_request_id"] is not None
        or status.get("active_policy") != sample["active_policy"]
    ):
        emit("switch_skipped", **context, reason="state_unconfirmed_or_changed", status=status)
        return

    if guard is not None:
        guard(status)
    request_id = uuid4().hex
    context["request_id"] = request_id
    emit("switch_requested", **context, reason=decision.reason)
    try:
        result = await tools["sched.switch"](request_id, decision.target, args.switch_timeout)
    except asyncio.TimeoutError:
        emit("switch_timeout", **context)
        result = await wait_for_result(tools["sched.status"], request_id, args.status_wait, context, emit)
    except ResourcectlError as error:
        emit("switch_result_unknown", **context, error=str(error))
        return

    if result is None:
        emit("switch_result_unknown", **context)
        return False

    emit("switch_result", **context, result=result)
    if result["ok"] and result.get("active_policy") == decision.target:
        return result


def report(sample, decision, dry_run):
    feedback = sample["perf_feedback"]
    p99 = feedback["sched_lat_p99_us"] if feedback["sched_lat_samples"] >= 50 else None
    log(
        "decision",
        sample_id=sample["sample_id"],
        ts_ms=sample["ts_ms"],
        active_policy=sample["active_policy"],
        cpu_util=sample["workload_features"]["cpu_util"],
        usable_sched_lat_p99_us=p99,
        sched_lat_samples=feedback["sched_lat_samples"],
        dry_run=dry_run,
        **asdict(decision),
    )


async def run(command, args, dry_run):
    backend = Resourcectl(command)
    tools = Registry()
    tools.register("sample", backend.sample)
    tools.register("sched.status", backend.status)
    tools.register("sched.switch", backend.switch)

    skills = Registry()
    skills.register(
        "scheduling",
        SchedulingSkill(args.cpu_high, args.cpu_low, args.confirm_windows, args.min_residency_ms, args.busy_policy),
    )
    scheduling = skills["scheduling"]
    if args.apply_roundtrip:
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, task.cancel)
        try:
            experiment = Roundtrip(tools, scheduling, args, log, execute_switch, report)
            code = await experiment.run()
            try:
                await backend.finish(args.status_wait)
            except asyncio.TimeoutError:
                log("switch_process_unconfirmed")
                code = 1
            if code:
                try:
                    await experiment.status("handoff")
                except (ResourcectlError, asyncio.TimeoutError) as exc:
                    log("status_unavailable", error=str(exc))
            return code
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)
    try:
        async with aclosing(tools["sample"](args.interval_ms)) as stream:
            async for sample in stream:
                if args.record_samples:
                    log("sample", sample=sample)
                decision = scheduling(sample)
                report(sample, decision, dry_run)
                if decision.target is not None and not dry_run:
                    switched = await execute_switch(tools, sample, decision, args)
                    if args.apply:
                        return 0 if switched else 1
                    scheduling.reset_confirmation()
        if args.apply:
            log("apply_no_switch", reason="sample_stream_ended")
            return 1
        return 0
    finally:
        try:
            await backend.finish(args.status_wait)
        except asyncio.TimeoutError:
            print("A switch process still has no confirmed completion", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--resourcectl", help="Path to the real resourcectl executable (defaults to dry-run)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Log decisions without sending switches")
    mode.add_argument("--apply", action="store_true", help="Attempt one real switch, then exit")
    mode.add_argument("--apply-roundtrip", action="store_true",
                      help="Verify one default -> scx_rusty -> default roundtrip")
    parser.add_argument("--roundtrip-timeout", type=float, default=90.0)
    parser.add_argument("--record-samples", action="store_true")
    parser.add_argument("--samples", type=Path, default=DEFAULT_REPLAY, help="Mock input JSONL")
    parser.add_argument("--scenario", choices=("success", "timeout_then_load_failed"), default="success")
    parser.add_argument("--interval-ms", type=int, default=1000)
    parser.add_argument("--cpu-high", type=float, default=0.70)
    parser.add_argument("--cpu-low", type=float, default=0.30)
    parser.add_argument("--busy-policy", default="scx_rusty")
    parser.add_argument("--confirm-windows", type=int, default=2)
    parser.add_argument("--min-residency-ms", type=int)
    parser.add_argument("--switch-timeout", type=float, help="Soft timeout in seconds (apply: 1.5, Mock: 0.25)")
    parser.add_argument("--status-wait", type=float, help="Status wait in seconds (apply: 5, Mock: 2)")
    args = parser.parse_args()
    applying = args.apply or args.apply_roundtrip
    if applying and not args.resourcectl:
        parser.error("apply modes require --resourcectl")
    if args.min_residency_ms is None:
        args.min_residency_ms = 5000 if args.apply_roundtrip else 2000
    if args.apply_roundtrip and (args.busy_policy != "scx_rusty" or args.confirm_windows < 2):
        parser.error("roundtrip requires scx_rusty and at least two confirmation windows")
    if args.switch_timeout is None:
        args.switch_timeout = 1.5 if applying else 0.25
    if args.status_wait is None:
        args.status_wait = 5.0 if applying else 2.0
    if not 0 <= args.cpu_low < args.cpu_high <= 1:
        parser.error("require 0 <= cpu-low < cpu-high <= 1")
    if args.confirm_windows <= 0 or args.interval_ms <= 0 or args.min_residency_ms < 0:
        parser.error("interval and confirmation windows must be positive, and residency nonnegative")
    if any(not math.isfinite(limit) or limit <= 0 for limit in (args.switch_timeout, args.status_wait, args.roundtrip_timeout)):
        parser.error("timeouts must be finite and positive")
    try:
        if args.resourcectl:
            return asyncio.run(run([args.resourcectl], args, dry_run=not applying))
        else:
            with TemporaryDirectory(prefix="agent-mock-") as directory:
                command = [
                    sys.executable, "-m", "agent.mock_resourcectl",
                    "--state", str(Path(directory) / "state.json"),
                    "--samples", str(args.samples),
                    "--scenario", args.scenario,
                ]
                return asyncio.run(run(command, args, dry_run=args.dry_run))
    except ResourcectlError as error:
        print(error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
