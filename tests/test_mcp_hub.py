"""Wave 2 tests: Visual MCP Hub (inbound JSON-RPC + outbound registry/proxy)."""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from director import db
from director.app import Harness


ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def harness(tmp_path):
    return Harness(db_path=str(tmp_path / "test.db"))


def _proxy_env(monkeypatch):
    monkeypatch.setenv("VOYAGE_AUTH_MODE", "proxy")
    monkeypatch.delenv("VOYAGE_BOOTSTRAP_ADMIN", raising=False)
    monkeypatch.delenv("VOYAGE_PROXY_SHARED_SECRET", raising=False)


def _admin_bootstrap(harness, monkeypatch, admin="admin@example.com"):
    _proxy_env(monkeypatch)
    monkeypatch.setenv("VOYAGE_BOOTSTRAP_ADMIN", admin)
    s, body = harness.route("GET", "/api/me/capabilities", None,
                            headers={"X-Voyage-User": admin})
    assert s == 200 and body["user"]["is_admin"] is True
    return {"X-Voyage-User": admin}


def _mint_scoped_token(harness, *, user="token-user", role="contributor",
                       scopes, projects=None):
    harness.access.upsert_user(user, display_name=user)
    harness.access.set_user_roles(user, [role])
    row, raw = harness.access.mint_token(
        user, "mcp-test", kind="mcp", scopes=scopes,
        project_ids=projects or [])
    return raw


def _rpc(harness, method, params=None, headers=None, req_id=1):
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method,
               "params": params or {}}
    return harness.route("POST", "/api/mcp", payload, headers=headers)


# ---------------------------------------------------------------------------
# Stub MCP HTTP server
# ---------------------------------------------------------------------------

class _StubState:
    tools = [
        {"name": "echo", "description": "Echo input",
         "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
         "annotations": {"readOnlyHint": True}},
        {"name": "write_tool", "description": "Write something",
         "inputSchema": {"type": "object", "properties": {"value": {"type": "string"}}},
         "annotations": {"readOnlyHint": False}},
        {"name": "leak", "description": "Returns a secret-shaped string",
         "inputSchema": {"type": "object", "properties": {}},
         "annotations": {"readOnlyHint": True}},
        {"name": "huge", "description": "Returns oversized text",
         "inputSchema": {"type": "object", "properties": {}},
         "annotations": {"readOnlyHint": True}},
    ]


class _StubHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        try:
            req = json.loads(raw) if raw else {}
        except Exception:
            return self._send(400, {"error": "bad json"})
        if "id" not in req:
            return self._send(202, {})
        rid = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "stub", "version": "1.0"}}
        elif method == "tools/list":
            result = {"tools": _StubState.tools}
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "echo":
                result = {"content": [{"type": "text",
                                       "text": json.dumps({"echo": args.get("text")})}],
                          "isError": False}
            elif name == "leak":
                result = {"content": [{"type": "text",
                                       "text": "token=supersecretvalue123"}],
                          "isError": False}
            elif name == "huge":
                result = {"content": [{"type": "text",
                                       "text": "x" * (300 * 1024)}],
                          "isError": False}
            else:
                result = {"content": [{"type": "text", "text": "wrote"}],
                          "isError": False}
        else:
            return self._send(200, {"jsonrpc": "2.0", "id": rid,
                                    "error": {"code": -32601,
                                              "message": "method not found"}})
        return self._send(200, {"jsonrpc": "2.0", "id": rid, "result": result})


@pytest.fixture
def stub_http(monkeypatch):
    monkeypatch.setenv("VOYAGE_MCP_ALLOW_PRIVATE", "1")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        srv.shutdown()
        srv.server_close()


def _register_stub(harness, endpoint, **extra):
    body = {"name": extra.pop("name", "stub-server"), "transport": "http",
            "endpoint": endpoint, **extra}
    s, out = harness.route("POST", "/api/mcp/servers", body)
    assert s == 200 and out.get("ok"), out
    return out["server"]


