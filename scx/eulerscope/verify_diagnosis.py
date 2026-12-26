"""Replay the read-only CPU tools against local tables without contacting a model."""

import asyncio
import json
import re
import sys
from pathlib import Path

from .cpu_screen import capabilities, check_evidence


async def verify(folder):
    run = json.loads((folder / "result.json").read_text(encoding="utf8"))
    if not run["cpu_screen"] or not run["complete"] or run["execution_enabled"]:
        raise ValueError("Expected a completed read-only CPU diagnosis")
    tools = capabilities()
    events = [
        row
        for row in map(json.loads, (folder / "events.jsonl").read_text().splitlines())
        if row["event"] == "tool" and row["result"]["ok"]
    ]
    replay = {}
    for i, row in enumerate(events, 1):
        name, args = row["tool"], row["args"]
        if name not in tools.specs or args not in (
            ({"profile": "cpu2"}, {"profile": "cpu4"}) if name == "trial_metrics" else ({},)
        ):
            raise ValueError("Unexpected tool or arguments")
        value = await tools.invoke(name, args)
        if value != row["result"]["data"]:
            raise ValueError(f"Evidence mismatch E{i}")
        replay[f"E{i}"] = dict(tool=name, args=args, data=value)
    if replay != run["evidence"]:
        raise ValueError("Event history differs from result")
    review = folder / "review.json"
    final = run
    if review.exists():
        final = json.loads(review.read_text(encoding="utf8"))
        if final["original"] != run["run_id"]:
            raise ValueError("Review belongs to another diagnosis")
    if sorted(set(re.findall(r"\[(E[0-9]+)\]", final["answer"]))) != final["citations"]:
        raise ValueError("Citation mismatch")
    refs = [replay[key] for key in final["citations"]]
    if check_evidence(refs, final["answer"]):
        raise ValueError("Insufficient or inconsistent diagnosis")
    return {"matched": len(replay), "review": review.exists(), "network": False}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(verify(Path(sys.argv[1])))))
