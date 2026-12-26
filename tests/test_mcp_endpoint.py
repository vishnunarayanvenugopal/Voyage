"""Tests for the admin-only /api/mcp endpoint.

Covers:
  - _is_admin_request: Cf-Access email, Bearer token, missing/wrong credentials
  - harness.route GET /api/mcp: tool list returned when admin headers present
  - harness.route POST /api/mcp: each tool (board, decisions, context_search,
    dispatch, voyage_chat) and 400/403 guard rails
"""
import os
import pytest

from director.app import Harness


@pytest.fixture
def harness(tmp_path):
    return Harness(db_path=str(tmp_path / "test.db"))


# ── _is_admin_request unit tests ──────────────────────────────────────────────

def test_admin_ok_via_cf_access_email(monkeypatch):
    monkeypatch.setenv("DIRECTOR_ADMIN_EMAILS", "admin@example.com")
    monkeypatch.delenv("DIRECTOR_MCP_ADMIN_TOKEN", raising=False)
    headers = {"Cf-Access-Authenticated-User-Email": "admin@example.com"}
    assert Harness._is_admin_request(headers) is True


def test_admin_ok_via_bearer_token(monkeypatch):
    monkeypatch.delenv("DIRECTOR_ADMIN_EMAILS", raising=False)
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "supersecret")
    headers = {"Authorization": "Bearer supersecret"}
    assert Harness._is_admin_request(headers) is True


def test_admin_rejected_wrong_email(monkeypatch):
    monkeypatch.setenv("DIRECTOR_ADMIN_EMAILS", "admin@example.com")
    monkeypatch.delenv("DIRECTOR_MCP_ADMIN_TOKEN", raising=False)
    headers = {"Cf-Access-Authenticated-User-Email": "other@example.com"}
    assert Harness._is_admin_request(headers) is False


def test_admin_rejected_wrong_token(monkeypatch):
    monkeypatch.delenv("DIRECTOR_ADMIN_EMAILS", raising=False)
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "supersecret")
    headers = {"Authorization": "Bearer wrongtoken"}
    assert Harness._is_admin_request(headers) is False


def test_admin_rejected_no_credentials_when_configured(monkeypatch):
    monkeypatch.setenv("DIRECTOR_ADMIN_EMAILS", "admin@example.com")
    monkeypatch.delenv("DIRECTOR_MCP_ADMIN_TOKEN", raising=False)
    assert Harness._is_admin_request({}) is False


def test_admin_unconfigured_returns_false(monkeypatch):
    monkeypatch.delenv("DIRECTOR_ADMIN_EMAILS", raising=False)
    monkeypatch.delenv("DIRECTOR_MCP_ADMIN_TOKEN", raising=False)
    # No env vars → neither check passes → False (harness role check is the gate)
    assert Harness._is_admin_request({}) is False


# ── GET /api/mcp ──────────────────────────────────────────────────────────────

def test_get_mcp_with_valid_token_returns_tool_list(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "tok123")
    headers = {"Authorization": "Bearer tok123"}
    s, body = harness.route("GET", "/api/mcp", None, headers=headers)
    assert s == 200
    assert body["ok"] is True
    tools = body["mcp"]["tools"]
    for expected in ("voyage_chat", "board", "decisions", "context_search", "dispatch"):
        assert expected in tools


def test_get_mcp_without_credentials_returns_403(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "tok123")
    s, body = harness.route("GET", "/api/mcp", None, headers={})
    assert s == 403
    assert body["ok"] is False


# ── POST /api/mcp tool routing ────────────────────────────────────────────────

def _admin_headers(monkeypatch, token="testtoken"):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", token)
    return {"Authorization": f"Bearer {token}"}


def test_post_mcp_missing_tool_returns_400(harness, monkeypatch):
    hdrs = _admin_headers(monkeypatch)
    s, body = harness.route("POST", "/api/mcp", {}, headers=hdrs)
    assert s == 400
    assert "tool" in body.get("error", "")


def test_post_mcp_unknown_tool_returns_400(harness, monkeypatch):
    hdrs = _admin_headers(monkeypatch)
    s, body = harness.route("POST", "/api/mcp", {"tool": "nonexistent"}, headers=hdrs)
    assert s == 400


def test_post_mcp_board_tool(harness, monkeypatch):
    hdrs = _admin_headers(monkeypatch)
    s, body = harness.route("POST", "/api/mcp", {"tool": "board"}, headers=hdrs)
    assert s == 200
    assert body["ok"] is True
    assert body["tool"] == "board"
    assert isinstance(body["result"], list)


def test_post_mcp_decisions_tool(harness, monkeypatch):
    hdrs = _admin_headers(monkeypatch)
    # Seed a decision first so the result is non-trivially verifiable
    harness.route("POST", "/api/decisions",
                  {"topic": "test topic", "decision": "test decision",
                   "actor": "member-a"})
    s, body = harness.route("POST", "/api/mcp", {"tool": "decisions"}, headers=hdrs)
    assert s == 200
    assert body["tool"] == "decisions"
    assert isinstance(body["result"], list)
    assert any(d.get("topic") == "test topic" for d in body["result"])


def test_post_mcp_context_search_tool(harness, monkeypatch):
    hdrs = _admin_headers(monkeypatch)
    s, body = harness.route("POST", "/api/mcp",
                             {"tool": "context_search", "query": "harness"},
                             headers=hdrs)
    assert s == 200
    assert body["tool"] == "context_search"


def test_post_mcp_context_search_missing_query_returns_400(harness, monkeypatch):
    hdrs = _admin_headers(monkeypatch)
    s, body = harness.route("POST", "/api/mcp", {"tool": "context_search"},
                             headers=hdrs)
    assert s == 400


def test_post_mcp_voyage_chat_tool(harness, monkeypatch):
    hdrs = _admin_headers(monkeypatch)
    s, body = harness.route("POST", "/api/mcp",
                             {"tool": "voyage_chat", "content": "what tracks are open?"},
                             headers=hdrs)
    assert s == 200
    assert body["tool"] == "voyage_chat"
    assert "thread_id" in body


def test_post_mcp_voyage_chat_missing_content_returns_400(harness, monkeypatch):
    hdrs = _admin_headers(monkeypatch)
    s, body = harness.route("POST", "/api/mcp", {"tool": "voyage_chat"}, headers=hdrs)
    assert s == 400


def test_post_mcp_dispatch_tool(harness, monkeypatch):
    hdrs = _admin_headers(monkeypatch)
    s, body = harness.route("POST", "/api/mcp",
                             {"tool": "dispatch",
                              "intent": "run coverage check",
                              "track_id": "track-coverage",
                              "runner": "claude_cli"},
                             headers=hdrs)
    assert s == 200
    assert body["tool"] == "dispatch"
    assert body["result"]["ok"] is True


def test_post_mcp_dispatch_missing_fields_returns_400(harness, monkeypatch):
    hdrs = _admin_headers(monkeypatch)
    s, body = harness.route("POST", "/api/mcp",
                             {"tool": "dispatch", "intent": "x"},
                             headers=hdrs)
    assert s == 400


def test_post_mcp_no_credentials_returns_403(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "tok")
    s, body = harness.route("POST", "/api/mcp", {"tool": "board"}, headers={})
    assert s == 403
    assert body["ok"] is False
