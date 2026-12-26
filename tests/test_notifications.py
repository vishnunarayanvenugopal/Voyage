"""Test task completion notifications: once per task, with chat msg + OS notify."""
import os
from unittest.mock import patch, MagicMock
from director import db, notify


def test_notification_helpers_added_to_db(harness):
    """Verify db schema includes notified_at column."""
    with harness.conn() as c:
        cols = {r["name"] for r in c.execute(
            "PRAGMA table_info(tasks)").fetchall()}
    assert "notified_at" in cols


def test_mark_task_notified(harness):
    """Test marking a task as notified."""
    with harness.conn() as c:
        tid = db.create_task(c, track_id="track-dev-verify", sub_track_id=None,
                            title="test", intent="do x", runner="claude_cli")
        assert not db.is_task_notified(c, tid)
        db.mark_task_notified(c, tid)
        assert db.is_task_notified(c, tid)


def test_notification_fires_once_per_task(harness):
    """Verify notify_task_completion notifies only once."""
    with harness.conn() as c:
        tid = db.create_task(c, track_id="track-dev-verify", sub_track_id=None,
                            title="test", intent="do x", runner="claude_cli")
        thid = db.create_thread(c, title="thread1")
    with patch("director.notify._should_notify_os", return_value=True):
        with patch("subprocess.run") as mock_run:
            with harness.conn() as c:
                result1 = notify.notify_task_completion(c, tid, thread_id=thid,
                                                       status="done")
                assert result1 is True
            with harness.conn() as c:
                result2 = notify.notify_task_completion(c, tid, thread_id=thid,
                                                       status="done")
                assert result2 is False
            assert mock_run.call_count == 1


def test_notification_adds_chat_message(harness):
    """Verify notification adds message to chat thread."""
    with harness.conn() as c:
        tid = db.create_task(c, track_id="track-dev-verify", sub_track_id=None,
                            title="Deploy frontend", intent="do x", runner="claude_cli")
        thid = db.create_thread(c, title="thread1")
    with patch("subprocess.run"):
        with harness.conn() as c:
            notify.notify_task_completion(c, tid, thread_id=thid, status="done")
        with harness.conn() as c:
            msgs = db.get_messages(c, thid)
    assert len(msgs) == 1
    assert msgs[0]["role"] == "assistant"
    assert "Deploy frontend" in msgs[0]["content"]
    assert "done" in msgs[0]["content"]


def test_notification_os_alert_respects_disable_flag(harness):
    """Verify OS notification disabled in test/headless mode."""
    with harness.conn() as c:
        tid = db.create_task(c, track_id="track-dev-verify", sub_track_id=None,
                            title="test", intent="do x", runner="claude_cli")
        thid = db.create_thread(c, title="thread1")
    # Simulate pytest env
    with patch.dict(os.environ, {"PYTEST_CURRENT_TEST": "test_something"}):
        with patch("subprocess.run") as mock_run:
            with harness.conn() as c:
                notify.notify_task_completion(c, tid, thread_id=thid)
            # No OS notification in test env
            assert mock_run.call_count == 0
    # Verify message still added
    with harness.conn() as c:
        msgs = db.get_messages(c, thid)
    assert len(msgs) == 1


def test_notification_without_thread_id(harness):
    """Verify notification works without thread_id (OS only)."""
    with harness.conn() as c:
        tid = db.create_task(c, track_id="track-dev-verify", sub_track_id=None,
                            title="test", intent="do x", runner="claude_cli")
    with patch("subprocess.run"):
        with harness.conn() as c:
            result = notify.notify_task_completion(c, tid, thread_id=None,
                                                  status="awaiting_ack")
        assert result is True
        assert db.is_task_notified(c, tid)


def test_notification_ignores_missing_task(harness):
    """Verify notification silently ignores missing task."""
    with harness.conn() as c:
        result = notify.notify_task_completion(c, "nonexistent-task-id")
    assert result is False


def test_monitor_notifies_finished_tasks(harness):
    """Verify monitor sweep notifies completed tasks."""
    from director.app import Harness
    with harness.conn() as c:
        track_id = "track-dev-verify"
        tid = db.create_task(c, track_id=track_id, sub_track_id=None,
                            title="monitor-test", intent="work", runner="claude_cli",
                            status="done")
    # Simulate monitor tick
    with patch.object(notify, "notify_task_completion") as mock_notify:
        result = harness.monitor.tick()
    # Monitor should have called notify for the done task
    assert mock_notify.called


def test_all_completion_states_trigger_notification(harness):
    """Verify done/awaiting_ack/blocked all trigger notifications."""
    statuses = ["done", "awaiting_ack", "blocked"]
    for status in statuses:
        with harness.conn() as c:
            tid = db.create_task(c, track_id="track-dev-verify", sub_track_id=None,
                                title=f"test-{status}", intent="do x",
                                runner="claude_cli", status=status)
            thid = db.create_thread(c)
        with patch("subprocess.run"):
            with harness.conn() as c:
                result = notify.notify_task_completion(c, tid, thread_id=thid,
                                                      status=status)
            assert result is True
            assert f"test-{status}" in [
                m["content"] for m in db.get_messages(harness.conn(), thid)
                if m["role"] == "assistant"
            ][0]
