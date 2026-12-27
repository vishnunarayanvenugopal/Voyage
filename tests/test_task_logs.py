"""Unit tests for GET /api/tasks/<task_id>/logs (live streaming task logs)."""
import json
from pathlib import Path

from director import db
from director.app import Harness


def _harness(tmp_path):
    return Harness(db_path=str(tmp_path / "test.db"))


def _make_task(h, *, status="running", runner="opencode"):
    with h.conn() as c:
        return db.create_task(
            c, track_id="track-x", sub_track_id=None,
            title="Stream logs task", intent="stream logs",
            runner=runner, status=status)


def test_task_logs_formats_events_human_readable(tmp_path):
    h = _harness(tmp_path)
    tid = _make_task(h)
    with h.conn() as c:
        rid = db.start_run(c, task_id=tid, track_id="track-x",
                           runner_id="claude_cli", model="haiku",
                           phase="starting")
        db.add_event(c, run_id=rid, kind="start",
                     line="claude_cli (haiku) started")
        db.add_event(c, run_id=rid, kind="phase", phase="plan",
                     line="phase -> plan")
        noise = {"type": "system", "subtype": "thinking_tokens",
                 "estimated_tokens": 418}
        db.add_event(c, run_id=rid, kind="line",
                     line=json.dumps(noise), stream="stdout")
        tool_event = {
            "type": "assistant",
            "message": {"content": [
                {"type": "text", "text": "Checking repo status"},
                {"type": "tool_use", "name": "Bash",
                 "input": {"command": "git status --short"}},
            ]},
        }
        db.add_event(c, run_id=rid, kind="line",
                     line=json.dumps(tool_event), stream="stdout")
        db.add_event(c, run_id=rid, kind="line", line="plain log line")
        db.heartbeat(c, rid, last_line="Checking repo status")
        db.finish_run(c, rid, exit_code=0, outcome="done", duration_s=12.5)
        db.add_event(c, run_id=rid, kind="finish",
                     line="exit=0 outcome=done")
        db.update_task(c, tid, status="done")

    code, body = h.route("GET", f"/api/tasks/{tid}/logs", None)
    assert code == 200
    assert body["ok"] is True
    assert body["task_id"] == tid
    assert body["status"] == "done"
    assert body["terminal"] is True
    assert body["running"] is False
    assert body["model"] == "haiku"
    assert body["duration_s"] == 12.5
    assert body["last_line"] == "Checking repo status"

    texts = [ln["text"] for ln in body["lines"]]
    assert "phase -> plan" in texts
    assert "Checking repo status" in texts
    assert any("Bash: git status --short" in t for t in texts)
    assert "plain log line" in texts
    assert any(t.startswith("finish:") for t in texts)
    # No raw JSON blobs and no boilerplate thinking-token noise.
    for t in texts:
        assert not t.strip().startswith(("{", "["))
        assert '"type"' not in t
    assert not any("thinking_tokens" in t for t in texts)


def test_task_logs_running_task_keeps_polling_signal(tmp_path):
    h = _harness(tmp_path)
    tid = _make_task(h, status="running")
    with h.conn() as c:
        rid = db.start_run(c, task_id=tid, track_id="track-x",
                           runner_id="opencode", model="opencode/coder")
        db.add_event(c, run_id=rid, kind="line",
                     line="shell: echo hello", stream="stdout")

    code, body = h.route("GET", f"/api/tasks/{tid}/logs", None)
    assert code == 200
    assert body["status"] == "running"
    assert body["running"] is True
    assert body["terminal"] is False
    assert body["model"] == "opencode/coder"
    assert any("shell: echo hello" in ln["text"] for ln in body["lines"])


def test_task_logs_without_run_returns_empty_lines(tmp_path):
    h = _harness(tmp_path)
    tid = _make_task(h, status="pending")
    code, body = h.route("GET", f"/api/tasks/{tid}/logs", None)
    assert code == 200
    assert body["lines"] == []
    assert body["status"] == "pending"
    assert body["running"] is True


def test_task_logs_unknown_task_404(tmp_path):
    h = _harness(tmp_path)
    code, body = h.route("GET", "/api/tasks/task-does-not-exist/logs", None)
    assert code == 404
    assert "error" in body


def test_ui_has_live_logs_button_and_polling():
    index = (Path(__file__).resolve().parent.parent
             / "director" / "static" / "index.html")
    html = index.read_text()
    assert "Live Logs" in html
    assert "/api/tasks/" in html
    assert "/logs" in html
    assert "setInterval(()=>fetchTaskLogs(taskId),2000)" in html
