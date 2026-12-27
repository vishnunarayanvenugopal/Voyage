"""Day-0 dual-run parity: async background dispatch + shadow mode + chat auto-dispatch."""
import asyncio
import time

from director import db
from director.runners import Handoff


def _stub_live(harness, runner="claude_cli", *, delay=0.0, status="done", seen=None):
    """Replace a runner's live backend with a hermetic async stub."""
    r = harness.registry.get(runner)

    async def fake_run_live(*, intent, track, sub_track, model_alias=None,
                            sink=None, approval_reason="", branch="",
                            namespace=""):
        if seen is not None:
            seen.append({"intent": intent, "track": track, "sub_track": sub_track,
                         "branch": branch, "namespace": namespace,
                         "model_alias": model_alias})
        rid = sink.on_start(runner_id=runner, model="stub-model", track_id=track,
                            sub_track_id=sub_track or "", task_title=intent[:80])
        if delay:
            await asyncio.sleep(delay)
        sink.on_line(rid, "stdout", "plan the work")
        sink.on_phase(rid, "plan")
        sink.on_line(rid, "stdout", "done")
        sink.on_phase(rid, "done")
        sink.on_finish(rid, 0 if status == "done" else -1, outcome=status)
        return Handoff(runner=runner, status=status,
                       summary=f"[stub] finished {intent[:60]}",
                       whats_done="stub done", whats_next="ACK",
                       model="stub-model", category="llm")

    r.run_live = fake_run_live
    return r


# ---- (a) non-blocking background live dispatch -----------------------------

def test_dispatch_async_bg_returns_fast_and_completes(harness):
    # Use a 1.5s stub delay so blocking behaviour would clearly exceed the 0.9s
    # threshold even on slow machines with significant DB-write overhead.
    _stub_live(harness, "claude_cli", delay=1.5)
    t0 = time.monotonic()
    out = harness.dispatch(intent="audit the auth module",
                           track_id="track-coverage", runner="claude_cli",
                           branch="develop", async_bg=True, mode="live")
    elapsed = time.monotonic() - t0
    assert out["ok"] and out["async_bg"] is True and out["mode"] == "live"
    assert out["status"] == "running" and out["live"] is True
    assert out["run_id"] and out["task_id"]
    assert elapsed < 0.9, f"dispatch blocked for {elapsed:.3f}s"

    # run is registered immediately and visible in GET /api/agents
    s, agents = harness.route("GET", "/api/agents", None)
    assert s == 200
    assert any(a["run_id"] == out["run_id"] for a in agents["agents"])

    harness.bg_threads[out["run_id"]].join(timeout=5)
    with harness.conn() as c:
        row = db.get_run(c, out["run_id"])
        task = db.get_task(c, out["task_id"])
    assert row["outcome"] == "done" and row["finished_at"]
    assert task["status"] == "done" and task["handoff_id"]
    _, agents2 = harness.route("GET", "/api/agents", None)
    assert all(a["run_id"] != out["run_id"] for a in agents2["agents"])


def test_async_bg_protected_branch_still_gates_immediately(harness):
    out = harness.dispatch(intent="promote the build",
                           track_id="track-test-refinement", runner="claude_cli",
                           branch="main", async_bg=True, mode="live")
    assert out["ok"] and out["requires_gate"] is True
    assert out["status"] == "blocked" and not out.get("async_bg")


def test_api_dispatch_mode_live_defaults_async_but_async_bg_false_is_sync(harness):
    _stub_live(harness, "claude_cli")
    s, out = harness.route("POST", "/api/dispatch", {
        "intent": "audit the auth module", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "develop", "mode": "live"})
    assert s == 200 and out["async_bg"] is True and out["status"] == "running"
    harness.bg_threads[out["run_id"]].join(timeout=5)

    s2, out2 = harness.route("POST", "/api/dispatch", {
        "intent": "audit the auth module again", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "develop", "mode": "live",
        "async_bg": False})
    assert s2 == 200 and out2["async_bg"] is False
    assert out2["status"] == "done" and out2["run_id"]


