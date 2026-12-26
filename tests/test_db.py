from director import db


def test_schema_tables_created(harness):
    with harness.conn() as c:
        names = {r["name"] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    for t in ("tracks", "sub_tracks", "tasks", "handoffs", "acks", "todos", "cost_ledger"):
        assert t in names


def test_seed_is_idempotent(harness, cfg):
    with harness.conn() as c:
        db.seed_tracks(c, cfg["tracks"])  # second seed
        n = c.execute("SELECT COUNT(*) c FROM tracks").fetchone()["c"]
    assert n == len(cfg["tracks"])


def test_board_rows_match_config(harness, cfg):
    with harness.conn() as c:
        rows = db.board(c)
    assert len(rows) == len(cfg["tracks"])
    assert rows[0]["num_agents"] == 0
    assert "sub_tracks" in rows[0]


def test_task_handoff_cost_lifecycle(harness):
    with harness.conn() as c:
        tid = db.create_task(c, track_id="track-dev-verify", sub_track_id=None,
                             title="t", intent="do x", runner="claude_cli")
        db.record_handoff(c, task_id=tid, runner="claude_cli",
                          summary="done", status="awaiting_ack")
        db.record_cost(c, task_id=tid, runner="claude_cli", category="llm",
                       model="m", cost_usd=1.25)
        task = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        assert task["handoff_id"]
        assert abs(task["cost_usd"] - 1.25) < 1e-9
        roll = db.cost_rollup(c)
        assert abs(roll["total_usd"] - 1.25) < 1e-9
        assert roll["by_category"]["llm"]["cost"] == 1.25


def test_ack_action_sets_acked(harness):
    with harness.conn() as c:
        aid = db.create_ack(c, deliverable="d", proof_link="p")
        db.set_ack_action(c, aid, "ACK")
        row = c.execute("SELECT * FROM acks WHERE id=?", (aid,)).fetchone()
        assert row["acked"] == 1 and row["action"] == "ACK"
        db.set_ack_action(c, aid, "KEEP")
        row = c.execute("SELECT acked FROM acks WHERE id=?", (aid,)).fetchone()
        assert row["acked"] == 0


def test_agent_runs_schema(harness):
    with harness.conn() as c:
        names = {r["name"] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "agent_runs" in names and "agent_events" in names
        cols = {r["name"] for r in c.execute("PRAGMA table_info(agent_runs)").fetchall()}
        for col in ("run_id", "task_id", "track_id", "sub_track_id", "runner_id",
                    "model", "phase", "started_at", "heartbeat_at", "finished_at",
                    "duration_s", "phase_durations_json", "log_bytes", "last_line",
                    "stall_reason", "retry_count", "exit_code", "pr_url", "outcome"):
            assert col in cols
        ev_cols = {r["name"] for r in c.execute("PRAGMA table_info(agent_events)").fetchall()}
        for col in ("id", "run_id", "ts", "kind", "phase", "line", "stream"):
            assert col in ev_cols


def test_active_runs_filter(harness):
    with harness.conn() as c:
        r1 = db.start_run(c, runner_id="bash", model="bash")
        r2 = db.start_run(c, runner_id="bash", model="bash")
        db.finish_run(c, r1, exit_code=0, outcome="done", duration_s=1.0)
        active = [r["run_id"] for r in db.active_runs(c)]
    assert r2 in active and r1 not in active


def test_agent_kpis_shape(harness):
    with harness.conn() as c:
        rid = db.start_run(c, track_id="track-custom-harness",
                           runner_id="bash", model="bash")
        db.set_phase(c, rid, "plan", '{"starting": 1.0, "plan": 2.0}')
        db.finish_run(c, rid, exit_code=0, outcome="done", duration_s=3.0)
        out = db.agent_kpis(c)
    assert set(out) == {"one_shot_by_model", "phase_time_pct", "top_stuck_causes",
                        "retry_waste_ratio", "runs_spend_by_track"}
    assert "bash" in out["one_shot_by_model"]
    assert isinstance(out["phase_time_pct"], dict)
    assert isinstance(out["top_stuck_causes"], list)
    assert isinstance(out["runs_spend_by_track"], list)
