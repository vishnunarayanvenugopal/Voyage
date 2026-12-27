"""Comprehensive tests for the VOYAGE daemon hub endpoints and daemon client."""
from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from director.app import Harness
from director.daemon import BLOCKED_PATTERNS, PolicyViolation, VoyageDaemon, WorkspaceBreach
import director.db as db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def h(tmp_path):
    return Harness(db_path=str(tmp_path / "test.db"))


def _register(h, *, name="node-a", token="tok-aaa",
               person_id="alice@example.com", workspace="/workspace/alice"):
    status, body = h.route("POST", "/api/daemon/register",
                           {"name": name, "token": token, "workspace": workspace},
                           headers={"cf-access-authenticated-user-email": person_id})
    return status, body


def _heartbeat(h, node_id, person_id="alice@example.com"):
    return h.route("POST", "/api/daemon/heartbeat",
                   {"node_id": node_id},
                   headers={"cf-access-authenticated-user-email": person_id})


def _dispatch_job(h, node_id, command, person_id="alice@example.com",
                  timeout_s=30):
    return h.route("POST", "/api/daemon/dispatch",
                   {"node_id": node_id, "command": command,
                    "timeout_s": timeout_s},
                   headers={"cf-access-authenticated-user-email": person_id})


def _poll(h, node_id, person_id="alice@example.com"):
    return h.route("POST", "/api/daemon/poll",
                   {"node_id": node_id},
                   headers={"cf-access-authenticated-user-email": person_id})


def _result(h, node_id, job_id, exit_code=0, stdout="ok", stderr="",
            person_id="alice@example.com"):
    return h.route("POST", "/api/daemon/result",
                   {"node_id": node_id, "job_id": job_id,
                    "exit_code": exit_code, "stdout": stdout,
                    "stderr": stderr},
                   headers={"cf-access-authenticated-user-email": person_id})


# ---------------------------------------------------------------------------
# 1. Register
# ---------------------------------------------------------------------------

class TestRegister:
    def test_register_success(self, h):
        status, body = _register(h)
        assert status == 200
        assert body["ok"]
        assert body["node_id"].startswith("dn-")
        assert body["person_id"] == "alice@example.com"

    def test_register_missing_name(self, h):
        status, body = h.route(
            "POST", "/api/daemon/register",
            {"token": "t", "workspace": "/w"},
            headers={"cf-access-authenticated-user-email": "alice@example.com"})
        assert status == 400

    def test_register_missing_token(self, h):
        status, body = h.route(
            "POST", "/api/daemon/register",
            {"name": "n", "workspace": "/w"},
            headers={"cf-access-authenticated-user-email": "alice@example.com"})
        assert status == 400

    def test_register_idempotent(self, h, tmp_path):
        _, b1 = _register(h)
        _, b2 = _register(h)
        assert b1["node_id"] == b2["node_id"]

    def test_register_stores_hashed_token(self, h, tmp_path):
        _register(h, token="secret-token")
        with h.conn() as c:
            row = c.execute("SELECT token_hash FROM daemon_nodes").fetchone()
        assert row["token_hash"] == hashlib.sha256(b"secret-token").hexdigest()
        assert "secret-token" not in row["token_hash"]


# ---------------------------------------------------------------------------
# 2. Heartbeat
# ---------------------------------------------------------------------------

class TestHeartbeat:
    def test_heartbeat_ok(self, h):
        _, reg = _register(h)
        status, body = _heartbeat(h, reg["node_id"])
        assert status == 200
        assert body["ok"]

    def test_heartbeat_unknown_node(self, h):
        status, body = _heartbeat(h, "dn-doesnotexist")
        assert status == 404

    def test_heartbeat_wrong_user(self, h):
        _, reg = _register(h)
        status, _ = h.route(
            "POST", "/api/daemon/heartbeat",
            {"node_id": reg["node_id"]},
            headers={"cf-access-authenticated-user-email": "eve@example.com"})
        assert status == 404

    def test_heartbeat_killed_node(self, h):
        _, reg = _register(h)
        h.route("POST", f"/api/daemon/nodes/{reg['node_id']}/kill", {},
                headers={"cf-access-authenticated-user-email": "alice@example.com"})
        status, body = _heartbeat(h, reg["node_id"])
        assert status == 410


# ---------------------------------------------------------------------------
# 3. Dispatch → Poll → Result lifecycle
# ---------------------------------------------------------------------------