# ---- (b) shadow-mode preamble injection ------------------------------------

def test_shadow_mode_prepends_config_preamble(harness):
    seen = []
    _stub_live(harness, "claude_cli", seen=seen)
    assert "shadow_preamble" in harness.config["policy"]
    s, out = harness.route("POST", "/api/dispatch", {
        "intent": "refine flaky tests", "track_id": "track-test-refinement",
        "runner": "claude_cli", "branch": "develop",
        "mode": "shadow", "async_bg": True})
    assert s == 200 and out["mode"] == "shadow" and out["async_bg"]
    harness.bg_threads[out["run_id"]].join(timeout=5)
    assert seen, "shadow worker was not invoked"
    sent = seen[0]["intent"]
    assert "/tmp/wt-shadow-" in sent
    assert out["run_id"] in sent
    assert "refine flaky tests" in sent
    assert "Do NOT push" in sent


def test_shadow_mode_sync_path_also_prepends_preamble(harness):
    seen = []
    _stub_live(harness, "claude_cli", seen=seen)
    out = harness.dispatch(intent="refine flaky tests",
                           track_id="track-test-refinement",
                           runner="claude_cli", branch="develop",
                           async_bg=False, mode="shadow")
    assert out["ok"] and out["mode"] == "shadow" and out["run_id"]
    assert seen and "/tmp/wt-shadow-" in seen[0]["intent"]


def test_shadow_fallback_preamble_when_config_missing(harness):
    harness.config["policy"].pop("shadow_preamble", None)
    pre = harness._shadow_preamble("run-abc123")
    assert "/tmp/wt-shadow-run-abc123" in pre
    assert "Do NOT push" in pre
    assert "local tests" in pre


# ---- (c) POST /api/chat mode=shadow + auto_dispatch=True -------------------

def test_chat_mode_shadow_auto_dispatch_launches_bg_run(harness):
    seen = []
    for rid in harness.registry.ids():
        _stub_live(harness, rid, seen=seen)
    s, body = harness.route("POST", "/api/chat", {
        "content": "improve coverage", "mode": "shadow", "auto_dispatch": True})
    assert s == 200 and body["ok"] and body["mode"] == "shadow"
    d = body["dispatched"]
    assert d and d["ok"] and d["async_bg"] is True and d["mode"] == "shadow"
    assert d["run_id"] and d["status"] == "running"
    harness.bg_threads[d["run_id"]].join(timeout=5)

    assert seen and "/tmp/wt-shadow-" in seen[0]["intent"]
    with harness.conn() as c:
        row = db.get_run(c, d["run_id"])
    assert row["outcome"] == "done"
    _, msgs = harness.route("GET", f"/api/threads/{body['thread_id']}/messages", None)
    cards = [m["card"] for m in msgs["messages"]
             if m["card"] and m["card"].get("kind") == "dispatch"]
    assert cards and cards[0]["run_id"] == d["run_id"]


def test_chat_auto_dispatch_skips_smalltalk(harness):
    s, body = harness.route("POST", "/api/chat", {
        "content": "hi", "mode": "shadow", "auto_dispatch": True})
    assert s == 200 and body["dispatched"] is None


def test_chat_default_mode_is_dry_run_in_tests(harness):
    # conftest sets CAPTAIN_DISABLE_LIVE=1 -> chat defaults to dry_run
    s, body = harness.route("POST", "/api/chat", {"content": "improve coverage"})
    assert s == 200 and body["mode"] == "dry_run"
    assert body["dispatched"] is None  # dry-run plan card, no auto dispatch


# ---- SQLite concurrency settings ------------------------------------------

def test_connect_enables_wal_and_timeout(harness):
    with harness.conn() as c:
        mode = c.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
        busy = c.execute("PRAGMA busy_timeout").fetchone()[0]
        assert busy >= 15000
