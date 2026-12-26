"""Goldilocks context loader: intent, budget ceiling, graded shedding."""
from director.app import Harness
from director import context_loader
from director.context_loader import assemble, classify_intent, ON_DEMAND_TOOLS


def _h(tmp_path):
    return Harness(db_path=str(tmp_path / "a.db"),
                   person_id="alice", project_id="proj-alpha")


def test_intent_by_id_and_keyword(tmp_path):
    h = _h(tmp_path)
    assert classify_intent("inspect track-build now", h.config)["track"] == "track-build"
    assert classify_intent("work the online review stage",
                           h.config)["track"] == "track-review"
    i = classify_intent("promote the build", h.config)
    assert i["task_kind"] == "dispatch"
    assert i["project"] == "proj-alpha"


def test_small_context_within_ceiling_no_shed(tmp_path):
    h = _h(tmp_path)
    ctx = assemble(h, "status of alpha build", recent_turns=[])
    assert ctx.within_ceiling and ctx.shed == []
    assert ",".join(ON_DEMAND_TOOLS) in ctx.text          # deep detail deferred
    assert "[L0 org baseline]" in ctx.text and "[L1 project" in ctx.text


def test_typical_turn_lands_in_band(tmp_path):
    h = _h(tmp_path)
    turns = [{"role": "user", "content": "x" * 14000} for _ in range(3)]
    ctx = assemble(h, "status of alpha build", recent_turns=turns, ceiling=25000)
    assert ctx.in_typical_band, ctx.tokens
    assert ctx.within_ceiling


def test_shedding_fires_and_reduces_tokens(tmp_path):
    h = _h(tmp_path)
    h.dispatch(intent="build the thing", track_id="track-build",
               runner="claude_cli", branch="develop")
    big = [{"role": "user", "content": "y" * 1600} for _ in range(5)]
    full = assemble(h, "status of build", recent_turns=big, ceiling=1_000_000)
    shed = assemble(h, "status of build", recent_turns=big, ceiling=800)
    assert shed.shed and "dropped_oldest_turn" in shed.shed
    assert shed.tokens < full.tokens


def test_ceiling_is_hard_bound(tmp_path):
    h = _h(tmp_path)
    # modest turns + tight ceiling -> loader sheds down under the ceiling
    turns = [{"role": "user", "content": "z" * 1200} for _ in range(4)]
    ctx = assemble(h, "status", recent_turns=turns, ceiling=900)
    assert ctx.within_ceiling
    assert "dropped_oldest_turn" in ctx.shed


def test_loader_wired_into_agent_loop(tmp_path):
    from director.agent_loop import AgentLoop, ScriptedTransport
    h = _h(tmp_path)
    loop = AgentLoop(h, ScriptedTransport([{"final": "done"}]), use_goldilocks=True)
    res = loop.run("inspect track-build")
    assert res.converged
    # the seeded Goldilocks context is counted in the first turn's token budget
    assert res.max_context_tokens <= res.ceiling