class TestLifecycle:
    def test_full_lifecycle(self, h):
        _, reg = _register(h)
        nid = reg["node_id"]

        ds, db_ = _dispatch_job(h, nid, "echo hello")
        assert ds == 200
        assert db_["status"] == "queued"
        job_id = db_["job_id"]

        ps, pb = _poll(h, nid)
        assert ps == 200
        assert pb["job"]["id"] == job_id
        assert pb["job"]["command"] == "echo hello"

        rs, rb = _result(h, nid, job_id, exit_code=0, stdout="hello\n")
        assert rs == 200
        assert rb["ok"]
        assert rb["exit_code"] == 0

        with h.conn() as c:
            row = c.execute("SELECT * FROM daemon_jobs WHERE id=?",
                            (job_id,)).fetchone()
        assert dict(row)["status"] == "done"
        assert dict(row)["stdout"] == "hello\n"

    def test_poll_empty_queue(self, h):
        _, reg = _register(h)
        ps, pb = _poll(h, reg["node_id"])
        assert ps == 200
        assert pb["job"] is None

    def test_multiple_jobs_fifo(self, h):
        _, reg = _register(h)
        nid = reg["node_id"]
        _, j1 = _dispatch_job(h, nid, "cmd1")
        _, j2 = _dispatch_job(h, nid, "cmd2")
        _, pb1 = _poll(h, nid)
        assert pb1["job"]["id"] == j1["job_id"]
        _, pb2 = _poll(h, nid)
        assert pb2["job"]["id"] == j2["job_id"]

    def test_result_unknown_job(self, h):
        _, reg = _register(h)
        rs, _ = _result(h, reg["node_id"], "dj-nonexistent")
        assert rs == 404

    def test_audit_log_populated(self, h):
        _, reg = _register(h)
        nid = reg["node_id"]
        _, dj = _dispatch_job(h, nid, "ls")
        _poll(h, nid)
        _result(h, nid, dj["job_id"])
        with h.conn() as c:
            events = [r["event"] for r in
                      c.execute("SELECT event FROM daemon_audit "
                                "ORDER BY id").fetchall()]
        assert "register" in events
        assert "dispatch" in events
        assert "poll" in events
        assert "result" in events


# ---------------------------------------------------------------------------
# 4. Cross-user isolation
# ---------------------------------------------------------------------------

class TestCrossUserIsolation:
    def test_bob_cannot_poll_alices_job(self, h):
        _, reg_a = _register(h, name="alice-node", person_id="alice@example.com")
        _, reg_b = h.route(
            "POST", "/api/daemon/register",
            {"name": "bob-node", "token": "tok-bob", "workspace": "/w/bob"},
            headers={"cf-access-authenticated-user-email": "bob@example.com"})
        nid_a = reg_a["node_id"]
        nid_b = reg_b["node_id"]

        _dispatch_job(h, nid_a, "echo alice-secret",
                      person_id="alice@example.com")

        ps, pb = h.route("POST", "/api/daemon/poll",
                         {"node_id": nid_a},
                         headers={"cf-access-authenticated-user-email": "bob@example.com"})
        assert ps == 404

    def test_bob_cannot_post_result_for_alices_job(self, h):
        _, reg_a = _register(h)
        nid_a = reg_a["node_id"]
        _, dj = _dispatch_job(h, nid_a, "echo secret")
        _poll(h, nid_a)

        rs, _ = _result(h, nid_a, dj["job_id"], person_id="eve@example.com")
        assert rs == 404

    def test_bob_cannot_see_alices_nodes(self, h):
        _register(h, name="alice-node", person_id="alice@example.com")
        gs, gb = h.route("GET", "/api/daemon/nodes", {},
                         headers={"cf-access-authenticated-user-email": "bob@example.com"})
        assert gs == 200
        assert gb["nodes"] == []

    def test_alice_can_see_own_nodes(self, h):
        _register(h, name="alice-node", person_id="alice@example.com")
        gs, gb = h.route("GET", "/api/daemon/nodes", {},
                         headers={"cf-access-authenticated-user-email": "alice@example.com"})
        assert gs == 200
        assert len(gb["nodes"]) == 1
        assert gb["nodes"][0]["name"] == "alice-node"

    def test_dispatch_to_another_users_node_fails(self, h):
        _, reg_a = _register(h, name="alice-node", person_id="alice@example.com")
        nid_a = reg_a["node_id"]
        ds, _ = h.route("POST", "/api/daemon/dispatch",
                        {"node_id": nid_a, "command": "ls"},
                        headers={"cf-access-authenticated-user-email": "eve@example.com"})
        assert ds == 404


