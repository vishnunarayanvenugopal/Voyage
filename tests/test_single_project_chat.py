"""Tests for single canonical chat per (actor, project_id) + project switch.

Covers:
  (a) one canonical chat thread per (person_id, project_id) with an idempotent
      consolidation migration that preserves every message in chronological order.
  (b) switching project loads a distinct canonical chat and distinct Work Tracks
      / Tasks / Handoffs / Decisions / Topology for that project.
  (c) UI wiring: collapsed thread rail, top topology hero (visible on load),
      Work Tracks Board dock displayed by default, project switch reloads chat.
"""
import os
import re
from pathlib import Path

os.environ.setdefault("CAPTAIN_DISABLE_LIVE", "1")

from director import db
from director.app import Harness


ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "director" / "static" / "index.html"


def _harness(tmp_path):
    return Harness(db_path=str(tmp_path / "test.db"))


# ---------------------------------------------------------------------------
# (a) Single canonical thread per (actor, project_id) + consolidation
# ---------------------------------------------------------------------------

def test_get_or_create_project_thread_is_single_canonical_per_scope(tmp_path):
    h = _harness(tmp_path)
    with h.conn() as c:
        a1 = db.get_or_create_project_thread(c, "alice", "proj-x")
        a2 = db.get_or_create_project_thread(c, "alice", "proj-x")
        b1 = db.get_or_create_project_thread(c, "bob", "proj-x")
        a_other = db.get_or_create_project_thread(c, "alice", "proj-y")
        a_none = db.get_or_create_project_thread(c, "alice", None)

    assert a1 == a2, "same (actor, project) must reuse one canonical thread"
    assert len({a1, b1, a_other, a_none}) == 4, "distinct scopes get distinct threads"
    with h.conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM chat_threads ORDER BY id").fetchall()]
    assert len(rows) == 4
    keys = {(r["person_id"], r["project_id"]) for r in rows}
    assert keys == {("alice", "proj-x"), ("bob", "proj-x"),
                    ("alice", "proj-y"), ("alice", None)}


def test_consolidate_merges_duplicates_and_preserves_messages(tmp_path):
    h = _harness(tmp_path)
    with h.conn() as c:
        db.init_db(c)
        # Three duplicate threads of the same (alice, proj-x) scope.
        t1 = db.create_thread(c, title="first", person_id="alice",
                              project_id="proj-x")
        t2 = db.create_thread(c, title="second", person_id="alice",
                              project_id="proj-x")
        t3 = db.create_thread(c, title="third", person_id="alice",
                              project_id="proj-x")
        # Another scope that must stay untouched.
        other = db.create_thread(c, title="bob chat", person_id="bob",
                                 project_id="proj-x")
        # Interleaved chronological messages across the duplicates.
        db.add_message(c, thread_id=t1, role="user", content="m1")
        db.add_message(c, thread_id=t2, role="user", content="m2")
        db.add_message(c, thread_id=t1, role="assistant", content="m3")
        db.add_message(c, thread_id=t3, role="user", content="m4")
        db.add_message(c, thread_id=other, role="user", content="bob-1")

        res = db.consolidate_threads_per_user_project(c)
        assert res == 2, "two duplicate threads (t2, t3) folded into t1"
        # idempotent second run
        assert db.consolidate_threads_per_user_project(c) == 0

        rows = [dict(r) for r in c.execute(
            "SELECT * FROM chat_threads WHERE person_id='alice' "
            "AND project_id='proj-x'").fetchall()]
        assert len(rows) == 1
        canonical = rows[0]["id"]
        assert canonical == t1  # earliest thread is canonical
        msgs = db.get_messages(c, canonical)
        assert [m["content"] for m in msgs] == ["m1", "m2", "m3", "m4"]
        assert all(m["thread_id"] == canonical for m in msgs)
        # Unrelated scope untouched.
        assert db.get_thread(c, other) is not None
        assert len(db.get_messages(c, other)) == 1


def test_init_db_auto_consolidates_existing_duplicates(tmp_path):
    h = _harness(tmp_path)
    with h.conn() as c:
        db.init_db(c)
        t1 = db.create_thread(c, title="A", person_id="alice",
                              project_id="proj-x")
        t2 = db.create_thread(c, title="B", person_id="alice",
                              project_id="proj-x")
        db.add_message(c, thread_id=t1, role="user", content="early")
        db.add_message(c, thread_id=t2, role="user", content="late")

        # init_db is invoked on harness boot and auto-runs consolidation.
        db.init_db(c)
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM chat_threads WHERE person_id='alice' "
            "AND project_id='proj-x'").fetchall()]
        assert len(rows) == 1
        assert [m["content"] for m in db.get_messages(c, rows[0]["id"])] == [
            "early", "late"]


