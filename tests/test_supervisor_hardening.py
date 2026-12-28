"""Closed-loop supervisor & anti-zombie hardening tests (hermetic)."""
import os
import time

from director import db


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _task(harness, *, status="running", title="do work", intent="finish work",
          person_id=None, project_id=None):
    with harness.conn() as c:
        return db.create_task(
            c, track_id="track-custom-harness", sub_track_id=None,
            title=title, intent=intent, runner="claude_cli", status=status,
            person_id=person_id, project_id=project_id)


def _run(harness, task_id, *, started=None, heartbeat=None, last_line="",
         finished=False, outcome="done", runner_id="claude_cli"):
    with harness.conn() as c:
        rid = db.start_run(
            c, task_id=task_id, track_id="track-custom-harness",
            runner_id=runner_id, model="m")
        c.execute(
            "UPDATE agent_runs SET started_at=COALESCE(?,started_at), "
            "heartbeat_at=COALESCE(?,heartbeat_at), last_line=COALESCE(?,last_line) "
            "WHERE run_id=?",
            (started, heartbeat, last_line, rid))
        c.commit()
        if finished:
            db.finish_run(c, rid, exit_code=1, outcome=outcome, duration_s=1.0)
    return rid


def _run_row(harness, run_id):
    with harness.conn() as c:
        return db.get_run(c, run_id)


def _task_row(harness, task_id):
    with harness.conn() as c:
        return db.get_task(c, task_id)


def test_orphan_reconciliation(harness):
    now = time.time()
    tid = _task(harness)
    rid = _run(harness, tid, started=_iso(now - 120), heartbeat=_iso(now - 5))
    # Hermetic mode skips reconciliation unless explicitly enforced.
    assert harness.monitor.reconcile_orphans(now_ts=now) == []
    assert _run_row(harness, rid)["finished_at"] is None
    # Enforced reconciliation reaps runs with no live handle.
    reaped = harness.monitor.reconcile_orphans(now_ts=now,
                                               enforce_in_tests=True)
    assert rid in reaped
    row = _run_row(harness, rid)
    assert row["finished_at"] and row["outcome"] == "interrupted"
    # Runs with a live handle or within grace period stay active.
    live_rid = _run(harness, tid, started=_iso(now - 120),
                    heartbeat=_iso(now - 5))
    harness.live_runs[live_rid] = object()
    young_rid = _run(harness, tid, started=_iso(now - 5),
                     heartbeat=_iso(now - 5))
    reaped2 = harness.monitor.reconcile_orphans(now_ts=now,
                                                enforce_in_tests=True)
    assert live_rid not in reaped2 and young_rid not in reaped2
    assert _run_row(harness, live_rid)["finished_at"] is None
    assert _run_row(harness, young_rid)["finished_at"] is None


def test_orphan_reconciliation_closes_dangling_task(harness):
    now = time.time()
    tid = _task(harness, status="running", title="crashed worker")
    rid = _run(harness, tid, started=_iso(now - 500), heartbeat=_iso(now - 490))
    assert harness.monitor.reconcile_orphans(now_ts=now,
                                             enforce_in_tests=True) == [rid]
    task = _task_row(harness, tid)
    assert task["status"] == "blocked"
    assert task["handoff_id"]
    assert "interrupted" in (task["whats_done"] or "").lower()
    assert "retry/reroute" in (task["whats_next"] or "").lower()
    # A task with a live handle is never closed.
    live_tid = _task(harness, status="running", title="live worker")
    live_rid = _run(harness, live_tid, started=_iso(now - 500),
                    heartbeat=_iso(now - 490))
    harness.live_runs[live_rid] = object()
    assert harness.monitor.reconcile_orphans(now_ts=now,
                                             enforce_in_tests=True) == []
    assert _task_row(harness, live_tid)["status"] == "running"
    # A task already dangling from an earlier reconcile is swept on boot too.
    dangling_tid = _task(harness, status="running", title="already dangling")
    _run(harness, dangling_tid, started=_iso(now - 500),
         heartbeat=_iso(now - 490), finished=True, outcome="interrupted")
    with harness.conn() as c:
        c.execute("UPDATE tasks SET updated_at=? WHERE id=?",
                  (_iso(now - 400), dangling_tid))
        c.commit()
    harness.monitor.reconcile_orphans(now_ts=now, enforce_in_tests=True)
    assert _task_row(harness, dangling_tid)["status"] == "blocked"


def test_host_load_circuit_breaker(harness, monkeypatch):
    monkeypatch.delenv("CAPTAIN_DISABLE_LIVE", raising=False)
    m = harness.monitor
    m.max_concurrent_workers = 2
    m.max_load_per_cpu = 2.5
    monkeypatch.setattr(os, "getloadavg",
                        lambda: (9999.0, 9999.0, 9999.0))
    assert m._can_kick() is False
    assert m.status()["load_paused"] is True
    monkeypatch.setattr(os, "getloadavg", lambda: (0.1, 0.1, 0.1))
    assert m._can_kick() is True
    assert m.status()["load_paused"] is False


