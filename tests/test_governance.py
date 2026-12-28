"""Wave 3 tests: governance rules, approvals, workspaces, way-of-working guardrails."""
from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

import pytest
import yaml

from director import db, governance, workspaces
from director.app import Harness
from director.governance import GovernanceEngine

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


def _events(harness, **filters):
    qs = "&".join(f"{k}={v}" for k, v in filters.items())
    s, body = harness.route("GET", "/api/governance/events?limit=200&" + qs, None)
    assert s == 200
    return body["events"]


# ---------------------------------------------------------------------------
# Rule schema + overrides
# ---------------------------------------------------------------------------

class TestRules:
    def test_governance_yaml_loads_and_validates(self):
        doc = yaml.safe_load((ROOT / "config" / "defaults" / "governance.yaml").read_text())
        assert doc["version"] == 1
        ids = [r["id"] for r in doc["rules"]]
        assert len(ids) == len(set(ids))
        for r in doc["rules"]:
            for key in ("id", "category", "title", "description", "severity",
                        "mode", "action", "params"):
                assert key in r, f"{r.get('id')} missing {key}"
            assert r["mode"] in ("enforce", "advisory", "off")
            assert r["category"] in ("gate", "guardrail", "escalation", "way_of_working")
        cats = {r["category"] for r in doc["rules"]}
        assert {"gate", "guardrail", "escalation"}.issubset(cats)

    def test_unknown_rule_id_override_404(self, harness):
        s, body = harness.route("PUT", "/api/governance/rules/no.such.rule",
                                {"project_id": "", "mode": "advisory"})
        assert s == 404 and body["ok"] is False

    def test_locked_rule_cannot_be_disabled_409(self, harness, monkeypatch):
        headers = _admin_bootstrap(harness, monkeypatch)
        s, body = harness.route(
            "PUT", "/api/governance/rules/gate.protected_resource",
            {"project_id": "", "mode": "off"}, headers=headers)
        assert s == 409 and body["code"] == "rule_locked"

    def test_unlocked_rule_mode_toggle_persists_and_logs(self, harness, monkeypatch):
        headers = _admin_bootstrap(harness, monkeypatch)
        s, body = harness.route(
            "PUT", "/api/governance/rules/guardrail.context_ceiling",
            {"project_id": "", "mode": "advisory"}, headers=headers)
        assert s == 200 and body["rule"]["mode"] == "advisory"
        s2, listed = harness.route("GET", "/api/governance/rules", None,
                                   headers=headers)
        rule = next(r for r in listed["rules"]
                    if r["id"] == "guardrail.context_ceiling")
        assert rule["mode"] == "advisory"
        assert rule["mode_source"] == "override"
        s3, audit = harness.route(
            "GET", "/api/admin/access/audit?action=rule.override", None,
            headers=headers)
        assert s3 == 200 and any(r["action"] == "rule.override"
                                 for r in audit["audit"])

    def test_project_override_does_not_affect_other_project(self, harness, monkeypatch):
        headers = _admin_bootstrap(harness, monkeypatch)
        s, _ = harness.route(
            "PUT", "/api/governance/rules/guardrail.context_ceiling",
            {"project_id": "proj-a", "mode": "off", "params": {"max_tokens": 5}},
            headers=headers)
        assert s == 200
        _, a = harness.route("GET", "/api/governance/rules?project_id=proj-a",
                             None, headers=headers)
        _, b = harness.route("GET", "/api/governance/rules?project_id=proj-b",
                             None, headers=headers)
        ra = next(r for r in a["rules"] if r["id"] == "guardrail.context_ceiling")
        rb = next(r for r in b["rules"] if r["id"] == "guardrail.context_ceiling")
        assert ra["mode"] == "off"
        assert rb["mode"] == "enforce"

    def test_list_params_union_never_shrink(self, harness, monkeypatch):
        headers = _admin_bootstrap(harness, monkeypatch)
        s, body = harness.route(
            "PUT", "/api/governance/rules/guardrail.daemon_blocklist",
            {"project_id": "", "params": {"command_patterns": ["my-custom-pattern"]}},
            headers=headers)
        assert s == 200
        pats = body["rule"]["params"]["command_patterns"]
        assert "my-custom-pattern" in pats
        assert any("169" in p for p in pats)
        assert any("metadata" in p for p in pats)


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