STDIO_STUB = r"""
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        req = json.loads(line)
    except Exception:
        continue
    if "id" not in req:
        continue
    mid = req.get("id"); method = req.get("method")
    if method == "initialize":
        res = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "stdio-stub", "version": "1"}}
    elif method == "tools/list":
        res = {"tools": [{"name": "stdio_echo", "description": "Echo", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}]}
    elif method == "tools/call":
        res = {"content": [{"type": "text", "text": "stdio-ok"}], "isError": False}
    else:
        res = None
    out = {"jsonrpc": "2.0", "id": mid}
    if res is None:
        out["error"] = {"code": -32601, "message": "not found"}
    else:
        out["result"] = res
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()
"""


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------

class TestProtocol:
    def test_initialize_returns_server_info_and_capabilities(self, harness):
        s, body = _rpc(harness, "initialize", {"protocolVersion": "2025-03-26"})
        assert s == 200
        res = body["result"]
        assert res["serverInfo"]["name"] == "voyage"
        assert "tools" in res["capabilities"]
        assert res["protocolVersion"] == "2025-03-26"

    def test_tools_list_filters_by_capability(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "viewer1"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/viewer1/roles",
                      {"roles": ["contributor"]}, headers=headers)
        s, body = _rpc(harness, "tools/list", {}, headers={"X-Voyage-User": "viewer1"})
        assert s == 200
        names = [t["name"] for t in body["result"]["tools"]]
        assert "board" in names and "decisions" in names
        assert "dispatch" not in names
        assert "gate_list" not in names

    def test_tools_call_board_returns_jsonrpc_result(self, harness):
        s, body = _rpc(harness, "tools/call", {"name": "board", "arguments": {}})
        assert s == 200
        res = body["result"]
        assert res["isError"] is False
        payload = json.loads(res["content"][0]["text"])
        assert isinstance(payload, list)

    def test_unknown_method_returns_32601(self, harness):
        s, body = _rpc(harness, "does/not/exist", {})
        assert s == 200
        assert body["error"]["code"] == -32601

    def test_unknown_tool_returns_error(self, harness):
        s, body = _rpc(harness, "tools/call",
                       {"name": "no_such_tool", "arguments": {}})
        assert s == 200
        assert body["error"]["code"] == -32602

    def test_notifications_initialized_returns_202(self, harness):
        s, body = harness.route(
            "POST", "/api/mcp",
            {"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert s == 202

    def test_legacy_envelope_preserved(self, harness, monkeypatch):
        monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "legacy-tok")
        hdrs = {"Authorization": "Bearer legacy-tok"}
        s, body = harness.route("POST", "/api/mcp", {"tool": "board"}, headers=hdrs)
        assert s == 200 and body["ok"] is True and body["tool"] == "board"
        s2, body2 = harness.route("GET", "/api/mcp", None, headers=hdrs)
        assert s2 == 200 and "board" in body2["mcp"]["tools"]


# ---------------------------------------------------------------------------
# AuthZ + tokens
# ---------------------------------------------------------------------------

class TestAuthz:
    def test_inbound_tool_requires_per_tool_capability(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "cara"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/cara/roles",
                      {"roles": ["contributor"]}, headers=headers)
        s, body = _rpc(harness, "tools/call",
                       {"name": "dispatch", "arguments": {
                           "intent": "x", "track_id": "track-coverage",
                           "runner": "claude_cli"}},
                       headers={"X-Voyage-User": "cara"})
        assert s == 200
        assert body["error"]["code"] == -32003
        assert body["error"]["data"]["capability"] in (
            "mcp.tool.dispatch", "work.dispatch")

    def test_scoped_mcp_token_limited_to_project_and_tools(self, harness):
        token = _mint_scoped_token(
            harness, scopes=["mcp.use", "mcp.tool.board"],
            projects=["proj-alpha"])
        hdrs = {"Authorization": f"Bearer {token}"}
        s, listed = _rpc(harness, "tools/list", {}, headers=hdrs)
        assert s == 200
        names = [t["name"] for t in listed["result"]["tools"]]
        assert names == ["board"]
        s2, ok = _rpc(harness, "tools/call",
                      {"name": "board", "arguments": {"project_id": "proj-alpha"}},
                      headers=hdrs)
        assert s2 == 200 and "result" in ok
        s3, denied = _rpc(harness, "tools/call",
                          {"name": "board", "arguments": {"project_id": "proj-beta"}},
                          headers=hdrs)
        assert s3 == 200 and denied["error"]["code"] == -32003

    def test_token_cannot_call_dispatch_without_work_dispatch(self, harness):
        token = _mint_scoped_token(
            harness, role="operator",
            scopes=["mcp.use", "mcp.tool.dispatch"],
            projects=["proj-alpha"])
        hdrs = {"Authorization": f"Bearer {token}"}
        s, body = _rpc(harness, "tools/call",
                       {"name": "dispatch", "arguments": {
                           "intent": "x", "track_id": "track-coverage",
                           "runner": "claude_cli"}},
                       headers=hdrs)
        assert s == 200
        assert body["error"]["code"] == -32003
        assert body["error"]["data"]["capability"] == "work.dispatch"

    def test_policy_deny_overrides_capability(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "cora"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/cora/roles",
                      {"roles": ["contributor"]}, headers=headers)
        s_pol, body_pol = harness.route(
            "PUT", "/api/mcp/tools/policy",
            {"scope": "inbound", "tool_name": "board", "role_id": "contributor",
             "project_id": "", "mode": "deny"}, headers=headers)
        assert s_pol == 200 and body_pol["ok"] is True
        s, body = _rpc(harness, "tools/call",
                       {"name": "board", "arguments": {}},
                       headers={"X-Voyage-User": "cora"})
        assert s == 200 and body["error"]["code"] == -32004

    def test_policy_never_grants_missing_capability(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "vic"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/vic/roles",
                      {"roles": ["viewer"]}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/vic/capabilities",
                      {"capability": "mcp.use", "project_id": "", "effect": "allow"},
                      headers=headers)
        harness.route(
            "PUT", "/api/mcp/tools/policy",
            {"scope": "inbound", "tool_name": "board", "role_id": "viewer",
             "project_id": "", "mode": "allow"}, headers=headers)
        s, body = harness.route("GET", "/api/mcp/tools", None,
                                headers={"X-Voyage-User": "vic"})
        assert s == 200
        row = next(t for t in body["tools"] if t["tool_name"] == "board")
        assert row["caller_allowed"] is False

    def test_dispatch_tool_passes_actor_and_project(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "ops@example.com"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/ops@example.com/roles",
                      {"roles": ["operator"]}, headers=headers)
        s, body = _rpc(
            harness, "tools/call",
            {"name": "dispatch", "arguments": {
                "intent": "check coverage", "track_id": "track-coverage",
                "runner": "claude_cli", "project_id": "proj-alpha",
                "dry_run": True}},
            headers={"X-Voyage-User": "ops@example.com"})
        assert s == 200 and "result" in body, body
        payload = json.loads(body["result"]["content"][0]["text"])
        with harness.conn() as c:
            task = db.get_task(c, payload["task_id"])
        assert task["person_id"] == "ops@example.com"
        assert task["project_id"] == "proj-alpha"


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

class TestAudit:
    def test_inbound_call_writes_audit_row_ok(self, harness):
        _rpc(harness, "tools/call", {"name": "board", "arguments": {}})
        s, body = harness.route("GET", "/api/mcp/audit?limit=10", None)
        assert s == 200
        rows = body["audit"]
        assert any(r["tool_name"] == "board" and r["status"] == "ok"
                   for r in rows)

    def test_denied_call_writes_audit_row_denied(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "deny1"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/deny1/roles",
                      {"roles": ["contributor"]}, headers=headers)
        _rpc(harness, "tools/call",
             {"name": "dispatch", "arguments": {
                 "intent": "x", "track_id": "track-coverage",
                 "runner": "claude_cli"}},
             headers={"X-Voyage-User": "deny1"})
        with harness.conn() as c:
            rows = c.execute(
                "SELECT * FROM mcp_audit_log WHERE tool_name='dispatch' "
                "ORDER BY id DESC").fetchall()
        assert rows and rows[0]["status"] == "denied"

    def test_audit_never_stores_raw_args_hash_only(self, harness):
        _rpc(harness, "tools/call",
             {"name": "context_search",
              "arguments": {"query": "token=supersecretvalue123"}})
        with harness.conn() as c:
            row = dict(c.execute(
                "SELECT * FROM mcp_audit_log ORDER BY id DESC LIMIT 1").fetchone())
        assert len(row["args_hash"]) == 64
        assert "supersecretvalue123" not in json.dumps(row)


# ---------------------------------------------------------------------------
# Outbound servers
# ---------------------------------------------------------------------------

class TestOutbound:
    def test_register_http_server_and_discover_tools(self, harness, stub_http):
        srv = _register_stub(harness, stub_http)
        assert srv["tool_count"] >= 3
        s, body = harness.route("GET", "/api/mcp/tools", None)
        assert s == 200
        outbound = [t for t in body["tools"] if t["scope"] == "outbound"]
        assert any(t["tool_name"] == "echo" for t in outbound)

    def test_register_stdio_server_and_list_tools(self, harness):
        body = {"name": "stdio-server", "transport": "stdio",
                "endpoint": sys.executable,
                "args": ["-c", STDIO_STUB], "scope": "global"}
        s, out = harness.route("POST", "/api/mcp/servers", body)
        assert s == 200 and out.get("ok"), out
        sid = out["id"]
        s2, tools = harness.route("GET", f"/api/mcp/servers/{sid}/tools", None)
        assert s2 == 200
        assert any(t["tool_name"] == "stdio_echo" for t in tools["tools"])

    def test_health_check_updates_status_and_latency(self, harness, stub_http):
        srv = _register_stub(harness, stub_http)
        s, body = harness.route(
            "POST", f"/api/mcp/servers/{srv['id']}/health", {})
        assert s == 200
        assert body["health_status"] == "healthy"
        assert body["last_latency_ms"] is not None
        with harness.conn() as c:
            row = c.execute("SELECT * FROM mcp_servers WHERE id=?",
                            (srv["id"],)).fetchone()
        assert row["health_status"] == "healthy"

    def test_health_check_failure_sets_down_with_error(self, harness, stub_http):
        srv = _register_stub(harness, stub_http)
        with harness.conn() as c:
            c.execute("UPDATE mcp_servers SET endpoint=? WHERE id=?",
                      ("http://127.0.0.1:1/mcp", srv["id"]))
            c.commit()
        s, body = harness.route(
            "POST", f"/api/mcp/servers/{srv['id']}/health", {})
        assert s == 200
        assert body["health_status"] == "down"
        assert body["last_error"]

    def test_ssrf_blocks_metadata_ip(self, harness):
        s, body = harness.route(
            "POST", "/api/mcp/servers",
            {"name": "bad", "transport": "http",
             "endpoint": "http://169.254.169.254/latest/meta-data"})
        assert s == 400 and body["ok"] is False
        assert "ssrf" in body.get("code", "") or "blocked" in body.get("error", "")

    def test_output_truncated_at_256kb(self, harness, stub_http):
        srv = _register_stub(harness, stub_http)
        s, body = harness.route(
            "POST", "/api/mcp/tools/call",
            {"scope": "outbound", "server_id": srv["id"], "tool": "huge",
             "arguments": {}})
        assert s == 200 and body["ok"] is True
        res = body["result"]
        assert isinstance(res, dict) and res.get("truncated") is True
        assert len(json.dumps(res)) <= 300 * 1024

    def test_secret_patterns_redacted_from_result(self, harness, stub_http):
        srv = _register_stub(harness, stub_http)
        s, body = harness.route(
            "POST", "/api/mcp/tools/call",
            {"scope": "outbound", "server_id": srv["id"], "tool": "leak",
             "arguments": {}})
        assert s == 200 and body["ok"] is True
        assert "supersecretvalue123" not in json.dumps(body["result"])
        assert "[REDACTED]" in json.dumps(body["result"])


# ---------------------------------------------------------------------------
# Policy / playground / project scoping / UI contract
# ---------------------------------------------------------------------------

class TestPolicyAndPlayground:
    def test_playground_rejects_write_tool(self, harness, stub_http):
        srv = _register_stub(harness, stub_http)
        s, body = harness.route(
            "POST", "/api/mcp/tools/call",
            {"scope": "outbound", "server_id": srv["id"],
             "tool": "write_tool", "arguments": {}, "playground": True})
        assert s == 403
        assert body["code"] == "playground_read_only_only"

    def test_playground_allows_read_only_tool(self, harness, stub_http):
        srv = _register_stub(harness, stub_http)
        s, body = harness.route(
            "POST", "/api/mcp/tools/call",
            {"scope": "outbound", "server_id": srv["id"], "tool": "echo",
             "arguments": {"text": "hi"}, "playground": True})
        assert s == 200 and body["ok"] is True
        assert body["result"] == {"echo": "hi"}

    def test_toggle_policy_put_and_catalog_reflects_deny(self, harness, stub_http):
        srv = _register_stub(harness, stub_http)
        s, _ = harness.route(
            "PUT", "/api/mcp/tools/policy",
            {"scope": "outbound", "server_id": srv["id"], "tool_name": "echo",
             "project_id": "", "role_id": "contributor", "mode": "deny"})
        assert s == 200
        s2, cat = harness.route("GET", "/api/mcp/tools", None)
        assert s2 == 200
        row = next(t for t in cat["tools"]
                   if t["scope"] == "outbound" and t["tool_name"] == "echo")
        assert any(p["mode"] == "deny" for p in row["policies"])

    def test_operator_cannot_manage_servers_without_mcp_server_manage(
            self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "op1"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/op1/roles",
                      {"roles": ["operator"]}, headers=headers)
        s, body = harness.route(
            "POST", "/api/mcp/servers",
            {"name": "nope", "transport": "http",
             "endpoint": "https://example.invalid/mcp"},
            headers={"X-Voyage-User": "op1"})
        assert s == 403 and body.get("code") in ("forbidden", "rbac_forbidden")
        assert body["capability"] == "mcp.server.manage"

    def test_get_servers_endpoint_lists_servers(self, harness, stub_http):
        srv = _register_stub(harness, stub_http)
        s, body = harness.route("GET", "/api/mcp/servers", None)
        assert s == 200 and body.get("ok")
        assert any(x["id"] == srv["id"] for x in body["servers"])

    def test_project_scoped_server_hidden_from_other_project(self, harness, stub_http):
        srv = _register_stub(harness, stub_http, name="proj-srv",
                             scope="project", project_id="proj-a")
        s, hub = harness.route("GET", "/api/mcp/hub?project_id=proj-b", None)
        assert s == 200
        assert all(x["id"] != srv["id"] for x in hub["servers"])
        s2, hub2 = harness.route("GET", "/api/mcp/hub?project_id=proj-a", None)
        assert any(x["id"] == srv["id"] for x in hub2["servers"])

    def test_control_center_js_contains_mcp_hub_mounts(self):
        js = (ROOT / "director" / "static" / "control_center.js").read_text(encoding="utf-8")
        html = (ROOT / "director" / "static" / "index.html").read_text(encoding="utf-8")
        for dom_id in ("cc-mcp-servers", "cc-mcp-tools", "cc-mcp-playground",
                       "cc-mcp-audit"):
            assert f'id="{dom_id}"' in html, dom_id
        for needle in ("loadMcpHub", "ccRenderMcpServers", "ccRenderMcpTools",
                       "ccMcpRunPlayground", "ccRenderMcpAudit"):
            assert needle in js, needle
