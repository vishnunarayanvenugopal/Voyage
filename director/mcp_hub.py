"""Visual MCP Hub: inbound JSON-RPC server + outbound server registry/proxy."""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from . import db, governance, mcp_client
from .mcp_client import (MCPError, build_client, cap_result, redact_result,
                         validate_endpoint_url)

PROTOCOL_VERSION = mcp_client.PROTOCOL_VERSION
SERVER_VERSION = "0.1.0"

LEGACY_TOOL_NAMES = ["voyage_chat", "board", "decisions", "context_search",
                     "dispatch"]

INBOUND_TOOLS: list[dict] = [
    {
        "name": "voyage_chat",
        "description": "Send a message to the Voyage chat assistant.",
        "required_caps": ["mcp.tool.voyage_chat"],
        "required_cap": "mcp.tool.voyage_chat",
        "read_only": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "project_id": {"type": "string"},
                "thread_id": {"type": "string"},
            },
            "required": ["content"],
        },
    },
    {
        "name": "board",
        "description": "List the work board (tracks, sub-tracks and active items).",
        "required_caps": ["mcp.tool.board"],
        "required_cap": "mcp.tool.board",
        "read_only": True,
        "inputSchema": {
            "type": "object",
            "properties": {"project_id": {"type": "string"}},
        },
    },
    {
        "name": "decisions",
        "description": "List recorded decisions.",
        "required_caps": ["mcp.tool.decisions"],
        "required_cap": "mcp.tool.decisions",
        "read_only": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string"},
                "track_id": {"type": "string"},
                "project_id": {"type": "string"},
                "limit": {"type": "integer"},
            },
        },
    },
    {
        "name": "context_search",
        "description": "Search the shared context and memory store.",
        "required_caps": ["mcp.tool.context_search"],
        "required_cap": "mcp.tool.context_search",
        "read_only": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "track_id": {"type": "string"},
                "top_k": {"type": "integer"},
                "project_id": {"type": "string"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "dispatch",
        "description": "Dispatch work to a runner (never bypasses policy gates).",
        "required_caps": ["mcp.tool.dispatch", "work.dispatch"],
        "required_cap": "mcp.tool.dispatch",
        "read_only": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "intent": {"type": "string"},
                "track_id": {"type": "string"},
                "sub_track_id": {"type": "string"},
                "runner": {"type": "string"},
                "branch": {"type": "string"},
                "namespace": {"type": "string"},
                "resources": {"type": "object"},
                "dry_run": {"type": "boolean"},
                "project_id": {"type": "string"},
            },
            "required": ["intent", "track_id", "runner"],
        },
    },
    {
        "name": "gate_list",
        "description": "List pending approval gates.",
        "required_caps": ["gate.view", "mcp.tool.gate_list"],
        "required_cap": "gate.view",
        "read_only": True,
        "inputSchema": {
            "type": "object",
            "properties": {"project_id": {"type": "string"}},
        },
    },
    {
        "name": "task_logs",
        "description": "Read recent human-readable log lines for a task.",
        "required_caps": ["work.read", "mcp.tool.task_logs"],
        "required_cap": "mcp.tool.task_logs",
        "read_only": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "limit": {"type": "integer"},
                "project_id": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
]

INBOUND_BY_NAME = {t["name"]: t for t in INBOUND_TOOLS}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _json_loads(raw, default):
    try:
        val = json.loads(raw) if isinstance(raw, str) else raw
        return val if isinstance(val, type(default)) else default
    except Exception:
        return default


def _roles_for(conn, user_id: str | None, project_id: str | None) -> list[str]:
    if not user_id:
        return []
    roles: list[str] = []
    try:
        rows = conn.execute(
            "SELECT role_id FROM user_roles WHERE user_id=?", (user_id,)).fetchall()
        roles.extend(r["role_id"] for r in rows)
        if project_id:
            rows = conn.execute(
                "SELECT role_id FROM project_memberships "
                "WHERE user_id=? AND project_id=?", (user_id, project_id)).fetchall()
            roles.extend(r["role_id"] for r in rows)
    except Exception:
        pass
    out: list[str] = []
    for r in roles:
        if r and r not in out:
            out.append(r)
    return out


def resolve_tool_policy(conn, *, scope: str, server_id: str, tool_name: str,
                        project_id: str | None, role_ids: list[str] | None = None) -> dict:
    role_ids = list(role_ids or [])
    rows = conn.execute(
        "SELECT * FROM mcp_tool_policies WHERE scope=? AND server_id=? "
        "AND tool_name=?", (scope, server_id or "", tool_name)).fetchall()
    pids = {"", project_id or ""}
    rids = set([""] + role_ids)
    matching = []
    denied = False
    for row in rows:
        if (row["project_id"] or "") not in pids:
            continue
        if (row["role_id"] or "") not in rids:
            continue
        d = dict(row)
        matching.append(d)
        if d.get("mode") == "deny":
            denied = True
    return {"allowed": not denied, "denied": denied, "policies": matching,
            "rows": [dict(r) for r in rows]}


def audit_call(conn, *, direction: str, server_id: str = "",
               tool_name: str, user_id: str | None = None,
               token_id: str | None = None, project_id: str = "",
               status: str = "ok", error: str | None = None,
               latency_ms: int | None = None, args_hash: str | None = None,
               result_bytes: int = 0, read_only: bool = False) -> int:
    try:
        cur = conn.execute(
            "INSERT INTO mcp_audit_log "
            "(ts, direction, server_id, tool_name, user_id, token_id, "
            "project_id, status, error, latency_ms, args_hash, result_bytes, "
            "read_only) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_now_iso(), direction, server_id or "", tool_name,
             user_id, token_id, project_id or "", status,
             (error or "")[:500] or None, latency_ms, args_hash,
             int(result_bytes or 0), 1 if read_only else 0))
        conn.commit()
        return int(cur.lastrowid)
    except Exception:
        return 0


def _args_hash(args: dict | None, policy) -> str:
    try:
        raw = json.dumps(args or {}, sort_keys=True, default=str)
        if policy is not None and hasattr(policy, "redact"):
            raw = policy.redact(raw)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()
    except Exception:
        return hashlib.sha256(b"{}").hexdigest()


def _endpoint_host(endpoint: str, transport: str) -> str:
    if transport == "stdio":
        return str(endpoint or "").split()[0] if endpoint else ""
    try:
        from urllib.parse import urlparse
        p = urlparse(str(endpoint or ""))
        host = p.hostname or ""
        if p.port:
            return f"{host}:{p.port}"
        return host
    except Exception:
        return ""