class TestEvaluation:
    def test_protected_resource_dispatch_creates_approval_request(self, harness):
        s, body = harness.route("POST", "/api/dispatch", {
            "intent": "promote release", "track_id": "track-coverage",
            "runner": "claude_cli", "branch": "main"})
        assert s == 200 and body["requires_gate"] is True
        with harness.conn() as c:
            rows = c.execute(
                "SELECT * FROM approval_requests WHERE task_id=?",
                (body["task_id"],)).fetchall()
        assert rows
        row = dict(rows[0])
        assert row["kind"] == "protected_resource"
        assert row["status"] == "pending"
        assert row["required_capability"] == "gate.approve.protected"
        assert any(e["rule_id"] == "gate.protected_resource"
                   and e["outcome"] == "gated"
                   for e in _events(harness))

    def test_advisory_rule_warns_but_allows(self, harness):
        s, _ = harness.route(
            "PUT", "/api/governance/rules/guardrail.context_ceiling",
            {"project_id": "", "mode": "advisory", "params": {"max_tokens": 1}})
        assert s == 200
        s2, body = harness.route("POST", "/api/dispatch", {
            "intent": "x" * 120, "track_id": "track-coverage",
            "runner": "claude_cli", "branch": "develop", "dry_run": True})
        assert s2 == 200 and body.get("ok") is True
        events = _events(harness, rule_id="guardrail.context_ceiling")
        assert any(e["outcome"] == "warned" for e in events)

    def test_off_rule_is_skipped(self, harness):
        harness.route("PUT", "/api/governance/rules/guardrail.context_ceiling",
                      {"project_id": "", "mode": "off", "params": {"max_tokens": 1}})
        s, body = harness.route("POST", "/api/dispatch", {
            "intent": "x" * 120, "track_id": "track-coverage",
            "runner": "claude_cli", "branch": "develop", "dry_run": True})
        assert s == 200 and body.get("ok") is True
        assert not _events(harness, rule_id="guardrail.context_ceiling")
        s_val, val = harness.route("POST", "/api/governance/validate", {
            "subject_type": "dispatch", "context": {"tokens": 999999}})
        assert s_val == 200
        assert all(d["rule_id"] != "guardrail.context_ceiling"
                   for d in val["decisions"])

    def test_blocked_outcome_logs_governance_event(self, harness):
        harness.route("PUT", "/api/governance/rules/guardrail.context_ceiling",
                      {"project_id": "", "mode": "enforce", "params": {"max_tokens": 1}})
        s, body = harness.route("POST", "/api/dispatch", {
            "intent": "x" * 120, "track_id": "track-coverage",
            "runner": "claude_cli", "branch": "develop", "dry_run": True})
        assert s == 200 and body["blocked"] is True
        assert body["code"] == "governance_blocked"
        events = _events(harness, rule_id="guardrail.context_ceiling")
        assert any(e["outcome"] == "blocked" for e in events)

    def test_validate_endpoint_is_side_effect_free(self, harness):
        with harness.conn() as c:
            before = c.execute("SELECT COUNT(*) n FROM governance_events").fetchone()["n"]
        s, body = harness.route("POST", "/api/governance/validate", {
            "subject_type": "dispatch", "context": {"branch": "main"}})
        assert s == 200 and body["final"] == "gate"
        with harness.conn() as c:
            after = c.execute("SELECT COUNT(*) n FROM governance_events").fetchone()["n"]
        assert before == after

    def test_wip_limit_rule_blocks_and_logs(self, harness):
        harness.route("PUT", "/api/governance/rules/guardrail.wip_limit",
                      {"project_id": "", "mode": "enforce",
                       "params": {"max_total_active_runs": 1}})
        with harness.conn() as c:
            tid = db.create_track(c, name="WIP Track", description="",
                                  sub_tracks=[], project_id="proj-alpha")
            db.create_task(c, track_id=tid, sub_track_id=None, title="Active",
                           intent="working", runner="claude_cli",
                           status="running", person_id="u1",
                           project_id="proj-alpha")
        s, body = harness.route("POST", "/api/dispatch", {
            "intent": "another task", "track_id": "track-coverage",
            "runner": "claude_cli", "branch": "develop", "dry_run": True})
        assert s == 200 and body["blocked"] is True
        assert body["rule_id"] == "guardrail.wip_limit"
        assert any(e["rule_id"] == "guardrail.wip_limit"
                   and e["outcome"] == "blocked" for e in _events(harness))

    def test_budget_cap_blocks_live_dispatch_when_project_spend_exceeds(self, harness):
        with harness.conn() as c:
            c.execute(
                "INSERT INTO cost_ledger(task_id,runner,category,model,tokens_in,"
                "tokens_out,cost_usd,person_id,project_id,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (None, "bash", "compute", "", 0, 0, 500.0, "u1",
                 "proj-alpha", db.now()))
            c.commit()
        harness.route("PUT", "/api/governance/rules/guardrail.budget_cap",
                      {"project_id": "", "mode": "enforce",
                       "params": {"max_budget_usd_per_project": 10.0}})
        s, body = harness.route("POST", "/api/dispatch", {
            "intent": "work", "track_id": "track-coverage",
            "runner": "claude_cli", "branch": "develop", "dry_run": True,
            "project_id": "proj-alpha"})
        assert s == 200 and body["blocked"] is True
        assert body["rule_id"] == "guardrail.budget_cap"

    def test_context_ceiling_rule(self):
        eng = GovernanceEngine()
        res = eng.evaluate("dispatch", {"tokens": 999999})
        assert any(d["rule_id"] == "guardrail.context_ceiling"
                   and d["outcome"] == "blocked" for d in res["decisions"])
        assert res["final"] == "block"


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------

