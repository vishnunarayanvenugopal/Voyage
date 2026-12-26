"""Unit tests for GET /api/topology — agent topology tree & data-flow star map."""
import os
import pytest

os.environ.setdefault("CAPTAIN_DISABLE_LIVE", "1")

from director import db
from director.app import Harness


def _harness(tmp_path):
    return Harness(db_path=str(tmp_path / "test.db"))


class TestTopologyEndpoint:
    def test_topology_returns_200_and_ok(self, tmp_path):
        h = _harness(tmp_path)
        s, body = h.route("GET", "/api/topology", None)
        assert s == 200
        assert body.get("ok") is True

    def test_topology_has_nodes_and_edges(self, tmp_path):
        h = _harness(tmp_path)
        _, body = h.route("GET", "/api/topology", None)
        assert isinstance(body.get("nodes"), list)
        assert isinstance(body.get("edges"), list)
        assert len(body["nodes"]) > 0
        assert len(body["edges"]) > 0

    def test_topology_node_schema(self, tmp_path):
        h = _harness(tmp_path)
        _, body = h.route("GET", "/api/topology", None)
        for n in body["nodes"]:
            for field in ("id", "label", "kind", "duty", "model", "status"):
                assert field in n, f"node missing field: {field}"

    def test_topology_edge_schema(self, tmp_path):
        h = _harness(tmp_path)
        _, body = h.route("GET", "/api/topology", None)
        for e in body["edges"]:
            for field in ("from", "to", "flow_type", "count"):
                assert field in e, f"edge missing field: {field}"
            assert isinstance(e["count"], int)
            assert e["count"] >= 1

    def test_topology_has_orchestrator_node(self, tmp_path):
        h = _harness(tmp_path)
        _, body = h.route("GET", "/api/topology", None)
        ids = {n["id"] for n in body["nodes"]}
        assert "orchestrator" in ids

    def test_topology_has_core_node_kinds(self, tmp_path):
        h = _harness(tmp_path)
        _, body = h.route("GET", "/api/topology", None)
        kinds = {n["kind"] for n in body["nodes"]}
        for expected in ("orchestrator", "rag", "monitor", "ledger", "tracks"):
            assert expected in kinds, f"missing kind: {expected}"

    def test_topology_crew_nodes_from_members(self, tmp_path):
        h = _harness(tmp_path)
        with h.conn() as c:
            db.upsert_member(c, person_id="alice", display_name="Alice",
                             role="lead", status="online")
        _, body = h.route("GET", "/api/topology", None)
        crew_ids = {n["id"] for n in body["nodes"] if n["kind"] == "crew"}
        assert "crew_alice" in crew_ids

    def test_topology_crew_node_has_duty_and_status(self, tmp_path):
        h = _harness(tmp_path)
        with h.conn() as c:
            db.upsert_member(c, person_id="bob", display_name="Bob",
                             role="member", status="busy")
        _, body = h.route("GET", "/api/topology", None)
        bob = next((n for n in body["nodes"] if n["id"] == "crew_bob"), None)
        assert bob is not None
        assert "busy" in bob["duty"] or "busy" in bob["status"]

    def test_topology_edges_reference_valid_nodes(self, tmp_path):
        h = _harness(tmp_path)
        _, body = h.route("GET", "/api/topology", None)
        node_ids = {n["id"] for n in body["nodes"]}
        for e in body["edges"]:
            assert e["from"] in node_ids, f"edge.from={e['from']} not in nodes"
            assert e["to"] in node_ids, f"edge.to={e['to']} not in nodes"

    def test_topology_adds_worker_node_for_active_run(self, tmp_path):
        h = _harness(tmp_path)
        with h.conn() as c:
            rid = db.start_run(c, track_id="track-coverage",
                               runner_id="claude_cli", model="sonnet")
        _, body = h.route("GET", "/api/topology", None)
        worker_ids = {n["id"] for n in body["nodes"] if n["kind"] == "worker"}
        assert f"worker_{rid}" in worker_ids

    def test_topology_worker_node_schema(self, tmp_path):
        h = _harness(tmp_path)
        with h.conn() as c:
            rid = db.start_run(c, track_id="track-coverage",
                               runner_id="claude_cli", model="opus")
        _, body = h.route("GET", "/api/topology", None)
        wn = next((n for n in body["nodes"] if n["id"] == f"worker_{rid}"), None)
        assert wn is not None
        assert wn["kind"] == "worker"
        assert wn["status"] == "running"
        assert "opus" in wn["model"]

    def test_topology_orchestrator_has_outgoing_edges(self, tmp_path):
        h = _harness(tmp_path)
        _, body = h.route("GET", "/api/topology", None)
        out_edges = [e for e in body["edges"] if e["from"] == "orchestrator"]
        assert len(out_edges) > 0

    def test_topology_crew_prompt_edge_created_after_chat(self, tmp_path):
        h = _harness(tmp_path)
        with h.conn() as c:
            db.upsert_member(c, person_id="carol", display_name="Carol",
                             role="member", status="online")
            tid = db.create_thread(c, title="hello", person_id="carol")
            db.add_message(c, thread_id=tid, role="user", content="hi")
        _, body = h.route("GET", "/api/topology", None)
        prompt_edges = [e for e in body["edges"]
                        if e["from"] == "crew_carol"
                        and e["flow_type"] == "prompt"]
        assert len(prompt_edges) == 1
        assert prompt_edges[0]["count"] >= 1
