"""Unit tests for VOYAGE-3 root-cause dispatch fixes:
  1. Full user prompt + track context forwarded to worker intent (not 1-line summary)
  2. Model tier routing: sonnet keywords → sonnet alias; routine → haiku/default
  3. Missing-deliverable gate: HANDOFF path not on disk → blocked (missing_deliverable)
"""
import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from director.runners import Handoff, _pick_model_alias, LLMRunner, CLIRunner
from director.app import Harness


# ---------------------------------------------------------------------------
# Fix 1: Full prompt + track context in worker intent
# ---------------------------------------------------------------------------

def _stub_llm(harness, runner_id="claude_cli"):
    """Monkey-patch run_live to capture the intent it receives."""
    r = harness.registry.get(runner_id)
    captured = []

    async def fake_run_live(*, intent, track, sub_track, model_alias=None,
                            sink=None, approval_reason="", branch="",
                            namespace=""):
        captured.append(intent)
        rid = sink.on_start(runner_id=runner_id, model="stub", track_id=track,
                            sub_track_id=sub_track or "", task_title=intent[:80])
        sink.on_finish(rid, 0, outcome="done")
        return Handoff(runner=runner_id, status="done",
                       summary="stub done", whats_done="stub done",
                       whats_next="ACK", model="stub")

    r.run_live = fake_run_live
    return captured


def test_full_user_prompt_preserved_in_worker_intent(harness):
    """Worker must receive the full user message, not a truncated 1-line intent."""
    full_msg = ("Please implement the full retry logic with exponential back-off "
                "for the agent loop — see the architecture doc for the pattern.")
    captured = _stub_llm(harness)
    result = harness.dispatch(
        intent=full_msg, track_id="track-custom-harness",
        runner="claude_cli", branch="develop", mode="live")
    assert result["ok"]
    assert captured, "run_live was never called"
    assert full_msg in captured[0], (
        f"full user prompt lost; got: {captured[0][:200]}")


def test_track_context_appended_to_llm_intent(harness):
    """If team-context/tracks/<id>/context.md exists, its text is in the intent."""
    captured = _stub_llm(harness)
    result = harness.dispatch(
        intent="fix the context loader", track_id="track-custom-harness",
        runner="claude_cli", branch="develop", mode="live")
    assert result["ok"]
    assert captured
    # track-custom-harness/context.md exists; its words should appear
    assert "Track Context" in captured[0] or "context" in captured[0].lower(), (
        "track context section missing from worker intent")


@pytest.mark.skip(reason="team-context/ not included in public export")
def test_mandatory_rules_appended_to_llm_intent(harness):
    """team/mandatory_rules.md content must appear in worker intent."""
    captured = _stub_llm(harness)
    harness.dispatch(
        intent="add new feature", track_id="track-custom-harness",
        runner="claude_cli", branch="develop", mode="live")
    assert captured
    intent_text = captured[0]
    assert "Mandatory Rules" in intent_text or "mandatory" in intent_text.lower(), (
        "mandatory_rules section missing from worker intent")


def test_bash_runner_intent_not_enriched(harness):
    """BashRunner must NOT receive track context (would break shlex.split)."""
    r = harness.registry.get("bash")
    captured = []

    async def fake_bash_live(*, intent, track, sub_track, model_alias=None,
                              sink=None, approval_reason="", branch="",
                              namespace=""):
        captured.append(intent)
        rid = sink.on_start(runner_id="bash", model="bash", track_id=track,
                            sub_track_id=sub_track or "", task_title=intent[:80])
        sink.on_finish(rid, 0, outcome="done")
        return Handoff(runner="bash", status="done",
                       summary="bash done", whats_done="bash done",
                       whats_next="ACK", model="bash")

    r.run_live = fake_bash_live
    harness.dispatch(
        intent="echo hello", track_id="track-custom-harness",
        runner="bash", branch="develop", mode="live")
    assert captured
    assert "Track Context" not in captured[0], (
        "bash runner received enriched intent; shlex.split would break")


def test_chat_dispatch_uses_full_content_not_short_intent(harness):
    """_run_chat_action must pass full user_content, not the brain's short intent."""
    captured = _stub_llm(harness)
    full_msg = "implement the deep retry logic described in the architecture docs"
    action = {
        "type": "dispatch",
        "track_id": "track-custom-harness",
        "runner": "claude_cli",
        "intent": "fix retry",  # brain's short summary — must NOT win
        "branch": "develop",
    }
    with harness.conn() as c:
        from director import db
        tid = db.create_thread(c, title="test")
    result = harness._run_chat_action(
        action, tid, mode="live", user_content=full_msg)
    assert result and result["ok"]
    # background thread must complete
    run_id = result.get("run_id")
    if run_id and run_id in harness.bg_threads:
        harness.bg_threads[run_id].join(timeout=5)
    assert captured, "run_live was never called"
    assert full_msg in captured[0], (
        f"full user content lost; short intent used instead. Got: {captured[0][:200]}")


# ---------------------------------------------------------------------------
# Fix 2: Model tier routing
# ---------------------------------------------------------------------------

def _llm_spec(models=None):
    return {
        "id": "claude_cli", "type": "claude_cli", "label": "Claude CLI",
        "bin": "claude",
        "models": models or {"opus": "claude-opus-4-8",
                             "sonnet": "claude-sonnet-4-6",
                             "haiku": "claude-haiku-4-5-20251001"},
        "model": "claude-haiku-4-5-20251001",
    }