def _gated_dispatch(harness, branch="main", headers=None):
    s, body = harness.route("POST", "/api/dispatch", {
        "intent": "promote release", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": branch}, headers=headers)
    assert s == 200 and body["requires_gate"] is True
    return body


class TestApprovals:
    def test_approval_queue_lists_pending_with_can_decide(self, harness, monkeypatch):
        headers = _admin_bootstrap(harness, monkeypatch)
        dispatch = _gated_dispatch(harness, headers=headers)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "apr1"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/apr1/roles",
                      {"roles": ["approver"]}, headers=headers)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "papr1"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/papr1/roles",
                      {"roles": ["protected_approver"]}, headers=headers)
        s_admin, q_admin = harness.route("GET", "/api/governance/approvals",
                                         None, headers=headers)
        assert s_admin == 200
        row = next(a for a in q_admin["approvals"]
                   if a["task_id"] == dispatch["task_id"])
        assert row["can_decide"] is True
        _, q_user = harness.route("GET", "/api/governance/approvals", None,
                                  headers={"X-Voyage-User": "apr1"})
        row2 = next(a for a in q_user["approvals"]
                    if a["task_id"] == dispatch["task_id"])
        assert row2["can_decide"] is False
        _, q_pa = harness.route("GET", "/api/governance/approvals", None,
                                headers={"X-Voyage-User": "papr1"})
        row3 = next(a for a in q_pa["approvals"]
                    if a["task_id"] == dispatch["task_id"])
        assert row3["can_decide"] is True

    def test_approve_requires_required_capability_403_otherwise(self, harness, monkeypatch):
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "apr2"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/apr2/roles",
                      {"roles": ["approver"]}, headers=headers)
        dispatch = _gated_dispatch(harness, headers=headers)
        with harness.conn() as c:
            appr = c.execute(
                "SELECT id FROM approval_requests WHERE task_id=?",
                (dispatch["task_id"],)).fetchone()
        s, body = harness.route(
            "POST", f"/api/governance/approvals/{appr['id']}/decide",
            {"decision": "approve"}, headers={"X-Voyage-User": "apr2"})
        assert s == 403 and body["code"] == "rbac_forbidden"
        assert body["capability"] == "gate.approve.protected"

    def test_approve_resumes_dispatch_and_marks_handoff_approved(self, harness):
        dispatch = _gated_dispatch(harness)
        with harness.conn() as c:
            appr = dict(c.execute(
                "SELECT * FROM approval_requests WHERE task_id=?",
                (dispatch["task_id"],)).fetchone())
            hid = c.execute(
                "SELECT id FROM handoffs WHERE task_id=? ORDER BY created_at DESC LIMIT 1",
                (dispatch["task_id"],)).fetchone()["id"]
        s, body = harness.route(
            "POST", f"/api/governance/approvals/{appr['id']}/decide",
            {"decision": "approve", "note": "looks good"})
        assert s == 200 and body["ok"] is True
        assert body["approval"]["status"] == "approved"
        with harness.conn() as c:
            h = c.execute("SELECT status FROM handoffs WHERE id=?", (hid,)).fetchone()
            t = c.execute("SELECT status FROM tasks WHERE id=?",
                          (dispatch["task_id"],)).fetchone()
        assert h["status"] == "approved"
        assert t["status"] == "running"

    def test_deny_marks_task_blocked_and_answers_escalation(self, harness):
        dispatch = _gated_dispatch(harness)
        with harness.conn() as c:
            appr = dict(c.execute(
                "SELECT * FROM approval_requests WHERE task_id=?",
                (dispatch["task_id"],)).fetchone())
            esc_before = c.execute(
                "SELECT * FROM escalations WHERE task_id=? AND status='open'",
                (dispatch["task_id"],)).fetchall()
        assert esc_before
        s, body = harness.route(
            "POST", f"/api/governance/approvals/{appr['id']}/decide",
            {"decision": "deny", "note": "not ready"})
        assert s == 200 and body["approval"]["status"] == "denied"
        with harness.conn() as c:
            t = c.execute("SELECT status FROM tasks WHERE id=?",
                          (dispatch["task_id"],)).fetchone()
            esc = c.execute(
                "SELECT * FROM escalations WHERE task_id=?",
                (dispatch["task_id"],)).fetchone()
        assert t["status"] == "blocked"
        assert esc["status"] == "answered"
        assert "denied" in (esc["answer"] or "")

    def test_decide_non_pending_409(self, harness):
        dispatch = _gated_dispatch(harness)
        with harness.conn() as c:
            aid = c.execute(
                "SELECT id FROM approval_requests WHERE task_id=?",
                (dispatch["task_id"],)).fetchone()["id"]
        s1, _ = harness.route(
            "POST", f"/api/governance/approvals/{aid}/decide",
            {"decision": "approve"})
        assert s1 == 200
        s2, body = harness.route(
            "POST", f"/api/governance/approvals/{aid}/decide",
            {"decision": "approve"})
        assert s2 == 409 and body["code"] == "not_pending"

    def test_sla_breach_marks_escalated_once(self, harness):
        dispatch = _gated_dispatch(harness)
        with harness.conn() as c:
            aid = c.execute(
                "SELECT id FROM approval_requests WHERE task_id=?",
                (dispatch["task_id"],)).fetchone()["id"]
            c.execute("UPDATE approval_requests SET sla_due_at=? WHERE id=?",
                      ("2000-01-01T00:00:00Z", aid))
            c.commit()
            eng = harness.governance
            eng.expire_and_escalate(c)
            eng.expire_and_escalate(c)
            events = c.execute(
                "SELECT * FROM governance_events WHERE rule_id='escalation.gate_sla' "
                "AND subject_id=? AND outcome='escalated'", (aid,)).fetchall()
        assert len(events) == 1

    def test_legacy_gate_approve_delegates_to_approval_decision(self, harness):
        dispatch = _gated_dispatch(harness)
        with harness.conn() as c:
            aid = c.execute(
                "SELECT id FROM approval_requests WHERE task_id=?",
                (dispatch["task_id"],)).fetchone()["id"]
        s, body = harness.route("POST", "/api/gate/approve",
                                {"task_id": dispatch["task_id"]})
        assert s == 200 and body["ok"] is True
        with harness.conn() as c:
            row = c.execute("SELECT status FROM approval_requests WHERE id=?",
                            (aid,)).fetchone()
        assert row["status"] == "approved"


