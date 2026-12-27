"""Independent observation process. Never imported by the measurement driver."""

import json
import math
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .integration import LIVE, WINDOWS, closed_loop, verify

ROOT = LIVE.parent


def event(row, expected, source):
    """Normalize one 200 ms record. Times in the source log are nanoseconds."""
    if (
        not isinstance(row, dict)
        or type(row.get("i")) is not int
        or row["i"] != expected
        or not 1 <= expected <= WINDOWS
    ):
        raise ValueError("window sequence")
    latencies = row.get("latencies")
    busy = row.get("busy")
    pending = row.get("pending")
    if "pending" not in row and isinstance(row.get("detail"), dict):
        pending = row["detail"].get("pending")
    if (
        not isinstance(latencies, list)
        or len(latencies) > 40
        or type(busy) not in (int, float)
        or not 0 <= busy <= 2.5
        or not all(type(ns) is int and 0 <= ns < 2**64 for ns in latencies)
        or type(pending) is not int
        or pending < 0
        or not all(type(row.get(key)) is bool for key in ("before", "after"))
        or not isinstance(row.get("reason"), str)
    ):
        raise ValueError("invalid telemetry")
    rank = math.ceil(len(latencies) * 0.99)
    return {
        "schema": "5.0.2",
        "source": source,
        "window": expected,
        "busy": round(busy, 4),
        "p99": round(sorted(latencies)[rank - 1] / 1e6, 4) if latencies else None,
        "samples": len(latencies),
        "pending": pending,
        "misses": sum(ns > 5_000_000 for ns in latencies),
        "weight": 1000 if row["after"] else 100,
        "changed": row["before"] != row["after"],
        "reason": row["reason"],
    }


def history():
    verify()
    raw = json.loads((ROOT / "data/observations.json").read_bytes())
    result = {}
    for dataset, groups in raw.items():
        for k, rows in groups.items():
            verified = list(closed_loop(dataset, int(k)))
            if len(verified) != len(rows):
                raise ValueError("incomplete replay")
            result[dataset + "-" + k] = [
                event(x, i, "replay") for i, x in enumerate(rows, 1)
            ]
    return result


def follow(path):
    # Wait for newline before parsing. Each browser owns a separate read cursor.
    offset = 0
    index = 1
    identity = None
    while index <= WINDOWS:
        if path.is_symlink() or path.resolve() != path.absolute():
            raise ValueError("unexpected link")
        if not path.exists():
            if identity is not None:
                raise ValueError("file removed")
            yield None
            continue
        stat = path.stat()
        if identity is None:
            identity = stat.st_ino
        if stat.st_ino != identity or stat.st_size < offset:
            raise ValueError("stream replaced")
        with path.open("rb") as f:
            f.seek(offset)
            line = f.readline(65537)
        if len(line) > 65536:
            raise ValueError("oversized record")
        if not line.endswith(bytes([10])):
            yield None
            continue
        item = event(json.loads(line), index, "guest_log")
        offset += len(line)
        index += 1
        yield item


def page(data, plans=None, *, interactive=False):
    def embed(obj):
        return json.dumps(
            obj, ensure_ascii=True, allow_nan=False, separators=(",", ":")
        ).replace("<", chr(92) + "u003c")

    template = (ROOT / "dashboard/index.html").read_text(encoding="utf8")
    if "trial" not in data:
        if plans is None:
            from .copilot import presets
            from .recordings import recordings

            plans = {**recordings(), **presets()}
        from .ablation import experiment

        panel = (ROOT / "dashboard/copilot.html").read_text(encoding="utf8")
        study = (ROOT / "dashboard/ablation.html").read_text(encoding="utf8")
        panel += study.replace("/*STUDY*/null", embed(experiment()))
        if interactive:
            panel = panel.replace('id="custom" hidden', 'id="custom"')
        template = template.replace("<!--PLANNER-->", panel)
    return template.replace("/*DATA*/null", embed(data)).replace(
        "/*PLANS*/null", embed(plans)
    )


def stopped(log, trial):
    """run.sh publishes stage failures at the runner root, not in the trial folder."""
    root = log.parents[2]
    stages = ("ready", "pair") if trial == 2 else ("ready", "pair", "continue")
    if (log.parent / "stop.json").exists():
        return True
    for stage in stages:
        if (root / f"stop-{stage}.json").exists():
            return True
        # Snapshot creation can fail. The EXIT handler still prints a STOP marker.
        output = root / f"{stage}.log"
        if output.is_file():
            with output.open("rb") as f:
                f.seek(max(0, output.stat().st_size - 4096))
                if b"STOP: keep all output, no retries" in f.read():
                    return True
    return False


def serve(trial, port):
    if trial not in (2, 3, 5, 8):
        raise ValueError("V4 trial required")
    log = LIVE / "formal" / f"{trial:02}-v4" / "events.jsonl"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") not in (
                f"127.0.0.1:{port}",
                f"localhost:{port}",
            ):
                return self.send_error(403)
            if self.path not in ("/", "/events"):
                return self.send_error(404)
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "text/html; charset=utf-8" if self.path == "/" else "text/event-stream",
            )
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            if self.path == "/":
                self.wfile.write(page({"trial": trial}).encode())
                return

            def send(obj):
                self.wfile.write(("data: " + json.dumps(obj) + chr(10) * 2).encode())
                self.wfile.flush()

            try:
                for row in follow(log):
                    if row is None:
                        if stopped(log, trial):
                            send({"stop": True})
                            return
                        time.sleep(0.2)
                    else:
                        send(row)
                send({"stop": True} if stopped(log, trial) else {"end": True})
            except (BrokenPipeError, ConnectionResetError):
                return
            except (ValueError, KeyError, TypeError, OSError):
                send({"stop": True})

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"http://127.0.0.1:{port} | read-only {log}", flush=True)
        server.serve_forever()