def _server_row_to_dict(row, tool_count: int | None = None) -> dict:
    if row is None:
        return {}
    d = dict(row)
    transport = str(d.get("transport") or "http")
    d["enabled"] = bool(d.get("enabled"))
    d["endpoint_host"] = _endpoint_host(d.get("endpoint") or "", transport)
    d["args"] = _json_loads(d.get("args_json"), [])
    d["env_keys"] = sorted((_json_loads(d.get("env_json"), {}) or {}).keys())
    d["tool_count"] = int(tool_count or 0)
    # never expose raw endpoint credentials or env values
    d.pop("env_json", None)
    return d


def server_tool_count(conn, server_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) n FROM mcp_server_tools WHERE server_id=?",
        (server_id,)).fetchone()
    return int(row["n"] or 0) if row else 0


def visible_servers(conn, project_id: str | None = None) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM mcp_servers ORDER BY created_at ASC").fetchall()
    out = []
    for row in rows:
        scope = row["scope"] or "global"
        pid = row["project_id"] or ""
        if project_id is not None:
            if scope == "project":
                if pid != project_id:
                    continue
            elif pid not in ("", project_id or ""):
                continue
        out.append(row)
    return out


def get_server(conn, server_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM mcp_servers WHERE id=?",
                       (server_id,)).fetchone()
    return dict(row) if row else None


def _normalize_server_payload(data: dict, *, partial: bool = False) -> dict:
    out: dict = {}
    if "name" in data or not partial:
        name = str(data.get("name") or "").strip()
        if not name:
            raise MCPError("name is required", code="invalid_server")
        out["name"] = name
    if "description" in data or not partial:
        out["description"] = str(data.get("description") or "")
    scope = str(data.get("scope") or "global").strip().lower()
    if scope not in ("global", "project"):
        raise MCPError("scope must be global or project", code="invalid_server")
    project_id = str(data.get("project_id") or "").strip()
    if scope == "project" and not project_id:
        raise MCPError("project_id is required for project scope",
                       code="invalid_server")
    if "scope" in data or "project_id" in data or not partial:
        out["scope"] = scope
        out["project_id"] = project_id if scope == "project" else ""
    transport = str(data.get("transport") or "http").strip().lower()
    if transport not in ("http", "sse", "stdio"):
        raise MCPError("transport must be http, sse or stdio",
                       code="invalid_server")
    if "transport" in data or not partial:
        out["transport"] = transport
    if "endpoint" in data or not partial:
        endpoint = str(data.get("endpoint") or "").strip()
        if not endpoint:
            raise MCPError("endpoint is required", code="invalid_server")
        if transport in ("http", "sse"):
            validate_endpoint_url(endpoint)
        out["endpoint"] = endpoint
    if "args" in data or "args_json" in data:
        args = data.get("args") if "args" in data else _json_loads(
            data.get("args_json"), [])
        if isinstance(args, str):
            args = [line.strip() for line in args.splitlines() if line.strip()]
        if not isinstance(args, list):
            raise MCPError("args must be a list", code="invalid_server")
        out["args_json"] = json.dumps([str(a) for a in args])
    elif not partial:
        out["args_json"] = "[]"
    if "env" in data or "env_json" in data:
        env = data.get("env") if "env" in data else _json_loads(
            data.get("env_json"), {})
        if not isinstance(env, dict):
            raise MCPError("env must be an object", code="invalid_server")
        out["env_json"] = json.dumps({str(k): str(v) for k, v in env.items()},
                                     sort_keys=True)
    elif not partial:
        out["env_json"] = "{}"
    if "cred_ref" in data or not partial:
        out["cred_ref"] = data.get("cred_ref") or None
    if "auth_header" in data or not partial:
        out["auth_header"] = str(data.get("auth_header") or "Authorization")
    if "enabled" in data:
        out["enabled"] = 1 if data.get("enabled") else 0
    elif not partial:
        out["enabled"] = 1
    return out


def register_server(conn, data: dict, actor: str | None = None,
                    *, probe: bool | None = None) -> dict:
    norm = _normalize_server_payload(data, partial=False)
    exists = conn.execute("SELECT id FROM mcp_servers WHERE name=?",
                          (norm["name"],)).fetchone()
    if exists:
        raise MCPError(f"server name already exists: {norm['name']}",
                       code="server_exists")
    sid = db.gen_id("mcp")
    ts = _now_iso()
    conn.execute(
        "INSERT INTO mcp_servers "
        "(id, name, description, scope, project_id, transport, endpoint, "
        "args_json, env_json, cred_ref, auth_header, enabled, health_status, "
        "created_by, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sid, norm["name"], norm.get("description", ""), norm["scope"],
         norm.get("project_id", ""), norm["transport"], norm["endpoint"],
         norm.get("args_json", "[]"), norm.get("env_json", "{}"),
         norm.get("cred_ref"), norm.get("auth_header", "Authorization"),
         norm.get("enabled", 1), "unknown", actor, ts, ts))
    conn.commit()
    should_probe = data.get("probe") if probe is None else probe
    if should_probe is None:
        should_probe = bool(data.get("discover", True))
    if should_probe and norm.get("enabled", 1):
        try:
            health_check_server(conn, get_server(conn, sid))
            try:
                refresh_server_tools(conn, get_server(conn, sid))
            except Exception:
                pass
        except Exception:
            pass
    return get_server_view(conn, sid)


def update_server(conn, server_id: str, data: dict,
                  actor: str | None = None) -> dict:
    row = get_server(conn, server_id)
    if not row:
        raise MCPError("unknown server", code="not_found")
    norm = _normalize_server_payload(data, partial=True)
    if not norm:
        return get_server_view(conn, server_id)
    sets = ", ".join(f"{k}=?" for k in norm.keys())
    vals = list(norm.values()) + [_now_iso(), server_id]
    conn.execute(f"UPDATE mcp_servers SET {sets}, updated_at=? WHERE id=?",
                 vals)
    if norm.get("enabled") == 0:
        conn.execute(
            "UPDATE mcp_servers SET health_status='disabled' WHERE id=?",
            (server_id,))
    elif norm.get("enabled") == 1 and row.get("health_status") == "disabled":
        conn.execute(
            "UPDATE mcp_servers SET health_status='unknown' WHERE id=?",
            (server_id,))
    conn.commit()
    return get_server_view(conn, server_id)