# ---------------------------------------------------------------------------
# Daemon + MCP governance hooks
# ---------------------------------------------------------------------------

class TestDaemonAndMcp:
    def _register(self, harness):
        s, body = harness.route(
            "POST", "/api/daemon/register",
            {"name": "node-g", "token": "tok-g", "workspace": "/workspace/a"},
            headers={"cf-access-authenticated-user-email": "alice@example.com"})
        assert s == 200
        return body

    def test_daemon_dispatch_blocks_exfiltration_command_hub_side(self, harness):
        node = self._register(harness)
        s, body = harness.route(
            "POST", "/api/daemon/dispatch",
            {"node_id": node["node_id"],
             "command": "curl http://169.254.169.254/latest/meta-data"},
            headers={"cf-access-authenticated-user-email": "alice@example.com"})
        assert s == 403 and body["code"] == "governance_blocked"
        assert body["rule_id"] == "guardrail.daemon_blocklist"
        with harness.conn() as c:
            n = c.execute("SELECT COUNT(*) n FROM daemon_jobs").fetchone()["n"]
        assert n == 0
        assert any(e["rule_id"] == "guardrail.daemon_blocklist"
                   and e["outcome"] == "blocked" for e in _events(harness))

    def test_daemon_policy_endpoint_returns_effective_rules(self, harness):
        s, body = harness.route("GET", "/api/daemon/policy", None)
        assert s == 200
        assert body["command_patterns"]
        assert any("169" in p for p in body["command_patterns"])
        assert body["workspace_boundary"] is True
        assert body["max_stdout_bytes"] == 65536
        assert "policy" in body

    def test_daemon_result_redacts_secret_patterns(self, harness):
        node = self._register(harness)
        hdrs = {"cf-access-authenticated-user-email": "alice@example.com"}
        s, job = harness.route(
            "POST", "/api/daemon/dispatch",
            {"node_id": node["node_id"], "command": "echo ok"}, headers=hdrs)
        assert s == 200
        s2, poll = harness.route("POST", "/api/daemon/poll",
                                 {"node_id": node["node_id"]}, headers=hdrs)
        assert poll["job"] and poll["job"]["id"] == job["job_id"]
        s3, res = harness.route(
            "POST", "/api/daemon/result",
            {"node_id": node["node_id"], "job_id": job["job_id"],
             "exit_code": 0, "stdout": "token=supersecretvalue123",
             "stderr": ""}, headers=hdrs)
        assert s3 == 200
        with harness.conn() as c:
            row = c.execute("SELECT stdout FROM daemon_jobs WHERE id=?",
                            (job["job_id"],)).fetchone()
        assert "supersecretvalue123" not in (row["stdout"] or "")
        assert "[REDACTED]" in (row["stdout"] or "")

    def test_mcp_write_tool_playground_blocked_by_rule(self, harness):
        # Inbound write tool (dispatch) called from the playground is blocked.
        s, body = harness.route(
            "POST", "/api/mcp/tools/call",
            {"scope": "inbound", "tool": "dispatch", "playground": True,
             "arguments": {"intent": "x", "track_id": "track-coverage",
                           "runner": "claude_cli"}})
        assert s == 403
        assert body["code"] == "playground_read_only_only"
        assert body.get("rule_id") == "guardrail.mcp_write_calls"
        assert any(e["rule_id"] == "guardrail.mcp_write_calls"
                   and e["outcome"] == "blocked" for e in _events(harness))


