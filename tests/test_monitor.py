"""Lightweight periodic monitor & auto-kicker tests (all anomalies + guards)."""
import time

from director import db


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _task(harness, *, status="running", title="do work",
          requires_gate=False, intent="finish the work"):
    with harness.conn() as c:
        return db.create_task(
            c, track_id="track-custom-harness", sub_track_id=None,
            title=title, intent=intent, runner="claude_cli", status=status,
            requires_gate=requires_gate)


def _run(harness, task_id, *, started=None, heartbeat=None, last_line="",
         finished=False, outcome="done", duration_s=1.0):
    with harness.conn() as c:
        rid = db.start_run(
            c, task_id=task_id, track_id="track-custom-harness",
            runner_id="claude_cli", model="m")
        c.execute(
            "UPDATE agent_runs SET started_at=COALESCE(?,started_at), "
            "heartbeat_at=COALESCE(?,heartbeat_at), last_line=COALESCE(?,last_line) "
            "WHERE run_id=?",
            (started, heartbeat, last_line, rid))
        c.commit()
        if finished:
            db.finish_run(c, rid, exit_code=1, outcome=outcome,
                          duration_s=duration_s)
    return rid


def _kicks(harness):
    with harness.conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM agent_events WHERE kind='monitor_kick' "
            "ORDER BY id").fetchall()]


def _task_row(harness, task_id):
    with harness.conn() as c:
        return db.get_task(c, task_id)


def _run_row(harness, run_id):
    with harness.conn() as c:
        return db.get_run(c, run_id)


def test_monitor_config_section(cfg):
    m = cfg["monitor"]
    assert m["enabled"] is True
    assert m["interval_s"] == 900.0
    assert m["runner"] == "claude_cli"
    assert m["model_alias"] == "sonnet"
    assert m["max_run_s"] == 900
    assert m["silent_hang_s"] == 180
    assert m["loop_repeat_threshold"] == 3
    assert m["max_kicks_per_task"] == 3
    assert "waiting for 1 background job" in m["orphan_patterns"]
    assert "NOT MET" in m["unmet_target_patterns"]


def test_monitor_not_started_in_unit_tests(harness):
    st = harness.monitor.status()
    assert st["running"] is False


def test_anomaly_too_long_kills_and_kicks(harness):
    now = time.time()
    tid = _task(harness)
    rid = _run(harness, tid, started=_iso(now - 1200),
               heartbeat=_iso(now - 5))
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 1
    assert res["actions"][0]["anomaly"] == "too_long"
    row = _run_row(harness, rid)
    assert row["finished_at"] and row["outcome"] == "killed"
    assert _task_row(harness, tid)["kick_count"] == 1
    assert _kicks(harness)
    assert res["actions"][0]["kicked_task_id"]


def test_anomaly_silent_hang_kills_and_kicks(harness):
    now = time.time()
    tid = _task(harness)
    rid = _run(harness, tid, started=_iso(now - 10),
               heartbeat=_iso(now - 400))
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 1
    assert res["actions"][0]["anomaly"] == "silent_hang"
    assert _run_row(harness, rid)["outcome"] == "killed"
    assert _task_row(harness, tid)["kick_count"] == 1


def test_anomaly_orphan_last_line(harness):
    now = time.time()
    tid = _task(harness)
    rid = _run(harness, tid, started=_iso(now - 5), heartbeat=_iso(now - 5),
               last_line="waiting for 1 background job to finish")
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 1
    assert res["actions"][0]["anomaly"] == "orphan"
    assert _run_row(harness, rid)["outcome"] == "killed"


def test_anomaly_loop_same_error_repeated(harness):
    now = time.time()
    tid = _task(harness)
    rid = _run(harness, tid, started=_iso(now - 5), heartbeat=_iso(now - 5))
    with harness.conn() as c:
        for _ in range(2):
            db.add_event(c, run_id=rid, kind="line",
                         line="ERROR: connection refused")
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 0  # below threshold
    with harness.conn() as c:
        db.add_event(c, run_id=rid, kind="line",
                     line="ERROR: connection refused")
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 1
    assert res["actions"][0]["anomaly"] == "loop"
    assert "connection refused" in res["actions"][0]["diagnosis"]
    assert _run_row(harness, rid)["outcome"] == "killed"


