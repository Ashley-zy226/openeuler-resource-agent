"""System pressure and application scene are separate observations."""
import json

from agent.resourcectl import decode_sample
from .models import numeric


def extract(sample, busy):
    sample = decode_sample(json.dumps(sample, allow_nan=False))
    fields, perf = sample["workload_features"], sample["perf_feedback"]
    cpu = fields["cpu_util"]
    psi, queue = perf.get("cpu_psi_some_pct"), fields.get("runq_len_avg")
    if ((psi is not None and not numeric(psi, 0, 100))
            or (queue is not None and not numeric(queue)) or not sample["sample_id"]):
        raise ValueError("Invalid sample ID, PSI or run queue length")
    return {"cpu_util": cpu, "cpu_busy": cpu >= busy,
            "cpu_psi_some_pct": psi, "runq_len_avg": queue}
