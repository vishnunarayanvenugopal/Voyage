def test_get_config_has_no_secret_values(harness):
    s, body = harness.route("GET", "/api/config", None)
    assert s == 200
    assert "runners" in body and body["runners"]
    # policy view must not leak env var names' values or secret_patterns
    txt = str(body)
    assert "secret_patterns" not in body["policy"]
    assert "api_key_env" not in txt


def test_get_tracks_board(harness, cfg):
    s, body = harness.route("GET", "/api/tracks", None)
    assert s == 200
    assert len(body["tracks"]) == len(cfg["tracks"])
    cols = body["tracks"][0]
    for k in ("name", "sub_tracks", "status", "num_agents", "working_on", "whats_next"):
        assert k in cols


def test_dispatch_creates_task_and_handoff(harness):
    s, body = harness.route("POST", "/api/dispatch", {
        "intent": "fill coverage gaps", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "develop"})
    assert s == 200 and body["ok"]
    assert body["status"] == "awaiting_ack"
    # task now shows on the board
    _, tr = harness.route("GET", "/api/tracks", None)
    dev = next(t for t in tr["tracks"] if t["id"] == "track-coverage")
    assert dev["num_agents"] == 0  # awaiting_ack is "worked_on", not active
    assert dev["worked_on"]
    # handoff feed has the entry
    _, feed = harness.route("GET", "/api/handoffs", None)
    assert feed["handoffs"][0]["task_id"] == body["task_id"]


def test_dispatch_protected_branch_requires_gate(harness):
    s, body = harness.route("POST", "/api/dispatch", {
        "intent": "promote to main", "track_id": "track-main-release",
        "runner": "claude_cli", "branch": "main"})
    assert body["requires_gate"] is True
    assert body["status"] == "blocked"
    task_id = body["task_id"]
    # approve the gate
    s2, b2 = harness.route("POST", "/api/gate/approve", {"task_id": task_id})
    assert s2 == 200 and b2["status"] == "running"


def test_dispatch_unknown_runner_400(harness):
    s, body = harness.route("POST", "/api/dispatch", {
        "intent": "x", "track_id": "track-dev-verify", "runner": "ghost"})
    assert s == 400


def test_dispatch_empty_intent_400(harness):
    s, body = harness.route("POST", "/api/dispatch", {
        "intent": "  ", "track_id": "track-dev-verify", "runner": "claude_cli"})
    assert s == 400


def test_cost_rollup_and_budget(harness):
    harness.route("POST", "/api/dispatch", {
        "intent": "x", "track_id": "track-dev-verify", "runner": "claude_cli"})
    s, body = harness.route("GET", "/api/cost", None)
    assert s == 200
    assert body["budget_usd"] > 0
    assert "remaining_usd" in body and "by_runner" in body


def test_ack_action_endpoint(harness):
    with harness.conn() as c:
        from director import db
        aid = db.create_ack(c, deliverable="d")
    s, body = harness.route("POST", "/api/ack", {"ack_id": aid, "action": "REMOVE"})
    assert s == 200 and body["ok"]
    s2, _ = harness.route("POST", "/api/ack", {"ack_id": aid, "action": "WAT"})
    assert s2 == 400


def test_handoff_ack_endpoint(harness):
    _, d = harness.route("POST", "/api/dispatch", {
        "intent": "x", "track_id": "track-dev-verify", "runner": "claude_cli"})
    s, body = harness.route("POST", "/api/handoff/ack", {"handoff_id": d["handoff_id"]})
    assert s == 200 and body["ok"]
    _, feed = harness.route("GET", "/api/handoffs", None)
    assert feed["handoffs"][0]["acked"] == 1


def test_unknown_route_404(harness):
    s, _ = harness.route("GET", "/api/nope", None)
    assert s == 404


def test_agents_endpoint(harness):
    from director import db
    with harness.conn() as c:
        rid = db.start_run(c, track_id="track-custom-harness",
                           runner_id="bash", model="bash")
    s, body = harness.route("GET", "/api/agents", None)
    assert s == 200
    assert any(a["run_id"] == rid for a in body["agents"])
    s2, logb = harness.route("GET", f"/api/agents/{rid}/log", None)
    assert s2 == 200 and "lines" in logb


def test_agents_kpis_endpoint(harness):
    s, body = harness.route("GET", "/api/agents/kpis", None)
    assert s == 200
    assert set(body) == {"one_shot_by_model", "phase_time_pct",
                         "top_stuck_causes", "retry_waste_ratio",
                         "runs_spend_by_track"}


def test_kill_endpoint(harness):
    from director import db
    from director.runners import RunHandle
    with harness.conn() as c:
        rid = db.start_run(c, track_id="track-custom-harness",
                           runner_id="bash", model="bash")
    harness.live_runs[rid] = RunHandle(run_id=rid, proc=None, task=None)
    s, body = harness.route("POST", f"/api/agents/{rid}/kill", {})
    assert s == 200 and body["ok"]
    assert body["outcome"] == "killed"
    assert rid not in harness.live_runs
    with harness.conn() as c:
        row = db.get_run(c, rid)
    assert row["outcome"] == "killed" and row["finished_at"]