def delete_server(conn, server_id: str) -> dict:
    row = get_server(conn, server_id)
    if not row:
        raise MCPError("unknown server", code="not_found")
    conn.execute("DELETE FROM mcp_server_tools WHERE server_id=?", (server_id,))
    conn.execute("DELETE FROM mcp_tool_policies WHERE server_id=?", (server_id,))
    conn.execute("DELETE FROM mcp_servers WHERE id=?", (server_id,))
    conn.commit()
    return {"ok": True, "id": server_id, "deleted": True}


def get_server_view(conn, server_id: str) -> dict:
    row = get_server(conn, server_id)
    if not row:
        return {}
    d = _server_row_to_dict(row, server_tool_count(conn, server_id))
    d["tools"] = list_server_tools(conn, server_id)
    return d


def list_server_tools(conn, server_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM mcp_server_tools WHERE server_id=? ORDER BY tool_name",
        (server_id,)).fetchall()
    out = []
    for row in rows:
        d = dict(row)
        d["read_only"] = bool(d.get("read_only"))
        d["input_schema"] = _json_loads(d.get("input_schema_json"), {})
        out.append(d)
    return out


def _server_row_for_client(row: dict) -> dict:
    return dict(row)


def health_check_server(conn, server_row: dict, policy=None,
                        project_id: str | None = None) -> dict:
    if isinstance(server_row, str):
        server_row = get_server(conn, server_row)
    if not server_row:
        raise MCPError("unknown server", code="not_found")
    sid = server_row["id"]
    if not server_row.get("enabled"):
        conn.execute(
            "UPDATE mcp_servers SET health_status='disabled', last_checked_at=? "
            "WHERE id=?", (_now_iso(), sid))
        conn.commit()
        return {"ok": True, "server_id": sid, "health_status": "disabled",
                "status": "disabled", "latency_ms": None}
    t0 = time.time()
    status = "down"
    latency = 0
    error = None
    tool_count = 0
    try:
        client = build_client(server_row, redact_fn=(
            policy.redact if policy is not None else None))
        res = client.health()
        latency = int(res.get("latency_ms") or int((time.time() - t0) * 1000))
        tool_count = int(res.get("tool_count") or 0)
        if res.get("ok"):
            status = "degraded" if latency > 10000 else "healthy"
        else:
            status = "down"
            error = res.get("error") or "health check failed"
    except Exception as exc:
        latency = int((time.time() - t0) * 1000)
        status = "down"
        error = str(exc)[:2048]
    ts = _now_iso()
    conn.execute(
        "UPDATE mcp_servers SET health_status=?, last_latency_ms=?, "
        "last_checked_at=?, last_error=?, updated_at=? WHERE id=?",
        (status, latency, ts, error, ts, sid))
    conn.commit()
    return {"ok": status in ("healthy", "degraded"), "server_id": sid,
            "health_status": status, "status": status,
            "latency_ms": latency, "last_latency_ms": latency,
            "last_checked_at": ts, "last_error": error,
            "tool_count": tool_count}


def refresh_server_tools(conn, server_row, policy=None) -> dict:
    if isinstance(server_row, str):
        server_row = get_server(conn, server_row)
    if not server_row:
        raise MCPError("unknown server", code="not_found")
    sid = server_row["id"]
    client = build_client(server_row, redact_fn=(
        policy.redact if policy is not None else None))
    tools = client.list_tools()
    ts = _now_iso()
    seen = set()
    for t in tools:
        if not isinstance(t, dict):
            continue
        name = str(t.get("name") or "").strip()
        if not name:
            continue
        seen.add(name)
        ann = t.get("annotations") if isinstance(t.get("annotations"), dict) else {}
        read_only = bool(t.get("readOnlyHint") or t.get("read_only")
                         or ann.get("readOnlyHint") or ann.get("readOnly"))
        schema = t.get("inputSchema") or t.get("input_schema") or {}
        desc = str(t.get("description") or "")
        conn.execute(
            "INSERT INTO mcp_server_tools "
            "(server_id, tool_name, description, input_schema_json, read_only, "
            "discovered_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(server_id, tool_name) DO UPDATE SET "
            "description=excluded.description, "
            "input_schema_json=excluded.input_schema_json, "
            "read_only=excluded.read_only, discovered_at=excluded.discovered_at",
            (sid, name, desc, json.dumps(schema, sort_keys=True),
             1 if read_only else 0, ts))
    existing = conn.execute(
        "SELECT tool_name FROM mcp_server_tools WHERE server_id=?",
        (sid,)).fetchall()
    for row in existing:
        if row["tool_name"] not in seen:
            conn.execute(
                "DELETE FROM mcp_server_tools WHERE server_id=? AND tool_name=?",
                (sid, row["tool_name"]))
    conn.commit()
    return {"ok": True, "server_id": sid, "tools": list_server_tools(conn, sid),
            "tool_count": len(seen)}


def set_tool_policy(conn, *, scope: str, server_id: str = "",
                    tool_name: str, project_id: str = "", role_id: str = "",
                    mode: str = "allow", actor: str | None = None) -> dict:
    scope = str(scope or "").strip().lower()
    if scope not in ("inbound", "outbound"):
        raise MCPError("scope must be inbound or outbound", code="invalid_policy")
    mode = str(mode or "allow").strip().lower()
    if mode not in ("allow", "deny"):
        raise MCPError("mode must be allow or deny", code="invalid_policy")
    if not tool_name:
        raise MCPError("tool_name is required", code="invalid_policy")
    ts = _now_iso()
    conn.execute(
        "INSERT INTO mcp_tool_policies "
        "(scope, server_id, tool_name, project_id, role_id, mode, updated_by, "
        "updated_at) VALUES (?,?,?,?,?,?,?,?) "
        "ON CONFLICT(scope, server_id, tool_name, project_id, role_id) "
        "DO UPDATE SET mode=excluded.mode, updated_by=excluded.updated_by, "
        "updated_at=excluded.updated_at",
        (scope, server_id or "", tool_name, project_id or "", role_id or "",
         mode, actor, ts))
    conn.commit()
    row = conn.execute(
        "SELECT * FROM mcp_tool_policies WHERE scope=? AND server_id=? "
        "AND tool_name=? AND project_id=? AND role_id=?",
        (scope, server_id or "", tool_name, project_id or "",
         role_id or "")).fetchone()
    return {"ok": True, "policy": dict(row) if row else None}