# ---------------------------------------------------------------------------
# 5. Policy gate (daemon client-side: PolicyViolation / WorkspaceBreach)
# ---------------------------------------------------------------------------

class TestPolicyGate:
    def _make_daemon(self, tmp_path):
        ws = tmp_path / "workspace"
        ws.mkdir()
        d = VoyageDaemon.__new__(VoyageDaemon)
        d.workspace = ws
        d._stop = False
        return d

    def test_imds_blocked(self, tmp_path):
        d = self._make_daemon(tmp_path)
        with pytest.raises(PolicyViolation):
            d._check_policy("curl http://169.254.169.254/latest/meta-data/")

    def test_gcp_metadata_blocked(self, tmp_path):
        d = self._make_daemon(tmp_path)
        with pytest.raises(PolicyViolation):
            d._check_policy("curl metadata.google.internal/computeMetadata/v1/")

    def test_aws_creds_cat_blocked(self, tmp_path):
        d = self._make_daemon(tmp_path)
        with pytest.raises(PolicyViolation):
            d._check_policy("cat ~/.aws/credentials")

    def test_kubeconfig_cat_blocked(self, tmp_path):
        d = self._make_daemon(tmp_path)
        with pytest.raises(PolicyViolation):
            d._check_policy("cat ~/.kube/config")

    def test_ssh_key_cat_blocked(self, tmp_path):
        d = self._make_daemon(tmp_path)
        with pytest.raises(PolicyViolation):
            d._check_policy("cat ~/.ssh/id_rsa")

    def test_proc_environ_blocked(self, tmp_path):
        d = self._make_daemon(tmp_path)
        with pytest.raises(PolicyViolation):
            d._check_policy("cat /proc/1/environ")

    def test_printenv_secret_blocked(self, tmp_path):
        d = self._make_daemon(tmp_path)
        with pytest.raises(PolicyViolation):
            d._check_policy("printenv AWS_SECRET_ACCESS_KEY")

    def test_safe_command_allowed(self, tmp_path):
        d = self._make_daemon(tmp_path)
        d._check_policy("echo hello world")
        d._check_policy("pytest tests/")
        d._check_policy("ls -la /home/user/workspace")

    def test_workspace_boundary_enforced(self, tmp_path):
        d = self._make_daemon(tmp_path)
        with pytest.raises(WorkspaceBreach):
            d._check_workspace("/etc/passwd")

    def test_workspace_boundary_subdir_ok(self, tmp_path):
        d = self._make_daemon(tmp_path)
        sub = tmp_path / "workspace" / "project"
        sub.mkdir()
        d._check_workspace(str(sub))

    def test_workspace_path_traversal_blocked(self, tmp_path):
        d = self._make_daemon(tmp_path)
        traversal = str(tmp_path / "workspace" / ".." / ".." / "etc")
        with pytest.raises(WorkspaceBreach):
            d._check_workspace(traversal)


# ---------------------------------------------------------------------------
# 6. Stale / offline node detection
# ---------------------------------------------------------------------------

class TestStaleNodes:
    def test_node_marked_offline_after_ttl(self, h, tmp_path):
        with h.conn() as c:
            db.register_daemon_node(
                c, person_id="alice@example.com", name="old-node",
                workspace="/w", token_hash="hash")
            past = "2000-01-01T00:00:00Z"
            c.execute("UPDATE daemon_nodes SET last_seen=?", (past,))
            c.commit()
            nodes = db.list_daemon_nodes(c, "alice@example.com", stale_ttl_s=60)
        assert nodes[0]["status"] == "offline"

    def test_fresh_node_online(self, h):
        _, reg = _register(h)
        with h.conn() as c:
            nodes = db.list_daemon_nodes(c, "alice@example.com", stale_ttl_s=60)
        assert nodes[0]["status"] == "online"

    def test_killed_node_cannot_receive_jobs(self, h):
        _, reg = _register(h)
        nid = reg["node_id"]
        h.route("POST", f"/api/daemon/nodes/{nid}/kill", {},
                headers={"cf-access-authenticated-user-email": "alice@example.com"})
        ds, db_ = _dispatch_job(h, nid, "ls")
        assert ds == 410

    def test_killed_node_poll_returns_gone(self, h):
        _, reg = _register(h)
        nid = reg["node_id"]
        h.route("POST", f"/api/daemon/nodes/{nid}/kill", {},
                headers={"cf-access-authenticated-user-email": "alice@example.com"})
        ps, _ = _poll(h, nid)
        assert ps == 410