def test_reroute_endpoint(harness):
    from director import db
    _, d = harness.route("POST", "/api/dispatch", {
        "intent": "fill coverage gaps", "track_id": "track-coverage",
        "runner": "aihub", "branch": "develop"})
    with harness.conn() as c:
        rid = db.start_run(c, task_id=d["task_id"], track_id="track-coverage",
                           runner_id="aihub", model="default")
    s, body = harness.route("POST", f"/api/agents/{rid}/reroute", {})
    assert s == 200 and body["ok"]
    assert body["rerouted_to"] == "claude_cli"
    assert body["dispatch"]["ok"]
    with harness.conn() as c:
        row = db.get_run(c, rid)
    assert row["outcome"] == "killed"


# ---- /api/mcp admin auth tests ------------------------------------------------

def _admin_headers(token="test-secret"):
    return {"Authorization": f"Bearer {token}"}


def _cf_headers(email="admin@example.com"):
    return {"Cf-Access-Authenticated-User-Email": email}


def test_mcp_get_no_auth_forbidden(harness):
    s, body = harness.route("GET", "/api/mcp", None, headers={})
    assert s == 403
    assert body["ok"] is False


def test_mcp_post_no_auth_forbidden(harness):
    s, body = harness.route("POST", "/api/mcp", {"tool": "board"}, headers={})
    assert s == 403
    assert body["ok"] is False


def test_mcp_get_bearer_token(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "test-secret")
    s, body = harness.route("GET", "/api/mcp", None, headers=_admin_headers())
    assert s == 200 and body["ok"]
    assert "voyage_chat" in body["mcp"]["tools"]
    assert "dispatch" in body["mcp"]["tools"]


def test_mcp_get_invalid_token_forbidden(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "real-token")
    s, body = harness.route("GET", "/api/mcp", None, headers=_admin_headers("wrong"))
    assert s == 403


def test_mcp_get_cf_access_email(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_ADMIN_EMAILS", "admin@example.com")
    s, body = harness.route("GET", "/api/mcp", None, headers=_cf_headers())
    assert s == 200 and body["ok"]


def test_mcp_get_cf_access_unknown_email(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_ADMIN_EMAILS", "admin@example.com")
    s, body = harness.route("GET", "/api/mcp", None,
                            headers=_cf_headers("hacker@evil.com"))
    assert s == 403


def test_mcp_post_board_tool(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "test-secret")
    s, body = harness.route("POST", "/api/mcp", {"tool": "board"},
                            headers=_admin_headers())
    assert s == 200 and body["ok"]
    assert body["tool"] == "board"
    assert "result" in body


def test_mcp_post_decisions_tool(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "test-secret")
    s, body = harness.route("POST", "/api/mcp", {"tool": "decisions"},
                            headers=_admin_headers())
    assert s == 200 and body["ok"]
    assert body["tool"] == "decisions"
    assert isinstance(body["result"], list)


def test_mcp_post_context_search_tool(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "test-secret")
    s, body = harness.route("POST", "/api/mcp",
                            {"tool": "context_search", "query": "harness policy"},
                            headers=_admin_headers())
    assert s == 200 and body["ok"]
    assert body["tool"] == "context_search"


def test_mcp_post_context_search_missing_query(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "test-secret")
    s, body = harness.route("POST", "/api/mcp", {"tool": "context_search"},
                            headers=_admin_headers())
    assert s == 400


def test_mcp_post_voyage_chat_tool(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "test-secret")
    s, body = harness.route("POST", "/api/mcp",
                            {"tool": "voyage_chat", "content": "what is the board status?"},
                            headers=_admin_headers())
    assert s == 200 and body["ok"]
    assert body["tool"] == "voyage_chat"
    assert "thread_id" in body


def test_mcp_post_dispatch_tool(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "test-secret")
    s, body = harness.route("POST", "/api/mcp",
                            {"tool": "dispatch", "intent": "audit coverage",
                             "track_id": "track-coverage", "runner": "claude_cli",
                             "dry_run": True},
                            headers=_admin_headers())
    assert s == 200 and body["ok"]
    assert body["tool"] == "dispatch"


def test_mcp_post_dispatch_missing_fields(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "test-secret")
    s, body = harness.route("POST", "/api/mcp",
                            {"tool": "dispatch", "intent": "x"},
                            headers=_admin_headers())
    assert s == 400


def test_mcp_post_missing_tool_field(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "test-secret")
    s, body = harness.route("POST", "/api/mcp", {}, headers=_admin_headers())
    assert s == 400


def test_mcp_post_unknown_tool(harness, monkeypatch):
    monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "test-secret")
    s, body = harness.route("POST", "/api/mcp", {"tool": "rm_rf"},
                            headers=_admin_headers())
    assert s == 400