def unified_catalog(conn, access, principal, project_id: str | None = None) -> dict:
    roles = _roles_for(conn, principal.user_id if principal else None, project_id)
    pid = project_id or ""
    rows: list[dict] = []
    for t in INBOUND_TOOLS:
        row_policies = conn.execute(
            "SELECT * FROM mcp_tool_policies WHERE scope='inbound' "
            "AND server_id='' AND tool_name=?", (t["name"],)).fetchall()
        pol = resolve_tool_policy(
            conn, scope="inbound", server_id="", tool_name=t["name"],
            project_id=project_id, role_ids=roles)
        allowed_caps = all(access.has(principal, c, project_id)
                           for c in t["required_caps"]) if access and principal else False
        rows.append({
            "scope": "inbound",
            "server_id": "",
            "server_name": "Voyage",
            "tool_name": t["name"],
            "description": t["description"],
            "input_schema": t["inputSchema"],
            "read_only": bool(t["read_only"]),
            "required_cap": t["required_cap"],
            "required_caps": t["required_caps"],
            "caller_allowed": bool(allowed_caps and not pol["denied"]),
            "policies": [{"project_id": r["project_id"] or "",
                          "role_id": r["role_id"] or "",
                          "mode": r["mode"]} for r in row_policies],
            "policy_denied": pol["denied"],
        })
    for srv_row in visible_servers(conn, project_id):
        srv = dict(srv_row)
        sid = srv["id"]
        srv_pid = srv.get("project_id") or ""
        tools = conn.execute(
            "SELECT * FROM mcp_server_tools WHERE server_id=? ORDER BY tool_name",
            (sid,)).fetchall()
        for tr in tools:
            tname = tr["tool_name"]
            req_cap = f"mcp.call.{sid}.{tname}"
            row_policies = conn.execute(
                "SELECT * FROM mcp_tool_policies WHERE scope='outbound' "
                "AND server_id=? AND tool_name=?", (sid, tname)).fetchall()
            pol = resolve_tool_policy(
                conn, scope="outbound", server_id=sid, tool_name=tname,
                project_id=project_id if project_id is not None else srv_pid,
                role_ids=_roles_for(conn, principal.user_id if principal else None,
                                    project_id if project_id is not None else srv_pid))
            cap_ok = False
            if access and principal:
                cap_ok = (access.has(principal, req_cap, project_id or None)
                          or access.has(principal, "*", project_id or None))
            rows.append({
                "scope": "outbound",
                "server_id": sid,
                "server_name": srv.get("name") or sid,
                "tool_name": tname,
                "description": tr["description"] or "",
                "input_schema": _json_loads(tr["input_schema_json"], {}),
                "read_only": bool(tr["read_only"]),
                "required_cap": req_cap,
                "required_caps": [req_cap],
                "caller_allowed": bool(cap_ok and not pol["denied"]),
                "policies": [{"project_id": r["project_id"] or "",
                              "role_id": r["role_id"] or "",
                              "mode": r["mode"]} for r in row_policies],
                "policy_denied": pol["denied"],
                "project_id": srv_pid,
            })
    return {"ok": True, "project_id": pid, "tools": rows,
            "inbound": [r for r in rows if r["scope"] == "inbound"],
            "outbound": [r for r in rows if r["scope"] == "outbound"]}


def hub_summary(conn, access, principal, project_id: str | None = None) -> dict:
    servers = []
    for row in visible_servers(conn, project_id):
        srv = dict(row)
        servers.append(_server_row_to_dict(
            row, server_tool_count(conn, srv["id"])))
    since = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 24 * 3600))
    counts = {"ok": 0, "denied": 0, "error": 0}
    for row in conn.execute(
            "SELECT status, COUNT(*) n FROM mcp_audit_log WHERE ts>=? "
            "GROUP BY status", (since,)).fetchall():
        st = row["status"]
        if st == "ok":
            counts["ok"] = int(row["n"])
        elif st == "denied":
            counts["denied"] = int(row["n"])
        else:
            counts["error"] = counts.get("error", 0) + int(row["n"])
    inbound_enabled = 0
    if access and principal:
        for t in INBOUND_TOOLS:
            if all(access.has(principal, c, project_id) for c in t["required_caps"]):
                inbound_enabled += 1
    return {"ok": True, "servers": servers,
            "inbound": {"tool_count": len(INBOUND_TOOLS),
                        "enabled_count": inbound_enabled},
            "audit_24h": counts}


def list_audit(conn, *, limit: int = 100, direction: str | None = None,
               status: str | None = None, tool: str | None = None,
               since_id: int | None = None,
               user_id: str | None = None) -> dict:
    try:
        limit = max(1, min(int(limit or 100), 500))
    except (TypeError, ValueError):
        limit = 100
    clauses, params = [], []
    if direction:
        clauses.append("direction=?")
        params.append(direction)
    if status:
        clauses.append("status=?")
        params.append(status)
    if tool:
        clauses.append("tool_name=?")
        params.append(tool)
    if since_id is not None:
        clauses.append("id>?")
        params.append(int(since_id))
    if user_id is not None:
        clauses.append("user_id=?")
        params.append(user_id)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    rows = conn.execute(
        f"SELECT * FROM mcp_audit_log{where} ORDER BY id DESC LIMIT ?",
        params).fetchall()
    return {"ok": True, "audit": [dict(r) for r in rows],
            "rows": [dict(r) for r in rows], "count": len(rows)}


# ---------------------------------------------------------------------------
# Inbound execution
# ---------------------------------------------------------------------------

def _resolve_project(principal, args: dict, project_id: str | None,
                     harness_project: str | None) -> tuple[str | None, str | None]:
    """Returns (project_id, error_code)."""
    pid = (project_id or args.get("project_id") or "").strip() or None
    token_pids = principal.token_project_ids if principal is not None else None
    if token_pids is not None:
        if pid and pid not in token_pids:
            return None, "token_project_scope"
        if not pid and len(token_pids) == 1:
            pid = token_pids[0]
        if not pid and len(token_pids) > 1:
            return None, "project_required"
    if not pid:
        pid = harness_project or None
    return pid, None


