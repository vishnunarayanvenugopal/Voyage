# Captain Work Harness (Phase 2c — Natural Chat + Auto-Track + Per-User Tracks)

Thin, generic orchestrator: a Captain sets intent, work fans out to pluggable
runners, state is durable in SQLite, cost is capped, guardrails are enforced in
code (not the prompt). **100% generic** — all program knowledge lives in
`config/program.yaml`; zero product hardcoding in Python/UI.

## Phase 2 additions

- **Chat-first UI** (`director/static/index.html`): persistent chat threads in
  `director.db`, markdown rendering, inline **dispatch / tool-call cards**, and a
  toggleable right **sub-UI panel** (Work Tracks · Handoffs/ACKs · Cost) so the
  Captain chats naturally while watching live track health beside it.
- **Natural chat + auto-track inference** (`director/chat.py`): the Captain just
  says what they're working on — a keyword/intent classifier (plus a live LLM via
  the configured OpenAI-compatible runner when env creds are set) maps it onto a
  Work Track + Sub-Track; if nothing fits, it asks which track. Greetings get a
  warm reply, never a robotic "name a track".
- **Per-user configurable tracks**: the Work Tracks panel has a **＋ Add / Edit
  Track** modal to create/rename/delete tracks & sub-tracks per person/project.
- **Cost by category AND by work track**: the Cost panel shows spend per category
  and per Work Track (highest-spend first).
- **Real tool-calling agent loop** (`director/agent_loop.py`): bounded loop over
  5 tools (`list_tracks · query_db · policy_check · dispatch_worker · read_handoff`)
  that enforces the **≤40k context ceiling** (oldest observations compacted every
  turn) and the **Policy Gate** (protected-branch dispatches come back blocked).
- **6-scenario benchmark** (`scripts/eval_agent_loop.py`): deterministic & offline
  by default (100% in unit tests); `--live` runs the same scenarios against a real
  OpenAI-compatible `/v1` backend and scores tool-call accuracy, turns-to-converge,
  context tokens/turn vs the 246k flat-prompt baseline, latency and cost.

```bash
python3 scripts/eval_agent_loop.py                 # deterministic, offline
HELIX_BASE_URL=… HELIX_API_KEY=… \
python3 scripts/eval_agent_loop.py --live --runner helix_v1 --model claude-opus-4-8
```

## Launch (1 command)

```bash
./run.sh            # → http://127.0.0.1:8787
```

Fresh DB + seeded tracks are created automatically on first run.

## Architecture

```
Captain ──▶ Harness (app.py)          thin core, ≤40k ctx/turn, rehydrates from DB
             ├─ PolicyGate (policy.py) Layer-1: branch/env gates, turn/retry/budget
             │                          caps, ≤40k ctx ceiling, zero-secret-echo
             │                          → Layer-2 shell via ~/.config/.../command-shims
             ├─ RunnerRegistry         Claude CLI · OpenAI-compat /v1 · bash (by config)
             ├─ Handoff Collector      every worker → schema'd ≤30-line handoff + cost
             └─ SQLite (db.py)         tracks·sub_tracks·tasks·handoffs·acks·todos·cost_ledger
Web UI (static/index.html) ─ stdlib http.server (server.py) ─ JSON API
```

### Web UI panels
1. **Work Tracks & Sub-Tracks Board** — 6 columns, 100% from config.
2. **Captain Intent Box** — directive + auto-inferred Track/Sub-Track + Runner → dispatch.
3. **Handoff & ACK Feed + Gate Approvals** — ACK / Keep / Remove / Approve Gate.
4. **Cost Burn-Down & Budget** — live rollup by runner & category.

## DB

- `scripts/init_db.py` — fresh `director.db`, seed 8 tracks from config.
- `scripts/migrate_from_program_tracker.py` — imports ONLY open/active items
  from the legacy `program_tracker.db` (opened **read-only**, never mutated).

```bash
python3 scripts/migrate_from_program_tracker.py --dry-run
python3 scripts/migrate_from_program_tracker.py
```

## Test

```bash
python3 -m pytest -q          # DB · Policy Gate · Runners · API · generic-config guard
```