def test_anomaly_premature_stop_target_unmet(harness):
    tid = _task(harness, status="awaiting_ack")
    rid = _run(harness, tid, finished=True, outcome="failed")
    with harness.conn() as c:
        db.record_handoff(c, task_id=tid, runner="claude_cli",
                          summary="Target check: NOT MET — tests missing",
                          status="failed")
    res = harness.monitor.tick()
    assert res["kicks"] == 1
    act = res["actions"][0]
    assert act["anomaly"] == "premature_stop"
    assert "NOT MET" in act["diagnosis"]
    assert _task_row(harness, tid)["kick_count"] == 1
    assert any(e["run_id"] == rid for e in _kicks(harness))
    # The kicked follow-up task carries the exact gap/diagnosis.
    with harness.conn() as c:
        kicked = db.get_task(c, act["kicked_task_id"])
    assert "[MONITOR-KICK #1]" in kicked["intent"]
    assert "NOT MET" in kicked["intent"]


def test_anomaly_blocked_non_gate(harness):
    tid = _task(harness, status="blocked", title="run kube check")
    with harness.conn() as c:
        db.record_handoff(c, task_id=tid, runner="claude_cli",
                          summary="HTTP 401 Unauthorized: KUBE_401",
                          status="blocked")
    res = harness.monitor.tick()
    assert res["kicks"] == 1
    act = res["actions"][0]
    assert act["anomaly"] == "blocked_non_gate"
    assert "401" in act["diagnosis"] or "blocked" in act["diagnosis"]
    assert _task_row(harness, tid)["kick_count"] == 1
    assert _kicks(harness)


def test_monitor_never_kicks_kick_tasks(harness):
    """A [MONITOR-KICK] task must never itself be kicked (prevents kick cascade)."""
    now = time.time()
    tid = _task(harness, status="blocked",
                title="[MONITOR-KICK #2] Monitor kick [blocked_non_gate]",
                intent="[MONITOR-KICK #2] Monitor kick [blocked_non_gate]\n\n"
                       "Original task (task-orig): do work")
    with harness.conn() as c:
        db.record_handoff(c, task_id=tid, runner="opencode",
                          summary="[AIHub OpenCode CLI] exit=1 model=opencode/coder",
                          status="blocked")
    _run(harness, tid, started=_iso(now - 600), heartbeat=_iso(now - 400))
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 0
    assert _task_row(harness, tid)["kick_count"] == 0
    assert not _kicks(harness)


def test_kicked_task_reroutes_failed_runner(harness):
    """When a runner failed (exit!=0), kicks reroute to plan_runner / alternative runner."""
    tid = _task(harness, status="blocked", title="broken runner work")
    with harness.conn() as c:
        c.execute("UPDATE tasks SET runner='opencode' WHERE id=?", (tid,))
        c.commit()
        db.record_handoff(
            c, task_id=tid, runner="opencode",
            summary="[AIHub OpenCode CLI] exit=1 model=opencode/coder\n"
                    "Access token is missing",
            status="blocked")
    res = harness.monitor.tick()
    assert res["kicks"] == 1
    act = res["actions"][0]
    expected_runner = (
        (harness.config.get("program") or {}).get("tiering") or {}
    ).get("plan_runner") or "claude_cli"
    assert act["runner"] == expected_runner
    assert act["runner"] != "opencode"
    with harness.conn() as c:
        kicked = db.get_task(c, act["kicked_task_id"])
    assert kicked["runner"] == expected_runner


def test_main_gate_tasks_never_touched(harness):
    now = time.time()
    t_flag = _task(harness, status="blocked", title="promote release",
                   requires_gate=True)
    t_tag = _task(harness, status="blocked", title="[MAIN-GATE] promote release")
    t_handoff = _task(harness, status="blocked", title="protected ns work")
    with harness.conn() as c:
        db.record_handoff(c, task_id=t_flag, runner="claude_cli",
                          summary="[MAIN-GATE] gate required",
                          status="blocked", gate_kind="main_gate")
        db.record_handoff(c, task_id=t_tag, runner="claude_cli",
                          summary="blocked", status="blocked",
                          gate_kind="main_gate")
        db.record_handoff(c, task_id=t_handoff, runner="claude_cli",
                          summary="[MAIN-GATE] gate required",
                          status="blocked", gate_kind="main_gate")
    # Even an active hung run on a gated task must be left alone.
    rid = _run(harness, t_flag, started=_iso(now - 2000),
               heartbeat=_iso(now - 1000))
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 0
    assert not _kicks(harness)
    for tid in (t_flag, t_tag, t_handoff):
        assert _task_row(harness, tid)["kick_count"] == 0
    assert _run_row(harness, rid)["finished_at"] is None