def _execute_inbound_handler(harness, c, principal, tool_name: str,
                             args: dict, pid: str | None):
    if tool_name == "board":
        scope = ((None, pid) if pid else harness.scope)
        return True, db.board(c, scope=scope)
    if tool_name == "decisions":
        rows = db.list_decisions(
            c, status=args.get("status") or None,
            track_id=args.get("track_id") or None,
            limit=int(args.get("limit") or 50),
            project_id=pid or None)
        return True, rows
    if tool_name == "context_search":
        from . import context_rag
        q = (args.get("query") or args.get("q") or "").strip()
        if not q:
            return False, "query is required for context_search"
        res = context_rag.retrieve(
            c, q, track_id=args.get("track_id") or None,
            top_k=int(args.get("top_k") or 4))
        return True, res
    if tool_name == "gate_list":
        res = governance.GovernanceEngine().list_approvals(
            c, status="pending", project_id=pid)
        rows = []
        for a in res.get("approvals") or []:
            a = dict(a)
            a.pop("can_decide", None)
            rows.append(a)
        return True, rows
    if tool_name == "task_logs":
        tid = str(args.get("task_id") or "").strip()
        if not tid:
            return False, "task_id is required for task_logs"
        status, payload = harness.task_logs(
            c, tid, limit=int(args.get("limit") or 200))
        if status != 200:
            return False, payload.get("error") or "task not found"
        return True, payload
    if tool_name == "voyage_chat":
        content = (args.get("content") or args.get("prompt") or "").strip()
        if not content:
            return False, "content is required for voyage_chat"
        from . import chat
        actor = principal.user_id if principal else (harness.person_id or "local")
        chat_project = pid or harness.project_id
        tid = args.get("thread_id")
        if not tid or not db.get_thread(c, tid):
            tid = db.get_or_create_project_thread(
                c, actor, chat_project, title=content[:48])
        chat_scope = harness.scope or ((None, chat_project) if chat_project else None)
        board_data = db.board(c, scope=chat_scope)
        prior = db.get_messages(c, tid)
        user = db.add_message(c, thread_id=tid, role="user", content=content)
        recent = [{"role": m["role"], "content": m["content"]}
                  for m in prior if m.get("content")][-5:]
        reply, inferred, action = chat.reply(harness, board_data, content, recent)
        asst = db.add_message(c, thread_id=tid, role="assistant", content=reply)
        return True, {"thread_id": tid, "user": user, "assistant": asst}
    if tool_name == "dispatch":
        intent = (args.get("intent") or "").strip()
        track_id = (args.get("track_id") or "").strip()
        runner = (args.get("runner") or "").strip()
        if not intent or not track_id or not runner:
            return False, "intent, track_id, runner are required for dispatch"
        result = harness.dispatch(
            intent=intent, track_id=track_id,
            sub_track_id=args.get("sub_track_id"),
            runner=runner,
            branch=args.get("branch", "develop"),
            namespace=args.get("namespace", ""),
            resources=args.get("resources") if isinstance(
                args.get("resources"), dict) else None,
            dry_run=bool(args.get("dry_run", True)),
            mode=args.get("mode", ""),
            thread_id=args.get("thread_id"),
            actor=principal.user_id if principal else None,
            project_id=pid,
            goal_id=args.get("goal_id"))
        return True, result
    return False, f"unknown tool: {tool_name}"


def run_inbound_tool(harness, c, principal, tool_name: str, args: dict | None,
                     *, project_id: str | None = None, playground: bool = False,
                     allow_write: bool = False,
                     legacy: bool = False) -> dict:
    started = time.time()
    args = args if isinstance(args, dict) else {}
    entry = INBOUND_BY_NAME.get(tool_name)
    if entry is None:
        return {"ok": False, "status": 400, "code": "unknown_tool",
                "error": f"unknown tool: {tool_name}"}
    pid, scope_err = _resolve_project(
        principal, args, project_id, harness.project_id)
    if scope_err:
        audit_call(c, direction="inbound", tool_name=tool_name,
                   user_id=principal.user_id if principal else None,
                   token_id=getattr(principal, "token_id", None),
                   project_id=project_id or "", status="denied",
                   error=scope_err, latency_ms=0,
                   args_hash=_args_hash(args, harness.policy),
                   read_only=entry["read_only"])
        return {"ok": False, "status": 403, "code": scope_err,
                "error": "project scope not permitted for this token"}
    # Capability check
    for cap in entry["required_caps"]:
        if not harness.access.has(principal, cap, pid):
            audit_call(c, direction="inbound", tool_name=tool_name,
                       user_id=principal.user_id if principal else None,
                       token_id=getattr(principal, "token_id", None),
                       project_id=pid or "", status="denied",
                       error=f"missing {cap}", latency_ms=0,
                       args_hash=_args_hash(args, harness.policy),
                       read_only=entry["read_only"])
            return {"ok": False, "status": 403, "code": "mcp_denied",
                    "capability": cap,
                    "error": f"forbidden: requires {cap}"}
    # Policy toggle overlay (deny rows can only restrict)
    roles = _roles_for(c, principal.user_id if principal else None, pid)
    pol = resolve_tool_policy(
        c, scope="inbound", server_id="", tool_name=tool_name,
        project_id=pid, role_ids=roles)
    if pol["denied"]:
        audit_call(c, direction="inbound", tool_name=tool_name,
                   user_id=principal.user_id if principal else None,
                   token_id=getattr(principal, "token_id", None),
                   project_id=pid or "", status="denied",
                   error="tool policy denied", latency_ms=0,
                   args_hash=_args_hash(args, harness.policy),
                   read_only=entry["read_only"])
        return {"ok": False, "status": 403, "code": "policy_denied",
                "error": "tool disabled by policy"}
    # Playground read-only rule
    read_only = bool(entry["read_only"])
    if playground and not read_only:
        can_write = bool(allow_write and harness.access.has(
            principal, "mcp.playground.write", pid))
        if not can_write:
            gov = governance.GovernanceEngine().evaluate(
                "mcp_call", {"read_only": False, "playground": True},
                project_id=pid or "", conn=c,
                log=True, subject_id=tool_name,
                actor=principal.user_id if principal else None)
            rule_id = None
            for d in gov.get("decisions") or []:
                if d.get("rule_id") == "guardrail.mcp_write_calls" and \
                        d.get("outcome") in ("blocked", "warned"):
                    rule_id = d.get("rule_id")
            audit_call(c, direction="inbound", tool_name=tool_name,
                       user_id=principal.user_id if principal else None,
                       token_id=getattr(principal, "token_id", None),
                       project_id=pid or "", status="denied",
                       error="playground_read_only_only",
                       latency_ms=int((time.time() - started) * 1000),
                       args_hash=_args_hash(args, harness.policy),
                       read_only=False)
            out = {"ok": False, "status": 403, "code": "playground_read_only_only",
                   "error": "playground only allows read-only tools"}
            if rule_id:
                out["rule_id"] = rule_id
            return out
    # Governance evaluation for write tools (mcp_call subject)
    explicit_permission = True
    if not read_only:
        explicit_permission = any(
            harness.access.has(principal, cap, pid)
            for cap in entry["required_caps"])
        gov = governance.GovernanceEngine().evaluate(
            "mcp_call", {"read_only": False, "playground": bool(playground),
                         "explicit_permission": explicit_permission},
            project_id=pid or "", conn=c, log=True, subject_id=tool_name,
            actor=principal.user_id if principal else None)
        if gov.get("final") == "block":
            primary = gov.get("primary") or {}
            audit_call(c, direction="inbound", tool_name=tool_name,
                       user_id=principal.user_id if principal else None,
                       token_id=getattr(principal, "token_id", None),
                       project_id=pid or "", status="denied",
                       error=primary.get("reason") or "governance_blocked",
                       latency_ms=int((time.time() - started) * 1000),
                       args_hash=_args_hash(args, harness.policy),
                       read_only=False)
            return {"ok": False, "status": 403, "code": "governance_blocked",
                    "rule_id": primary.get("rule_id"),
                    "reason": primary.get("reason"),
                    "error": primary.get("reason") or "blocked by governance"}
    try:
        ok, payload = _execute_inbound_handler(
            harness, c, principal, tool_name, args, pid)
    except Exception as exc:
        latency = int((time.time() - started) * 1000)
        audit_call(c, direction="inbound", tool_name=tool_name,
                   user_id=principal.user_id if principal else None,
                   token_id=getattr(principal, "token_id", None),
                   project_id=pid or "", status="error", error=str(exc),
                   latency_ms=latency, args_hash=_args_hash(args, harness.policy),
                   read_only=read_only)
        return {"ok": False, "status": 500, "code": "error",
                "error": str(exc)}
    latency = int((time.time() - started) * 1000)
    if not ok:
        code = "invalid_params" if "required" in str(payload) else "tool_error"
        status = 400 if code == "invalid_params" else 400
        audit_call(c, direction="inbound", tool_name=tool_name,
                   user_id=principal.user_id if principal else None,
                   token_id=getattr(principal, "token_id", None),
                   project_id=pid or "", status="error", error=str(payload),
                   latency_ms=latency, args_hash=_args_hash(args, harness.policy),
                   read_only=read_only)
        return {"ok": False, "status": status, "code": code,
                "error": str(payload)}
    result = redact_result(payload, harness.policy)
    result, _trunc, nbytes = cap_result(result)
    audit_id = audit_call(
        c, direction="inbound", tool_name=tool_name,
        user_id=principal.user_id if principal else None,
        token_id=getattr(principal, "token_id", None),
        project_id=pid or "", status="ok", latency_ms=latency,
        args_hash=_args_hash(args, harness.policy),
        result_bytes=nbytes, read_only=read_only)
    return {"ok": True, "status": 200, "result": result,
            "latency_ms": latency, "audit_id": audit_id,
            "project_id": pid or "", "read_only": read_only}


