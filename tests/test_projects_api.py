"""Tests for GET /api/projects and project-scoped track/task/thread/handoff queries."""
import pytest
from director.app import Harness
from director import db


@pytest.fixture
def harness(tmp_path):
    return Harness(db_path=str(tmp_path / "test.db"))


def test_get_projects_returns_list(harness):
    s, body = harness.route("GET", "/api/projects", None)
    assert s == 200
    assert body["ok"] is True
    projects = body["projects"]
    assert isinstance(projects, list)
    # program.yaml defines at least the default project
    ids = [p["id"] for p in projects]
    assert "default" in ids


def test_get_projects_has_required_fields(harness):
    _, body = harness.route("GET", "/api/projects", None)
    for p in body["projects"]:
        assert "id" in p
        assert "name" in p


def test_project_scope_tracks(harness, tmp_path):
    # Seed a track under project-X
    with harness.conn() as c:
        db.init_db(c)
        tid = db.create_track(c, name="Proj-X Track", description="",
                              sub_tracks=[], project_id="project-x")

    s, body = harness.route("GET", "/api/tracks?project_id=project-x", None)
    assert s == 200
    ids = [t["id"] for t in body["tracks"]]
    assert tid in ids

    # Other project sees different tracks
    _, body2 = harness.route("GET", "/api/tracks?project_id=project-y", None)
    ids2 = [t["id"] for t in body2["tracks"]]
    assert tid not in ids2


def test_project_scope_tasks(harness, tmp_path):
    with harness.conn() as c:
        db.init_db(c)
        track_id = db.create_track(c, name="T", description="", sub_tracks=[],
                                   project_id="project-a")
        task_id = db.create_task(c, track_id=track_id, sub_track_id=None,
                                 title="Task A", intent="x", runner="bash",
                                 status="running", project_id="project-a")

    s, body = harness.route("GET", "/api/tasks?project_id=project-a", None)
    assert s == 200
    ids = [t["id"] for t in body["tasks"]]
    assert task_id in ids

    _, body2 = harness.route("GET", "/api/tasks?project_id=project-b", None)
    ids2 = [t["id"] for t in body2["tasks"]]
    assert task_id not in ids2


def test_project_scope_threads(harness, tmp_path):
    with harness.conn() as c:
        db.init_db(c)
        t1 = db.create_thread(c, title="Thread A", project_id="project-a")
        t2 = db.create_thread(c, title="Thread B", project_id="project-b")

    _, r1 = harness.route("GET", "/api/threads?project_id=project-a", None)
    ids1 = [t["id"] for t in r1["threads"]]
    assert t1 in ids1
    assert t2 not in ids1

    _, r2 = harness.route("GET", "/api/threads?project_id=project-b", None)
    ids2 = [t["id"] for t in r2["threads"]]
    assert t2 in ids2
    assert t1 not in ids2


def test_no_project_scope_returns_all(harness, tmp_path):
    with harness.conn() as c:
        db.init_db(c)
        t1 = db.create_thread(c, title="Thread A", project_id="project-a")
        t2 = db.create_thread(c, title="Thread B", project_id="project-b")

    _, r = harness.route("GET", "/api/threads", None)
    ids = [t["id"] for t in r["threads"]]
    assert t1 in ids
    assert t2 in ids
