# VOYAGE — Autonomous Multi-Agent Team Harness

**Coordinate a whole crew of AI agents from a single chat interface.**

VOYAGE is a lightweight, fully generic orchestration harness that lets a team captain dispatch, monitor, and steer multiple AI coding agents in parallel — all from one browser tab. All program and product knowledge lives in `config/program.yaml`; zero hardcoding in Python or the UI.

---

## Key Features

- **Single-chat crew workspace** — persistent chat threads with auto-track inference; the captain just describes what they want and VOYAGE routes it to the right Work Track
- **Compact Left Active-Lane Rail + Detail Drawer** — always-visible mini-pills showing every live agent run; click any pill to open a full detail drawer with live logs, steer, and re-kick controls
- **Live Topology view** — interactive SVG dependency graph of tasks and agents; accessible via the `Topology` header button or Cmd+K palette
- **Autonomous Goal Continuation & Scoped Leases** — auto-goal mode re-dispatches work automatically; dev-namespace leases are scoped and expire cleanly
- **Dev Release Train & Human Gates** — batch queuing for dev-namespace deployments with configurable slot capacity, smoke checks, and mandatory human approval gates for protected branches
- **Compounding Team Memory** — per-project context chunks, decisions ledger, and direction-setting modal; searchable via `/api/context/search`
- **Multi-Runner support** — pluggable runners: Claude CLI, OpenCode CLI, OpenAI-compatible `/v1`, and plain Bash; configured entirely in YAML

---

## Quick Start

### Prerequisites

- Python 3.11+
- `pip install -r requirements.txt`
- (Optional) `node` on PATH — required only for the JS syntax tests

### Install

```bash
git clone https://github.com/vishnunarayanvenugopal/Voyage.git
cd Voyage
pip install -r requirements.txt
```

### Configure

Copy and edit the sample configs:

```bash
# Edit org-level policy caps (read-only baseline)
vi config/org.yaml

# Edit program, runners, tracks, members, and automations
vi config/program.yaml
```

At minimum, set the runner `env` vars for whichever runner you use (e.g. `HELIX_BASE_URL` / `HELIX_API_KEY` for the OpenAI-compatible runner).

### Run

```bash
./run.sh
# → http://127.0.0.1:8787
```

A fresh SQLite DB and seeded Work Tracks are created automatically on first run.

---

## Architecture

```
Captain ──▶ Harness (director/app.py)
             │
             ├─ PolicyGate (policy.py)   Layer-1 branch/env/budget/secret guards
             │                            → Layer-2 command-shims (optional)
             ├─ RunnerRegistry            Claude CLI · OpenAI-compat · OpenCode · Bash
             ├─ Monitor (monitor.py)      Periodic anomaly detector + auto-kicker
             ├─ Train (train.py)          Dev release train + slot scheduler
             ├─ Chat (chat.py)            LLM brain + reply-format builder
             ├─ Context RAG               Chunk store + semantic search
             └─ SQLite (db.py)
                  tracks · sub_tracks · tasks · agent_runs · handoffs
                  acks · todos · cost_ledger · locks · decisions · automations

Web UI (director/static/index.html)
  └─ stdlib http.server (director/server.py) ── JSON API (/api/*)
```

### UI Panels

| Tab | Purpose |
|-----|---------|
| **Tracks** | 8-column Work Track board; tasks per sub-track |
| **Agents / Live** | Active lane accordion with stage pipeline + controls |
| **Handoffs** | ACK / Keep / Remove / Approve Gate for runner handoffs |
| **Assign** | Dispatch new work with runner + track selection |
| **Cost** | Burn-down by runner and Work Track |
| **Train** | Dev release train queue, slot bars, crew load |
| **Memory** | Context chunks, decisions ledger, direction modal |
| **Topology** | Interactive dependency graph (tree / star layouts) |

---

## Configuration & Customization

All configuration lives under `config/`:

```
config/
  org.yaml            ← L0 org-wide policy caps (read-only baseline)
  program.yaml        ← L1 program config: runners, tracks, members, monitor, train, automations
  projects/
    proj-alpha.yaml   ← per-project overrides (optional)
    proj-beta.yaml
```

### Adding a project

Add an entry to `projects:` in `program.yaml`:

```yaml
projects:
  - id: my-project
    name: "My Project"
    description: "Description shown in the UI dropdown"
```

Then create `config/projects/my-project.yaml` for project-level overrides.

### Adding a runner

Add an entry to `runners:` in `program.yaml`:

```yaml
runners:
  - id: my_runner
    label: "My Runner"
    type: openai_compatible        # or: claude_cli | opencode_cli | bash
    base_url_env: MY_RUNNER_URL
    api_key_env: MY_RUNNER_KEY
    model: my-model-name
    cost_category: llm
    enabled: true
```

### Adding Work Tracks

Add entries to `tracks:` in `program.yaml`. The UI board, dispatch dropdown, and reply format builder are all driven by this list — no code changes needed.

---

## Testing

```bash
# Fast subset (config guard + generic tests)
python3 -m pytest tests/test_generic_config.py -v

# Full suite
python3 -m pytest -q
```

The test suite covers: DB operations, PolicyGate, RunnerRegistry, monitor/auto-kicker, release train, context RAG, chat reply-format builder, task logs, Team UI, Big UI v4 (requires `node`).

---

## Project Layout

```
director/           Core Python package
  app.py            Harness + HTTP router
  server.py         stdlib HTTP server + MCP endpoint
  config.py         YAML config loader + L0/L1 tightening validator
  db.py             SQLite schema + all queries
  policy.py         Layer-1 policy gate
  runners.py        Pluggable runner registry
  monitor.py        Anomaly detector + auto-kicker + automations
  train.py          Dev release train scheduler
  chat.py           LLM brain + reply-format builder
  context_rag.py    Context chunk store + search
  locks.py          Distributed lock primitives
  static/
    index.html      Single-file SPA (no build step)
config/             All program/product knowledge lives here
scripts/            DB init, migration, eval, sync utilities
tests/              pytest suite (~500 tests)
```

---

## License

MIT
