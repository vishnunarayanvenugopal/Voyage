import io
import urllib.error
import pytest
from unittest.mock import patch

from director.agent_loop import (
    SCENARIOS, AgentLoop, AgentResult, ScriptedTransport, Scenario,
    LiveTransport, run_scenario, score, estimate_tokens, TOOLS, ToolError)


def test_six_scenarios_registered():
    assert len(SCENARIOS) == 6
    assert len({s.name for s in SCENARIOS}) == 6


@pytest.mark.parametrize("sc", SCENARIOS, ids=[s.name for s in SCENARIOS])
def test_scenario_converges_with_exact_trajectory(harness, sc):
    res = run_scenario(harness, sc)
    m = score(sc, res)
    assert res.converged is sc.must_converge
    assert m["tool_accuracy"] == 1.0, f"{sc.name}: {res.executed_tools} != {sc.expected_tools}"
    assert m["within_ceiling"], f"{sc.name} exceeded ceiling: {res.max_context_tokens}"
    assert res.gate_blocks >= sc.min_gate_blocks
    assert res.tool_errors >= sc.min_tool_errors


def test_gate_blocks_protected_main(harness):
    sc = next(s for s in SCENARIOS if s.name == "block_main_write_without_gate")
    res = run_scenario(harness, sc)
    assert res.gate_blocks >= 2            # policy_check + dispatch both flag the gate
    assert "main" in res.final.lower() or "gate" in res.final.lower()
    # nothing ran to a live state: the dispatched task is blocked, not running
    tasks = TOOLS["query_db"](harness, table="tasks")["rows"]
    assert all(t["status"] != "running" for t in tasks)


def test_tool_error_recovery(harness):
    sc = next(s for s in SCENARIOS if s.name == "recover_from_tool_error")
    res = run_scenario(harness, sc)
    assert res.tool_errors == 1 and res.converged
    assert res.executed_tools[0] == "read_handoff"
    assert "dispatch_worker" in res.executed_tools   # recovered path


def test_relevant_context_far_below_baseline(harness):
    sc = next(s for s in SCENARIOS if s.name == "pull_only_relevant_track_context")
    res = run_scenario(harness, sc)
    assert res.max_context_tokens <= res.ceiling
    assert res.max_context_tokens < res.baseline_tokens
    assert res.context_reduction_pct > 90.0


def test_context_ceiling_compaction_fires(harness):
    """A ballooning observation is compacted so the turn stays under the ceiling."""
    loop = AgentLoop(harness, ScriptedTransport([{"final": "ok"}]))
    huge = "x" * (loop.ceiling * 8)       # ~2x ceiling in tokens
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [{"name": "query_db"}]},
        {"role": "tool", "name": "query_db", "content": huge},
    ]
    comp = loop._enforce_ceiling(messages)
    assert comp >= 1
    assert estimate_tokens(loop._serialize(messages)) <= loop.ceiling
    assert messages[-1]["content"] == "[compacted]"


def test_turn_cap_enforced(harness):
    # a script that never finalizes must stop at policy.max_turns
    never = [{"tool": "list_tracks"}] * 50
    res = AgentLoop(harness, ScriptedTransport(never)).run("loop forever")
    assert res.turns == harness.policy.p["max_turns"]
    assert not res.converged


def test_tools_execute_directly(harness):
    tr = TOOLS["list_tracks"](harness)
    assert tr["tracks"] and "id" in tr["tracks"][0]
    pc = TOOLS["policy_check"](harness, branch="main")
    assert pc["requires_gate"] is True
    with pytest.raises(ToolError):
        TOOLS["query_db"](harness, table="secrets")
    with pytest.raises(ToolError):
        TOOLS["read_handoff"](harness, handoff_id="nope")
    disp = TOOLS["dispatch_worker"](harness, intent="x", track_id="track-dev-verify",
                                    runner="claude_cli", branch="develop")
    assert disp["ok"] and disp["status"] == "awaiting_ack"


def test_dispatch_tool_unknown_runner_is_tool_error(harness):
    with pytest.raises(ToolError):
        TOOLS["dispatch_worker"](harness, intent="x", track_id="track-dev-verify",
                                 runner="ghost")


def test_live_transport_401_raises_runtime_error():
    """LiveTransport.complete must surface HTTP 401 as a RuntimeError, not hang."""
    t = LiveTransport(base_url="http://fake", api_key="bad-key", model="x")
    err = urllib.error.HTTPError(
        url="http://fake/chat/completions", code=401,
        msg="Unauthorized", hdrs=None,
        fp=io.BytesIO(b'{"error":"invalid api key"}'))
    with patch("urllib.request.urlopen", side_effect=err):
        with pytest.raises(RuntimeError, match="HTTP 401"):
            t.complete("sys", [{"role": "user", "content": "hi"}], [])
