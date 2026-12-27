"""Only write cpu.weight in the current experiment's foreground child."""

import json
from time import monotonic_ns


class WeightTool:
    def __init__(self, fg, bg, pid, out):
        if fg.parent != bg.parent or fg.name != "fg" or bg.name != "bg":
            raise ValueError("invalid group pair")
        self.fg, self.bg, self.pid = fg, bg, pid
        self.path = fg / "cpu.weight"
        self.log = out / "weights.jsonl"

    def check(self, expected, live=True):
        if (
            int(self.path.read_text()) != expected
            or int((self.bg / "cpu.weight").read_text()) != 100
        ):
            raise RuntimeError("weight drift")
        ids = (self.fg / "cgroup.procs").read_text().split()
        if ids != ([str(self.pid)] if live else []):
            raise RuntimeError("unexpected foreground membership")

    def apply(self, on, reason):
        old, new = (100, 1000) if on else (1000, 100)
        live = reason != "cleanup"
        self.check(old, live)
        self.path.write_text(str(new))
        self.check(new, live)
        with self.log.open("a") as f:
            print(
                json.dumps(
                    dict(
                        pid=self.pid,
                        old=old,
                        new=new,
                        reason=reason,
                        verified_ns=monotonic_ns(),
                    )
                ),
                file=f,
            )

    def finish(self):
        if int(self.path.read_text()) == 1000:
            self.apply(False, "cleanup")
        self.check(100, False)


def audit_weights(folder, expected, pid, final):
    path = folder / "weights.jsonl"
    rows = (
        [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
    )
    cleanup = bool(expected and expected[-1]["after"])
    if len(rows) != len(expected) + int(cleanup):
        raise ValueError("weight receipt count")
    for e, r in zip(expected, rows):
        if not (
            e["now"] <= r["verified_ns"] <= e["done"]
            and r["pid"] == pid
            and r["reason"] == e["reason"]
            and r["old"] == (1000 if e["before"] else 100)
            and r["new"] == (1000 if e["after"] else 100)
        ):
            raise ValueError("invalid weight receipt")
    if cleanup:
        r = rows[-1]
        if (r["reason"], r["pid"], r["old"], r["new"]) != (
            "cleanup",
            pid,
            1000,
            100,
        ) or r["verified_ns"] <= expected[-1]["done"]:
            raise ValueError("invalid cleanup")
    if not all(x["cpu.weight"] == "100" and not x["cgroup.procs"] for x in final):
        raise ValueError("unclean final state")
