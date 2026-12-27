"""Loopback-only planning console. No model credentials, file access API or apply mode."""

import asyncio
import errno
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .copilot import session
from .monitor import history, page


def server(port):
    home = page(history(), interactive=True).encode()

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def local(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def send(self, status, body, mime="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'",
            )
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.local() or self.path != "/":
                return self.send(404, b"{}")
            self.send(200, home, "text/html")

        def do_POST(self):
            if (
                not self.local()
                or self.path != "/plan"
                or self.headers.get("Origin") != "http://" + self.headers["Host"]
                or self.headers.get("Content-Type") != "application/json"
                or self.headers.get("Transfer-Encoding")
            ):
                return self.send(403, b"{}")
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 4096:
                    raise ValueError()
                value = json.loads(self.rfile.read(length))
                if (
                    type(value) is not dict
                    or set(value) != {"goal", "dataset", "block"}
                    or type(value["goal"]) is not str
                    or type(value["block"]) is not int
                    or type(value["dataset"]) is not str
                ):
                    raise ValueError()
                result = asyncio.run(session(**value))
                self.send(200, json.dumps(result, allow_nan=False).encode())
            except (ValueError, RecursionError, UnicodeError):
                self.send(400, b"{}")
            except (OSError, RuntimeError):
                self.send(503, b"{}")

    # An idle browser preconnection must not block the next page or plan request.
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def available_server(port):
    """Use an OS-assigned loopback port if another process owns the requested port."""
    try:
        return server(port)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE or port == 0:
            raise
        return server(0)


def serve(port, *, open_browser=False):
    with available_server(port) as app:
        url = f"http://127.0.0.1:{app.server_port}/"
        if port and port != app.server_port:
            print(f"端口 {port} 已占用，请使用下方新地址。")
        print(
            f"EulerScope · 本地只读规划 {url}\n请保留此窗口，按 Control+C 停止服务。",
            flush=True,
        )
        if open_browser:
            import webbrowser

            webbrowser.open(url)
        try:
            app.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    serve(8765, open_browser=True)