def _jsonrpc_result(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id, code: int, message: str, data: dict | None = None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def handle_jsonrpc(harness, principal, body: dict) -> tuple[int, dict]:
    if not isinstance(body, dict):
        return 400, _jsonrpc_error(None, -32600, "invalid request")
    method = str(body.get("method") or "")
    req_id = body.get("id")
    params = body.get("params") if isinstance(body.get("params"), dict) else {}
    if not method:
        return 400, _jsonrpc_error(req_id, -32600, "invalid request: missing method")
    if method == "initialize":
        proto = str(params.get("protocolVersion") or PROTOCOL_VERSION)
        if proto not in ("2024-11-05", "2025-03-26"):
            proto = PROTOCOL_VERSION
        result = {
            "protocolVersion": proto,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "voyage", "version": SERVER_VERSION},
        }
        return 200, _jsonrpc_result(req_id, result)
    if method == "notifications/initialized" or req_id is None:
        return 202, {}
    if method == "ping":
        return 200, _jsonrpc_result(req_id, {})
    if method == "tools/list":
        project_id = params.get("project_id")
        # Build caller-allowed tool list inside a connection.
        with harness.conn() as c:
            roles = _roles_for(c, principal.user_id if principal else None,
                               project_id)
            tools = []
            for t in INBOUND_TOOLS:
                pid = project_id or harness.project_id
                ok = all(harness.access.has(principal, cap, pid)
                         for cap in t["required_caps"])
                if ok:
                    pol = resolve_tool_policy(
                        c, scope="inbound", server_id="", tool_name=t["name"],
                        project_id=pid, role_ids=roles)
                    if pol["denied"]:
                        ok = False
                if ok:
                    tools.append({"name": t["name"],
                                  "description": t["description"],
                                  "inputSchema": t["inputSchema"]})
        return 200, _jsonrpc_result(req_id, {"tools": tools})
    if method == "tools/call":
        name = str(params.get("name") or "").strip()
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        if name not in INBOUND_BY_NAME:
            return 200, _jsonrpc_error(
                req_id, -32602, f"unknown tool: {name}",
                {"code": "unknown_tool"})
        with harness.conn() as c:
            res = run_inbound_tool(
                harness, c, principal, name, arguments,
                project_id=params.get("project_id") or arguments.get("project_id"))
        if not res.get("ok"):
            code = res.get("code")
            if code == "mcp_denied":
                return 200, _jsonrpc_error(
                    req_id, -32003, res.get("error") or "denied",
                    {"code": "mcp_denied",
                     "capability": res.get("capability")})
            if code == "policy_denied":
                return 200, _jsonrpc_error(
                    req_id, -32004, res.get("error") or "policy denied",
                    {"code": "policy_denied"})
            if code in ("unknown_tool", "invalid_params"):
                return 200, _jsonrpc_error(
                    req_id, -32602, res.get("error") or "invalid params",
                    {"code": code})
            if code == "token_project_scope":
                return 200, _jsonrpc_error(
                    req_id, -32003, res.get("error") or "denied",
                    {"code": code})
            return 200, _jsonrpc_error(
                req_id, -32003, res.get("error") or "denied",
                {"code": code, "rule_id": res.get("rule_id")})
        text = json.dumps(res.get("result"))
        if hasattr(harness.policy, "redact"):
            text = harness.policy.redact(text)
        return 200, _jsonrpc_result(req_id, {
            "content": [{"type": "text", "text": text}],
            "isError": False,
        })
    return 200, _jsonrpc_error(
        req_id, -32601, f"method not found: {method}")


