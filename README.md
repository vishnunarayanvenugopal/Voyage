# VOYAGE — Autonomous Multi-Agent Team Harness

**Coordinate a whole crew of AI coding agents from a single chat interface.**

![Python](https://img.shields.io/badge/python-3.11%2B-blue?logo=python&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-green)
![Tests](https://img.shields.io/badge/tests-500%2B-brightgreen?logo=pytest)
![Daemon](https://img.shields.io/badge/daemon-outbound--only-orange?logo=shield)
![Zero deps](https://img.shields.io/badge/runtime%20deps-stdlib%20only-lightgrey)

VOYAGE is a lightweight, fully generic orchestration harness. Dispatch, monitor, and steer multiple AI coding agents in parallel — all from one browser tab. All program and product knowledge lives in `config/program.yaml`; zero hardcoding in Python or the UI.

---

## Feature Matrix

| Feature | What it does |
|---|---|
| **Single-Chat Crew Workspace** | Persistent chat threads with auto-track inference — describe the goal, VOYAGE routes it |
| **Compact Active-Lane Rail + Detail Drawer** | Always-visible mini-pills for every live agent run; click to open live logs, steer, re-kick |
| **Live /topology Graph** | Interactive SVG dependency graph of tasks and agents; tree or star layout |
| **Scoped Leases & Dev Release Train** | Dev-namespace leases expire cleanly; batch queuing with slot capacity + human approval gates |
| **Compounding Team Memory** | Per-project context chunks, decisions ledger, direction modal; searchable via `/api/context/search` |
| **Fail-Closed Outbound Daemon** | Optional local worker node: outbound-only HTTPS, zero inbound ports, blocks IMDS + credential dumps |
| **Multi-Runner Pluggable Backends** | Claude CLI, OpenCode CLI, OpenAI-compatible `/v1`, plain Bash — swap via YAML |

---

## Quick Start

```bash
# 1 — clone
git clone https://github.com/vishnunarayanvenugopal/Voyage.git
cd Voyage

# 2 — install (stdlib only; PyYAML + pytest)
pip install -r requirements.txt

# 3 — run  (creates director.db + seeds tracks on first launch)
./run.sh
# → http://127.0.0.1:8787
```

Set runner credentials before dispatching work (see [Customizing config](#customizing-config) below).

---

## Architecture

```mermaid
graph TD
    Captain["👤 Captain (browser)"]
    UI["Web UI\ndirector/static/index.html"]
    Server["HTTP Server\ndirector/server.py :8787"]
    Harness["Harness\ndirector/app.py"]
    PG["PolicyGate\npolicy.py\nLayer-1 guards"]
    RR["RunnerRegistry\nrunners.py\nClaude · OpenAI · Bash"]
    Mon["Monitor\nmonitor.py\nauto-kicker"]
    Train["Train\ntrain.py\nrelease scheduler"]
    Chat["Chat\nchat.py\nLLM brain"]
    RAG["ContextRAG\ncontext_rag.py"]
    DB["SQLite\ndirector.db"]
    Daemon["Local Daemon\ndirector/daemon.py\noutbound-only"]
    Hub["Hub\n(remote VOYAGE instance)"]

    Captain -->|browser| UI
    UI -->|JSON API| Server
    Server --> Harness
    Harness --> PG
    Harness --> RR
    Harness --> Mon
    Harness --> Train
    Harness --> Chat
    Harness --> RAG
    Harness --> DB
    Daemon -->|outbound HTTPS only| Hub
    Hub -->|long-poll jobs| Daemon
```

### UI Panels

| Tab | Purpose |
|---|---|
| **Tracks** | 8-column Work Track board; tasks per sub-track |
| **Agents / Live** | Active lane accordion with stage pipeline + controls |
| **Handoffs** | ACK / Keep / Remove / Approve Gate for runner handoffs |
| **Assign** | Dispatch new work with runner + track selection |
| **Cost** | Burn-down by runner and Work Track |
| **Train** | Dev release train queue, slot bars, crew load |
| **Memory** | Context chunks, decisions ledger, direction modal |
| **Topology** | Interactive dependency graph (tree / star layouts) |

---

## Project Layout

```
Voyage/
├── run.sh                    ← one-command launch
├── requirements.txt          ← PyYAML + pytest (stdlib runtime)
├── Dockerfile                ← non-root, port 8787
├── config/
│   ├── org.yaml              ← L0 policy caps (read-only baseline)
│   ├── program.yaml          ← L1 runners · tracks · members · monitor · train
│   └── projects/             ← per-project overrides (optional)
├── director/                 ← core Python package
│   ├── app.py                ← harness + HTTP router
│   ├── server.py             ← stdlib HTTP server + MCP endpoint
│   ├── config.py             ← YAML loader + L0/L1 tightening validator
│   ├── db.py                 ← SQLite schema + all queries
│   ├── policy.py             ← Layer-1 policy gate
│   ├── runners.py            ← pluggable runner registry
│   ├── monitor.py            ← anomaly detector + auto-kicker + automations
│   ├── train.py              ← dev release train scheduler
│   ├── chat.py               ← LLM brain + reply-format builder
│   ├── context_rag.py        ← context chunk store + search
│   ├── daemon.py             ← outbound-only local daemon worker
│   └── static/index.html    ← single-file SPA (no build step)
├── scripts/                  ← DB init, migration, eval utilities
├── team-context/             ← knowledge pack (rules · architecture · workflows)
└── tests/                    ← pytest suite (500+ tests, 33 modules)
```

---

<details>
<summary><strong>Running the Secure Local Daemon</strong></summary>

The daemon connects your local machine to a remote VOYAGE hub. It opens **zero inbound ports** — all connectivity is outbound HTTPS only.

```bash
python -m director.daemon \
  --hub  https://your-hub.example.com \
  --token <node-token-from-hub> \
  --workspace /home/user/projects \
  [--name   mynode] \
  [--poll-interval 2]
```

**What the daemon blocks (fail-closed policy):**

| Pattern | Blocked reason |
|---|---|
| `169.254.169.254` | AWS / Azure IMDS credential endpoint |
| `metadata.google.internal` | GCP metadata server |
| `printenv AWS_*` / `env \| grep secret` | Env-var exfiltration |
| `cat ~/.aws/credentials` | AWS credential file read |
| `cat ~/.kube/config` | Kubernetes credential file read |
| `cat ~/.ssh/id_rsa` | SSH private key read |
| `/proc/*/environ` | Process environment dump |
| `curl / wget 169.254.*` | IMDS via HTTP client |

Any blocked command returns a `PolicyViolation` error; the job result is posted back to the hub as failed — no silent pass-through.

**Workspace boundary:** the daemon refuses any path outside `--workspace`. Attempts to escape via `../` are rejected as `WorkspaceBreach`.

**Hub kill-switch:** a `410 Gone` from the hub causes the daemon to exit cleanly (`KillSwitch`).

</details>

<details>
<summary><strong>Customizing config/program.yaml & config/org.yaml</strong></summary>

All program knowledge lives in `config/program.yaml`. Edit it to retarget VOYAGE at any project — no code changes needed.

#### Add a runner

```yaml
runners:
  - id: my_runner
    label: "My Runner"
    type: openai_compatible        # claude_cli | opencode_cli | bash | openai_compatible
    base_url_env: MY_RUNNER_URL    # env var holding the base URL
    api_key_env:  MY_RUNNER_KEY    # env var holding the API key
    model: my-model-name
    cost_category: llm
    enabled: true
```

Export the env vars before running:

```bash
export MY_RUNNER_URL=https://api.example.com/v1
export MY_RUNNER_KEY=sk-...
./run.sh
```

#### Add a Work Track

```yaml
tracks:
  - id: my-track
    name: "My Track"
    description: "What this track does"
    sub_tracks:
      - id: my-track/phase-1
        name: "Phase 1"
      - id: my-track/phase-2
        name: "Phase 2"
```

The UI board, dispatch dropdown, and reply-format builder update automatically.

#### Add a project

```yaml
projects:
  - id: my-project
    name: "My Project"
    description: "Description shown in the UI dropdown"
```

Then create `config/projects/my-project.yaml` for project-level policy overrides.

#### org.yaml — L0 policy ceiling

`config/org.yaml` is the read-only platform ceiling. Values here can only be **tightened** by `program.yaml`, never loosened. Key knobs:

```yaml
policy:
  max_turns: 8
  max_retries: 2
  max_budget_usd_per_task: 10.0
  context_ceiling_tokens: 25000
```

</details>

<details>
<summary><strong>Key HTTP API Endpoints</strong></summary>

All endpoints are served at `http://127.0.0.1:8787` (or `DIRECTOR_PORT`).

#### Read (GET)

| Endpoint | Description |
|---|---|
| `GET /healthz` | Liveness probe — `{"ok": true}` |
| `GET /api/config` | Loaded program config |
| `GET /api/projects` | Project list |
| `GET /api/tracks` | Tracks + sub-tracks |
| `GET /api/tasks` | All tasks (filterable by project/track) |
| `GET /api/agents` | Active and recent agent runs |
| `GET /api/agents/kpis` | Aggregated KPIs |
| `GET /api/handoffs` | Pending handoffs |
| `GET /api/acks` | ACK queue |
| `GET /api/cost` | Cost ledger by runner / track |
| `GET /api/memory` | Context chunks + decisions |
| `GET /api/topology` | Task dependency graph |
| `GET /api/team/members` | Member presence + assignments |
| `GET /api/team/locks` | Active distributed locks |
| `GET /api/train/status` | Release train status |
| `GET /api/train/slots` | Slot capacity view |
| `GET /api/monitor/status` | Monitor + anomaly status |
| `GET /api/mcp` | MCP tool manifest |
| `GET /api/daemon/nodes` | Registered daemon nodes |

#### Write (POST)

| Endpoint | Description |
|---|---|
| `POST /api/dispatch` | Dispatch a new task to a runner |
| `POST /api/chat/stream` | Streaming chat with LLM brain |
| `POST /api/context/sync` | Sync context chunk store |
| `POST /api/context/query` | Semantic context search |
| `POST /api/monitor/tick` | Manual monitor tick |
| `POST /api/monitor/toggle` | Enable / disable monitor |

</details>

<details>
<summary><strong>Running Tests</strong></summary>

```bash
# Fast smoke test (config guard)
python3 -m pytest tests/test_generic_config.py -v

# Full suite
python3 -m pytest -q

# Single module
python3 -m pytest tests/test_policy.py -v
```

The suite covers: config loading · DB operations · PolicyGate · RunnerRegistry · monitor/auto-kicker · release train · context RAG · chat reply-format · task logs · Team UI · Big UI v4 · daemon security policy · topology graph · handoffs + ACKs.

> **Note:** Big UI v4 tests (`test_voyage_big_ui_v4.py`) require `node` on `PATH` for JS syntax checks. All other tests run with Python only.

Environment variables used in tests:

| Variable | Purpose |
|---|---|
| `CAPTAIN_DISABLE_LIVE=1` | Skip live Claude CLI calls (set automatically in CI) |
| `DIRECTOR_PORT` | Override server port (default `8787`) |

</details>

---

## Docker

```bash
docker build -t voyage .
docker run -p 8787:8787 voyage
# → http://localhost:8787
```

Runs as non-root (UID 65532).

---

## License

MIT
