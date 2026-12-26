"""Agent telemetry: stall classifier, DB sink lifecycle, KPI aggregation."""
import json

from director import db, telemetry
from director.runners import RunHandle
from director.telemetry import (DEFAULT_STALL, classify_stall, DBSink,
                                summarize_line)


def test_classify_stall_kube401():
    assert classify_stall("HTTP 401 Unauthorized", 0, None, DEFAULT_STALL, 180) == "KUBE_401"
    assert classify_stall("error: Forbidden", 0, None, DEFAULT_STALL, 180) == "KUBE_401"


def test_classify_stall_macos_tcc():
    assert classify_stall("osascript requests accessibility access", 0, None,
                          DEFAULT_STALL, 180) == "MACOS_TCC_HANG"


def test_classify_stall_headless_confirm():
    assert classify_stall("Continue? [y/N]", 0, None, DEFAULT_STALL, 180) == "HEADLESS_CONFIRM_STOP"


def test_classify_stall_silent_hang():
    assert classify_stall("", 200, None, DEFAULT_STALL, 180) == "SILENT_HANG_180S"
    assert classify_stall("ok", 10, None, DEFAULT_STALL, 180) is None


def test_classify_stall_policy_block():
    assert classify_stall("blocked by policy: command-shim required", 0, None,
                          DEFAULT_STALL, 180) == "POLICY_BLOCK"


def test_classify_stall_ignores_json_tool_payload():
    # Successful tool-use payload quoting code/files with 401/forbidden text
    # must not be misclassified as a real auth failure.
    payload = {
        "type": "tool_use",
        "part": {
            "type": "tool", "tool": "shell",
            "state": {
                "status": "completed",
                "input": {"command": "grep -n '401\\|forbidden' file.go"},
                "output": "line 401: Forbidden stage token\n4012 other /401/path",
                "metadata": {"metadata": {"exit": 0}},
            },
        },
    }
    assert classify_stall(json.dumps(payload), 0, None, DEFAULT_STALL, 180) is None


def test_classify_stall_matches_json_text_and_error_output():
    text_evt = {"type": "text", "part": {"type": "text",
                                         "text": "error: HTTP 401 Unauthorized"}}
    assert classify_stall(json.dumps(text_evt), 0, None,
                          DEFAULT_STALL, 180) == "KUBE_401"
    err_evt = {
        "type": "tool_use",
        "part": {
            "type": "tool", "tool": "shell",
            "state": {"status": "error", "output": "Unauthorized: token expired",
                      "metadata": {"metadata": {"exit": 1}}},
        },
    }
    assert classify_stall(json.dumps(err_evt), 0, None,
                          DEFAULT_STALL, 180) == "KUBE_401"


def test_classify_stall_rejects_401_inside_larger_tokens():
    assert classify_stall("step 14012 finished in 4012ms", 0, None,
                          DEFAULT_STALL, 180) is None
    assert classify_stall("file_401.go", 0, None, DEFAULT_STALL, 180) is None
    assert classify_stall("port 4010 open", 0, None, DEFAULT_STALL, 180) is None
    assert classify_stall("error code 401", 0, None,
                          DEFAULT_STALL, 180) == "KUBE_401"


def test_summarize_line_json_text_and_tool():
    text_evt = {"type": "text",
                "part": {"type": "text", "text": "Confirmed — audit is clean."}}
    assert summarize_line(json.dumps(text_evt)) == "Confirmed — audit is clean."

    tool_evt = {
        "type": "tool_use",
        "part": {
            "type": "tool", "tool": "shell",
            "state": {
                "status": "completed",
                "input": {"command": "cd /repo && ls -la"},
                "output": "x" * 3000,
            },
        },
    }
    summary = summarize_line(json.dumps(tool_evt))
    assert summary == "shell: cd /repo && ls -la"
    assert len(summary) <= 140


def test_summarize_line_clamps_long_text_and_falls_back():
    long_text = {"type": "text", "part": {"type": "text", "text": "a" * 500}}
    s = summarize_line(json.dumps(long_text))
    assert len(s) <= 140 and s.endswith("…")
    plain = summarize_line("line " + "z" * 400)
    assert len(plain) <= 140
    unknown = summarize_line(json.dumps({"foo": "bar", "n": 1}))
    assert len(unknown) <= 140 and "bar" in unknown


def test_dbsink_last_line_stores_human_summary_for_json(harness):
    sink = DBSink(harness, track_id="track-custom-harness")
    rid = sink.on_start(runner_id="opencode", model="vendor/model-7")
    payload = {
        "type": "tool_use",
        "part": {
            "type": "tool", "tool": "shell",
            "state": {
                "status": "completed",
                "input": {"command": "cd /repo && ls -la"},
                "output": "w" * 3000,
                "metadata": {"metadata": {"exit": 0}},
            },
        },
    }
    sink.on_line(rid, "stdout", json.dumps(payload))
    with harness.conn() as c:
        row = db.get_run(c, rid)
    assert row["last_line"] == "shell: cd /repo && ls -la"
    assert len(row["last_line"]) <= 140
    assert row["stall_reason"] is None


def test_dbsink_start_heartbeat_finish(harness):
    sink = DBSink(harness, track_id="track-custom-harness", task_title="ship it")
    rid = sink.on_start(runner_id="bash", model="bash", track_id="track-custom-harness")
    assert rid and sink.run_id == rid
    sink.on_line(rid, "stdout", "planning the work")
    sink.on_phase(rid, "plan")
    sink.on_line(rid, "stdout", "implementing now")
    sink.on_phase(rid, "implement")
    sink.on_finish(rid, 0, pr_url="", outcome="done")
    with harness.conn() as c:
        row = db.get_run(c, rid)
        events = db.run_log_tail(c, rid)
    assert row["outcome"] == "done"
    assert row["exit_code"] == 0
    assert row["finished_at"]
    assert row["last_line"] == "implementing now"
    assert row["log_bytes"] > 0
    assert row["phase"]
    assert row["phase_durations_json"]
    assert any("plan" in (e.get("phase") or "") for e in events)
    assert any(e["kind"] == "finish" for e in events)
    # finished run is no longer active
    with harness.conn() as c:
        assert all(r["run_id"] != rid for r in db.active_runs(c))