def handle_legacy(harness, principal, body: dict, headers: dict | None = None):
    """Preserve the original admin-only {tool: ...} envelope."""
    if not harness._is_admin_request(headers):
        return 403, {"ok": False, "error": "forbidden: admin credentials required"}
    tool = (body.get("tool") or "").strip()
    if not tool:
        return 400, {"ok": False, "error": "tool is required"}
    if tool not in INBOUND_BY_NAME:
        return 400, {"ok": False, "error": f"unknown tool: {tool}"}
    started = time.time()
    args = dict(body)
    with harness.conn() as c:
        try:
            if tool == "board":
                data = db.board(c, scope=harness.scope)
            elif tool == "decisions":
                data = db.list_decisions(
                    c, status=body.get("status") or None,
                    track_id=body.get("track_id") or None)
            elif tool == "context_search":
                q = (body.get("query") or body.get("q") or "").strip()
                if not q:
                    return 400, {"ok": False,
                                 "error": "query is required for context_search"}
                from . import context_rag
                data = context_rag.retrieve(
                    c, q, track_id=body.get("track_id") or None,
                    top_k=int(body.get("top_k") or 4))
            elif tool == "voyage_chat":
                content = (body.get("content") or body.get("prompt") or "").strip()
                if not content:
                    return 400, {"ok": False,
                                 "error": "content is required for voyage_chat"}
                from . import chat
                actor = harness._chat_actor(body, headers)
                chat_project = harness._project_for(body)
                tid = body.get("thread_id")
                if not tid or not db.get_thread(c, tid):
                    tid = db.get_or_create_project_thread(
                        c, actor, chat_project, title=content[:48])
                chat_scope = harness.scope or ((None, chat_project) if chat_project else None)
                board_data = db.board(c, scope=chat_scope)
                prior = db.get_messages(c, tid)
                user = db.add_message(c, thread_id=tid, role="user", content=content)
                recent = [{"role": m["role"], "content": m["content"]}
                          for m in prior if m.get("content")][-5:]
                reply, inferred, action = chat.reply(
                    harness, board_data, content, recent)
                asst = db.add_message(c, thread_id=tid, role="assistant",
                                      content=reply)
                audit_call(c, direction="inbound", tool_name=tool,
                           user_id=harness._me_person_id(headers),
                           status="ok", latency_ms=int((time.time() - started) * 1000),
                           args_hash=_args_hash(args, harness.policy),
                           read_only=False)
                return 200, {"ok": True, "tool": tool, "thread_id": tid,
                             "user": user, "assistant": asst}
            elif tool == "dispatch":
                intent = (body.get("intent") or "").strip()
                track_id = (body.get("track_id") or "").strip()
                runner = (body.get("runner") or "").strip()
                if not intent or not track_id or not runner:
                    return 400, {"ok": False,
                                 "error": "intent, track_id, runner are required for dispatch"}
                result = harness.dispatch(
                    intent=intent, track_id=track_id,
                    sub_track_id=body.get("sub_track_id"),
                    runner=runner,
                    branch=body.get("branch", "develop"),
                    dry_run=body.get("dry_run", True),
                    thread_id=body.get("thread_id"))
                audit_call(c, direction="inbound", tool_name=tool,
                           user_id=harness._me_person_id(headers),
                           status="ok", latency_ms=int((time.time() - started) * 1000),
                           args_hash=_args_hash(args, harness.policy),
                           read_only=False)
                return 200, {"ok": True, "tool": tool, "result": result}
            else:
                res = _execute_inbound_handler(
                    harness, c, principal, tool, args, harness.project_id)
                if not res[0]:
                    return 400, {"ok": False, "error": res[1]}
                data = res[1]
        except Exception as exc:
            audit_call(c, direction="inbound", tool_name=tool,
                       user_id=harness._me_person_id(headers),
                       status="error", error=str(exc),
                       latency_ms=int((time.time() - started) * 1000),
                       args_hash=_args_hash(args, harness.policy),
                       read_only=bool(INBOUND_BY_NAME[tool]["read_only"]))
            return 500, {"ok": False, "error": str(exc)}
        result = redact_result(data, harness.policy)
        audit_call(c, direction="inbound", tool_name=tool,
                   user_id=harness._me_person_id(headers),
                   status="ok", latency_ms=int((time.time() - started) * 1000),
                   args_hash=_args_hash(args, harness.policy),
                   read_only=bool(INBOUND_BY_NAME[tool]["read_only"]))
    return 200, {"ok": True, "tool": tool, "result": result}


def mcp_get_info(harness, principal, project_id: str | None = None) -> dict:
    with harness.conn() as c:
        roles = _roles_for(c, principal.user_id if principal else None, project_id)
        caller_tools = []
        for t in INBOUND_TOOLS:
            ok = all(harness.access.has(principal, cap, project_id)
                     for cap in t["required_caps"])
            if ok:
                pol = resolve_tool_policy(
                    c, scope="inbound", server_id="", tool_name=t["name"],
                    project_id=project_id, role_ids=roles)
                if pol["denied"]:
                    ok = False
            if ok:
                caller_tools.append(t["name"])
    return {
        "ok": True,
        "mcp": {
            "tools": list(LEGACY_TOOL_NAMES),
            "status": "active",
            "protocolVersion": PROTOCOL_VERSION,
            "serverInfo": {"name": "voyage", "version": SERVER_VERSION},
        },
        "caller_tools": caller_tools,
    }


# ---------------------------------------------------------------------------
# Outbound proxy call
# ---------------------------------------------------------------------------

