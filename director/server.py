"""Lightweight stdlib HTTP server (zero external deps) on localhost:8787.

Serves the single-page Web UI and the JSON API via the shared Harness router.
"""
from __future__ import annotations

import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .app import Harness

STATIC = Path(__file__).resolve().parent / "static"
HOST = os.environ.get("DIRECTOR_HOST", "0.0.0.0")
PORT = int(os.environ.get("DIRECTOR_PORT", "8787"))

_ASSET_RE = re.compile(r"^[a-z0-9_]+\.(css|js)$")


def asset_path(name: str) -> Path | None:
    """Resolve a static asset name under STATIC (allowlist, no traversal)."""
    if not name or not _ASSET_RE.match(name):
        return None
    base = STATIC.resolve()
    candidate = (base / name).resolve()
    if candidate.parent != base or not candidate.exists():
        return None
    return candidate

_harness: Harness | None = None

def get_harness() -> Harness:
    global _harness
    if _harness is None:
        _harness = Harness()
    return _harness


class Handler(BaseHTTPRequestHandler):
    server_version = "VOYAGE/0.1"

    def log_message(self, fmt, *args):  # quiet by default
        if os.environ.get("DIRECTOR_VERBOSE"):
            super().log_message(fmt, *args)

    def _send_json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, rel, content_type):
        path = STATIC / rel
        if not path.exists():
            self._send_json(404, {"error": "not found"})
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html", "/topology"):
            return self._send_file("index.html", "text/html; charset=utf-8")
        if path == "/healthz":
            return self._send_json(200, {"ok": True})
        if path.startswith("/assets/"):
            name = path[len("/assets/"):]
            target = asset_path(name)
            if target is None:
                return self._send_json(404, {"error": "not found"})
            ctype = ("text/css; charset=utf-8" if name.endswith(".css")
                     else "application/javascript; charset=utf-8")
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path.startswith("/api/"):
            # Pass the raw path so GET handlers can read query-string params.
            hdrs = dict(self.headers)
            status, payload = get_harness().route(
                "GET", self.path, None, headers=hdrs,
                remote_addr=self.client_address[0])
            return self._send_json(status, payload)
        return self._send_json(404, {"error": "not found"})

    def _send_sse(self, status: int, payload: dict) -> None:
        """Send a single SSE event (data: <json>\n\n) then close the stream."""
        data = ("data: " + json.dumps(payload) + "\n\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if not path.startswith("/api/"):
            return self._send_json(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return self._send_json(400, {"error": "invalid JSON"})
        # SSE streaming endpoint: use text/event-stream response
        hdrs = dict(self.headers)
        if path == "/api/chat/stream":
            status, payload = get_harness().route(
                "POST", path, body, headers=hdrs,
                remote_addr=self.client_address[0])
            return self._send_sse(status, payload)
        hdrs = dict(self.headers)
        status, payload = get_harness().route(
            "POST", path, body, headers=hdrs,
            remote_addr=self.client_address[0])
        return self._send_json(status, payload)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return None

    def _do_write(self, method: str):
        path = self.path.split("?", 1)[0]
        if not path.startswith("/api/"):
            return self._send_json(404, {"error": "not found"})
        body = self._read_json_body()
        if body is None:
            return self._send_json(400, {"error": "invalid JSON"})
        hdrs = dict(self.headers)
        status, payload = get_harness().route(
            method, self.path, body, headers=hdrs,
            remote_addr=self.client_address[0])
        return self._send_json(status, payload)

    def do_PUT(self):
        return self._do_write("PUT")

    def do_DELETE(self):
        return self._do_write("DELETE")


def make_server(host=HOST, port=PORT) -> ThreadingHTTPServer:
    get_harness()  # init DB + seed before accepting requests
    return ThreadingHTTPServer((host, port), Handler)


def main():
    srv = make_server()
    h = get_harness()
    h.monitor.start()  # periodic lightweight monitor daemon (tick() also manual)
    print(f"VOYAGE → http://{HOST}:{PORT}  (Ctrl-C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        h.monitor.stop()
        srv.server_close()


if __name__ == "__main__":
    main()
