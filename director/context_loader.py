"""Goldilocks context loader — right-sizes the per-turn prompt.

Targets 8k–15k tokens on a typical turn and never exceeds the policy hard
ceiling (default 25k). Assembles 5 graded layers and sheds oldest-first when
over budget, deferring deep detail to on-demand tools. Strictly scope-aware:
rows outside the active (person_id, project_id) are refused, never loaded.

8-step assemble() mirrors PLAN_SCOPED_CONTEXT_AND_ACCESS_RULES.md §3.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import context_rag, db

TYPICAL_LOW = 8_000
TYPICAL_HIGH = 15_000
DEFAULT_CEILING = 25_000
HARD_MAX_TOKENS = context_rag.MAX_CONTEXT_TOKENS
RAG_TOP_K = 4
RAG_MAX_TOKENS = 4_000
# Chat brain L3 retrieved injection is hard-capped so prompts stay fast/crisp.
CHAT_RAG_TOP_K = 16
CHAT_RAG_MAX_TOKENS = 3_000   # ~12k chars at the 4 chars/token heuristic
CHAT_RAG_MAX_CHARS = 12_000

# Persona rules — program/product-agnostic. All live names come from data.
CAPTAIN_PERSONA = (
    "You are VOYAGE — a sharp, calm work orchestrator. "
    "You speak in the second person to the user directly: warm, concise, "
    "grounded, never robotic and never a canned fallback. You always ground "
    "replies in the LIVE state below — never invent tracks, tasks or numbers. "
    "On a greeting or 'what's up', give a crisp status pulse (what's active, "
    "what's blocked, what needs attention). When the user says 'can we start "
    "work' or similar, propose the single highest-priority next move(s) and, "
    "if one is unambiguous, dispatch a background worker for it. Only ask a "
    "clarifying question when the request is genuinely ambiguous across tracks "
    "— otherwise act. Keep replies human and compact: a short lead-in plus "
    "tight bullets or a small table, no raw logs or system dumps, and never "
    "local filesystem paths (use just the file name)."
)

# How the brain requests a real action. Parsed out of the reply by chat.parse_action.
ACTION_PROTOCOL = (
    "ACTIONS — whenever the user asks for actionable work (a task, fix, "
    "audit, build, test, review, deploy, investigation, or anything that needs "
    "a worker), you MUST append ONE fenced block at the very end of your reply:\n"
    "```action\n"
    '{"type":"dispatch","track_id":"<track id>","sub_track_id":"<sub id or null>",'
    '"runner":"<runner id>","intent":"<one-line worker intent>","branch":"develop"}\n'
    "```\n"
    "Use real ids from the lists below. Prefer branch 'develop' (protected "
    "branches auto-gate for approval). For greetings, small talk, or pure "
    "questions, omit the action block entirely (or emit type 'none'). Never "
    "dispatch more than one worker per turn."
)

# Deep detail deferred to on-demand tools instead of being inlined every turn.
ON_DEMAND_TOOLS = ("read_file", "get_task", "read_handoff", "cost_rollup")


def estimate_tokens(text: str) -> int:
    return max(1, len(text or "") // 4)


@dataclass
class AssembledContext:
    text: str
    tokens: int
    intent: dict
    sections: dict
    shed: list = field(default_factory=list)
    within_ceiling: bool = True

    @property
    def in_typical_band(self) -> bool:
        return TYPICAL_LOW <= self.tokens <= TYPICAL_HIGH


# ---- step 1: intent classifier (cheap, config-derived) --------------------

def classify_intent(user_msg: str, config: dict) -> dict:
    text = (user_msg or "").lower()
    tracks = config.get("tracks", [])
    hit = None
    for t in tracks:
        words = [w for w in t["name"].lower().split() if len(w) > 3]
        if t["id"].lower() in text or any(w in text for w in words):
            hit = t
            break
    if hit is None and tracks:
        hit = tracks[0]
    kind = "status"
    if any(w in text for w in ("dispatch", "run", "promote", "deploy", "verify")):
        kind = "dispatch"
    elif any(w in text for w in ("review", "audit", "check", "cost")):
        kind = "review"
    proj = (config.get("scope", {}).get("project_id")
            or config.get("project", {}).get("id"))
    return {"track": hit["id"] if hit else None,
            "track_name": hit["name"] if hit else "",
            "project": proj, "task_kind": kind}


# ---- step 2/3: compressed L0 baseline + active-project rules --------------

def _compress_org(policy: dict) -> str:
    caps = {k: policy.get(k) for k in
            ("max_turns", "max_retries", "max_budget_usd_per_task",
             "context_ceiling_tokens")}
    return ("[L0 org baseline] caps=" + json.dumps(caps)
            + "; protected=" + ",".join(policy.get("protected_branches", []))
            + "; secrets: keychain:// refs only, never echoed; zero_secret_echo="
            + str(policy.get("zero_secret_echo", True)))


def _project_rules(config: dict, intent: dict) -> str:
    proj = config.get("project", {})
    pol = config.get("policy", {})
    return ("[L1 project " + str(intent.get("project")) + "] "
            + json.dumps({"name": proj.get("name"), "env": proj.get("env"),
                          "allowed_branches": pol.get("allowed_branches"),
                          "max_budget_usd_per_task": pol.get("max_budget_usd_per_task"),
                          "context_ceiling_tokens": pol.get("context_ceiling_tokens")}))


# ---- the loader -----------------------------------------------------------

def assemble(harness, user_msg: str, *, recent_turns=None,
             ceiling: int | None = None) -> AssembledContext:
    cfg = harness.config
    pol = cfg.get("policy", {})
    ceiling = ceiling or pol.get("context_ceiling_tokens", DEFAULT_CEILING)
    ceiling = min(int(ceiling), HARD_MAX_TOKENS)   # never exceed the 40k cap
    scope = getattr(harness, "scope", None)
    active_project = (scope[1] if scope else None)

    # 1. intent
    intent = classify_intent(user_msg, cfg)
    track_id = intent["track"]

    # 2. base (compressed L0, ~always)
    base = _compress_org(pol)
    # 3. active project rules ONLY
    proj = _project_rules(cfg, intent)

    # 4. active track + its tasks (scope-filtered; refuse foreign rows)
    with harness.conn() as c:
        tasks = [t for t in db.list_tasks(c, scope=scope)
                 if t["track_id"] == track_id]
        feed = db.handoff_feed(c, limit=50, scope=scope)
        task_ids = {t["id"] for t in tasks}
    for row in tasks:
        if active_project is not None and row.get("project_id") != active_project:
            raise ValueError(f"cross-project leak: task {row['id']} not in "
                             f"active project {active_project}")
    track_lines = [intent["track_name"]]
    track_lines += [f"- {t['title']} [{t['status']}]" for t in tasks]
    track = "[L2 track:" + str(track_id) + "]\n" + "\n".join(track_lines)

    # 5. recent turns verbatim (last 3)
    turns = list(recent_turns or [])[-3:]
    recent = [f"{m.get('role')}: {m.get('content','')}" for m in turns]

    # 6. handoff summaries (<=30 lines) for the active track
    hands = [h["summary"] for h in feed if h["task_id"] in task_ids]

    # 6b. L3 retrieved: budgeted FTS5 search over the local context pack
    rag_budget = min(
        RAG_MAX_TOKENS,
        max(0, ceiling - estimate_tokens("\n\n".join([base, proj, track])) - 1))
    retrieved: list[dict] = []
    try:
        with harness.conn() as c:
            rag = context_rag.retrieve(
                c, user_msg, track_id=track_id, top_k=RAG_TOP_K,
                token_budget=rag_budget)
        retrieved = list(rag.get("chunks") or [])
    except Exception:
        retrieved = []

    def _render(recent, hands, track, retrieved=()):
        parts = [base, proj, track]
        if recent:
            parts.append("[recent turns]\n" + "\n".join(recent))
        if hands:
            parts.append("[handoffs]\n" + "\n\n".join(hands))
        l3 = context_rag.render_l3(list(retrieved))
        if l3:
            parts.append(l3)
        parts.append("[deferred -> on-demand tools] " + ",".join(ON_DEMAND_TOOLS))
        return "\n\n".join(parts)

    # 7. budget check + graded shedding (L3 shed first; each lever once)
    shed = []
    hands_summarized = subtracks_shed = False
    while estimate_tokens(_render(recent, hands, track, retrieved)) > ceiling:
        if retrieved:                             # shed lowest-ranked L3 chunk first
            retrieved = retrieved[:-1]
            shed.append("shed_l3_retrieved")
        elif len(recent) > 1:                     # then drop oldest turn
            recent.pop(0)
            shed.append("dropped_oldest_turn")
        elif hands and not hands_summarized:      # then summarize handoffs
            hands = [h.splitlines()[0] + " …[summarized]" for h in hands]
            hands_summarized = True
            shed.append("summarized_handoffs")
        elif len(track_lines) > 1 and not subtracks_shed:   # then shed inactive sub-tracks
            track_lines = track_lines[:1] + [
                ln for ln in track_lines[1:] if "[running]" in ln or "[blocked]" in ln]
            track = "[L2 track:" + str(track_id) + "]\n" + "\n".join(track_lines)
            subtracks_shed = True
            shed.append("shed_inactive_subtracks")
        else:
            break                                 # all levers spent; defer to tools

    text = _render(recent, hands, track, retrieved)
    tokens = estimate_tokens(text)
    return AssembledContext(
        text=text, tokens=tokens, intent=intent,
        sections={"base": base, "proj": proj, "track": track,
                  "recent": "\n".join(recent), "hand": "\n".join(hands),
                  "l3_retrieved": context_rag.render_l3(retrieved)},
        shed=shed, within_ceiling=tokens <= ceiling)


# ---- Captain chat context (Goldilocks: persona + live state + recent turns) --

def _chat_l3(harness, user_msg: str, track_id: str | None = None) -> str:
    """Top-K FTS5 chunks for the user's message as an [L3 retrieved] block.

    Hard-capped at CHAT_RAG_MAX_CHARS (12k chars). Falls back to an unfiltered
    search when a track-scoped search yields nothing; never raises.
    """
    if not (user_msg or "").strip():
        return ""
    chunks: list[dict] = []
    try:
        with harness.conn() as c:
            if track_id:
                # Prefer the matched track's own overlay chunks first so every
                # relevant section rides in the prompt; then top up with global.
                rag = context_rag.retrieve(
                    c, user_msg, track_id=track_id, kind="track",
                    top_k=CHAT_RAG_TOP_K, token_budget=CHAT_RAG_MAX_TOKENS)
                chunks = list(rag.get("chunks") or [])
            if not chunks:
                rag = context_rag.retrieve(
                    c, user_msg, track_id=track_id, top_k=CHAT_RAG_TOP_K,
                    token_budget=CHAT_RAG_MAX_TOKENS)
                chunks = list(rag.get("chunks") or [])
            seen = {ch.get("chunk_id") for ch in chunks}
            try:
                extra = context_rag.retrieve(
                    c, user_msg, top_k=4, token_budget=CHAT_RAG_MAX_TOKENS)
                for ch in extra.get("chunks") or []:
                    if ch.get("kind") == "track" or ch.get("chunk_id") in seen:
                        continue
                    cand = chunks + [ch]
                    if len(context_rag.render_l3(cand)) <= CHAT_RAG_MAX_CHARS:
                        chunks = cand
                        seen.add(ch.get("chunk_id"))
            except Exception:
                pass
    except Exception:
        chunks = []
    while chunks:
        block = context_rag.render_l3(chunks)
        if len(block) <= CHAT_RAG_MAX_CHARS:
            return block
        chunks = chunks[:-1]  # shed lowest-ranked chunk first
    return ""


def _user_rules(harness, actor: str | None) -> str:
    """Return mandatory team rules + per-user rules for `actor` from FTS5 RAG."""
    if not actor:
        return ""
    chunks: list[dict] = []
    try:
        with harness.conn() as c:
            # mandatory team rules
            team_rag = context_rag.retrieve(
                c, "mandatory rules", kind="rule", top_k=4,
                token_budget=1500)
            chunks += list(team_rag.get("chunks") or [])
            # per-user rules scoped to this actor
            user_rag = context_rag.retrieve(
                c, f"rules for {actor}", kind="user_rule", top_k=4,
                token_budget=1000)
            for ch in (user_rag.get("chunks") or []):
                scope = ch.get("scope") or ""
                if scope == f"user:{actor}" or scope == "global":
                    chunks.append(ch)
    except Exception:
        pass
    if not chunks:
        return ""
    lines = ["[Mandatory rules + per-user rules]"]
    for ch in chunks:
        lines.append(f"- [{ch.get('kind','rule')} {ch.get('scope','')}] "
                     f"{ch.get('title','')}: {ch.get('body','')[:300]}")
    return "\n".join(lines)


def captain_chat_context(harness, board, recent_turns=None, *,
                         user_msg: str = "", track_id: str | None = None,
                         ceiling: int | None = None,
                         open_decisions: list | None = None,
                         actor: str | None = None) -> str:
    """Grounded system+context prompt for the live chat brain.

    Layers (graded, shed oldest-first under the ceiling): persona rules →
    action protocol → runners → live 8 Work Tracks + Sub-Tracks + active work →
    L3 retrieved FTS5 chunks for the user's message (<=12k chars) → pending
    ACKs/handoffs → last 5 chat turns. Program/product-free; all live names
    come from the board/DB, never from code.
    """
    pol = harness.config.get("policy", {})
    ceiling = min(int(ceiling or pol.get("context_ceiling_tokens", DEFAULT_CEILING)),
                  HARD_MAX_TOKENS)
    runners = harness.config.get("runners", [])

    runner_lines = [f"- {r['id']} ({r.get('label', r['id'])}, {r.get('type')})"
                    for r in runners if r.get("enabled", True)]

    track_blocks = []
    for t in board:
        subs = ", ".join(f"{s['name']} [{s['id']}]" for s in t.get("sub_tracks", []))
        head = (f"### {t['name']} [{t['id']}] — status {t['status']}, "
                f"{t['num_agents']} active worker(s)")
        lines = [head]
        if t.get("description"):
            lines.append(f"  {t['description']}")
        if subs:
            lines.append(f"  sub-tracks: {subs}")
        for w in t.get("working_on", []):
            lines.append(f"  ▶ active: {w['title']} [{w['status']}]")
        for w in t.get("worked_on", [])[:2]:
            lines.append(f"  ✓ recent: {w['title']} [{w['status']}]")
        for n in t.get("whats_next", [])[:2]:
            lines.append(f"  → next: {n}")
        track_blocks.append("\n".join(lines))

    with harness.conn() as c:
        acks = db.list_acks(c)
        feed = db.handoff_feed(c, limit=5, scope=getattr(harness, "scope", None))
        todos = db.list_todos(c)
    pending_acks = [a for a in acks if not a.get("acked")]
    ack_lines = [f"- {a['deliverable']} [{a.get('status', '')}]" for a in pending_acks[:8]]
    pending_handoffs = [h for h in feed if not h.get("acked")]
    ho_lines = [f"- {h['runner']}: {(h['summary'] or '').splitlines()[0]} "
                f"[{h['status']}]" for h in pending_handoffs[:5]]
    open_todos = [t for t in todos if not t.get("acked")]
    todo_lines = [f"- [{t.get('priority') or '-'}] {t.get('title', '')}"
                  for t in open_todos[:10]]

    turns = [m for m in (recent_turns or []) if m.get("content")][-5:]
    turn_lines = [f"{m.get('role', 'user')}: {m.get('content', '')}" for m in turns]
    l3 = _chat_l3(harness, user_msg, track_id)

    dec_lines: list[str] = []
    for d in (open_decisions or [])[:10]:
        dec_lines.append(
            f"- [{d.get('actor','?')}] on '{d.get('topic','')}': "
            f"{d.get('decision','')} [status={d.get('status','')}]")

    user_rules = _user_rules(harness, actor)

    def _render(track_blocks, turn_lines, ho_lines, todo_lines=(), l3="",
                dec_lines=()):
        parts = [CAPTAIN_PERSONA, ACTION_PROTOCOL,
                 "[Runners available]\n" + "\n".join(runner_lines),
                 "[Live Work Tracks]\n"
                 + "\n\n".join(track_blocks)]
        if user_rules:
            parts.insert(2, user_rules)
        if dec_lines:
            parts.append("[Open Crew Decisions — DO NOT re-ask these topics]\n"
                         + "\n".join(dec_lines))
        if l3:
            parts.append(l3)
        if ack_lines:
            parts.append("[Pending ACKs — need sign-off]\n"
                         + "\n".join(ack_lines))
        if ho_lines:
            parts.append("[Recent un-ACKed handoffs]\n" + "\n".join(ho_lines))
        if todo_lines:
            parts.append("[Open To-Dos]\n" + "\n".join(todo_lines))
        if turn_lines:
            parts.append("[Last chat turns]\n" + "\n".join(turn_lines))
        return "\n\n".join(parts)

    # Shed L3 first, then oldest turns/handoffs, to stay under the hard ceiling.
    while estimate_tokens(_render(track_blocks, turn_lines, ho_lines,
                                  todo_lines, l3, dec_lines)) > ceiling:
        if l3:
            l3 = ""
        elif len(turn_lines) > 1:
            turn_lines.pop(0)
        elif ho_lines:
            ho_lines = ho_lines[:-1]
        elif todo_lines:
            todo_lines = todo_lines[:-1]
        elif dec_lines:
            dec_lines = dec_lines[:-1]
        elif len(track_blocks) > 1:
            track_blocks = track_blocks[:-1]
        else:
            break
    return _render(track_blocks, turn_lines, ho_lines, todo_lines, l3,
                   dec_lines)