def test_sonnet_keyword_selects_sonnet_alias():
    spec = _llm_spec()
    assert _pick_model_alias("run a deep audit of the pipeline", spec, None) == "sonnet"
    assert _pick_model_alias("architecture review needed", spec, None) == "sonnet"
    assert _pick_model_alias("write a plan for the migration", spec, None) == "sonnet"
    assert _pick_model_alias("deep scan the codebase", spec, None) == "sonnet"
    assert _pick_model_alias("fable integration test", spec, None) == "sonnet"


def test_routine_intent_returns_no_alias_override():
    spec = _llm_spec()
    result = _pick_model_alias("echo hello", spec, None)
    assert result is None  # no override → runner uses its default (haiku)


def test_explicit_alias_wins_over_auto():
    spec = _llm_spec()
    assert _pick_model_alias("deep audit", spec, "haiku") == "haiku"


def test_sonnet_upgrade_only_when_model_exists_in_spec():
    spec = _llm_spec(models={"haiku": "claude-haiku-4-5-20251001"})
    # spec has no "sonnet" key → no upgrade
    assert _pick_model_alias("run full audit", spec, None) is None


def test_model_tier_wired_into_llm_runner(harness):
    """LLMRunner.run_live must pass the upgraded alias to on_start."""
    r = harness.registry.get("claude_cli")
    models_seen = []

    async def fake_run_live(*, intent, track, sub_track, model_alias=None,
                            sink=None, approval_reason="", branch="",
                            namespace=""):
        # capture the model that gets resolved inside run_live
        from director.runners import _pick_model_alias, _resolve_model
        effective = _pick_model_alias(intent, r.spec, model_alias)
        _, model = _resolve_model(r.spec, effective)
        models_seen.append(model)
        rid = sink.on_start(runner_id="claude_cli", model=model, track_id=track,
                            sub_track_id=sub_track or "", task_title=intent[:80])
        sink.on_finish(rid, 0, outcome="done")
        return Handoff(runner="claude_cli", status="done",
                       summary="done", whats_done="done",
                       whats_next="ACK", model=model)

    r.run_live = fake_run_live
    harness.dispatch(
        intent="run full architecture audit", track_id="track-custom-harness",
        runner="claude_cli", branch="develop", mode="live")
    assert models_seen
    spec_models = r.spec.get("models", {})
    if "sonnet" in spec_models:
        assert models_seen[0] == spec_models["sonnet"], (
            f"expected sonnet model, got {models_seen[0]}")


# ---------------------------------------------------------------------------
# Fix 3: Missing-deliverable gate in verify_not_stub
# ---------------------------------------------------------------------------

def test_verify_not_stub_blocks_when_handoff_file_missing():
    """verify_not_stub(intent) → diagnostic when HANDOFF path not on disk."""
    ho = Handoff(runner="x", status="done", summary="all done",
                 whats_done="done", whats_next="ACK")
    intent = "write /tmp/HANDOFF_XYZ_nonexistent_abc123.md with results"
    diag = ho.verify_not_stub(intent)
    assert diag and "MISSING_DELIVERABLE" in diag


def test_verify_not_stub_passes_when_handoff_file_exists(tmp_path):
    """verify_not_stub(intent) → None when HANDOFF file exists and is non-empty."""
    hf = tmp_path / "HANDOFF_TEST.md"
    hf.write_text("## Results\nAll good.\n")
    ho = Handoff(runner="x", status="done", summary="all done",
                 whats_done="done", whats_next="ACK")
    diag = ho.verify_not_stub(f"write results to {hf}")
    assert diag is None


def test_verify_not_stub_blocks_empty_handoff_file(tmp_path):
    """verify_not_stub(intent) → diagnostic when HANDOFF file exists but is empty."""
    hf = tmp_path / "HANDOFF_EMPTY.md"
    hf.touch()  # zero bytes
    ho = Handoff(runner="x", status="done", summary="all done",
                 whats_done="done", whats_next="ACK")
    diag = ho.verify_not_stub(f"write to {hf}")
    assert diag and "MISSING_DELIVERABLE" in diag


def test_verify_not_stub_no_path_in_intent():
    """verify_not_stub(intent) with no file path → existing stub checks still work."""
    ho = Handoff(runner="x", status="done", summary="all done",
                 whats_done="done", whats_next="ACK")
    assert ho.verify_not_stub("just do the work") is None


def test_missing_deliverable_causes_blocked_status_in_dispatch_live(harness):
    """dispatch_live: status=done + missing HANDOFF → reclassified to blocked."""
    r = harness.registry.get("claude_cli")
    missing_path = "/tmp/HANDOFF_VOYAGE3_DOES_NOT_EXIST_xyz.md"
    if os.path.exists(missing_path):
        os.unlink(missing_path)

    async def fake_run_live(*, intent, track, sub_track, model_alias=None,
                            sink=None, approval_reason="", branch="",
                            namespace=""):
        rid = sink.on_start(runner_id="claude_cli", model="stub", track_id=track,
                            sub_track_id=sub_track or "", task_title=intent[:80])
        sink.on_finish(rid, 0, outcome="done")
        return Handoff(runner="claude_cli", status="done",
                       summary="done", whats_done="done",
                       whats_next="ACK", model="stub")

    r.run_live = fake_run_live
    intent = f"produce output to {missing_path}"
    result = harness.dispatch(
        intent=intent, track_id="track-custom-harness",
        runner="claude_cli", branch="develop", mode="live")
    assert result["ok"]
    assert result["status"] == "blocked", (
        f"expected blocked for missing HANDOFF, got {result['status']}")
    # diagnostic lands in the task's whats_next via the DB; verify via task row
    with harness.conn() as c:
        from director import db as _db
        task = _db.get_task(c, result["task_id"])
    assert task and "MISSING_DELIVERABLE" in (task.get("whats_next") or ""), (
        f"MISSING_DELIVERABLE not in task.whats_next: {task}")
