"""Outbound MCP client transports (HTTP/SSE + stdio) with SSRF guard.

Stdlib only. Supports JSON-RPC 2.0 initialize / notifications/initialized /
tools/list / tools/call and health probes. Every failure raises MCPError.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import select
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import secrets as secrets_mod

PROTOCOL_VERSION = "2025-03-26"
CLIENT_NAME = "voyage"
CLIENT_VERSION = "0.1.0"
MAX_OUTPUT_BYTES = 256 * 1024
DEFAULT_TIMEOUT_S = 20.0

_METADATA_HOSTS = {
    "169.254.169.254",
    "169.254.170.2",
    "metadata.google.internal",
    "metadata",
    "fd00:ec2::254",
}
_METADATA_HOSTNAMES = {
    "metadata.google.internal", "metadata", "instance-data",
}
_KEYCHAIN_REF = re.compile(r"^keychain://[^/\s]+/[^/\s]+/[^/\s]+/[^/\s]+$")


class MCPError(Exception):
    def __init__(self, message: str, *, code: str = "mcp_error",
                 status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


class MCPTimeout(MCPError):
    def __init__(self, message: str = "mcp call timed out"):
        super().__init__(message, code="timeout")


def _allow_private() -> bool:
    return str(os.environ.get("VOYAGE_MCP_ALLOW_PRIVATE", "")).strip().lower() in (
        "1", "true", "yes", "on")


def _is_metadata_ip(ip: str | None) -> bool:
    if not ip:
        return False
    low = ip.strip().lower()
    if low in _METADATA_HOSTS:
        return True
    try:
        addr = ipaddress.ip_address(low)
    except ValueError:
        return False
    if str(addr) in _METADATA_HOSTS:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        if str(addr.ipv4_mapped) in _METADATA_HOSTS:
            return True
    return False


def validate_endpoint_url(url: str) -> None:
    """SSRF guard: block metadata endpoints, private nets unless explicitly allowed."""
    if not url or not str(url).strip():
        raise MCPError("endpoint is required", code="invalid_endpoint")
    parsed = urllib.parse.urlparse(str(url).strip())
    if parsed.scheme not in ("http", "https"):
        raise MCPError("endpoint must be an http(s) URL", code="invalid_endpoint")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise MCPError("endpoint host is required", code="invalid_endpoint")
    if host in _METADATA_HOSTNAMES or host in _METADATA_HOSTS:
        raise MCPError(f"endpoint host blocked: {host}", code="ssrf_blocked")
    infos = []
    try:
        infos = socket.getaddrinfo(host, parsed.port or 80,
                                   proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        # Unresolvable host: reject unless private explicitly allowed.
        if not _allow_private():
            raise MCPError(f"endpoint host unresolvable: {host}", code="ssrf_blocked")
    addrs = []
    for info in infos:
        try:
            addrs.append(info[4][0])
        except Exception:
            continue
    if not addrs and re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
        addrs.append(host)
    for ip in addrs:
        if _is_metadata_ip(ip) or _is_metadata_ip(host):
            raise MCPError(f"endpoint address blocked: {ip}", code="ssrf_blocked")
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        if (addr.is_loopback or addr.is_private or addr.is_link_local
                or addr.is_reserved or addr.is_multicast
                or addr.is_unspecified):
            if not _allow_private():
                raise MCPError(
                    f"private/loopback endpoint blocked: {ip} "
                    "(set VOYAGE_MCP_ALLOW_PRIVATE=1 to allow)",
                    code="ssrf_blocked")


def _resolve_value(value: str) -> str:
    val = str(value if value is not None else "")
    if not val:
        return val
    if _KEYCHAIN_REF.match(val):
        try:
            return secrets_mod.resolve_any_ref(val).reveal()
        except Exception as exc:
            raise MCPError(f"credential resolution failed: {exc}",
                           code="cred_unresolved")
    return val


def _auth_headers(auth_header: str, cred_ref: str | None) -> dict[str, str]:
    if not cred_ref:
        return {}
    secret = _resolve_value(str(cred_ref))
    if not secret:
        return {}
    name = (auth_header or "Authorization").strip() or "Authorization"
    value = secret
    if " " not in secret:
        value = f"Bearer {secret}"
    return {name: value}


class _BaseClient:
    def __init__(self, *, timeout: float | None = None,
                 redact_fn=None):
        self.timeout = float(
            timeout if timeout is not None
            else os.environ.get("VOYAGE_MCP_TIMEOUT_S", DEFAULT_TIMEOUT_S))
        self.redact_fn = redact_fn
        self.last_error: str | None = None

    def initialize(self) -> dict:
        raise NotImplementedError

    def list_tools(self) -> list[dict]:
        raise NotImplementedError

    def call_tool(self, name: str, arguments: dict | None = None) -> Any:
        raise NotImplementedError

    def health(self) -> dict:
        t0 = time.time()
        try:
            self.initialize()
            tools = self.list_tools()
            latency = int((time.time() - t0) * 1000)
            return {"ok": True, "latency_ms": latency,
                    "tool_count": len(tools), "error": None}
        except Exception as exc:
            latency = int((time.time() - t0) * 1000)
            self.last_error = str(exc)[:2048]
            return {"ok": False, "latency_ms": latency, "tool_count": 0,
                    "error": self.last_error}


def _extract_content_result(result: Any) -> Any:
    """Normalize MCP content array to plain data when appropriate."""
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        texts = []
        for block in result["content"]:
            if isinstance(block, dict) and block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
        if texts:
            joined = "\n".join(texts)
            try:
                return json.loads(joined)
            except Exception:
                return joined
    return result


def _rpc_error(resp: dict) -> MCPError:
    err = resp.get("error") if isinstance(resp, dict) else None
    if isinstance(err, dict):
        msg = str(err.get("message") or "mcp error")
        code = err.get("code")
        return MCPError(f"{msg} (code {code})", code="rpc_error")
    return MCPError("mcp error response", code="rpc_error")


class MCPHttpClient(_BaseClient):
    def __init__(self, endpoint: str, *, auth_header: str = "Authorization",
                 cred_ref: str | None = None, headers: dict | None = None,
                 extra_headers: dict | None = None, timeout: float | None = None,
                 redact_fn=None):
        super().__init__(timeout=timeout, redact_fn=redact_fn)
        self.endpoint = str(endpoint or "").strip()
        self.auth_header = auth_header or "Authorization"
        self.cred_ref = cred_ref
        self.extra_headers = dict(extra_headers or headers or {})
        self._next_id = 0

    def _headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"{CLIENT_NAME}/{CLIENT_VERSION}",
        }
        h.update(self.extra_headers)
        h.update(_auth_headers(self.auth_header, self.cred_ref))
        return h

    def _post(self, payload: dict, *, allow_empty: bool = False) -> dict:
        validate_endpoint_url(self.endpoint)
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint, data=body, method="POST", headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                if not raw:
                    if allow_empty:
                        return {}
                    return {}
                try:
                    data = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    raise MCPError("invalid JSON from MCP server",
                                   code="invalid_response")
                return data if isinstance(data, dict) else {"result": data}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            raise MCPError(f"HTTP {exc.code}: {detail}", code="http_error",
                           status=exc.code)
        except (TimeoutError, socket.timeout) as exc:
            raise MCPTimeout() from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise MCPTimeout() from exc
            raise MCPError(f"connection failed: {reason}", code="connection_error")
        except MCPError:
            raise
        except Exception as exc:
            raise MCPError(str(exc), code="client_error")

    def _request(self, method: str, params: dict | None = None) -> Any:
        self._next_id += 1
        req_id = self._next_id
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method,
                   "params": params or {}}
        resp = self._post(payload)
        if isinstance(resp, dict) and resp.get("error"):
            raise _rpc_error(resp)
        return resp.get("result") if isinstance(resp, dict) else resp

    def _notify(self, method: str, params: dict | None = None) -> None:
        payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        try:
            self._post(payload, allow_empty=True)
        except MCPError:
            pass

    def initialize(self) -> dict:
        result = self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
        })
        self._notify("notifications/initialized", {})
        return result if isinstance(result, dict) else {}

    def list_tools(self) -> list[dict]:
        self.initialize()
        result = self._request("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else result
        return tools if isinstance(tools, list) else []

    def call_tool(self, name: str, arguments: dict | None = None) -> Any:
        self.initialize()
        result = self._request("tools/call", {
            "name": name, "arguments": arguments or {}})
        return _extract_content_result(result)


class MCPStdioClient(_BaseClient):
    """Newline-delimited JSON-RPC over a stdio subprocess."""

    def __init__(self, command: str, args: list[str] | None = None,
                 env: dict | None = None, *, timeout: float | None = None,
                 redact_fn=None):
        super().__init__(timeout=timeout, redact_fn=redact_fn)
        self.command = str(command or "").strip()
        self.args = [str(a) for a in (args or [])]
        self.env_spec = env if isinstance(env, dict) else {}
        self._next_id = 0

    def _build_env(self) -> dict:
        env = dict(os.environ)
        for k, v in self.env_spec.items():
            env[str(k)] = _resolve_value(v)
        return env

    def _spawn(self) -> subprocess.Popen:
        if not self.command:
            raise MCPError("command is required", code="invalid_command")
        try:
            return subprocess.Popen(
                [self.command, *self.args],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, bufsize=1,
                env=self._build_env(), start_new_session=True)
        except FileNotFoundError as exc:
            raise MCPError(f"command not found: {self.command}",
                           code="spawn_failed") from exc
        except Exception as exc:
            raise MCPError(f"spawn failed: {exc}", code="spawn_failed")

    @staticmethod
    def _read_line(proc: subprocess.Popen, deadline: float) -> dict:
        remaining = max(0.0, deadline - time.time())
        if remaining <= 0:
            raise MCPTimeout()
        try:
            ready, _, _ = select.select([proc.stdout], [], [], remaining)
        except Exception:
            ready = [proc.stdout]
        if not ready:
            raise MCPTimeout()
        line = proc.stdout.readline()
        if not line:
            raise MCPError("stdio server closed stdout", code="connection_error")
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            raise MCPError("invalid JSON line from stdio MCP server",
                           code="invalid_response")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _session(self, method: str, params: dict | None = None) -> Any:
        proc = self._spawn()
        deadline = time.time() + self.timeout
        try:
            init_id = 1
            init = {"jsonrpc": "2.0", "id": init_id, "method": "initialize",
                    "params": {"protocolVersion": PROTOCOL_VERSION,
                               "capabilities": {},
                               "clientInfo": {"name": CLIENT_NAME,
                                              "version": CLIENT_VERSION}}}
            if proc.stdin is not None:
                proc.stdin.write(json.dumps(init) + "\n")
                proc.stdin.write(json.dumps({
                    "jsonrpc": "2.0", "method": "notifications/initialized",
                    "params": {}}) + "\n")
                proc.stdin.flush()
            while True:
                resp = self._read_line(proc, deadline)
                if resp.get("id") == init_id:
                    if resp.get("error"):
                        raise _rpc_error(resp)
                    break
            self._next_id += 1
            req_id = self._next_id + 1
            req = {"jsonrpc": "2.0", "id": req_id, "method": method,
                   "params": params or {}}
            if proc.stdin is not None:
                proc.stdin.write(json.dumps(req) + "\n")
                proc.stdin.flush()
            while True:
                resp = self._read_line(proc, deadline)
                if resp.get("id") == req_id:
                    if resp.get("error"):
                        raise _rpc_error(resp)
                    return resp.get("result")
        except MCPTimeout:
            self._kill(proc)
            self._capture_stderr(proc)
            raise
        except MCPError as exc:
            self._kill(proc)
            err = self._capture_stderr(proc)
            if err:
                self.last_error = err
            raise
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=1)
            except Exception:
                self._kill(proc)
                try:
                    proc.wait(timeout=1)
                except Exception:
                    pass

    def _capture_stderr(self, proc: subprocess.Popen) -> str:
        try:
            err = proc.stderr.read() if proc.stderr else ""
            err = str(err or "")[:2048]
            self.last_error = err
            return err
        except Exception:
            return ""

    def initialize(self) -> dict:
        return {"protocolVersion": PROTOCOL_VERSION,
                "serverInfo": {"name": "stdio"}}

    def list_tools(self) -> list[dict]:
        result = self._session("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else result
        return tools if isinstance(tools, list) else []

    def call_tool(self, name: str, arguments: dict | None = None) -> Any:
        result = self._session("tools/call", {
            "name": name, "arguments": arguments or {}})
        return _extract_content_result(result)

    def health(self) -> dict:
        t0 = time.time()
        try:
            tools = self.list_tools()
            latency = int((time.time() - t0) * 1000)
            return {"ok": True, "latency_ms": latency,
                    "tool_count": len(tools), "error": None}
        except Exception as exc:
            latency = int((time.time() - t0) * 1000)
            self.last_error = (self.last_error or str(exc))[:2048]
            return {"ok": False, "latency_ms": latency, "tool_count": 0,
                    "error": self.last_error}


def build_client(server: dict, *, redact_fn=None, timeout: float | None = None):
    transport = str(server.get("transport") or "http").lower()
    if transport == "stdio":
        try:
            args = json.loads(server.get("args_json") or "[]")
        except Exception:
            args = []
        if not isinstance(args, list):
            args = []
        try:
            env = json.loads(server.get("env_json") or "{}")
        except Exception:
            env = {}
        if not isinstance(env, dict):
            env = {}
        return MCPStdioClient(
            server.get("endpoint") or "", args=args, env=env,
            timeout=timeout, redact_fn=redact_fn)
    endpoint = server.get("endpoint") or ""
    validate_endpoint_url(endpoint)
    return MCPHttpClient(
        endpoint, auth_header=server.get("auth_header") or "Authorization",
        cred_ref=server.get("cred_ref"), timeout=timeout, redact_fn=redact_fn)


def redact_result(result: Any, policy) -> Any:
    """Apply secret redaction to a client result without losing structure."""
    if policy is None:
        return result
    redact = getattr(policy, "redact", None)
    if not callable(redact):
        return result
    if isinstance(result, str):
        return redact(result)
    try:
        dumped = json.dumps(result, default=str)
        redacted = redact(dumped)
        try:
            return json.loads(redacted)
        except Exception:
            return redacted
    except Exception:
        try:
            return redact(str(result))
        except Exception:
            return result


def cap_result(result: Any, max_bytes: int = MAX_OUTPUT_BYTES) -> tuple[Any, bool, int]:
    """Bound serialized result size. Returns (result, truncated, bytes)."""
    try:
        text = json.dumps(result, default=str)
    except Exception:
        text = str(result)
    raw = text.encode("utf-8", errors="replace")
    size = len(raw)
    if size <= max_bytes:
        return result, False, size
    budget = max(1024, max_bytes - 512)
    preview = raw[:budget].decode("utf-8", errors="ignore")
    capped = {"truncated": True, "original_bytes": size,
              "preview": preview}
    out_text = json.dumps(capped)
    return capped, True, len(out_text.encode("utf-8"))