def test_stale_blocked_task_skipped(harness):
    now = time.time()
    stale = _task(harness, status="blocked", title="stale blocked work")
    with harness.conn() as c:
        db.record_handoff(c, task_id=stale, runner="claude_cli",
                          summary="HTTP 401 Unauthorized", status="blocked")
        old_ts = _iso(now - 5000)
        c.execute("UPDATE tasks SET updated_at=?, created_at=? WHERE id=?",
                  (old_ts, old_ts, stale))
        c.commit()
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 0
    assert _task_row(harness, stale)["kick_count"] == 0
    # A fresh blocked task is still auto-kicked.
    fresh = _task(harness, status="blocked", title="fresh blocked work")
    with harness.conn() as c:
        db.record_handoff(c, task_id=fresh, runner="claude_cli",
                          summary="HTTP 401 Unauthorized", status="blocked")
    res2 = harness.monitor.tick(now_ts=time.time())
    assert res2["kicks"] == 1
    assert res2["actions"][0]["task_id"] == fresh


def test_quota_cooldown_and_dispatch_reroute(harness):
    now = time.time()
    tid = _task(harness, status="awaiting_ack")
    rid = _run(harness, tid, finished=True, outcome="failed",
               runner_id="opencode")
    with harness.conn() as c:
        db.record_handoff(c, task_id=tid, runner="opencode",
                          summary="Rate limit reached for this runner",
                          status="failed")
    harness.monitor.tick(now_ts=now)
    st = harness.monitor.status()
    assert "opencode" in st["runner_cooldowns"]
    assert st["runner_cooldowns"]["opencode"] > now
    out = harness.dispatch(
        intent="reroute check work", track_id="track-custom-harness",
        runner="opencode", branch="develop", mode="live")
    assert out["ok"]
    with harness.conn() as c:
        task = db.get_task(c, out["task_id"])
        reroutes = [dict(r) for r in c.execute(
            "SELECT * FROM agent_events WHERE kind='reroute'").fetchall()]
    assert task["runner"] != "opencode"
    assert task["runner"] == "aihub"
    assert any("opencode" in (r["line"] or "") and "aihub" in (r["line"] or "")
               for r in reroutes)


def test_milestone_progress_pulse_to_canonical_thread(harness):
    now = time.time()
    tid = _task(harness, title="Harden supervisor",
                person_id="member-a", project_id="proj-alpha")
    rid = _run(harness, tid, started=_iso(now - 600),
               heartbeat=_iso(now - 5),
               last_line='{"type": "tool", "raw": true}')
    with harness.conn() as c:
        db.add_event(c, run_id=rid, kind="line",
                     line='{"raw": "json_payload"}')
        db.add_event(c, run_id=rid, kind="line",
                     line="Running hardening tests in phase 2")
        db.set_phase(c, rid, "testing")
    res = harness.monitor.tick(now_ts=now)
    assert len(res["pulses"]) == 1
    with harness.conn() as c:
        thread_id = db.get_or_create_project_thread(
            c, "member-a", "proj-alpha")
        msgs = db.get_messages(c, thread_id)
    pulses = [m for m in msgs if "Milestone Pulse" in (m["content"] or "")]
    assert pulses
    content = pulses[-1]["content"]
    assert "Harden supervisor" in content
    assert "testing" in content
    assert "Running hardening tests in phase 2" in content
    assert "json_payload" not in content
    assert '{"' not in content
    # No duplicate pulse within the same interval.
    res2 = harness.monitor.tick(now_ts=now)
    assert res2["pulses"] == []


def test_course_correction_block_in_kicked_intent(harness):
    now = time.time()
    tid = _task(harness, intent="do original work")
    rid = _run(harness, tid, started=_iso(now - 1200),
               heartbeat=_iso(now - 5))
    with harness.conn() as c:
        db.add_event(c, run_id=rid, kind="line",
                     line="ERROR: migration checksum mismatch")
        db.add_event(c, run_id=rid, kind="line",
                     line="FAIL: deliverable missing tests")
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 1
    with harness.conn() as c:
        kicked = db.get_task(c, res["actions"][0]["kicked_task_id"])
    intent = kicked["intent"]
    assert "[COURSE-CORRECTION]" in intent
    assert "too_long" in intent
    assert "migration checksum mismatch" in intent
    assert "FAIL: deliverable missing tests" in intent
    assert "Do not repeat the failing approach" in intent
    assert "verify deliverables" in intent.lower()
    assert "[MONITOR-KICK #1]" in intent
    assert "do original work" in intent
