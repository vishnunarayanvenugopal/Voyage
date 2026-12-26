"""Strict multi-person / multi-project isolation across DAOs + context loader."""
import pytest

from director import db
from director.app import Harness
from director import context_loader


def _alpha(db_path):
    return Harness(db_path=str(db_path), person_id="alice", project_id="proj-alpha")


def _beta(db_path):
    return Harness(db_path=str(db_path), person_id="bob", project_id="proj-beta")


def test_cross_project_rows_isolated_same_db(tmp_path):
    shared = tmp_path / "shared.db"
    ha = _alpha(shared)
    hb = _beta(shared)   # same physical DB, different scope
    ha.dispatch(intent="build alpha", track_id="track-build", runner="claude_cli",
                branch="develop")
    hb.dispatch(intent="ingest beta", track_id="track-ingest", runner="claude_cli",
                branch="develop")
    with ha.conn() as c:
        a_tasks = db.list_tasks(c, scope=ha.scope)
        b_tasks = db.list_tasks(c, scope=hb.scope)
    assert len(a_tasks) == 1 and a_tasks[0]["project_id"] == "proj-alpha"
    assert len(b_tasks) == 1 and b_tasks[0]["project_id"] == "proj-beta"
    assert a_tasks[0]["id"] != b_tasks[0]["id"]


def test_board_scoped_to_active_project(tmp_path):
    shared = tmp_path / "shared.db"
    ha = _alpha(shared)
    _beta(shared)
    _, body = ha.route("GET", "/api/tracks", None)
    names = {t["name"] for t in body["tracks"]}
    assert names == {"Alpha Build", "Alpha Review"}   # no Beta tracks leak in


def test_cross_person_db_paths_isolated(tmp_path):
    ha = _alpha(tmp_path / "alice.db")
    hb = _beta(tmp_path / "bob.db")
    ha.dispatch(intent="build alpha", track_id="track-build", runner="claude_cli",
                branch="develop")
    # bob's db never sees alice's row — different path entirely
    with hb.conn() as c:
        assert db.list_tasks(c, scope=hb.scope) == []
        assert db.list_tasks(c) == []  # unfiltered: still empty


def test_context_loader_excludes_other_project(tmp_path):
    shared = tmp_path / "shared.db"
    ha = _alpha(shared)
    hb = _beta(shared)
    ha.dispatch(intent="alpha-build-task", track_id="track-build", runner="claude_cli",
                branch="develop")
    hb.dispatch(intent="beta-ingest-task", track_id="track-ingest", runner="claude_cli",
                branch="develop")
    ctx = context_loader.assemble(ha, "status of alpha build", recent_turns=[])
    assert "alpha-build-task" in ctx.text
    assert "beta-ingest-task" not in ctx.text


def test_context_loader_refuses_foreign_row(tmp_path, monkeypatch):
    ha = _alpha(tmp_path / "alice.db")
    foreign = {"id": "task-x", "track_id": "track-build", "title": "leak",
               "status": "running", "project_id": "proj-evil"}
    monkeypatch.setattr(db, "list_tasks", lambda c, scope=None: [foreign])
    with pytest.raises(ValueError, match="cross-project leak"):
        context_loader.assemble(ha, "status of alpha build", recent_turns=[])


def test_cred_scope_enforced_on_dispatch(tmp_path):
    # proj_runner's cred_ref is scoped to alice/proj-alpha; bob may not use it.
    hb = _beta(tmp_path / "bob.db")
    # bob's own proj_runner ref is bob/proj-beta — allowed
    out = hb.dispatch(intent="use runner", track_id="track-ingest",
                      runner="proj_runner", branch="develop")
    assert out.get("ok")