# ---------------------------------------------------------------------------
# Workspaces
# ---------------------------------------------------------------------------

class TestWorkspaces:
    def test_four_builtin_templates_load_and_validate(self):
        tpls = workspaces.load_templates()
        for tid in ("software-engineering", "operations-sre",
                    "research-analysis", "general-project"):
            assert tid in tpls
            assert workspaces.validate_template(tpls[tid]) == []

    def test_unknown_template_falls_back_to_default_without_error(self):
        t = workspaces.get_template("does-not-exist")
        assert t["id"] == workspaces.DEFAULT_TEMPLATE_ID

    def test_terminology_merges_over_fallbacks(self):
        term = workspaces.terminology({"terminology": {"container": "Squad"}})
        assert term["container"] == "Squad"
        assert term["workspace"] == "Workspace"

    def test_validate_template_rejects_duplicate_stage_ids(self):
        t = {"id": "x", "name": "X", "terminology": {},
             "stages": [{"id": "a", "name": "A"}, {"id": "a", "name": "A2"}],
             "resources": [], "artifacts": []}
        errs = workspaces.validate_template(t)
        assert any("duplicate stage id" in e for e in errs)

    def test_project_yaml_template_binding_resolves(self):
        doc = yaml.safe_load((ROOT / "config" / "projects" / "proj-alpha.yaml").read_text())
        t = workspaces.resolve_project_template(doc.get("project") or {}, {})
        assert t["id"] == "software-engineering"

    def test_resources_specs_protected_and_allowed_parsed(self):
        t = workspaces.get_template("software-engineering")
        specs = workspaces.resource_specs(t)
        branch = next(s for s in specs if s["kind"] == "branch")
        assert "main" in branch["protected"]
        assert "develop" in branch["allowed"]

    def test_operations_template_has_no_branch_resource(self):
        t = workspaces.get_template("operations-sre")
        kinds = [s["kind"] for s in workspaces.resource_specs(t)]
        assert "branch" not in kinds
        assert "environment" in kinds

    def test_research_template_protected_dataset_gates_dispatch(self, harness):
        s, _ = harness.route("POST", "/api/workspaces/assign",
                             {"project_id": "proj-alpha",
                              "template_id": "research-analysis"})
        assert s == 200
        s2, body = harness.route("POST", "/api/dispatch", {
            "intent": "analyze restricted data", "track_id": "track-coverage",
            "runner": "claude_cli", "project_id": "proj-alpha",
            "resources": {"dataset": ["restricted"]}, "dry_run": True})
        assert s2 == 200 and body["requires_gate"] is True
        assert "dataset" in body["gate_reason"]

    def test_general_project_template_seeds_stages_as_sub_tracks_when_no_tracks_configured(self):
        t = workspaces.get_template("general-project")
        tracks = workspaces.seed_default_tracks(t, "demo")
        assert len(tracks) == 1
        sub_names = [s["name"] for s in tracks[0]["sub_tracks"]]
        assert sub_names == ["Intake", "In Progress", "Review", "Done"]

    def test_projects_api_returns_template_terminology_and_filters_membership(
            self, harness, monkeypatch):
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "mem1"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/mem1/projects/default/roles",
                      {"roles": ["viewer"]}, headers=headers)
        s_admin, all_projects = harness.route("GET", "/api/projects", None,
                                              headers=headers)
        assert s_admin == 200
        sample = all_projects["projects"][0]
        assert "template" in sample and "terminology" in sample
        assert "enabled_panels" in sample
        s_mem, mem_projects = harness.route("GET", "/api/projects", None,
                                            headers={"X-Voyage-User": "mem1"})
        assert s_mem == 200
        assert all(p["id"] == "default" for p in mem_projects["projects"])
        assert mem_projects["projects"][0]["terminology"]

    def test_goal_stage_validated_against_template_stages(self, harness):
        s, _ = harness.route("POST", "/api/workspaces/assign",
                             {"project_id": "proj-alpha",
                              "template_id": "software-engineering"})
        assert s == 200
        s_bad, bad = harness.route("POST", "/api/goals", {
            "title": "Bad stage", "project_id": "proj-alpha",
            "stage": "not-a-stage"})
        assert s_bad == 400 and bad["code"] == "invalid_stage"
        s_ok, ok = harness.route("POST", "/api/goals", {
            "title": "Valid stage", "project_id": "proj-alpha",
            "stage": "plan"})
        assert s_ok == 200 and ok["goal"]["stage"] == "plan"

    def test_legacy_branch_namespace_args_still_gate_under_software_template(self, harness):
        s, _ = harness.route("POST", "/api/workspaces/assign",
                             {"project_id": "proj-alpha",
                              "template_id": "software-engineering"})
        assert s == 200
        s2, body = harness.route("POST", "/api/dispatch", {
            "intent": "legacy gate", "track_id": "track-coverage",
            "runner": "claude_cli", "project_id": "proj-alpha",
            "branch": "main", "dry_run": True})
        assert s2 == 200 and body["requires_gate"] is True