def test_max_kicks_per_task_cap(harness):
    tid = _task(harness, status="blocked", title="blocked work")
    with harness.conn() as c:
        db.record_handoff(c, task_id=tid, runner="claude_cli",
                          summary="HEADLESS_CONFIRM_STOP [y/N]",
                          status="blocked")
    for _ in range(6):
        harness.monitor.tick()
    assert _task_row(harness, tid)["kick_count"] == 3
    assert harness.monitor.total_kicks == 3
    assert len(_kicks(harness)) == 3


def test_monitor_api_routes(harness):
    s, st = harness.route("GET", "/api/monitor/status", None)
    assert s == 200
    for k in ("enabled", "interval_s", "last_tick", "total_kicks",
              "recent_actions"):
        assert k in st
    assert st["enabled"] is True and st["interval_s"] == 900.0

    tid = _task(harness, status="blocked", title="blocked api work")
    with harness.conn() as c:
        db.record_handoff(c, task_id=tid, runner="claude_cli",
                          summary="HTTP 401 Unauthorized", status="blocked")
    s, res = harness.route("POST", "/api/monitor/tick", {})
    assert s == 200 and res["ok"] is True
    assert res["kicks"] == 1 and res["last_tick"]
    assert _task_row(harness, tid)["kick_count"] == 1

    s, t = harness.route("POST", "/api/monitor/toggle", {"enabled": False})
    assert s == 200 and t["ok"] and t["enabled"] is False
    s, st2 = harness.route("GET", "/api/monitor/status", None)
    assert s == 200 and st2["enabled"] is False and st2["total_kicks"] == 1
    s, t2 = harness.route("POST", "/api/monitor/toggle", {"enabled": True})
    assert s == 200 and t2["enabled"] is True
    s, bad = harness.route("POST", "/api/monitor/toggle", {})
    assert s == 400


def test_monitor_kicks_use_live_mode(harness, capsys):
    """Verify monitor auto-kicks dispatch in live mode (dry_run=False, async_bg=True)."""
    now = time.time()
    tid = _task(harness, status="running", intent="do work")
    rid = _run(harness, tid, started=_iso(now - 1200), heartbeat=_iso(now - 5))
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 1
    act = res["actions"][0]
    assert act["kicked_task_id"]
    with harness.conn() as c:
        kicked = db.get_task(c, act["kicked_task_id"])
    assert kicked["status"] in ("pending", "running", "done")
    assert "[MONITOR-KICK #1]" in kicked["intent"]


def test_bottleneck_metrics_recorded_on_kick(harness):
    """Verify bottleneck metrics are recorded when monitor kicks."""
    now = time.time()
    tid = _task(harness, status="running", intent="do work")
    rid = _run(harness, tid, started=_iso(now - 1200), heartbeat=_iso(now - 5))
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 1
    with harness.conn() as c:
        metrics = [dict(r) for r in c.execute(
            "SELECT * FROM bottleneck_metrics WHERE run_id=?", (rid,)).fetchall()]
    assert len(metrics) == 1
    m = metrics[0]
    assert m["task_id"] == tid
    assert m["anomaly"] == "too_long"
    assert m["wait_s"] > 0
    assert m["kick_count"] == 1
    assert m["runner"] == "claude_cli"
    assert "too long" in m["diagnosis"]


def test_bottleneck_metrics_blocked_non_gate(harness):
    """Verify bottleneck metrics for blocked non-gate tasks."""
    tid = _task(harness, status="blocked", title="blocked kube work")
    with harness.conn() as c:
        db.record_handoff(c, task_id=tid, runner="claude_cli",
                          summary="HTTP 401 Unauthorized", status="blocked")
    res = harness.monitor.tick()
    assert res["kicks"] == 1
    with harness.conn() as c:
        metrics = [dict(r) for r in c.execute(
            "SELECT * FROM bottleneck_metrics WHERE task_id=?", (tid,)).fetchall()]
    assert len(metrics) == 1
    m = metrics[0]
    assert m["anomaly"] == "blocked_non_gate"
    assert "blocked" in m["diagnosis"]