def test_chat_endpoint_reuses_canonical_thread_per_actor_project(tmp_path):
    h = _harness(tmp_path)
    s, b1 = h.route("POST", "/api/chat", {
        "content": "hello alpha", "actor": "alice",
        "project_id": "proj-alpha", "mode": "dry_run"})
    assert s == 200 and b1["ok"]
    s, b2 = h.route("POST", "/api/chat", {
        "content": "again alpha", "actor": "alice",
        "project_id": "proj-alpha", "mode": "dry_run"})
    assert s == 200
    assert b2["thread_id"] == b1["thread_id"]
    tid = b1["thread_id"]
    _, msgs = h.route("GET", f"/api/threads/{tid}/messages?actor=alice", None)
    assert len(msgs["messages"]) == 4
    assert [m["content"] for m in msgs["messages"]
            if m["role"] == "user"] == ["hello alpha", "again alpha"]

    # Canonical lookup endpoint agrees (read-only, no extra thread created).
    s, canon = h.route(
        "GET", "/api/threads/canonical?actor=alice&project_id=proj-alpha", None)
    assert s == 200 and canon["thread_id"] == tid
    _, empty = h.route(
        "GET", "/api/threads/canonical?actor=alice&project_id=proj-beta", None)
    assert empty["thread_id"] is None


# ---------------------------------------------------------------------------
# (b) Project switch loads distinct chat + distinct tracks/work
# ---------------------------------------------------------------------------

def test_project_switch_loads_distinct_chat(tmp_path):
    h = _harness(tmp_path)
    _, a = h.route("POST", "/api/chat", {
        "content": "alpha work", "actor": "alice",
        "project_id": "proj-alpha", "mode": "dry_run"})
    _, b = h.route("POST", "/api/chat", {
        "content": "beta work", "actor": "alice",
        "project_id": "proj-beta", "mode": "dry_run"})
    assert a["thread_id"] != b["thread_id"]
    _, am = h.route("GET", f"/api/threads/{a['thread_id']}/messages?actor=alice", None)
    _, bm = h.route("GET", f"/api/threads/{b['thread_id']}/messages?actor=alice", None)
    assert any("alpha work" in (m["content"] or "") for m in am["messages"])
    assert not any("beta work" in (m["content"] or "") for m in am["messages"])
    assert any("beta work" in (m["content"] or "") for m in bm["messages"])
    assert not any("alpha work" in (m["content"] or "") for m in bm["messages"])


def test_project_switch_loads_distinct_configured_tracks(tmp_path):
    h = _harness(tmp_path)
    # All-projects (no ?project_id) shows the global seeded tracks.
    _, all_tracks = h.route("GET", "/api/tracks", None)
    all_ids = {t["id"] for t in all_tracks["tracks"]}
    assert "track-custom-harness" in all_ids

    _, alpha = h.route("GET", "/api/tracks?project_id=proj-alpha", None)
    alpha_ids = {t["id"] for t in alpha["tracks"]}
    assert {"track-build", "track-review"} <= alpha_ids
    assert "track-ingest" not in alpha_ids and "track-deploy" not in alpha_ids

    _, beta = h.route("GET", "/api/tracks?project_id=proj-beta", None)
    beta_ids = {t["id"] for t in beta["tracks"]}
    assert {"track-ingest", "track-deploy"} <= beta_ids
    assert "track-build" not in beta_ids and "track-review" not in beta_ids

    # Re-querying is idempotent (no duplicate rows).
    _, beta2 = h.route("GET", "/api/tracks?project_id=proj-beta", None)
    assert [t["id"] for t in beta2["tracks"]] == [t["id"] for t in beta["tracks"]]