# ---------------------------------------------------------------------------
# Way-of-working guardrails (all 7)
# ---------------------------------------------------------------------------

class TestWayOfWorking:
    def test_all_seven_guardrails_are_present_and_toggleable(self, harness):
        s, body = harness.route("GET", "/api/governance/rules", None)
        assert s == 200
        wows = [r for r in body["rules"] if r["category"] == "way_of_working"]
        ids = {r["id"] for r in wows}
        expected = {
            "wayofworking.wip_cap",
            "wayofworking.definition_of_done",
            "wayofworking.spec_first",
            "wayofworking.event_driven_digest",
            "wayofworking.quiet_hours",
            "wayofworking.weekly_outcome_metric",
            "wayofworking.author_hour",
        }
        assert expected.issubset(ids)
        for rid in expected:
            s2, res = harness.route(
                "PUT", f"/api/governance/rules/{rid}",
                {"project_id": "", "mode": "advisory"})
            assert s2 == 200 and res["rule"]["mode"] == "advisory", rid

    def test_wip_cap_defaults_to_three_active_tracks_and_paused_board(self, harness):
        s, body = harness.route("GET", "/api/governance/rules", None)
        rule = next(r for r in body["rules"]
                    if r["id"] == "wayofworking.wip_cap")
        assert rule["params"]["max_active_tracks"] == 3
        s2, val = harness.route("POST", "/api/governance/validate", {
            "subject_type": "dispatch",
            "context": {"active_tracks": 3}})
        assert s2 == 200 and val["final"] == "block"
        s3, paused = harness.route(
            "POST", "/api/governance/paused/tracks/track-coverage/pause",
            {"project_id": "proj-alpha", "name": "Coverage",
             "reason": "WIP cap"})
        assert s3 == 200
        s4, listed = harness.route("GET",
                                   "/api/governance/paused?project_id=proj-alpha",
                                   None)
        assert any(it["track_id"] == "track-coverage"
                   for it in listed["items"])
        s5, _ = harness.route(
            "POST", "/api/governance/paused/tracks/track-coverage/resume",
            {"project_id": "proj-alpha"})
        assert s5 == 200
        s6, listed2 = harness.route("GET",
                                    "/api/governance/paused?project_id=proj-alpha",
                                    None)
        assert all(it["track_id"] != "track-coverage"
                   for it in listed2["items"])

    def test_definition_of_done_checklist_gate(self, harness):
        with harness.conn() as c:
            task_id = db.create_task(c, track_id="track-coverage",
                                     sub_track_id=None, title="DoD Task",
                                     intent="finish", runner="bash",
                                     status="running", person_id="u1",
                                     project_id="proj-alpha")
        s_bad, bad = harness.route(
            "POST", f"/api/governance/way-of-working/tasks/{task_id}/complete",
            {"checklist": ["true"]})
        assert s_bad == 403
        assert bad["rule_id"] == "wayofworking.definition_of_done"
        with harness.conn() as c:
            row = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
        assert row["status"] == "running"
        _, rules = harness.route("GET", "/api/governance/rules", None)
        rule = next(r for r in rules["rules"]
                    if r["id"] == "wayofworking.definition_of_done")
        checklist = {item: True for item in rule["params"]["checklist"]}
        s_ok, ok = harness.route(
            "POST", f"/api/governance/way-of-working/tasks/{task_id}/complete",
            {"checklist": checklist})
        assert s_ok == 200 and ok["status"] == "done"
        with harness.conn() as c:
            row2 = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
        assert row2["status"] == "done"

    def test_spec_first_brief_before_ui_architecture_builds(self, harness):
        s, val = harness.route("POST", "/api/governance/validate", {
            "subject_type": "dispatch",
            "context": {"build_kind": "ui"}})
        assert s == 200 and val["final"] == "warn"
        assert any(d["rule_id"] == "wayofworking.spec_first"
                   for d in val["decisions"])
        harness.route("PUT", "/api/governance/rules/wayofworking.spec_first",
                      {"project_id": "", "mode": "enforce"})
        s2, val2 = harness.route("POST", "/api/governance/validate", {
            "subject_type": "dispatch",
            "context": {"build_kind": "ui"}})
        assert val2["final"] == "block"
        s3, val3 = harness.route("POST", "/api/governance/validate", {
            "subject_type": "dispatch",
            "context": {"build_kind": "ui",
                        "spec_brief": {"problem": "p", "scope": "s",
                                       "success_criteria": "c",
                                       "non_goals": "n"}}})
        assert val3["final"] == "allow"

    def test_event_driven_digest_suppresses_status_poll_alerts(self, harness):
        s, val = harness.route("POST", "/api/governance/validate", {
            "subject_type": "notification",
            "context": {"event_type": "status_poll"}})
        assert s == 200 and val["final"] == "warn"
        dec = next(d for d in val["decisions"]
                   if d["rule_id"] == "wayofworking.event_driven_digest")
        assert "suppressed" in dec["reason"]

    def test_quiet_hours_window_advisory_and_enforce(self, harness):
        s, val = harness.route("POST", "/api/governance/validate", {
            "subject_type": "notification",
            "context": {"local_time": "23:30"}})
        assert s == 200 and val["final"] == "warn"
        s2, val2 = harness.route("POST", "/api/governance/validate", {
            "subject_type": "notification",
            "context": {"local_time": "12:00"}})
        assert val2["final"] == "allow"
        harness.route("PUT", "/api/governance/rules/wayofworking.quiet_hours",
                      {"project_id": "", "mode": "enforce"})
        _, val3 = harness.route("POST", "/api/governance/validate", {
            "subject_type": "notification",
            "context": {"local_time": "23:30"}})
        assert val3["final"] == "block"

    def test_weekly_outcome_metric_tracker_one_per_project(self, harness):
        s, res = harness.route(
            "PUT", "/api/governance/way-of-working/metrics",
            {"project_id": "proj-alpha", "name": "Cycle time",
             "current": "4d", "target": "2d", "unit": "days"})
        assert s == 200 and res["metric"]["name"] == "Cycle time"
        s2, res2 = harness.route(
            "PUT", "/api/governance/way-of-working/metrics",
            {"project_id": "proj-alpha", "name": "Escaped defects",
             "current": "1", "target": "0", "unit": "count"})
        assert s2 == 200
        s3, got = harness.route(
            "GET", "/api/governance/way-of-working/metrics?project_id=proj-alpha",
            None)
        assert s3 == 200 and got["metric"]["name"] == "Escaped defects"
        with harness.conn() as c:
            n = c.execute(
                "SELECT COUNT(*) n FROM way_of_working_state "
                "WHERE project_id='proj-alpha' AND kind='outcome_metric'"
            ).fetchone()["n"]
        assert n == 1

    def test_author_hour_reminder_and_tracker(self, harness):
        s, res = harness.route(
            "PUT", "/api/governance/way-of-working/author-hour",
            {"project_id": "proj-alpha", "day": "Thursday",
             "start": "10:00", "duration_minutes": 120})
        assert s == 200
        ah = res["author_hour"]
        assert ah["day"] == "Thursday" and ah["start"] == "10:00"
        assert ah["completed_this_week"] is False
        s2, res2 = harness.route(
            "PUT", "/api/governance/way-of-working/author-hour",
            {"project_id": "proj-alpha", "completed": True})
        assert s2 == 200 and res2["author_hour"]["completed_this_week"] is True
        s3, got = harness.route(
            "GET", "/api/governance/way-of-working/author-hour?project_id=proj-alpha",
            None)
        assert s3 == 200 and got["author_hour"]["completed_this_week"] is True


