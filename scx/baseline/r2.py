"""Read-only identity checks for A's accepted three-cli-r2 build."""

import hashlib
import os
from pathlib import Path

from agent.resourcectl import ResourcectlError

SUITE = "fixed-r2-v1"
POLICIES = ("default", "scx_rusty", "scx_lavd")
CLI = Path("/root/three-cli-r2/resourcectl")
SYS = Path("/sys/kernel/sched_ext")
PROC = Path("/proc")
OPS = {
    "scx_rusty": "rusty_1.1.4_x86_64_unknown_linux_gnu",
    "scx_lavd": "lavd_1.0.19_x86_64_unknown_linux_gnu",
}
PROGRAMS = {
    "scx_rusty": "/root/scx/target/release/scx_rusty",
    "scx_lavd": "/root/pilot.0koPyPhg/lavd18/target/release/scx_lavd",
}
DIGESTS = {
    "resourcectl": "6ca7c00ef62bb9f3a22c6085e5b4431d37aba1dd8ae934a5484a070a4ed381ed",
    "request_snapshot.py": "7c780b8bd7f750034fe0f869b90b7d1f147c28bf1a0ec852eea1478f9f656239",
    "scx_rusty": "45012957703c8fcbbffc89434e1db23c5a3420d6660f2718ead4b3e6895ca40d",
    "scx_lavd": "6a47f79560eae46c2aec1466f2b1debf57de4f0f80e692cdf7a7d2287fdef97e",
}


def fingerprint(cli):
    files = {"resourcectl": cli, "request_snapshot.py": cli.with_name("request_snapshot.py"),
             **{name: Path(path) for name, path in PROGRAMS.items()}}
    hashes = {}
    for name, path in files.items():
        digest = hashlib.sha256()
        with path.open("rb") as src:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                digest.update(chunk)
        hashes[name] = digest.hexdigest()
        if hashes[name] != DIGESTS[name]:
            raise ValueError(f"R2 fingerprint mismatch: {path}")
    return hashes


def observe(status):
    """Sample kernel and process identity independently of the CLI response."""
    state = (SYS / "state").read_text().strip()
    identity = dict(state=state, enable_seq=int((SYS / "enable_seq").read_text()),
                    ops=None, pid=status["pid"], boot=(PROC / "sys/kernel/random/boot_id").read_text().strip())
    if state == "enabled":
        identity["ops"] = (SYS / "root/ops").read_text().strip()
    pid = status["pid"]
    if pid is not None:
        if type(pid) is not int or pid <= 1:
            raise ResourcectlError("Invalid managed PID")
        proc = PROC / str(pid)
        fields = (proc / "stat").read_text().rsplit(")", 1)[-1].split()
        if len(fields) < 20 or fields[0] in {"Z", "X"}:
            raise ResourcectlError("Managed process is not running")
        exe = os.readlink(proc / "exe")
        argv = (proc / "cmdline").read_bytes().rstrip(b"\0").decode().split("\0")
        identity.update(exe=exe, argv=argv, start_ticks=int(fields[19]))
    return identity


def validate(status, policy, identity):
    managed = policy in OPS
    pid = status["pid"]
    state = "enabled" if managed else "disabled"
    if (policy not in POLICIES or status["schema_version"] != "1.1" or status["ok"] is not True
            or status["error_code"] is not None or status["in_flight_request_id"] is not None
            or status["active_policy"] != policy or status["managed_by_agent"] is not managed
            or status["sched_ext_state"] != state or identity["state"] != state
            or identity["ops"] != OPS.get(policy) or identity["pid"] != pid
            or type(identity["enable_seq"]) is not int or not identity["boot"]):
        raise ResourcectlError("Unconfirmed policy, kernel ops or ownership")
    result = status["last_switch_result"]
    if managed:
        if (type(pid) is not int or pid <= 1 or identity["exe"] != PROGRAMS[policy]
                or identity["argv"] != [PROGRAMS[policy]] or identity["start_ticks"] <= 0
                or not isinstance(result, dict) or result.get("schema_version") != "1.1"
                or not result.get("request_id") or result.get("ok") is not True
                or result.get("active_policy") != policy or result.get("error_code", "missing") is not None):
            raise ResourcectlError("Unconfirmed scheduler process or load request")
    elif pid is not None:
        raise ResourcectlError("Unexpected PID under default scheduling")


def validate_pair(before, after, policy, first, last):
    validate(before, policy, first)
    validate(after, policy, last)
    if first != last or before["last_switch_result"] != after["last_switch_result"]:
        raise ResourcectlError("Kernel generation, process identity or request changed")
