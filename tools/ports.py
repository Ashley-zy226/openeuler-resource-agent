import json
import subprocess
from pathlib import Path


class MemoryWeight:
    def __init__(self):
        self.value = 100

    def read(self):
        return self.value

    def write(self, value, reason):
        self.value = value


class DelegatedWeight:
    """For a caller-owned, already delegated foreground group only."""

    def __init__(self, tool):
        self.tool = tool

    def read(self):
        value = int(self.tool.path.read_text())
        self.tool.check(value)
        return value

    def write(self, value, reason):
        if value not in (100, 1000) or reason == "cleanup":
            raise ValueError("unsupported write")
        self.tool.apply(value == 1000, reason)


def status():
    cli = Path(__file__).resolve().parents[1] / "scheduler/r2/resourcectl"
    return json.loads(
        subprocess.check_output(
            ["/usr/bin/python3", "-EsB", str(cli), "sched", "status"], timeout=5
        )
    )