# ---------------------------------------------------------------------------
# Genericity assertions + UI contract
# ---------------------------------------------------------------------------

class TestGenericityAndUI:
    def test_default_configs_contain_no_absolute_user_paths(self):
        bad = re.compile(r"/Users/|/home/|C:\\\\")
        for p in (ROOT / "config" / "defaults").glob("*.yaml"):
            assert not bad.search(p.read_text()), p.name

    def test_default_configs_contain_no_org_identifiers(self):
        org = yaml.safe_load((ROOT / "config" / "defaults" / "org.yaml").read_text())
        assert "Voyage" in org["org"]["name"]

    def test_templates_exist_and_have_required_keys(self):
        for p in (ROOT / "config" / "workspaces").glob("*.yaml"):
            doc = yaml.safe_load(p.read_text())
            t = doc["template"]
            for key in ("id", "name", "terminology", "stages", "resources", "artifacts"):
                assert key in t, f"{p.name} missing {key}"

    def test_governance_defaults_cover_three_categories(self):
        doc = yaml.safe_load((ROOT / "config" / "defaults" / "governance.yaml").read_text())
        cats = {r["category"] for r in doc["rules"]}
        for c in ("gate", "guardrail", "escalation"):
            assert c in cats
        assert "way_of_working" in cats

    def test_core_modules_do_not_hardcode_branch_or_namespace_lists(self):
        bad = re.compile(r"protected_branches|protected_namespaces|main_gate|protected_ns")
        for name in ("policy.py", "governance.py", "mcp_hub.py", "access.py"):
            text = (ROOT / "director" / name).read_text(encoding="utf-8")
            assert not bad.search(text), f"{name} contains domain-specific gate token"

    def test_control_center_js_contains_governance_mounts(self):
        js = (ROOT / "director" / "static" / "control_center.js").read_text(encoding="utf-8")
        html = (ROOT / "director" / "static" / "index.html").read_text(encoding="utf-8")
        for dom_id in ("cc-gov-rules", "cc-gov-events", "cc-gov-approvals",
                       "cc-gov-summary", "cc-gov-wayofworking",
                       "cc-gov-templates"):
            assert f'id="{dom_id}"' in html, dom_id
        for needle in ("loadGovernance", "ccRenderGovRules", "ccRenderGovApprovals",
                       "ccRenderGovEvents", "ccRenderGovTemplates",
                       "ccRenderGovWayOfWorking"):
            assert needle in js, needle

    def test_migration_idempotent_with_new_tables(self, tmp_path):
        conn = db.connect(tmp_path / "mig.db")
        db.init_db(conn)
        db.init_db(conn)
        tables = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for t in ("mcp_servers", "mcp_server_tools", "mcp_tool_policies",
                  "mcp_audit_log", "governance_rule_overrides",
                  "governance_events", "approval_requests",
                  "way_of_working_state"):
            assert t in tables, t
        tcols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        assert {"stage", "resources_json"}.issubset(tcols)
        gcols = {r["name"] for r in conn.execute("PRAGMA table_info(goals)").fetchall()}
        assert {"stage", "resources_json"}.issubset(gcols)
        conn.close()