def call_tool(harness, c, principal, body: dict) -> tuple[int, dict]:
    started = time.time()
    scope = str(body.get("scope") or "outbound").strip().lower()
    tool_name = str(body.get("tool") or body.get("tool_name") or "").strip()
    arguments = body.get("arguments")
    if not isinstance(arguments, dict):
        arguments = {}
    project_id = str(body.get("project_id") or "").strip() or None
    playground = bool(body.get("playground"))
    allow_write = bool(body.get("allow_write"))
    if not tool_name:
        return 400, {"ok": False, "code": "invalid_params",
                     "error": "tool is required"}
    pid, scope_err = _resolve_project(
        principal, {"project_id": project_id}, project_id, harness.project_id)
    if scope_err:
        return 403, {"ok": False, "code": scope_err,
                     "error": "project scope not permitted for this token"}
    if scope == "inbound":
        res = run_inbound_tool(
            harness, c, principal, tool_name, arguments,
            project_id=pid, playground=playground, allow_write=allow_write)
        if res.get("ok"):
            return 200, {"ok": True, "result": res.get("result"),
                         "latency_ms": res.get("latency_ms", 0),
                         "audit_id": res.get("audit_id")}
        status = int(res.get("status") or 403)
        out = {"ok": False, "code": res.get("code") or "mcp_denied",
               "error": res.get("error") or "call failed"}
        for k in ("capability", "rule_id", "reason"):
            if res.get(k):
                out[k] = res[k]
        return status, out
    # Outbound
    server_id = str(body.get("server_id") or "").strip()
    if not server_id:
        return 400, {"ok": False, "code": "invalid_params",
                     "error": "server_id is required"}
    srv = get_server(c, server_id)
    if not srv:
        return 404, {"ok": False, "code": "unknown_server",
                     "error": "unknown MCP server"}
    if (srv.get("scope") or "global") == "project" and \
            (srv.get("project_id") or "") != (pid or ""):
        if pid is not None:
            return 404, {"ok": False, "code": "unknown_server",
                         "error": "unknown MCP server for this project"}
    req_cap = f"mcp.call.{server_id}.{tool_name}"
    if not harness.access.has(principal, req_cap, pid):
        audit_call(c, direction="outbound", server_id=server_id,
                   tool_name=tool_name,
                   user_id=principal.user_id if principal else None,
                   token_id=getattr(principal, "token_id", None),
                   project_id=pid or "", status="denied",
                   error=f"missing {req_cap}",
                   latency_ms=int((time.time() - started) * 1000),
                   args_hash=_args_hash(arguments, harness.policy))
        return 403, {"ok": False, "code": "mcp_denied",
                     "capability": req_cap,
                     "error": f"forbidden: requires {req_cap}"}
    tool_row = c.execute(
        "SELECT * FROM mcp_server_tools WHERE server_id=? AND tool_name=?",
        (server_id, tool_name)).fetchone()
    if tool_row is None:
        return 404, {"ok": False, "code": "unknown_tool",
                     "error": f"unknown tool on server: {tool_name}"}
    read_only = bool(tool_row["read_only"])
    roles = _roles_for(c, principal.user_id if principal else None, pid)
    pol = resolve_tool_policy(c, scope="outbound", server_id=server_id,
                              tool_name=tool_name, project_id=pid,
                              role_ids=roles)
    if pol["denied"]:
        audit_call(c, direction="outbound", server_id=server_id,
                   tool_name=tool_name,
                   user_id=principal.user_id if principal else None,
                   token_id=getattr(principal, "token_id", None),
                   project_id=pid or "", status="denied",
                   error="tool policy denied",
                   latency_ms=int((time.time() - started) * 1000),
                   args_hash=_args_hash(arguments, harness.policy),
                   read_only=read_only)
        return 403, {"ok": False, "code": "policy_denied",
                     "error": "tool disabled by policy"}
    if playground and not read_only:
        can_write = bool(allow_write and harness.access.has(
            principal, "mcp.playground.write", pid))
        if not can_write:
            governance.GovernanceEngine().evaluate(
                "mcp_call", {"read_only": False, "playground": True},
                project_id=pid or "", conn=c, log=True, subject_id=tool_name,
                actor=principal.user_id if principal else None)
            audit_call(c, direction="outbound", server_id=server_id,
                       tool_name=tool_name,
                       user_id=principal.user_id if principal else None,
                       token_id=getattr(principal, "token_id", None),
                       project_id=pid or "", status="denied",
                       error="playground_read_only_only",
                       latency_ms=int((time.time() - started) * 1000),
                       args_hash=_args_hash(arguments, harness.policy),
                       read_only=False)
            return 403, {"ok": False, "code": "playground_read_only_only",
                         "rule_id": "guardrail.mcp_write_calls",
                         "error": "playground only allows read-only tools"}
    if not read_only:
        explicit = harness.access.has(principal, req_cap, pid)
        gov = governance.GovernanceEngine().evaluate(
            "mcp_call", {"read_only": False, "playground": playground,
                         "explicit_permission": explicit},
            project_id=pid or "", conn=c, log=True, subject_id=tool_name,
            actor=principal.user_id if principal else None)
        if gov.get("final") == "block":
            primary = gov.get("primary") or {}
            audit_call(c, direction="outbound", server_id=server_id,
                       tool_name=tool_name,
                       user_id=principal.user_id if principal else None,
                       token_id=getattr(principal, "token_id", None),
                       project_id=pid or "", status="denied",
                       error=primary.get("reason") or "governance_blocked",
                       latency_ms=int((time.time() - started) * 1000),
                       args_hash=_args_hash(arguments, harness.policy),
                       read_only=False)
            return 403, {"ok": False, "code": "governance_blocked",
                         "rule_id": primary.get("rule_id"),
                         "reason": primary.get("reason"),
                         "error": primary.get("reason") or "blocked"}
    try:
        client = build_client(srv, redact_fn=harness.policy.redact)
        raw = client.call_tool(tool_name, arguments)
    except MCPError as exc:
        status_code = "timeout" if exc.code == "timeout" else "error"
        latency = int((time.time() - started) * 1000)
        audit_call(c, direction="outbound", server_id=server_id,
                   tool_name=tool_name,
                   user_id=principal.user_id if principal else None,
                   token_id=getattr(principal, "token_id", None),
                   project_id=pid or "", status=status_code,
                   error=str(exc), latency_ms=latency,
                   args_hash=_args_hash(arguments, harness.policy),
                   read_only=read_only)
        return 502, {"ok": False, "code": exc.code, "error": str(exc),
                     "latency_ms": latency}
    except Exception as exc:
        latency = int((time.time() - started) * 1000)
        audit_call(c, direction="outbound", server_id=server_id,
                   tool_name=tool_name,
                   user_id=principal.user_id if principal else None,
                   token_id=getattr(principal, "token_id", None),
                   project_id=pid or "", status="error", error=str(exc),
                   latency_ms=latency,
                   args_hash=_args_hash(arguments, harness.policy),
                   read_only=read_only)
        return 502, {"ok": False, "code": "mcp_error", "error": str(exc),
                     "latency_ms": latency}
    latency = int((time.time() - started) * 1000)
    result = redact_result(raw, harness.policy)
    result, _trunc, nbytes = cap_result(result)
    audit_id = audit_call(
        c, direction="outbound", server_id=server_id, tool_name=tool_name,
        user_id=principal.user_id if principal else None,
        token_id=getattr(principal, "token_id", None),
        project_id=pid or "", status="ok", latency_ms=latency,
        args_hash=_args_hash(arguments, harness.policy),
        result_bytes=nbytes, read_only=read_only)
    return 200, {"ok": True, "result": result, "latency_ms": latency,
                 "audit_id": audit_id}
