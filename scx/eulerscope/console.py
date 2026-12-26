"""Loopback-only CPU diagnosis console. No scheduler or general CLI endpoint."""

import asyncio
import json
import os
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from . import advisor, cpu_screen, objectives, strategy
from .verify_diagnosis import verify

ROOT = Path(__file__).parent


async def archive():
    record = json.loads((ROOT / "data/diagnosis.json").read_text(encoding="utf8"))
    tools = cpu_screen.capabilities()
    evidence = {}
    for event in record["events"]:
        if event["event"] == "tool":
            packet = event["result"]
            actual = await tools.invoke(event["tool"], event["args"])
            if actual != packet["data"] or packet["id"] != f"E{len(evidence) + 1}":
                raise ValueError("Archived observations differ from CPU tables")
            evidence[packet["id"]] = event
    refs = sorted(set(re.findall(r"\[(E\d+)\]", record["answer"])))
    if refs != record["citations"] or cpu_screen.check_evidence(
        [evidence[key] for key in refs], record["answer"]
    ):
        raise ValueError("Invalid archived citations")
    return record


def page(token="", context=None):
    rows, digest = context or objectives.context()
    saved = json.loads((ROOT / "data/strategy.json").read_text(encoding="utf8"))
    if (
        saved["source"] != "screen"
        or saved["scores"] != strategy.evidence("screen")
        or saved["proposal"]["target"] != "default"
        or saved["state"] != "hold"
    ):
        raise ValueError("Historical proposal mismatch")
    config = {
        "ipc": {
            "digest": digest,
            "results": {
                profile: {
                    str(t): objectives.evaluate(rows, profile, t)
                    for t in objectives.HORIZONS
                }
                for profile in objectives.PROFILES
            },
        },
        "saved": saved,
        "archive": asyncio.run(archive()),
        "token": token,
        "ready": bool(token and os.getenv("DEEPSEEK_API_KEY")),
    }
    data = json.dumps(config, ensure_ascii=False).replace("<", "\\u003c")
    return (
        (ROOT / "console.html")
        .read_text(encoding="utf8")
        .replace("__SESSION__", data)
        .encode()
    )


def request_args(body, folder):
    from .__main__ import parse

    if not isinstance(body, dict) or set(body) != {"goal", "provider"}:
        raise ValueError
    goal, provider = body["goal"], body["provider"]
    if not isinstance(goal, str) or not 0 < len(goal.strip()) <= 2000:
        raise ValueError
    if provider not in ("mock", "deepseek") or goal.strip().startswith("-"):
        raise ValueError
    if provider == "deepseek" and not os.getenv("DEEPSEEK_API_KEY"):
        raise ValueError
    return parse(
        [
            "ask",
            goal.strip(),
            "--cpu-screen",
            "--provider",
            provider,
            *(["--model", "deepseek-flash"] if provider == "deepseek" else []),
            "--max-rounds",
            "8",
            "--max-calls",
            "10",
            "--budget",
            "110",
            "--out",
            str(folder),
        ]
    )


class Handler(BaseHTTPRequestHandler):
    def headers_for(self, mime):
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; "
            "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
        )
        self.end_headers()

    def local(self):
        return self.headers.get("Host") == self.server.host

    def do_GET(self):
        if not self.local() or self.path != "/":
            return self.send_error(404)
        self.headers_for("text/html")
        self.wfile.write(self.server.page)

    def push(self, row):
        self.wfile.write((json.dumps(row, ensure_ascii=False) + "\n").encode())
        self.wfile.flush()

    def strategy_request(self, body, folder):
        # No web route has access to a training directory or an R2 target.
        if self.path == "/propose":
            if set(body) == {"profile", "horizon", "provider"}:
                plan = asyncio.run(
                    strategy.propose_ipc(
                        self.server.ipc,
                        body["provider"],
                        body["profile"],
                        body["horizon"],
                    )
                )
                folder.mkdir(mode=0o700, parents=True)
                strategy.save(folder, "plan", plan)
                return {"plan": plan, "folder": folder.name}
            if set(body) != {"source", "provider"} or body["source"] not in (
                "screen",
                "sandbox",
            ):
                raise ValueError
            self.server.pending = None
            plan = asyncio.run(strategy.propose(body["source"], body["provider"]))
            folder.mkdir(mode=0o700, parents=True)
            strategy.save(folder, "plan", plan)
            if plan["source"] == "sandbox" and plan["state"] == "pending":
                self.server.pending = (plan, strategy.Ticket(plan), folder)
            return {"plan": plan, "folder": folder.name}
        pending = self.server.pending
        if not pending or body != {"id": pending[0]["id"]}:
            raise ValueError
        self.server.pending = None
        plan, ticket, path = pending
        return asyncio.run(strategy.execute(plan, ticket, body["id"], path))

    def do_POST(self):
        if (
            not self.local()
            or self.path not in ("/diagnose", "/propose", "/approve")
            or self.headers.get("Origin") != "http://" + self.server.host
            or self.headers.get("X-Session") != self.server.token
            or self.headers.get_content_type() != "application/json"
        ):
            return self.send_error(403)
        folder = self.server.runs / uuid4().hex
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16384:
                raise ValueError
            body = json.loads(self.rfile.read(size))
            if self.path == "/diagnose":
                args = request_args(body, folder)
            elif not isinstance(body, dict):
                raise ValueError
        except (ValueError, RecursionError):
            return self.send_error(400)
        if not self.server.busy.acquire(False):
            return self.send_error(409)
        try:
            if self.path != "/diagnose":
                try:
                    result = self.strategy_request(body, folder)
                except (RuntimeError, ValueError, OSError, KeyError, TypeError):
                    return self.send_error(400)
                self.headers_for("application/json")
                self.push(result)
                return
            self.headers_for("application/x-ndjson")
            try:
                advisor.run(args, None, observe=self.push)
                audit = asyncio.run(verify(folder))
                result = json.loads((folder / "result.json").read_text(encoding="utf8"))
                self.push(
                    {
                        "event": "done",
                        "audit": audit,
                        "folder": folder.name,
                        "answer": result["answer"],
                        "model": result["model"],
                        "transport": result.get("transport", []),
                    }
                )
            except (BrokenPipeError, ConnectionResetError):
                return
            except (RuntimeError, ValueError, OSError, KeyError, TypeError) as exc:
                self.push(
                    {
                        "event": "stop",
                        "reason": type(exc).__name__,
                        "folder": folder.name,
                    }
                )
        finally:
            self.server.busy.release()


def server(port, runs=Path("runs/console"), context=None):
    if not 0 <= port <= 65535:
        raise ValueError("Invalid port")
    token = secrets.token_hex(24)
    context = context or objectives.context()
    html = page(token, context)
    http = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    http.host = f"127.0.0.1:{http.server_port}"
    http.token, http.page, http.runs = token, html, runs
    http.ipc = context
    http.pending = None
    http.busy = threading.Lock()
    return http


def run(args):
    context = objectives.context(args.ipc_review, args.sha256)
    if args.export:
        html = page(context=context)
        with args.export.open("xb") as output:
            output.write(html)
        return
    with server(args.port, context=context) as http:
        print(f"EulerScope 控制台 http://{http.host}/   Ctrl+C 退出", flush=True)
        http.serve_forever()