def test_project_switch_scopes_tasks_handoffs_decisions_topology(tmp_path):
    h = _harness(tmp_path)
    _, alpha_tracks = h.route("GET", "/api/tracks?project_id=proj-alpha", None)
    _, beta_tracks = h.route("GET", "/api/tracks?project_id=proj-beta", None)
    at = next(t["id"] for t in alpha_tracks["tracks"] if t["id"] == "track-build")
    bt = next(t["id"] for t in beta_tracks["tracks"] if t["id"] == "track-ingest")

    for i in range(2):
        _, d = h.route("POST", "/api/dispatch", {
            "intent": f"alpha task {i}", "track_id": at, "runner": "claude_cli",
            "branch": "develop", "dry_run": True, "project_id": "proj-alpha"})
        assert d["ok"]
    _, bd = h.route("POST", "/api/dispatch", {
        "intent": "beta task", "track_id": bt, "runner": "claude_cli",
        "branch": "develop", "dry_run": True, "project_id": "proj-beta"})
    assert bd["ok"]

    for i in range(2):
        _, dec = h.route("POST", "/api/decisions", {
            "topic": f"alpha topic {i}", "decision": "go",
            "actor": "alice", "project_id": "proj-alpha"})
        assert dec["ok"]
    _, bdec = h.route("POST", "/api/decisions", {
        "topic": "beta topic", "decision": "go",
        "actor": "alice", "project_id": "proj-beta"})
    assert bdec["ok"]

    _, a_tasks = h.route("GET", "/api/tasks?project_id=proj-alpha", None)
    _, b_tasks = h.route("GET", "/api/tasks?project_id=proj-beta", None)
    assert len(a_tasks["tasks"]) == 2
    assert all(t["project_id"] == "proj-alpha" for t in a_tasks["tasks"])
    assert len(b_tasks["tasks"]) == 1
    assert b_tasks["tasks"][0]["project_id"] == "proj-beta"

    _, a_ho = h.route("GET", "/api/handoffs?project_id=proj-alpha", None)
    _, b_ho = h.route("GET", "/api/handoffs?project_id=proj-beta", None)
    assert len(a_ho["handoffs"]) == 2
    assert all(x["project_id"] == "proj-alpha" for x in a_ho["handoffs"])
    assert len(b_ho["handoffs"]) == 1
    assert b_ho["handoffs"][0]["project_id"] == "proj-beta"

    _, a_dec = h.route("GET", "/api/decisions?project_id=proj-alpha", None)
    _, b_dec = h.route("GET", "/api/decisions?project_id=proj-beta", None)
    assert len(a_dec["decisions"]) == 2
    assert all(d["project_id"] == "proj-alpha" for d in a_dec["decisions"])
    assert len(b_dec["decisions"]) == 1
    assert b_dec["decisions"][0]["topic"] == "beta topic"

    _, a_topo = h.route("GET", "/api/topology?project_id=proj-alpha", None)
    _, b_topo = h.route("GET", "/api/topology?project_id=proj-beta", None)
    a_nodes = {n["id"]: n for n in a_topo["nodes"]}
    b_nodes = {n["id"]: n for n in b_topo["nodes"]}
    assert "2 task(s)" in a_nodes["work_tracks"]["duty"]
    assert "1 task(s)" in b_nodes["work_tracks"]["duty"]
    assert "2 decision(s)" in a_nodes["decision_ledger"]["duty"]
    assert "1 decision(s)" in b_nodes["decision_ledger"]["duty"]


def test_chat_dispatch_in_project_tags_task_with_project(tmp_path):
    h = _harness(tmp_path)
    # Ensure the project's tracks are seeded so the chat brain can infer one.
    h.route("GET", "/api/tracks?project_id=proj-alpha", None)
    _, d = h.route("POST", "/api/dispatch", {
        "intent": "alpha build work", "track_id": "track-build",
        "runner": "claude_cli", "branch": "develop",
        "dry_run": True, "project_id": "proj-alpha"})
    assert d["ok"]
    with h.conn() as c:
        task = db.get_task(c, d["task_id"])
    assert task["project_id"] == "proj-alpha"


# ---------------------------------------------------------------------------
# (c) UI structure guards (topology hero on top, board default, no thread rail)
# ---------------------------------------------------------------------------

def test_ui_topology_hero_visible_at_top_on_main_load():
    html = INDEX.read_text(encoding="utf-8")
    # Hero sits before the grid (top of the workspace) and is NOT hidden on main.
    assert html.find('id="topology-hero"') < html.find('id="grid"')
    assert "hero.style.display='none'" not in html
    assert "hero.style.display='none'" not in html.replace(" ", "")
    assert 'id="topo-collapse-btn"' in html
    assert "toggleTopoHero" in html
    assert 'id="topo-tree-btn"' in html and 'id="topo-star-btn"' in html
    assert "heroTopoView" in html


def test_ui_work_tracks_board_enabled_and_visible_by_default():
    html = INDEX.read_text(encoding="utf-8")
    grid_m = re.search(r'<div[^>]*id="grid"[^>]*>', html)
    assert grid_m and "nopanel" not in grid_m.group(0)
    dock = re.search(r'<section[^>]*id="board-dock"[^>]*>', html)
    assert dock, "Work Tracks Board dock missing"
    assert 'id="tab-tracks"' in html
    # Board dock is enabled/expanded by default and sits right above the chat.
    assert 'class="board-dock"' in html
    assert html.find('id="board-dock"') > html.find('id="topology-hero"')
    assert html.find('id="board-dock"') < html.find('class="chat"')


def test_ui_thread_rail_collapsed_and_single_chat_per_project():
    html = INDEX.read_text(encoding="utf-8")
    rail = re.search(r'<aside[^>]*class="rail"[^>]*>', html)
    assert rail and "hidden" in rail.group(0), "thread rail must be hidden by default"
    # restoreThread resolves the canonical thread for (actor, project).
    m = re.search(r"async function restoreThread\(\)\{.*?\n\}", html, re.DOTALL)
    assert m and "/api/threads" in m.group(0)
    assert "project_id:SEL_PROJECT" in m.group(0)
    # Project dropdown switch reloads chat + board + topology.
    pm = re.search(r"sel\.onchange=async\(\)=>\{.*?\};", html, re.DOTALL)
    assert pm
    body = pm.group(0)
    for call in ("refreshPanel()", "restoreThread()", "loadTopologyHero()"):
        assert call in body, f"project switch must call {call}"
    # Decisions + board reload scoped to the selected project.
    mem = re.search(r"async function loadMemoryTab\(\)\{.*?\n\}", html, re.DOTALL)
    assert mem and "scopedUrl('/api/decisions')" in mem.group(0)