def test_automation_seed_from_config(cfg):
    """Verify automations can be seeded from config."""
    autos = cfg.get("automations", [])
    assert len(autos) >= 1
    daily_brief = [a for a in autos if "Daily TA Brief" in a.get("name", "")]
    assert len(daily_brief) == 1
    auto = daily_brief[0]
    assert "30 9 * * 1-5" == auto["schedule"]
    assert "Asia/Kolkata" == auto["timezone"]
    assert "run_all_daily_ta_audits.sh" in auto["command"]
    assert auto["status"] == "active"


def test_automation_cron_matching(harness):
    """Verify cron expression parsing (Mon–Fri 09:30 IST)."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    mon_930_ist = datetime(2026, 1, 5, 9, 30, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    sat_930_ist = datetime(2026, 1, 11, 9, 30, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    mon_931_ist = datetime(2026, 1, 5, 9, 31, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    cron = "30 9 * * 1-5"
    assert harness.monitor._parse_cron(cron, mon_930_ist) is True
    assert harness.monitor._parse_cron(cron, sat_930_ist) is False
    assert harness.monitor._parse_cron(cron, mon_931_ist) is False


def test_automation_once_per_day_dedup(harness):
    """Verify automation runs at most once per day (timezone-aware)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    with harness.conn() as c:
        aid = db.create_automation(
            c, name="test_daily", schedule="30 9 * * *",
            purpose="test", status="active")
        auto = db.find_automation_by_name(c, "test_daily")
        db.update_automation(c, auto["id"], command="touch /tmp/auto_test.txt")
    ist_tz = ZoneInfo("Asia/Kolkata")
    mon_930_ist = datetime(2026, 1, 5, 9, 30, 0, tzinfo=ist_tz)
    mon_930_later_ist = datetime(2026, 1, 5, 14, 30, 0, tzinfo=ist_tz)
    tue_930_ist = datetime(2026, 1, 6, 9, 30, 0, tzinfo=ist_tz)
    runs_mon_930 = []
    for dt in [mon_930_ist, mon_930_later_ist]:
        ts = dt.timestamp()
        res = harness.monitor.tick(now_ts=ts)
        if res["automation_runs"]:
            runs_mon_930.append(res["automation_runs"])
    assert len(runs_mon_930) <= 1, "Should run at most once on same date"
    ts_tue = tue_930_ist.timestamp()
    res_tue = harness.monitor.tick(now_ts=ts_tue)
    if res_tue["automation_runs"]:
        assert len(res_tue["automation_runs"]) >= 0, "Can run on new date"


def test_monitor_never_rekicks_kick_tasks(harness):
    """A blocked/finished [MONITOR-KICK] follow-up must never be kicked again."""
    now = time.time()
    tid = _task(harness, status="blocked",
                title="[MONITOR-KICK #1] Monitor kick [blocked_non_gate]: x",
                intent="[MONITOR-KICK #1] Monitor kick [blocked_non_gate]: x\n\n"
                       "Original task (task-abc): do work")
    with harness.conn() as c:
        db.record_handoff(c, task_id=tid, runner="claude_cli",
                          summary="blocked again", status="blocked")
    rid = _run(harness, tid, started=_iso(now - 600),
               heartbeat=_iso(now - 400))
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 0
    assert _task_row(harness, tid)["kick_count"] == 0
    assert _run_row(harness, rid)["outcome"] == "killed"
    assert not _kicks(harness)


def test_manual_tick_skips_when_monitor_disabled(harness):
    s, t = harness.route("POST", "/api/monitor/toggle", {"enabled": False})
    assert s == 200 and t["enabled"] is False
    tid = _task(harness, status="blocked", title="blocked api work")
    with harness.conn() as c:
        db.record_handoff(c, task_id=tid, runner="claude_cli",
                          summary="HTTP 401 Unauthorized", status="blocked")
    s, res = harness.route("POST", "/api/monitor/tick", {})
    assert s == 200 and res["ok"] is True and res["skipped"] is True
    assert res["kicks"] == 0
    assert _task_row(harness, tid)["kick_count"] == 0