def test_finish_creates_ack(harness):
    sink = DBSink(harness, track_id="track-custom-harness", task_title="deliverable X")
    rid = sink.on_start(runner_id="bash", model="bash")
    sink.on_finish(rid, 0, pr_url="https://example.com/pr/1", outcome="done")
    with harness.conn() as c:
        acks = db.list_acks(c)
    assert any(a["deliverable"] == "deliverable X"
               and a["proof_link"] == "https://example.com/pr/1" for a in acks)


def test_live_bash_dispatch_records_agent_run(harness):
    s, body = harness.route("POST", "/api/dispatch", {
        "intent": "echo hello-telemetry", "track_id": "track-custom-harness",
        "runner": "bash", "branch": "develop", "dry_run": False})
    assert s == 200 and body["ok"] and body.get("run_id")
    with harness.conn() as c:
        row = db.get_run(c, body["run_id"])
        events = db.run_log_tail(c, body["run_id"])
    assert row is not None and row["outcome"] == "done"
    assert row["finished_at"]
    assert row["phase_durations_json"]
    assert any("hello-telemetry" in (e.get("line") or "") for e in events)


def test_on_start_reuses_preregistered_run_and_fills_missing_model(harness):
    sink = DBSink(harness, runner_id="bash")
    rid = sink.on_start(runner_id="bash", model="")
    sink.on_start(runner_id="bash", model="bash")
    with harness.conn() as c:
        row = db.get_run(c, rid)
    assert row["model"] == "bash"


def test_async_dispatch_resolves_default_model_into_agent_run(harness):
    from director.runners import Handoff
    r = harness.registry.get("opencode")
    spec = r.spec
    expected = spec["models"][spec["default_model"]]

    async def fake_run_live(*, intent, track, sub_track, model_alias=None,
                            sink=None, approval_reason="", branch="",
                            namespace=""):
        alias = model_alias or spec["default_model"]
        model = spec["models"][alias]
        rid = sink.on_start(runner_id="opencode", model=model, track_id=track,
                            sub_track_id=sub_track or "")
        sink.on_finish(rid, 0, outcome="done")
        return Handoff(runner="opencode", status="done", summary="ok",
                       whats_done="ok", whats_next="ACK", model=model)

    r.run_live = fake_run_live
    out = harness.dispatch(intent="resolve default model",
                           track_id="track-coverage", runner="opencode",
                           branch="develop", async_bg=True, mode="live")
    assert out["ok"] and out.get("run_id")
    harness.bg_threads[out["run_id"]].join(timeout=5)
    with harness.conn() as c:
        row = db.get_run(c, out["run_id"])
    assert row["model"] == expected and row["model"] != ""
    k = telemetry.kpis([row], [])
    assert "" not in k["one_shot_by_model"]
    assert expected in k["one_shot_by_model"]


def test_dispatch_resolves_model_alias_override(harness):
    from director.runners import Handoff
    r = harness.registry.get("opencode")
    spec = r.spec
    alias = next(a for a in spec["models"] if a != spec["default_model"])
    expected = spec["models"][alias]

    async def fake_run_live(*, intent, track, sub_track, model_alias=None,
                            sink=None, approval_reason="", branch="",
                            namespace=""):
        rid = sink.on_start(runner_id="opencode", model="", track_id=track,
                            sub_track_id=sub_track or "")
        sink.on_finish(rid, 0, outcome="done")
        return Handoff(runner="opencode", status="done", summary="ok",
                       whats_done="ok", whats_next="ACK", model=expected)

    r.run_live = fake_run_live
    out = harness.dispatch(intent="resolve alias model",
                           track_id="track-coverage", runner="opencode",
                           branch="develop", model_alias=alias,
                           async_bg=True, mode="live")
    harness.bg_threads[out["run_id"]].join(timeout=5)
    with harness.conn() as c:
        row = db.get_run(c, out["run_id"])
    assert row["model"] == expected


def test_resolve_runner_model_helper(cfg):
    from director.app import resolve_runner_model
    specs = {r["id"]: r for r in cfg["runners"]}
    op = specs["opencode"]
    assert resolve_runner_model(op) == op["models"][op["default_model"]]
    assert resolve_runner_model(op, "reasoner") == op["models"]["reasoner"]
    assert resolve_runner_model(specs["bash"]) == ""


def test_kpis_function_five_keys(harness):
    with harness.conn() as c:
        db.start_run(c, run_id="run-k1", track_id="track-custom-harness",
                     runner_id="bash", model="bash")
        db.set_phase(c, "run-k1", "implement", '{"plan": 1.0, "implement": 3.0}')
        db.heartbeat(c, "run-k1", "401 unauthorized", 10, "KUBE_401")
        db.finish_run(c, "run-k1", exit_code=1, outcome="failed", duration_s=4.0)
        rows = [db.get_run(c, "run-k1")]
    out = telemetry.kpis(rows, [])
    assert set(out) == {"one_shot_by_model", "phase_time_pct", "top_stuck_causes",
                        "retry_waste_ratio", "runs_spend_by_track"}
    assert out["top_stuck_causes"][0]["stall_reason"] == "KUBE_401"
    assert out["phase_time_pct"]["implement"] == 75.0
