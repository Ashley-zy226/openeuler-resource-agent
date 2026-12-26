"""Async v1.1 subprocess transport for resourcectl_ext cgroup & eBPF commands."""

import asyncio
from contextlib import suppress
from pathlib import Path

from agent.resourcectl import ResourcectlError, decode, decode_sample


def decode_cgroup_sample(line: bytes):
    sample = decode_sample(line)
    cg = sample.get("cgroup_stats")
    if not isinstance(cg, dict):
        raise ResourcectlError("Expected cgroup_stats object in extension sample")
    hook = cg.get("ebpf_hook")
    if (
        not isinstance(cg.get("group"), str)
        or type(cg.get("cgroup_id")) is not int
        or type(cg.get("cpu_weight")) is not int
        or not 1 <= cg["cpu_weight"] <= 10000
        or not isinstance(cg.get("cpu_max"), str)
        or type(cg.get("usage_usec_delta")) is not int
        or cg["usage_usec_delta"] < 0
        or type(cg.get("nr_throttled_delta")) is not int
        or cg["nr_throttled_delta"] < 0
        or not isinstance(hook, dict)
        or type(hook.get("attached")) is not bool
        or type(hook.get("wakeup_events")) is not int
        or type(hook.get("runq_lat_samples")) is not int
    ):
        raise ResourcectlError("Invalid cgroup_stats or ebpf_hook fields")
    return sample


class CgroupClient:
    def __init__(self, command, status_timeout=2.0):
        self.command = [str(x) for x in command]
        self.status_timeout = status_timeout
        self.pending_op = None

    async def _spawn(self, *args, stdin_pipe=False):
        try:
            return await asyncio.create_subprocess_exec(
                *self.command,
                *(str(a) for a in args),
                stdin=asyncio.subprocess.PIPE if stdin_pipe else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise ResourcectlError(f"Cannot start resourcectl_ext: {exc}") from exc

    @staticmethod
    async def _stop(process):
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.communicate(), timeout=1)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()

    @staticmethod
    def _response(output: bytes, returncode: int):
        response = decode(output)
        if type(response.get("ok")) is not bool or returncode != (0 if response["ok"] else 1):
            raise ResourcectlError("resourcectl_ext exit code does not match response.ok")
        return response

    async def sample(
        self,
        interval_ms: int,
        group: str,
        *,
        ebpf_events: Path | None = None,
        max_windows: int | None = None,
        sync_stdin: bool = False,
    ):
        cmd = ["sample", "--interval-ms", str(interval_ms), "--cgroup", group]
        if ebpf_events is not None:
            cmd += ["--ebpf-events", str(ebpf_events)]
        if max_windows is not None:
            cmd += ["--max-windows", str(max_windows)]
        if sync_stdin:
            cmd.append("--sync-stdin")
        process = await self._spawn(*cmd, stdin_pipe=sync_stdin)
        try:
            while True:
                if sync_stdin:
                    process.stdin.write(b"\n")
                    await process.stdin.drain()
                line = await process.stdout.readline()
                if not line:
                    break
                yield decode_cgroup_sample(line)
            if sync_stdin and process.stdin:
                process.stdin.close()
            if await process.wait() != 0:
                raise ResourcectlError(f"Extension sampling exited with code {process.returncode}")
        finally:
            if process.returncode is None:
                await self._stop(process)

    async def status(self, group: str):
        process = await self._spawn("cgroup", "status", "--group", group)
        try:
            output, _ = await asyncio.wait_for(process.communicate(), self.status_timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            await self._stop(process)
            raise
        return self._response(output, process.returncode)

    async def _mutate(self, request_id: str, *args):
        process = await self._spawn("cgroup", *args)
        output, _ = await process.communicate()
        result = self._response(output, process.returncode)
        if result.get("request_id") != request_id:
            raise ResourcectlError("Mismatched cgroup response request_id")
        return result

    async def set_limits(self, request_id: str, group: str, cpu_weight: int, cpu_max: str | None, timeout: float):
        if self.pending_op is not None and not self.pending_op.done():
            raise ResourcectlError("A cgroup operation is still in flight")
        args = ["set", "--request-id", request_id, "--group", group, "--cpu-weight", str(cpu_weight)]
        if cpu_max is not None:
            args += ["--cpu-max", cpu_max]
        self.pending_op = asyncio.create_task(self._mutate(request_id, *args))
        self.pending_op.add_done_callback(self._consume)
        return await asyncio.wait_for(asyncio.shield(self.pending_op), timeout)

    async def reset(self, request_id: str, group: str, timeout: float):
        if self.pending_op is not None and not self.pending_op.done():
            raise ResourcectlError("A cgroup operation is still in flight")
        args = ["reset", "--request-id", request_id, "--group", group]
        self.pending_op = asyncio.create_task(self._mutate(request_id, *args))
        self.pending_op.add_done_callback(self._consume)
        return await asyncio.wait_for(asyncio.shield(self.pending_op), timeout)

    @staticmethod
    def _consume(task):
        if not task.cancelled():
            task.exception()

    async def finish(self, timeout: float = 5.0):
        if self.pending_op is not None:
            with suppress(ResourcectlError):
                await asyncio.wait_for(asyncio.shield(self.pending_op), timeout)
