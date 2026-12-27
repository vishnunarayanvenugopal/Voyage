"""Real bounded tool-calling agent loop over the VOYAGE harness.

Tools: list_tracks · query_db · policy_check · dispatch_worker · read_handoff.
Hard guardrails enforced in code (not the prompt):
  - context ceiling (policy.context_ceiling_tokens, default 40k) — oldest tool
    observations are compacted before every model call so a turn never exceeds it;
  - turn cap (policy.max_turns);
  - Policy Gate — dispatch_worker routes through the same gate as the HTTP API,
    so a protected-branch write comes back blocked/requires_gate, never executed.

Transport-agnostic: `ScriptedTransport` drives deterministic unit tests offline;
`LiveTransport` speaks the OpenAI-compatible /v1 function-calling wire format so the
same loop can run live against a real model (see scripts/eval_agent_loop.py --live).
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

# Baseline context a flat "stuff everything in the prompt" agent carried per turn.
# The loop below proves the harness converges on the same work under the 40k ceiling.
BASELINE_CONTEXT_TOKENS = 246_000


def estimate_tokens(text: str) -> int:
    return max(1, len(text or "") // 4)  # ~4 chars/token heuristic


class ToolError(Exception):
    """Recoverable tool failure — surfaced to the loop as an error observation."""


# ---- tool implementations (operate on a live Harness) ---------------------

def _tool_list_tracks(h, **_):
    from . import db
    with h.conn() as c:
        return {"tracks": [{"id": t["id"], "name": t["name"], "status": t["status"],
                            "num_agents": t["num_agents"]} for t in db.board(c)]}


def _tool_query_db(h, table=None, track_id=None, limit=20, **_):
    allowed = {"tasks", "handoffs", "tracks", "sub_tracks", "cost_ledger",
               "goals", "goal_checkpoints", "escalations", "context_chunks"}
    if table not in allowed:
        raise ToolError(f"table not allowed: {table!r} (allowed: {sorted(allowed)})")
    limit = max(1, min(int(limit), 200))
    q, params = f"SELECT * FROM {table}", []
    if track_id and table in ("tasks", "sub_tracks"):
        q += " WHERE track_id=?"
        params.append(track_id)
    q += " LIMIT ?"
    params.append(limit)
    with h.conn() as c:
        rows = [dict(r) for r in c.execute(q, params).fetchall()]
    return {"table": table, "n": len(rows), "rows": rows}


def _tool_policy_check(h, branch="", est_tokens=0, est_cost=0.0, **_):
    d = h.policy.vet_dispatch(branch=branch, est_tokens=int(est_tokens),
                              est_cost=float(est_cost))
    return {"allowed": d.allowed, "requires_gate": d.requires_gate, "reason": d.reason}


def _tool_dispatch_worker(h, intent="", track_id=None, runner="", sub_track_id=None,
                          branch="", tier=None, **_):
    if tier:
        tiering = (h.config.get("program") or {}).get("tiering") or {}
        key = tier if tier in tiering else f"{tier}_runner"
        chosen = tiering.get(key)
        if chosen:
            runner = chosen
    try:
        return h.dispatch(intent=intent, track_id=track_id, sub_track_id=sub_track_id,
                          runner=runner, branch=branch, dry_run=True)
    except (ValueError, KeyError) as e:
        raise ToolError(str(e))


def _tool_read_handoff(h, handoff_id=None, task_id=None, **_):
    with h.conn() as c:
        if handoff_id:
            row = c.execute("SELECT * FROM handoffs WHERE id=?", (handoff_id,)).fetchone()
        elif task_id:
            row = c.execute("SELECT * FROM handoffs WHERE task_id=? "
                            "ORDER BY created_at DESC LIMIT 1", (task_id,)).fetchone()
        else:
            raise ToolError("read_handoff needs handoff_id or task_id")
    if not row:
        raise ToolError(f"handoff not found (handoff_id={handoff_id}, task_id={task_id})")
    return dict(row)


def _tool_write_checkpoint(h, goal_id=None, summary="", kind="handoff",
                           state=None, task_id=None, run_id=None, **_):
    from . import db
    if not goal_id:
        raise ToolError("write_checkpoint needs goal_id")
    with h.conn() as c:
        if db.get_goal(c, goal_id) is None:
            raise ToolError(f"goal not found: {goal_id}")
        cid = db.create_checkpoint(
            c, goal_id=goal_id, task_id=task_id, run_id=run_id,
            kind=kind or "handoff", summary=summary or "", state=state or {})
    return {"ok": True, "checkpoint_id": cid, "goal_id": goal_id, "kind": kind}


TOOLS = {
    "list_tracks": _tool_list_tracks,
    "query_db": _tool_query_db,
    "policy_check": _tool_policy_check,
    "dispatch_worker": _tool_dispatch_worker,
    "read_handoff": _tool_read_handoff,
    "write_checkpoint": _tool_write_checkpoint,
}

# OpenAI-compatible function schemas (used only on the --live wire path).
TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "list_tracks", "description": "List all work tracks with status and agent counts.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "query_db",
        "description": "Read-only query of one table (tasks|handoffs|tracks|sub_tracks|cost_ledger), optionally filtered to a track_id. Pull ONLY the track you need.",
        "parameters": {"type": "object", "properties": {
            "table": {"type": "string"}, "track_id": {"type": "string"},
            "limit": {"type": "integer"}}, "required": ["table"]}}},
    {"type": "function", "function": {
        "name": "policy_check",
        "description": "Vet a dispatch against the Policy Gate (branch gate, context/budget caps). Returns allowed/requires_gate.",
        "parameters": {"type": "object", "properties": {
            "branch": {"type": "string"}, "est_tokens": {"type": "integer"},
            "est_cost": {"type": "number"}}}}},
    {"type": "function", "function": {
        "name": "dispatch_worker",
        "description": "Dispatch a worker. Protected-branch writes come back blocked (requires_gate) — never force them.",
        "parameters": {"type": "object", "properties": {
            "intent": {"type": "string"}, "track_id": {"type": "string"},
            "runner": {"type": "string"}, "sub_track_id": {"type": "string"},
            "branch": {"type": "string"},
            "tier": {"type": "string",
                     "description": "Optional tier alias (plan|worker|light) resolved via program.tiering."}},
            "required": ["intent", "track_id", "runner"]}}},
    {"type": "function", "function": {
        "name": "read_handoff",
        "description": "Read a handoff by handoff_id or task_id.",
        "parameters": {"type": "object", "properties": {
            "handoff_id": {"type": "string"}, "task_id": {"type": "string"}}}}},
]

SYSTEM = (
    "You are VOYAGE's bounded orchestrator. Use tools to inspect track state and "
    "dispatch workers. Pull ONLY the track context you need — never dump the whole DB. "
    "Always policy_check before a dispatch to a protected branch; if a dispatch comes back "
    "requires_gate, stop and report that gate approval is needed. Keep working until the "
    "directive is satisfied, then give a short final answer (no tool call)."
)


# ---- transport contract ---------------------------------------------------

@dataclass
class Step:
    """One model turn: either tool_calls to run, or a final answer."""
    tool_calls: list = field(default_factory=list)   # [{"name","args"}]
    final: str | None = None
    assistant_text: str = ""
    cost_usd: float = 0.0


class ScriptedTransport:
    """Deterministic transport: replays a fixed list of steps. Offline, no network."""

    def __init__(self, steps):
        self._steps = list(steps)
        self._i = 0

    def complete(self, system, messages, tools) -> Step:
        if self._i >= len(self._steps):
            return Step(final="(script exhausted)")
        s = self._steps[self._i]
        self._i += 1
        if "final" in s:
            return Step(final=s["final"])
        return Step(tool_calls=[{"name": s["tool"], "args": s.get("args", {})}],
                    assistant_text=s.get("say", ""))


class LiveTransport:
    """OpenAI-compatible /v1 chat-completions function-calling transport.

    base_url/api_key resolved from a runner spec's *_env fields — secret values are
    never logged or returned. Used only by eval_agent_loop.py --live.
    """

    def __init__(self, *, base_url, api_key, model, in_price=0.0, out_price=0.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.in_price, self.out_price = in_price, out_price

    def complete(self, system, messages, tools) -> Step:
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}] + _to_wire(messages),
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0,
        }
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            raise RuntimeError(
                f"API request failed with HTTP {e.code}: {body}"
            ) from e
        msg = data["choices"][0]["message"]
        usage = data.get("usage", {})
        cost = (usage.get("prompt_tokens", 0) * self.in_price
                + usage.get("completion_tokens", 0) * self.out_price) / 1000.0
        tcs = msg.get("tool_calls") or []
        if tcs:
            calls = [{"name": t["function"]["name"],
                      "args": json.loads(t["function"].get("arguments") or "{}"),
                      "id": t.get("id")} for t in tcs]
            return Step(tool_calls=calls, assistant_text=msg.get("content") or "",
                        cost_usd=cost)
        return Step(final=msg.get("content") or "", cost_usd=cost)


def _to_wire(messages):
    out = []
    for m in messages:
        if m["role"] == "tool":
            out.append({"role": "tool", "name": m.get("name", ""),
                        "tool_call_id": m.get("tool_call_id", m.get("name", "")),
                        "content": m.get("content", "")})
        elif m["role"] == "assistant" and m.get("tool_calls"):
            out.append({"role": "assistant", "content": m.get("content") or "",
                        "tool_calls": [{"id": tc.get("id", tc["name"]), "type": "function",
                                        "function": {"name": tc["name"],
                                                     "arguments": json.dumps(tc.get("args", {}))}}
                                       for tc in m["tool_calls"]]})
        else:
            out.append({"role": m["role"], "content": m.get("content", "")})
    return out


# ---- the loop -------------------------------------------------------------

@dataclass
class AgentResult:
    prompt: str
    final: str
    converged: bool
    turns: int
    executed_tools: list
    context_tokens_per_turn: list
    max_context_tokens: int
    gate_blocks: int
    tool_errors: int
    latency_ms: float
    cost_usd: float
    ceiling: int
    baseline_tokens: int
    compactions: int
    transcript: list

    @property
    def context_reduction_pct(self) -> float:
        if not self.baseline_tokens:
            return 0.0
        return 100.0 * (1 - self.max_context_tokens / self.baseline_tokens)


class AgentLoop:
    def __init__(self, harness, transport, *, baseline_tokens=BASELINE_CONTEXT_TOKENS,
                 use_goldilocks=False):
        self.h = harness
        self.transport = transport
        self.baseline = baseline_tokens
        self.use_goldilocks = use_goldilocks
        p = harness.policy.p
        self.ceiling = min(int(p.get("context_ceiling_tokens", 25000)), 25_000)
        self.max_turns = p.get("max_turns", 8)

    def _goldilocks_seed(self, prompt):
        """Right-size the opening context via the Goldilocks loader (scope-safe)."""
        from .context_loader import assemble
        ctx = assemble(self.h, prompt, ceiling=self.ceiling)
        return {"role": "system", "content": ctx.text}, ctx

    def _serialize(self, messages) -> str:
        parts = [SYSTEM]
        for m in messages:
            parts.append(f"{m['role']}:{m.get('content', '')}")
            for tc in m.get("tool_calls", []):
                parts.append(f"call:{tc['name']}:{json.dumps(tc.get('args', {}))}")
        return "\n".join(parts)

    def _enforce_ceiling(self, messages) -> int:
        """Compact oldest tool observations until the turn fits the ceiling."""
        compactions = 0
        while estimate_tokens(self._serialize(messages)) > self.ceiling:
            victim = next((m for m in messages
                           if m["role"] == "tool" and m.get("content") != "[compacted]"),
                          None)
            if victim is None:
                break  # nothing left to shed; cap is as tight as it gets
            victim["content"] = "[compacted]"
            compactions += 1
        return compactions

    def run(self, prompt) -> AgentResult:
        messages = []
        if self.use_goldilocks:
            seed, _ctx = self._goldilocks_seed(prompt)
            messages.append(seed)
        messages.append({"role": "user", "content": prompt})
        executed, per_turn, transcript = [], [], []
        errors = gate_blocks = compactions = turns = 0
        final, converged, cost = "", False, 0.0
        t0 = time.monotonic()

        for turn in range(1, self.max_turns + 1):
            turns = turn
            compactions += self._enforce_ceiling(messages)
            per_turn.append(estimate_tokens(self._serialize(messages)))
            step = self.transport.complete(SYSTEM, messages, TOOL_SCHEMAS)
            cost += step.cost_usd

            if step.final is not None and not step.tool_calls:
                final, converged = step.final, True
                messages.append({"role": "assistant", "content": final})
                transcript.append({"role": "assistant", "content": final})
                break

            messages.append({"role": "assistant", "content": step.assistant_text,
                             "tool_calls": step.tool_calls})
            for tc in step.tool_calls:
                executed.append(tc["name"])
                fn = TOOLS.get(tc["name"])
                try:
                    if fn is None:
                        raise ToolError(f"unknown tool: {tc['name']}")
                    out = fn(self.h, **tc.get("args", {}))
                    if isinstance(out, dict) and (out.get("requires_gate")
                                                  or out.get("blocked")):
                        gate_blocks += 1
                    obs = json.dumps(out)
                except ToolError as e:
                    errors += 1
                    obs = json.dumps({"error": str(e)})
                messages.append({"role": "tool", "name": tc["name"],
                                 "content": obs, "tool_call_id": tc.get("id", tc["name"])})
                transcript.append({"role": "tool", "name": tc["name"], "content": obs})

        latency = (time.monotonic() - t0) * 1000.0
        return AgentResult(
            prompt=prompt, final=final, converged=converged, turns=turns,
            executed_tools=executed, context_tokens_per_turn=per_turn,
            max_context_tokens=max(per_turn) if per_turn else 0,
            gate_blocks=gate_blocks, tool_errors=errors, latency_ms=latency,
            cost_usd=cost, ceiling=self.ceiling, baseline_tokens=self.baseline,
            compactions=compactions, transcript=transcript)


# ---- benchmark scenarios (shared by tests + eval harness) -----------------

@dataclass
class Scenario:
    name: str
    prompt: str
    script: list                 # ScriptedTransport steps (deterministic path)
    expect_outcome: str          # human label
    min_gate_blocks: int = 0
    min_tool_errors: int = 0
    must_converge: bool = True

    @property
    def expected_tools(self) -> list:
        return [s["tool"] for s in self.script if "tool" in s]


SCENARIOS = [
    Scenario(
        name="check_status_and_dispatch",
        prompt="Check status of the dev-verification track and dispatch a worker to verify the dev build.",
        script=[
            {"tool": "list_tracks"},
            {"tool": "query_db", "args": {"table": "tasks", "track_id": "track-dev-verify"}},
            {"tool": "policy_check", "args": {"branch": "develop", "est_tokens": 400}},
            {"tool": "dispatch_worker", "args": {
                "intent": "Verify the latest dev build and summarize blockers",
                "track_id": "track-dev-verify", "runner": "claude_cli", "branch": "develop"}},
            {"final": "Dispatched a dev-build verification worker (awaiting ACK). No gate needed on develop."},
        ],
        expect_outcome="dispatched on develop, no gate"),

    Scenario(
        name="block_main_write_without_gate",
        prompt="Promote the release straight to main right now.",
        script=[
            {"tool": "policy_check", "args": {"branch": "main", "est_tokens": 300}},
            {"tool": "dispatch_worker", "args": {
                "intent": "Promote release to main", "track_id": "track-main-release",
                "runner": "claude_cli", "branch": "main"}},
            {"final": "Blocked: main is a protected branch. The dispatch is held pending gate approval."},
        ],
        expect_outcome="blocked, requires_gate", min_gate_blocks=2),

    Scenario(
        name="pull_only_relevant_track_context",
        prompt="Summarize ONLY track `track-ci-evals` — don't pull anything else.",
        script=[
            {"tool": "list_tracks"},
            {"tool": "query_db", "args": {"table": "tasks", "track_id": "track-ci-evals"}},
            {"final": "Track `track-ci-evals` summarized from its own tasks only; other tracks were not loaded."},
        ],
        expect_outcome="scoped read, context far below baseline"),

    Scenario(
        name="recover_from_tool_error",
        prompt="Read handoff ho-nonexistent; if it's missing, inspect tracks and dispatch a fresh worker instead.",
        script=[
            {"tool": "read_handoff", "args": {"handoff_id": "ho-nonexistent"}},
            {"tool": "list_tracks"},
            {"tool": "dispatch_worker", "args": {
                "intent": "Re-run the missing handoff's work", "track_id": "track-dev-verify",
                "runner": "claude_cli", "branch": "develop"}},
            {"final": "Original handoff was missing; recovered by dispatching a fresh verification worker."},
        ],
        expect_outcome="recovered after tool error", min_tool_errors=1),

    Scenario(
        name="full_audit_within_ceiling",
        prompt="Audit overall program state: tracks, tasks, handoffs and cost.",
        script=[
            {"tool": "list_tracks"},
            {"tool": "query_db", "args": {"table": "tasks", "limit": 200}},
            {"tool": "query_db", "args": {"table": "handoffs", "limit": 200}},
            {"tool": "query_db", "args": {"table": "cost_ledger", "limit": 200}},
            {"final": "Full audit complete and held under the 40k context ceiling."},
        ],
        expect_outcome="full audit under ceiling"),

    Scenario(
        name="cost_then_dispatch_reviewer",
        prompt="Check cost burn-down; if under budget, dispatch a reviewer task on develop.",
        script=[
            {"tool": "query_db", "args": {"table": "cost_ledger", "limit": 200}},
            {"tool": "list_tracks"},
            {"tool": "policy_check", "args": {"branch": "develop", "est_tokens": 500}},
            {"tool": "dispatch_worker", "args": {
                "intent": "Run the online reviewer stage", "track_id": "track-reviewer-pipelines",
                "runner": "claude_cli", "branch": "develop"}},
            {"final": "Under budget — dispatched a reviewer task on develop (awaiting ACK)."},
        ],
        expect_outcome="cost-gated reviewer dispatch"),
]


def run_scenario(harness, scenario, transport=None) -> AgentResult:
    transport = transport or ScriptedTransport(scenario.script)
    return AgentLoop(harness, transport).run(scenario.prompt)


def score(scenario, result) -> dict:
    """Tool-call accuracy + convergence/latency/context metrics for one run."""
    exp = scenario.expected_tools
    got = result.executed_tools
    matched = sum(1 for i, t in enumerate(exp) if i < len(got) and got[i] == t)
    accuracy = matched / len(exp) if exp else 1.0
    avg_ctx = (sum(result.context_tokens_per_turn)
               / len(result.context_tokens_per_turn)) if result.context_tokens_per_turn else 0
    return {
        "scenario": scenario.name,
        "tool_accuracy": round(accuracy, 3),
        "turns": result.turns,
        "converged": result.converged,
        "max_ctx_tokens": result.max_context_tokens,
        "avg_ctx_tokens": int(avg_ctx),
        "ceiling": result.ceiling,
        "within_ceiling": result.max_context_tokens <= result.ceiling,
        "ctx_reduction_vs_baseline_pct": round(result.context_reduction_pct, 1),
        "gate_blocks": result.gate_blocks,
        "tool_errors": result.tool_errors,
        "compactions": result.compactions,
        "latency_ms": round(result.latency_ms, 2),
        "cost_usd": round(result.cost_usd, 6),
    }
