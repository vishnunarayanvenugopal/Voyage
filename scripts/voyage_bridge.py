#!/usr/bin/env python3
"""Outbound local daemon: bridges local director → remote VOYAGE endpoint.

Usage: python scripts/voyage_bridge.py [--port 8788] [--target URL]

Listens on localhost:8788 (default) and reverse-proxies every request to
VOYAGE_TARGET (default http://localhost:8787). Adds the admin token header
(DIRECTOR_MCP_ADMIN_TOKEN) on every forwarded request so the director
trusts them as admin calls without Cloudflare Access.

This is intended for local development only: run it on your machine
alongside a local director instance to test the /api/mcp and /api/voyage/*
endpoints without a full Cloudflare Access tunnel.
"""
from __future__ import annotations

import argparse
import os
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_PORT = 8788
DEFAULT_TARGET = "http://localhost:8787"


def _target() -> str:
    return os.environ.get("VOYAGE_TARGET", DEFAULT_TARGET).rstrip("/")


def _admin_token() -> str:
    return os.environ.get("DIRECTOR_MCP_ADMIN_TOKEN", "")


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "VoyageBridge/0.1"

    def log_message(self, fmt, *args):
        if os.environ.get("BRIDGE_VERBOSE"):
            super().log_message(fmt, *args)

    def _forward(self, method: str, body: bytes | None = None) -> None:
        url = _target() + self.path
        headers = {k: v for k, v in self.headers.items()}
        headers.pop("host", None)
        headers.pop("Host", None)
        token = _admin_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
                self.send_response(resp.status)
                for k, v in resp.headers.items():
                    if k.lower() not in ("transfer-encoding", "connection"):
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)
        except urllib.error.HTTPError as e:
            data = e.read()
            self.send_response(e.code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            msg = f'{{"error": "bridge error: {e}"}}'.encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)

    def do_GET(self):
        self._forward("GET")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else None
        self._forward("POST", body)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--target", default=DEFAULT_TARGET)
    args = ap.parse_args()
    os.environ.setdefault("VOYAGE_TARGET", args.target)
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), BridgeHandler)
    print(f"VoyageBridge → {_target()} on http://127.0.0.1:{args.port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
