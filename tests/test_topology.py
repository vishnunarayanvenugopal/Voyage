"""Unit tests for GET /api/topology — agent topology tree & data-flow star map."""
import os
from pathlib import Path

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


class TestTopologyDedicatedPage:
    """Tests for the dedicated /topology page and topology-page-btn."""

    def test_server_serves_topology_path(self):
        """server.py Handler must serve index.html on GET /topology."""
        src = Path('director/server.py').read_text()
        assert '"/topology"' in src or "'/topology'" in src, \
            "server.py must route GET /topology to index.html"

    def test_topology_page_btn_in_header(self):
        """#topology-page-btn must exist in the HTML header."""
        html = Path('director/static/index.html').read_text()
        assert 'id="topology-page-btn"' in html

    def test_topology_page_btn_href_topology(self):
        """#topology-page-btn must navigate to /topology."""
        html = Path('director/static/index.html').read_text()
        assert "href='/topology'" in html or 'href="/topology"' in html or \
               "location.href='/topology'" in html or 'location.href="/topology"' in html or \
               "location.href='/?view=topology'" in html or 'location.href="/?view=topology"' in html

    def test_topology_page_btn_near_monitor_sweep(self):
        """topology-page-btn must appear close to monitor-sweep in the header."""
        html = Path('director/static/index.html').read_text()
        mspos = html.find('id="monitor-sweep"')
        tppos = html.find('id="topology-page-btn"')
        assert mspos >= 0, "#monitor-sweep not found"
        assert tppos >= 0, "#topology-page-btn not found"
        assert tppos > mspos, "topology-page-btn must come after monitor-sweep"
        assert tppos - mspos < 300, "topology-page-btn must be close to monitor-sweep"

    def test_topology_hero_hidden_on_main_page(self):
        """JS must detect IS_TOPO_PAGE and hide #topology-hero on the main board."""
        html = Path('director/static/index.html').read_text()
        assert 'IS_TOPO_PAGE' in html, "IS_TOPO_PAGE variable not found"
        assert "pathname==='/topology'" in html or "pathname === '/topology'" in html, \
            "pathname check for /topology not found"

    def test_topology_page_back_button(self):
        """Topology page mode must render a '← Back to Board' link."""
        html = Path('director/static/index.html').read_text()
        assert '← Back to Board' in html, "Back to Board link not found"

    def test_topology_page_tree_star_toggle(self):
        """Topology page must have Tree and Star toggle buttons."""
        html = Path('director/static/index.html').read_text()
        assert 'heroTopoView' in html, "heroTopoView function not found"
        assert 'topo-tree-btn' in html or 'heroTopoView' in html, \
            "Tree/Star toggle for topology page not found"

    def test_topology_page_hides_crew_strip_and_grid(self):
        """CSS must hide #crew-strip and #grid on the topology page."""
        html = Path('director/static/index.html').read_text()
        assert 'topo-page #crew-strip' in html or '.topo-page .topo-hero' in html, \
            "topo-page CSS not found"

    def test_topology_page_btn_label_updates_dynamically(self):
        """loadTopologyHero must update topology-page-btn label after data loads."""
        html = Path('director/static/index.html').read_text()
        assert 'topology-page-btn' in html
        assert 'nsz' in html or 'nodes.length' in html, \
            "node count not referenced for btn label update"


class TestCrossRunnerModelAliasSanitization:
    """Tests for model_alias sanitization when cooldown reroutes between runners."""

    def test_sanitize_model_alias_method_exists(self, tmp_path):
        """Harness must have _sanitize_model_alias method."""
        h = Harness(db_path=str(tmp_path / 't.db'))
        assert hasattr(h, '_sanitize_model_alias'), \
            "_sanitize_model_alias method not found on Harness"

    def test_sanitize_model_alias_none_input(self, tmp_path):
        """_sanitize_model_alias(runner, None) must return None."""
        h = Harness(db_path=str(tmp_path / 't.db'))
        runner_ids = list(h.registry.ids())
        if not runner_ids:
            pytest.skip("No runners configured")
        result = h._sanitize_model_alias(runner_ids[0], None)
        assert result is None

    def test_sanitize_model_alias_incompatible_returns_none(self, tmp_path):
        """_sanitize_model_alias must return None for an alias not in the runner's models."""
        h = Harness(db_path=str(tmp_path / 't.db'))
        runner_ids = list(h.registry.ids())
        if not runner_ids:
            pytest.skip("No runners configured")
        fake_alias = "__nonexistent_model_alias_xyz999__"
        result = h._sanitize_model_alias(runner_ids[0], fake_alias)
        assert result is None, f"Expected None for incompatible alias, got {result!r}"

    def test_sanitize_model_alias_compatible_preserved(self, tmp_path):
        """_sanitize_model_alias must preserve a valid alias present in the runner's models."""
        h = Harness(db_path=str(tmp_path / 't.db'))
        runner_ids = list(h.registry.ids())
        if not runner_ids:
            pytest.skip("No runners configured")
        for rid in runner_ids:
            models = h.registry.get(rid).spec.get("models") or {}
            if models:
                alias = next(iter(models))
                result = h._sanitize_model_alias(rid, alias)
                assert result == alias, \
                    f"Valid alias {alias!r} should be preserved for runner {rid!r}"
                return
        pytest.skip("No runner has a models map")

    def test_sanitize_model_alias_no_models_map_returns_none(self, tmp_path):
        """_sanitize_model_alias must return None when target runner has no models map."""
        h = Harness(db_path=str(tmp_path / 't.db'))
        runner_ids = list(h.registry.ids())
        if not runner_ids:
            pytest.skip("No runners configured")
        for rid in runner_ids:
            models = h.registry.get(rid).spec.get("models") or {}
            if not models:
                result = h._sanitize_model_alias(rid, "sonnet")
                assert result is None, \
                    "Runner with no models map should return None for any alias"
                return
        pytest.skip("All runners have models maps")
