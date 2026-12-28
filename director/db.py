"""Durable SQLite state: clean fresh schema + DAO. Single source of truth."""
from __future__ import annotations

import os
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "director.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT,
    order_index INTEGER DEFAULT 0,
    person_id   TEXT,
    project_id  TEXT,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sub_tracks (
    id          TEXT PRIMARY KEY,
    track_id    TEXT NOT NULL REFERENCES tracks(id),
    name        TEXT NOT NULL,
    status      TEXT DEFAULT 'active',
    order_index INTEGER DEFAULT 0,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id            TEXT PRIMARY KEY,
    track_id      TEXT,
    sub_track_id  TEXT,
    title         TEXT NOT NULL,
    intent        TEXT,
    runner        TEXT,
    status        TEXT DEFAULT 'pending',
    whats_done    TEXT,
    whats_next    TEXT,
    handoff_id    TEXT,
    cost_usd      REAL DEFAULT 0,
    requires_gate INTEGER DEFAULT 0,
    kick_count    INTEGER DEFAULT 0,
    person_id     TEXT,
    project_id    TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    notified_at   TEXT
);
CREATE TABLE IF NOT EXISTS handoffs (
    id         TEXT PRIMARY KEY,
    task_id    TEXT,
    runner     TEXT,
    summary    TEXT NOT NULL,
    status     TEXT,
    gate_kind  TEXT DEFAULT '',
    acked      INTEGER DEFAULT 0,
    person_id  TEXT,
    project_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS acks (
    id          TEXT PRIMARY KEY,
    deliverable TEXT NOT NULL,
    proof_link  TEXT,
    status      TEXT,
    action      TEXT,
    acked       INTEGER DEFAULT 0,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS todos (
    id         TEXT PRIMARY KEY,
    priority   TEXT,
    category   TEXT,
    title      TEXT NOT NULL,
    link       TEXT,
    status     TEXT,
    acked      INTEGER DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS automations (
    id             TEXT PRIMARY KEY,
    name           TEXT NOT NULL UNIQUE,
    schedule       TEXT,
    command        TEXT,
    status         TEXT DEFAULT 'active',
    purpose        TEXT,
    last_run_date  TEXT,
    timezone       TEXT DEFAULT 'UTC',
    created_at     TEXT NOT NULL,
    updated_at     TEXT
);
CREATE TABLE IF NOT EXISTS cost_ledger (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT,
    runner     TEXT,
    category   TEXT,
    model      TEXT,
    tokens_in  INTEGER DEFAULT 0,
    tokens_out INTEGER DEFAULT 0,
    cost_usd   REAL DEFAULT 0,
    person_id  TEXT,
    project_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_threads (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    person_id  TEXT,
    project_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id         TEXT PRIMARY KEY,
    thread_id  TEXT NOT NULL REFERENCES chat_threads(id),
    role       TEXT NOT NULL,          -- user | assistant | tool
    content    TEXT,                   -- markdown
    card       TEXT,                   -- JSON: inline tool-call / dispatch card
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_runs (
    run_id               TEXT PRIMARY KEY,
    task_id              TEXT,
    track_id             TEXT,
    sub_track_id         TEXT,
    runner_id            TEXT,
    model                TEXT,
    phase                TEXT,
    started_at           TEXT,
    heartbeat_at         TEXT,
    finished_at          TEXT,
    duration_s           REAL DEFAULT 0,
    phase_durations_json TEXT,
    log_bytes            INTEGER DEFAULT 0,
    last_line            TEXT,
    stall_reason         TEXT,
    retry_count          INTEGER DEFAULT 0,
    exit_code            INTEGER,
    pr_url               TEXT,
    outcome              TEXT,
    person_id            TEXT,
    project_id           TEXT
);
CREATE TABLE IF NOT EXISTS agent_events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    ts     TEXT,
    kind   TEXT,
    phase  TEXT,
    line   TEXT,
    stream TEXT
);
CREATE TABLE IF NOT EXISTS members (
    person_id              TEXT PRIMARY KEY,
    display_name           TEXT NOT NULL,
    role                   TEXT NOT NULL DEFAULT 'member',
    status                 TEXT DEFAULT 'offline',
    last_seen              TEXT,
    affinities_json        TEXT DEFAULT '[]',
    branch_prefix          TEXT DEFAULT '',
    pool_contribution_usd  REAL DEFAULT 0,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS locks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_key    TEXT NOT NULL,
    kind            TEXT NOT NULL,
    owner_person_id TEXT NOT NULL,
    task_id         TEXT,
    run_id          TEXT,
    project_id      TEXT NOT NULL DEFAULT '',
    acquired_at     TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    renewed_at      TEXT
);
CREATE TABLE IF NOT EXISTS assignments (
    id                   TEXT PRIMARY KEY,
    track_id             TEXT,
    sub_track_id         TEXT,
    title                TEXT NOT NULL,
    suggested_person_id  TEXT,
    claimed_by           TEXT,
    score                REAL DEFAULT 0,
    reason               TEXT DEFAULT '',
    status               TEXT DEFAULT 'suggested',
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pool_ledger (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,          -- contribution | burn
    person_id   TEXT,
    track_id    TEXT,
    model       TEXT,
    amount_usd  REAL DEFAULT 0,
    note        TEXT DEFAULT '',
    project_id  TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bottleneck_metrics (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT,
    track_id        TEXT,
    run_id          TEXT,
    anomaly         TEXT NOT NULL,
    wait_s          REAL DEFAULT 0,
    runner          TEXT,
    kick_count      INTEGER DEFAULT 0,
    diagnosis       TEXT,
    resolved        INTEGER DEFAULT 0,
    created_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    id          TEXT PRIMARY KEY,
    actor       TEXT NOT NULL,
    track_id    TEXT,
    topic       TEXT NOT NULL,
    decision    TEXT NOT NULL,
    status      TEXT DEFAULT 'open',
    person_id   TEXT,
    project_id  TEXT,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS env_slots (
    id              TEXT PRIMARY KEY,
    project_id      TEXT NOT NULL DEFAULT '',
    namespace       TEXT NOT NULL,
    cluster_ref     TEXT DEFAULT '',
    slot_kind       TEXT DEFAULT 'dev',
    capacity_units  INTEGER DEFAULT 1,
    used_units      INTEGER DEFAULT 0,
    enabled         INTEGER DEFAULT 1,
    updated_at      TEXT NOT NULL,
    UNIQUE(project_id, namespace)
);
CREATE TABLE IF NOT EXISTS release_trains (
    id            TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL DEFAULT '',
    namespace     TEXT NOT NULL,
    window_start  TEXT,
    window_end    TEXT,
    status        TEXT DEFAULT 'queued',
    batch_no      INTEGER DEFAULT 1,
    build_ref     TEXT,
    deploy_ref    TEXT,
    reason        TEXT,
    created_at    TEXT NOT NULL,
    finished_at   TEXT
);
CREATE TABLE IF NOT EXISTS train_items (
    id            TEXT PRIMARY KEY,
    train_id      TEXT NOT NULL,
    project_id    TEXT NOT NULL DEFAULT '',
    namespace     TEXT NOT NULL,
    pr_ref        TEXT,
    task_id       TEXT,
    track_id      TEXT,
    requested_by  TEXT,
    scope_json    TEXT DEFAULT '[]',
    units         INTEGER DEFAULT 1,
    status        TEXT DEFAULT 'queued',
    position      INTEGER DEFAULT 0,
    note          TEXT DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT
);
CREATE TABLE IF NOT EXISTS deploy_verifications (
    id            TEXT PRIMARY KEY,
    train_id      TEXT NOT NULL,
    check_name    TEXT NOT NULL,
    command_ref   TEXT,
    expected      TEXT,
    observed      TEXT,
    passed        INTEGER DEFAULT 0,
    run_id        TEXT,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS goals (
    id                        TEXT PRIMARY KEY,
    project_id                TEXT DEFAULT '',
    track_id                  TEXT,
    sub_track_id              TEXT,
    title                     TEXT,
    direction                 TEXT,
    acceptance_criteria_json  TEXT DEFAULT '[]',
    status                    TEXT DEFAULT 'active',
    created_by                TEXT,
    wave_index                INTEGER DEFAULT 0,
    max_waves                 INTEGER DEFAULT 6,
    max_continuations         INTEGER DEFAULT 3,
    max_turns_total           INTEGER DEFAULT 0,
    max_cost_usd              REAL DEFAULT 0,
    cost_used_usd             REAL DEFAULT 0,
    turns_used                INTEGER DEFAULT 0,
    current_stage             TEXT DEFAULT 'implement',
    runner                    TEXT,
    branch                    TEXT,
    namespace                 TEXT,
    scope_json                TEXT DEFAULT '[]',
    created_at                TEXT NOT NULL,
    updated_at                TEXT NOT NULL,
    closed_at                 TEXT
);
CREATE TABLE IF NOT EXISTS goal_checkpoints (
    id          TEXT PRIMARY KEY,
    goal_id     TEXT NOT NULL,
    task_id     TEXT,
    run_id      TEXT,
    seq         INTEGER DEFAULT 0,
    kind        TEXT DEFAULT 'handoff',
    summary     TEXT,
    state_json  TEXT DEFAULT '{}',
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS escalations (
    id            TEXT PRIMARY KEY,
    goal_id       TEXT,
    task_id       TEXT,
    kind          TEXT DEFAULT 'hard_gate',
    question      TEXT,
    options_json  TEXT DEFAULT '[]',
    status        TEXT DEFAULT 'open',
    answer        TEXT,
    answered_by   TEXT,
    created_at    TEXT NOT NULL,
    answered_at   TEXT
);
"""


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def gen_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def db_path() -> Path:
    return Path(os.environ.get("DIRECTOR_DB", str(DEFAULT_DB)))


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    # WAL + generous timeout so background worker threads and HTTP request
    # handlers can read/write concurrently without "database is locked".
    conn = sqlite3.connect(str(path or db_path()), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass  # e.g. in-memory DBs don't support WAL; timeout still applies
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate_scope(conn)
    _migrate_v2(conn)
    _migrate_daemon(conn)
    _migrate_access(conn)
    _migrate_mcp(conn)
    _migrate_governance(conn)
    _migrate_generic(conn)
    # Idempotent: fold any duplicate chat threads per (person_id, project_id)
    # into one canonical thread so history is never lost.
    consolidate_threads_per_user_project(conn)
    conn.commit()


def _migrate_mcp(conn: sqlite3.Connection) -> None:
    """Additive, idempotent MCP hub tables (outbound servers, tools, policy, audit)."""
    conn.executescript("""
CREATE TABLE IF NOT EXISTS mcp_servers (
  id              TEXT PRIMARY KEY,
  name            TEXT NOT NULL UNIQUE,
  description     TEXT NOT NULL DEFAULT '',
  scope           TEXT NOT NULL DEFAULT 'global',
  project_id      TEXT NOT NULL DEFAULT '',
  transport       TEXT NOT NULL DEFAULT 'http',
  endpoint        TEXT NOT NULL DEFAULT '',
  args_json       TEXT NOT NULL DEFAULT '[]',
  env_json        TEXT NOT NULL DEFAULT '{}',
  cred_ref        TEXT,
  auth_header     TEXT NOT NULL DEFAULT 'Authorization',
  enabled         INTEGER NOT NULL DEFAULT 1,
  health_status   TEXT NOT NULL DEFAULT 'unknown',
  last_latency_ms INTEGER,
  last_checked_at TEXT,
  last_error      TEXT,
  created_by      TEXT,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mcp_server_tools (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  server_id         TEXT NOT NULL REFERENCES mcp_servers(id) ON DELETE CASCADE,
  tool_name         TEXT NOT NULL,
  description       TEXT NOT NULL DEFAULT '',
  input_schema_json TEXT NOT NULL DEFAULT '{}',
  read_only         INTEGER NOT NULL DEFAULT 0,
  discovered_at     TEXT NOT NULL,
  UNIQUE(server_id, tool_name)
);
CREATE TABLE IF NOT EXISTS mcp_tool_policies (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  scope      TEXT NOT NULL,
  server_id  TEXT NOT NULL DEFAULT '',
  tool_name  TEXT NOT NULL,
  project_id TEXT NOT NULL DEFAULT '',
  role_id    TEXT NOT NULL DEFAULT '',
  mode       TEXT NOT NULL DEFAULT 'allow',
  updated_by TEXT,
  updated_at TEXT NOT NULL,
  UNIQUE(scope, server_id, tool_name, project_id, role_id)
);
CREATE TABLE IF NOT EXISTS mcp_audit_log (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  ts           TEXT NOT NULL,
  direction    TEXT NOT NULL,
  server_id    TEXT NOT NULL DEFAULT '',
  tool_name    TEXT NOT NULL,
  user_id      TEXT,
  token_id     TEXT,
  project_id   TEXT NOT NULL DEFAULT '',
  status       TEXT NOT NULL,
  error        TEXT,
  latency_ms   INTEGER,
  args_hash    TEXT,
  result_bytes INTEGER NOT NULL DEFAULT 0,
  read_only    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mcp_audit_ts ON mcp_audit_log(id DESC);
""")
    conn.commit()


def _migrate_governance(conn: sqlite3.Connection) -> None:
    """Additive, idempotent governance rules, events, approvals, way-of-working state."""
    conn.executescript("""
CREATE TABLE IF NOT EXISTS governance_rule_overrides (
  rule_id     TEXT NOT NULL,
  project_id  TEXT NOT NULL DEFAULT '',
  mode        TEXT NOT NULL DEFAULT 'enforce',
  params_json TEXT NOT NULL DEFAULT '{}',
  updated_by  TEXT,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (rule_id, project_id)
);
CREATE TABLE IF NOT EXISTS governance_events (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  ts           TEXT NOT NULL,
  rule_id      TEXT NOT NULL,
  category     TEXT NOT NULL,
  mode         TEXT NOT NULL,
  outcome      TEXT NOT NULL,
  subject_type TEXT NOT NULL,
  subject_id   TEXT,
  project_id   TEXT NOT NULL DEFAULT '',
  actor        TEXT,
  detail       TEXT
);
CREATE INDEX IF NOT EXISTS idx_gov_events_ts ON governance_events(id DESC);
CREATE INDEX IF NOT EXISTS idx_gov_events_rule ON governance_events(rule_id, id DESC);
CREATE TABLE IF NOT EXISTS approval_requests (
  id                   TEXT PRIMARY KEY,
  kind                 TEXT NOT NULL,
  rule_id              TEXT,
  task_id              TEXT,
  goal_id              TEXT,
  project_id           TEXT NOT NULL DEFAULT '',
  requested_by         TEXT,
  required_capability  TEXT NOT NULL DEFAULT 'gate.approve',
  summary              TEXT,
  payload_json         TEXT NOT NULL DEFAULT '{}',
  status               TEXT NOT NULL DEFAULT 'pending',
  decided_by           TEXT,
  decision_note        TEXT,
  created_at           TEXT NOT NULL,
  decided_at           TEXT,
  sla_due_at           TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approval_requests(status, created_at);
CREATE TABLE IF NOT EXISTS way_of_working_state (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id  TEXT NOT NULL DEFAULT '',
  kind        TEXT NOT NULL,
  data_json   TEXT NOT NULL DEFAULT '{}',
  updated_by  TEXT,
  updated_at  TEXT NOT NULL,
  UNIQUE(project_id, kind)
);
CREATE TABLE IF NOT EXISTS project_templates (
  project_id  TEXT PRIMARY KEY,
  template_id TEXT NOT NULL,
  updated_by  TEXT,
  updated_at  TEXT NOT NULL
);
""")
    conn.commit()


def _migrate_generic(conn: sqlite3.Connection) -> None:
    """Additive generic stage/resource columns on tasks and goals."""
    tcols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    for col, ddl in (("stage", "TEXT DEFAULT ''"),
                     ("resources_json", "TEXT DEFAULT '{}'")):
        if col not in tcols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
    gcols = {r["name"] for r in conn.execute("PRAGMA table_info(goals)").fetchall()}
    for col, ddl in (("stage", "TEXT DEFAULT ''"),
                     ("resources_json", "TEXT DEFAULT '{}'")):
        if col not in gcols:
            conn.execute(f"ALTER TABLE goals ADD COLUMN {col} {ddl}")
    conn.commit()


def _migrate_access(conn: sqlite3.Connection) -> None:
    """Additive, idempotent access & capabilities control-plane tables."""
    conn.executescript("""
CREATE TABLE IF NOT EXISTS users (
  id            TEXT PRIMARY KEY,
  display_name  TEXT NOT NULL DEFAULT '',
  email         TEXT,
  status        TEXT NOT NULL DEFAULT 'active',
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS roles (
  id          TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  builtin     INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS role_capabilities (
  role_id    TEXT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
  capability TEXT NOT NULL,
  PRIMARY KEY (role_id, capability)
);
CREATE TABLE IF NOT EXISTS user_roles (
  user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role_id    TEXT NOT NULL REFERENCES roles(id),
  granted_by TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (user_id, role_id)
);
CREATE TABLE IF NOT EXISTS project_memberships (
  id         TEXT PRIMARY KEY,
  user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  project_id TEXT NOT NULL,
  role_id    TEXT NOT NULL REFERENCES roles(id),
  granted_by TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(user_id, project_id, role_id)
);
CREATE TABLE IF NOT EXISTS user_capabilities (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  project_id TEXT NOT NULL DEFAULT '',
  capability TEXT NOT NULL,
  effect     TEXT NOT NULL CHECK(effect IN ('allow','deny')),
  granted_by TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(user_id, project_id, capability)
);
CREATE TABLE IF NOT EXISTS api_tokens (
  id               TEXT PRIMARY KEY,
  name             TEXT NOT NULL,
  token_prefix     TEXT NOT NULL,
  token_hash       TEXT NOT NULL UNIQUE,
  owner_user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  kind             TEXT NOT NULL DEFAULT 'api',
  scopes_json      TEXT NOT NULL DEFAULT '[]',
  project_ids_json TEXT NOT NULL DEFAULT '[]',
  expires_at       TEXT,
  last_used_at     TEXT,
  revoked_at       TEXT,
  created_by       TEXT,
  created_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS access_audit (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  ts            TEXT NOT NULL,
  actor_user_id TEXT,
  auth_method   TEXT,
  action        TEXT NOT NULL,
  target        TEXT,
  project_id    TEXT,
  detail        TEXT,
  allowed       INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_access_audit_ts ON access_audit(id DESC);
CREATE INDEX IF NOT EXISTS idx_api_tokens_hash ON api_tokens(token_hash);
""")
    conn.commit()


def _migrate_daemon(conn: sqlite3.Connection) -> None:
    """Add daemon tables if they don't exist yet (idempotent)."""
    conn.executescript("""
CREATE TABLE IF NOT EXISTS daemon_nodes (
    id          TEXT PRIMARY KEY,
    person_id   TEXT NOT NULL,
    name        TEXT NOT NULL,
    workspace   TEXT NOT NULL,
    token_hash  TEXT NOT NULL,
    status      TEXT DEFAULT 'online',
    last_seen   TEXT,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daemon_jobs (
    id          TEXT PRIMARY KEY,
    node_id     TEXT NOT NULL,
    person_id   TEXT NOT NULL,
    command     TEXT NOT NULL,
    workspace   TEXT,
    timeout_s   INTEGER DEFAULT 60,
    status      TEXT DEFAULT 'queued',
    exit_code   INTEGER,
    stdout      TEXT,
    stderr      TEXT,
    created_at  TEXT NOT NULL,
    claimed_at  TEXT,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS daemon_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event       TEXT NOT NULL,
    node_id     TEXT,
    job_id      TEXT,
    person_id   TEXT,
    detail      TEXT,
    ts          TEXT NOT NULL
);
""")
    conn.commit()


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """Additive migrations for leases/goals/train columns + unique lease index."""
    lcols = {r["name"] for r in conn.execute("PRAGMA table_info(locks)").fetchall()}
    for col, ddl in (("run_id", "TEXT"), ("renewed_at", "TEXT")):
        if col not in lcols:
            conn.execute(f"ALTER TABLE locks ADD COLUMN {col} {ddl}")
    tcols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    for col, ddl in (("branch", "TEXT"), ("namespace", "TEXT"), ("mode", "TEXT"),
                     ("scope_json", "TEXT DEFAULT '[]'"), ("goal_id", "TEXT"),
                     ("segment_index", "INTEGER DEFAULT 0")):
        if col not in tcols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
    icols = {r["name"] for r in conn.execute("PRAGMA table_info(train_items)").fetchall()}
    if "note" not in icols:
        conn.execute("ALTER TABLE train_items ADD COLUMN note TEXT DEFAULT ''")
    # Collapse legacy duplicate exact-key leases before enforcing uniqueness.
    try:
        conn.execute(
            "DELETE FROM locks WHERE id NOT IN ("
            "SELECT MAX(id) FROM locks GROUP BY project_id, resource_key)")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_locks_project_resource "
            "ON locks(project_id, resource_key)")
    except sqlite3.OperationalError:
        pass
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_goal_checkpoints_goal "
        "ON goal_checkpoints(goal_id, seq)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_train_items_train "
        "ON train_items(train_id, position)")
    conn.commit()


def consolidate_threads_per_user_project(conn: sqlite3.Connection) -> int:
    """Fold duplicate chat threads per (person_id, project_id) scope.

    The earliest thread (by created_at, then rowid) is the canonical thread.
    Every message from later duplicates is re-pointed to it, preserving
    chronological order, and the now-empty duplicates are deleted. Idempotent:
    a second call on an already-consolidated DB is a no-op. Returns the number
    of duplicate threads removed.
    """
    rows = conn.execute(
        "SELECT rowid AS _rowid, id, person_id, project_id, created_at, "
        "updated_at FROM chat_threads "
        "ORDER BY COALESCE(created_at,'') ASC, rowid ASC").fetchall()
    groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for row in rows:
        key = (row["person_id"] or "local", row["project_id"] or "")
        groups.setdefault(key, []).append(row)
    removed = 0
    for threads in groups.values():
        if len(threads) <= 1:
            continue
        canonical = threads[0]
        canonical_id = canonical["id"]
        max_updated = str(canonical["updated_at"] or "")
        for dup in threads[1:]:
            dup_id = dup["id"]
            conn.execute(
                "UPDATE chat_messages SET thread_id=? WHERE thread_id=?",
                (canonical_id, dup_id))
            left = conn.execute(
                "SELECT COUNT(*) n FROM chat_messages WHERE thread_id=?",
                (dup_id,)).fetchone()["n"]
            if left == 0:
                conn.execute("DELETE FROM chat_threads WHERE id=?", (dup_id,))
                removed += 1
            dup_updated = str(dup["updated_at"] or "")
            if dup_updated > max_updated:
                max_updated = dup_updated
        if max_updated:
            conn.execute(
                "UPDATE chat_threads SET updated_at=? WHERE id=?",
                (max_updated, canonical_id))
    conn.commit()
    return removed


def get_or_create_project_thread(conn: sqlite3.Connection,
                                 person_id: str | None,
                                 project_id: str | None,
                                 *, title: str = "New thread") -> str:
    """Return the single canonical chat thread for (person, project).

    Scope uses COALESCE(person_id,'local') and COALESCE(project_id,'') so
    legacy NULL / '' values map onto the same canonical thread. Consolidates
    any pre-existing duplicates first; creates a thread only if none exists.
    """
    consolidate_threads_per_user_project(conn)
    p_key = person_id or "local"
    q_key = project_id or ""
    row = conn.execute(
        "SELECT id FROM chat_threads "
        "WHERE COALESCE(person_id,'local')=? AND COALESCE(project_id,'')=? "
        "ORDER BY COALESCE(created_at,'') ASC, rowid ASC LIMIT 1",
        (p_key, q_key)).fetchone()
    if row:
        return row["id"]
    tid = gen_id("th")
    ts = now()
    conn.execute(
        "INSERT INTO chat_threads(id,title,person_id,project_id,created_at,"
        "updated_at) VALUES(?,?,?,?,?,?)",
        (tid, title or "New thread", person_id, project_id, ts, ts))
    conn.commit()
    return tid


def get_thread(conn, thread_id) -> dict | None:
    """Return one chat thread row as a dict, or None when it does not exist."""
    if not thread_id:
        return None
    row = conn.execute("SELECT * FROM chat_threads WHERE id=?",
                       (thread_id,)).fetchone()
    return dict(row) if row else None


def find_project_thread(conn, person_id: str | None = None,
                        project_id: str | None = None) -> dict | None:
    """Read-only canonical thread lookup for (person, project).

    Mirrors get_or_create_project_thread's scope keys
    (COALESCE(person_id,'local'), COALESCE(project_id,'')) and returns the
    earliest thread (the canonical one) or None when none exists yet.
    """
    p_key = person_id or "local"
    q_key = project_id or ""
    row = conn.execute(
        "SELECT * FROM chat_threads "
        "WHERE COALESCE(person_id,'local')=? AND COALESCE(project_id,'')=? "
        "ORDER BY COALESCE(created_at,'') ASC, rowid ASC LIMIT 1",
        (p_key, q_key)).fetchone()
    return dict(row) if row else None


def _migrate_scope(conn: sqlite3.Connection) -> None:
    """Add (person_id, project_id) scope columns to pre-scope databases."""
    for table in ("tracks", "tasks", "handoffs", "agent_runs",
                  "cost_ledger", "chat_threads", "decisions"):
        cols = {r["name"] for r in conn.execute(
            f"PRAGMA table_info({table})").fetchall()}
        for col in ("person_id", "project_id"):
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
    hcols = {r["name"] for r in conn.execute(
        "PRAGMA table_info(handoffs)").fetchall()}
    if "gate_kind" not in hcols:
        conn.execute("ALTER TABLE handoffs ADD COLUMN gate_kind TEXT DEFAULT ''")
    tcols = {r["name"] for r in conn.execute(
        "PRAGMA table_info(tasks)").fetchall()}
    for col, ddl in (("requires_gate", "INTEGER DEFAULT 0"),
                     ("kick_count", "INTEGER DEFAULT 0"),
                     ("notified_at", "TEXT")):
        if col not in tcols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
    acols = {r["name"] for r in conn.execute(
        "PRAGMA table_info(automations)").fetchall()}
    for col, ddl in (("command", "TEXT"),
                     ("last_run_date", "TEXT"),
                     ("timezone", "TEXT DEFAULT 'UTC'")):
        if col not in acols:
            conn.execute(f"ALTER TABLE automations ADD COLUMN {col} {ddl}")


def seed_tracks(conn: sqlite3.Connection, tracks: list[dict],
                *, person_id=None, project_id=None) -> None:
    """Idempotently seed tracks + sub-tracks from the generic config."""
    for ti, t in enumerate(tracks):
        conn.execute(
            "INSERT OR IGNORE INTO tracks(id,name,description,order_index,"
            "person_id,project_id,created_at) VALUES(?,?,?,?,?,?,?)",
            (t["id"], t["name"], t.get("description", ""), ti,
             person_id, project_id, now()),
        )
        for si, st in enumerate(t.get("sub_tracks", [])):
            conn.execute(
                "INSERT OR IGNORE INTO sub_tracks(id,track_id,name,status,order_index,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (st["id"], t["id"], st["name"], st.get("status", "active"), si, now()),
            )
    conn.commit()


# ---- track / sub-track CRUD (per-user configurable) ---------------------

def create_track(conn, *, name, description="", sub_tracks=None,
                 person_id=None, project_id=None) -> str:
    tid = gen_id("track")
    oi = conn.execute("SELECT COALESCE(MAX(order_index),-1)+1 o FROM tracks").fetchone()["o"]
    conn.execute(
        "INSERT INTO tracks(id,name,description,order_index,person_id,project_id,created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (tid, name, description, oi, person_id, project_id, now()))
    for i, sn in enumerate(sub_tracks or []):
        if sn.strip():
            conn.execute(
                "INSERT INTO sub_tracks(id,track_id,name,status,order_index,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (gen_id("st"), tid, sn.strip(), "active", i, now()))
    conn.commit()
    return tid


def update_track(conn, track_id, **fields) -> None:
    fields = {k: v for k, v in fields.items()
              if k in ("name", "description") and v is not None}
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE tracks SET {cols} WHERE id=?", (*fields.values(), track_id))
    conn.commit()


def delete_track(conn, track_id) -> None:
    conn.execute("DELETE FROM sub_tracks WHERE track_id=?", (track_id,))
    conn.execute("DELETE FROM tracks WHERE id=?", (track_id,))
    conn.commit()


def add_sub_track(conn, *, track_id, name) -> str:
    sid = gen_id("st")
    oi = conn.execute("SELECT COALESCE(MAX(order_index),-1)+1 o FROM sub_tracks "
                      "WHERE track_id=?", (track_id,)).fetchone()["o"]
    conn.execute(
        "INSERT INTO sub_tracks(id,track_id,name,status,order_index,created_at)"
        " VALUES(?,?,?,?,?,?)", (sid, track_id, name, "active", oi, now()))
    conn.commit()
    return sid


def delete_sub_track(conn, sub_track_id) -> None:
    conn.execute("DELETE FROM sub_tracks WHERE id=?", (sub_track_id,))
    conn.commit()


# ---- writes -------------------------------------------------------------

def create_task(conn, *, track_id, sub_track_id, title, intent, runner,
                status="running", person_id=None, project_id=None,
                requires_gate=False, kick_count=0, branch="", namespace="",
                mode="", scope_json="[]", goal_id=None, segment_index=0,
                stage="", resources=None) -> str:
    tid = gen_id("task")
    ts = now()
    scope_val = scope_json if isinstance(scope_json, str) else __import__("json").dumps(scope_json)
    res_val = (resources if isinstance(resources, str)
               else __import__("json").dumps(resources or {}))
    conn.execute(
        "INSERT INTO tasks(id,track_id,sub_track_id,title,intent,runner,status,"
        "whats_done,whats_next,cost_usd,requires_gate,kick_count,person_id,"
        "project_id,branch,namespace,mode,scope_json,goal_id,segment_index,"
        "stage,resources_json,created_at,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, track_id, sub_track_id, title, intent, runner, status, "", "", 0.0,
         1 if requires_gate else 0, int(kick_count or 0),
         person_id, project_id, branch or "", namespace or "", mode or "",
         scope_val, goal_id, int(segment_index or 0), stage or "", res_val,
         ts, ts),
    )
    conn.commit()
    return tid


def update_task(conn, task_id, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))
    conn.commit()


def record_handoff(conn, *, task_id, runner, summary, status,
                   person_id=None, project_id=None, gate_kind="") -> str:
    hid = gen_id("ho")
    conn.execute(
        "INSERT INTO handoffs(id,task_id,runner,summary,status,gate_kind,acked,"
        "person_id,project_id,created_at) VALUES(?,?,?,?,?,?,0,?,?,?)",
        (hid, task_id, runner, summary, status, gate_kind or "",
         person_id, project_id, now()),
    )
    conn.execute("UPDATE tasks SET handoff_id=?, updated_at=? WHERE id=?",
                 (hid, now(), task_id))
    conn.commit()
    return hid


def record_cost(conn, *, task_id, runner, category, model,
                tokens_in=0, tokens_out=0, cost_usd=0.0,
                person_id=None, project_id=None, track_id=None) -> None:
    conn.execute(
        "INSERT INTO cost_ledger(task_id,runner,category,model,tokens_in,tokens_out,"
        "cost_usd,person_id,project_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (task_id, runner, category, model, tokens_in, tokens_out, cost_usd,
         person_id, project_id, now()),
    )
    if task_id:
        conn.execute(
            "UPDATE tasks SET cost_usd = COALESCE(cost_usd,0)+?, updated_at=? WHERE id=?",
            (cost_usd, now(), task_id),
        )
    if cost_usd:
        # Shared pool burn ledger entry (budget accounting only; no shared keys).
        conn.execute(
            "INSERT INTO pool_ledger(kind,person_id,track_id,model,amount_usd,"
            "note,project_id,created_at) VALUES('burn',?,?,?,?,?,?,?)",
            (person_id, track_id, model, float(cost_usd or 0.0),
             f"run cost via {runner or 'runner'}", project_id or "", now()),
        )
    conn.commit()


def record_bottleneck_metric(conn, *, task_id, track_id, run_id, anomaly, wait_s=0.0,
                            runner=None, kick_count=0, diagnosis="", resolved=0) -> None:
    conn.execute(
        "INSERT INTO bottleneck_metrics(task_id,track_id,run_id,anomaly,wait_s,"
        "runner,kick_count,diagnosis,resolved,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (task_id, track_id, run_id, anomaly, float(wait_s or 0.0), runner,
         kick_count, diagnosis, resolved, now()),
    )
    conn.commit()


def create_ack(conn, *, deliverable, proof_link="", status="awaiting_ack") -> str:
    aid = gen_id("ack")
    conn.execute(
        "INSERT INTO acks(id,deliverable,proof_link,status,action,acked,created_at)"
        " VALUES(?,?,?,?,?,0,?)",
        (aid, deliverable, proof_link, status, "", now()),
    )
    conn.commit()
    return aid


def set_ack_action(conn, ack_id, action) -> None:
    acked = 1 if action in ("ACK", "REMOVE") else 0
    conn.execute("UPDATE acks SET action=?, acked=? WHERE id=?", (action, acked, ack_id))
    conn.commit()


def ack_handoff(conn, handoff_id) -> None:
    conn.execute("UPDATE handoffs SET acked=1 WHERE id=?", (handoff_id,))
    conn.commit()


def mark_task_notified(conn, task_id) -> None:
    """Mark task as notified at current time."""
    conn.execute("UPDATE tasks SET notified_at=? WHERE id=?", (now(), task_id))
    conn.commit()


def is_task_notified(conn, task_id) -> bool:
    """Check if task has already been notified."""
    row = conn.execute("SELECT notified_at FROM tasks WHERE id=?",
                      (task_id,)).fetchone()
    return bool(row and row["notified_at"])


# ---- chat threads / messages -------------------------------------------

def create_thread(conn, *, title="New thread", person_id=None,
                  project_id=None) -> str:
    tid = gen_id("th")
    ts = now()
    conn.execute(
        "INSERT INTO chat_threads(id,title,person_id,project_id,created_at,"
        "updated_at) VALUES(?,?,?,?,?,?)",
        (tid, title, person_id, project_id, ts, ts))
    conn.commit()
    return tid


def rename_thread(conn, thread_id, title) -> None:
    conn.execute("UPDATE chat_threads SET title=?, updated_at=? WHERE id=?",
                 (title, now(), thread_id))
    conn.commit()


def add_message(conn, *, thread_id, role, content="", card=None) -> dict:
    import json as _json
    mid = gen_id("msg")
    ts = now()
    card_s = _json.dumps(card) if card is not None else None
    conn.execute(
        "INSERT INTO chat_messages(id,thread_id,role,content,card,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (mid, thread_id, role, content, card_s, ts))
    conn.execute("UPDATE chat_threads SET updated_at=? WHERE id=?", (ts, thread_id))
    conn.commit()
    return {"id": mid, "thread_id": thread_id, "role": role,
            "content": content, "card": card, "created_at": ts}


def list_threads(conn, actor: str | None = None,
                 project_id: str | None = None) -> list[dict]:
    clauses, params = [], []
    if actor:
        # Own threads plus legacy/unscoped shared threads (person_id NULL).
        clauses.append("(person_id=? OR person_id IS NULL)"); params.append(actor)
    if project_id:
        clauses.append("project_id IS ?"); params.append(project_id)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return [dict(r) for r in conn.execute(
        f"SELECT * FROM chat_threads{where} ORDER BY updated_at DESC",
        params).fetchall()]


def get_messages(conn, thread_id, actor: str | None = None) -> list[dict]:
    import json as _json
    out = []
    if actor:
        row = conn.execute(
            "SELECT person_id FROM chat_threads WHERE id=?", (thread_id,)).fetchone()
        if row and row["person_id"] and row["person_id"] != actor:
            return []
    for r in conn.execute(
            "SELECT * FROM chat_messages WHERE thread_id=? "
            "ORDER BY created_at, rowid",
            (thread_id,)).fetchall():
        d = dict(r)
        d["card"] = _json.loads(d["card"]) if d["card"] else None
        out.append(d)
    return out


# ---- reads --------------------------------------------------------------

def _scope_sql(scope, prefix=""):
    """Return (clause, params) filtering by an active (person_id, project_id).

    If person_id is None only project_id is used (project-only scope).
    """
    if not scope:
        return "", []
    person_id, project_id = scope
    if person_id is None and project_id:
        return (f" AND {prefix}project_id IS ?", [project_id])
    return (f" AND {prefix}person_id IS ? AND {prefix}project_id IS ?",
            [person_id, project_id])


def board(conn, scope=None) -> list[dict]:
    """Generic board rows: one per track with sub-tracks, agent counts, activity."""
    rows = []
    sc, sp = _scope_sql(scope)
    tsql = ("SELECT * FROM tracks WHERE 1=1" + sc + " ORDER BY order_index")
    for t in conn.execute(tsql, sp).fetchall():
        subs = conn.execute(
            "SELECT * FROM sub_tracks WHERE track_id=? ORDER BY order_index",
            (t["id"],),
        ).fetchall()
        tasks = conn.execute(
            "SELECT * FROM tasks WHERE track_id=?" + sc + " ORDER BY updated_at DESC",
            [t["id"], *sp],
        ).fetchall()
        active = [x for x in tasks if x["status"] in ("running", "pending", "blocked")]
        done = [x for x in tasks if x["status"] in ("done", "awaiting_ack")]
        status = "blocked" if any(x["status"] == "blocked" for x in tasks) else (
            "active" if active else ("done" if done else "idle"))
        rows.append({
            "id": t["id"],
            "name": t["name"],
            "description": t["description"],
            "sub_tracks": [dict(s) for s in subs],
            "status": status,
            "num_agents": len(active),
            "working_on": [{"id": x["id"], "title": x["title"],
                            "status": x["status"],
                            "whats_done": x["whats_done"]} for x in active],
            "worked_on": [{"id": x["id"], "title": x["title"],
                           "status": x["status"],
                           "whats_done": x["whats_done"]} for x in done[:5]],
            "whats_next": [x["whats_next"] for x in tasks if x["whats_next"]][:3],
        })
    return rows


def list_tasks(conn, scope=None) -> list[dict]:
    sc, sp = _scope_sql(scope)
    return [dict(r) for r in conn.execute(
        "SELECT * FROM tasks WHERE 1=1" + sc + " ORDER BY updated_at DESC",
        sp).fetchall()]


def handoff_feed(conn, limit=50, scope=None) -> list[dict]:
    """Handoff feed enriched with task details; scoped by person/project.

    Project filtering also matches the linked task's project so older rows
    recorded without a handoff-level project_id stay in the right scope.
    """
    clauses, params = [], []
    if scope:
        person_id, project_id = scope
        if person_id is not None:
            clauses.append("h.person_id IS ?")
            params.append(person_id)
        if project_id:
            clauses.append(
                "(h.project_id IS ? OR ((h.project_id IS NULL OR h.project_id='') "
                "AND t.project_id IS ?))")
            params.extend([project_id, project_id])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (
        "SELECT h.*, t.title AS task_title, t.intent AS task_intent, "
        "t.whats_done AS whats_done, t.whats_next AS whats_next, "
        "t.track_id AS track_id, t.project_id AS task_project_id, "
        "t.created_at AS task_created_at, t.updated_at AS task_updated_at, "
        "t.status AS task_status, "
        "(SELECT ar.model FROM agent_runs ar WHERE ar.task_id = h.task_id "
        " AND ar.model IS NOT NULL AND ar.model != '' "
        " ORDER BY COALESCE(ar.started_at,'') DESC, ar.rowid DESC LIMIT 1) AS model "
        "FROM handoffs h LEFT JOIN tasks t ON t.id = h.task_id"
        + where + " ORDER BY h.created_at DESC LIMIT ?")
    return [dict(r) for r in conn.execute(sql, [*params, limit]).fetchall()]


def list_acks(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM acks ORDER BY created_at DESC").fetchall()]


def list_todos(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM todos ORDER BY created_at").fetchall()]


def cost_rollup(conn, project_id: str | None = None) -> dict:
    where = " WHERE cl.project_id IS ?" if project_id else ""
    params = [project_id] if project_id else []
    w_noalias = " WHERE project_id IS ?" if project_id else ""
    by_runner = {r["runner"]: dict(r) for r in conn.execute(
        "SELECT runner, SUM(cost_usd) cost, COUNT(*) n FROM cost_ledger"
        + w_noalias + " GROUP BY runner", params).fetchall()}
    by_category = {r["category"]: dict(r) for r in conn.execute(
        "SELECT category, SUM(cost_usd) cost, COUNT(*) n FROM cost_ledger"
        + w_noalias + " GROUP BY category", params).fetchall()}
    by_track = [dict(r) for r in conn.execute(
        "SELECT COALESCE(tr.name,'— untracked —') track, "
        "SUM(cl.cost_usd) cost, COUNT(*) n FROM cost_ledger cl "
        "LEFT JOIN tasks ta ON cl.task_id = ta.id "
        "LEFT JOIN tracks tr ON ta.track_id = tr.id"
        + where +
        " GROUP BY track ORDER BY cost DESC, n DESC", params).fetchall()]
    by_member = [dict(r) for r in conn.execute(
        "SELECT COALESCE(cl.person_id,'') person_id, "
        "COALESCE(m.display_name, cl.person_id, 'unattributed') member, "
        "SUM(cl.cost_usd) cost, COUNT(*) n FROM cost_ledger cl "
        "LEFT JOIN members m ON m.person_id = cl.person_id"
        + where +
        " GROUP BY cl.person_id ORDER BY cost DESC, n DESC", params).fetchall()]
    total = conn.execute(
        "SELECT COALESCE(SUM(cost_usd),0) t FROM cost_ledger" + w_noalias,
        params).fetchone()["t"]
    return {"by_runner": by_runner, "by_category": by_category,
            "by_track": by_track, "by_member": by_member, "total_usd": total}


# ---- agent run telemetry ---------------------------------------------------

def start_run(conn, *, run_id=None, task_id=None, track_id=None, sub_track_id=None,
              runner_id="", model="", phase="starting", person_id=None,
              project_id=None) -> str:
    rid = run_id or gen_id("run")
    ts = now()
    conn.execute(
        "INSERT INTO agent_runs(run_id,task_id,track_id,sub_track_id,runner_id,"
        "model,phase,started_at,heartbeat_at,finished_at,duration_s,"
        "phase_durations_json,log_bytes,last_line,stall_reason,retry_count,"
        "exit_code,pr_url,outcome,person_id,project_id) VALUES(?,?,?,?,?,?,?,?,"
        "?,NULL,0,NULL,0,'',NULL,0,NULL,NULL,NULL,?,?)",
        (rid, task_id, track_id, sub_track_id, runner_id, model, phase, ts, ts,
         person_id, project_id),
    )
    conn.commit()
    return rid


def set_run_model(conn, run_id, model) -> None:
    conn.execute(
        "UPDATE agent_runs SET model=? WHERE run_id=? "
        "AND (model IS NULL OR model='')",
        (model or "", run_id),
    )
    conn.commit()


def heartbeat(conn, run_id, last_line=None, log_bytes=None,
              stall_reason=None) -> None:
    conn.execute(
        "UPDATE agent_runs SET heartbeat_at=?, "
        "last_line=COALESCE(?, last_line), "
        "log_bytes=COALESCE(?, log_bytes), "
        "stall_reason=COALESCE(?, stall_reason) WHERE run_id=?",
        (now(), last_line, log_bytes, stall_reason, run_id),
    )
    conn.commit()


def set_phase(conn, run_id, phase, phase_durations_json=None) -> None:
    conn.execute(
        "UPDATE agent_runs SET phase=?, "
        "phase_durations_json=COALESCE(?, phase_durations_json) WHERE run_id=?",
        (phase, phase_durations_json, run_id),
    )
    conn.commit()


def finish_run(conn, run_id, *, exit_code=None, outcome="done", pr_url="",
               duration_s=0.0) -> int:
    cur = conn.execute(
        "UPDATE agent_runs SET finished_at=?, exit_code=?, outcome=?, "
        "pr_url=?, duration_s=? WHERE run_id=? AND finished_at IS NULL",
        (now(), exit_code, outcome, pr_url or "", float(duration_s or 0.0), run_id),
    )
    conn.commit()
    return cur.rowcount


def add_event(conn, *, run_id, kind, phase="", line="", stream="") -> int:
    cur = conn.execute(
        "INSERT INTO agent_events(run_id,ts,kind,phase,line,stream) "
        "VALUES(?,?,?,?,?,?)",
        (run_id, now(), kind, phase or "", line or "", stream or ""),
    )
    conn.commit()
    return cur.lastrowid


def active_runs(conn, project_id: str | None = None) -> list[dict]:
    """Active runs, optionally scoped to one project (task project fallback)."""
    if project_id:
        return [dict(r) for r in conn.execute(
            "SELECT r.* FROM agent_runs r "
            "LEFT JOIN tasks t ON t.id = r.task_id "
            "WHERE r.finished_at IS NULL "
            "AND (r.project_id = ? OR ((r.project_id IS NULL OR r.project_id='') "
            "AND t.project_id = ?)) "
            "ORDER BY r.started_at DESC",
            (project_id, project_id)).fetchall()]
    return [dict(r) for r in conn.execute(
        "SELECT * FROM agent_runs WHERE finished_at IS NULL "
        "ORDER BY started_at DESC").fetchall()]


def get_run(conn, run_id) -> dict | None:
    row = conn.execute("SELECT * FROM agent_runs WHERE run_id=?",
                       (run_id,)).fetchone()
    return dict(row) if row else None


def get_task(conn, task_id) -> dict | None:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return dict(row) if row else None


def run_log_tail(conn, run_id, n=200) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM agent_events WHERE run_id=? ORDER BY id DESC LIMIT ?",
        (run_id, int(n))).fetchall()
    return [dict(r) for r in reversed(rows)]


def agent_kpis(conn, silent_hang_s=None) -> dict:
    """5 agent-telemetry KPIs over agent_runs (+ cost_ledger/tracks joins).

    When silent_hang_s is given, active runs whose heartbeat has gone silent
    longer than that threshold are counted under SILENT_HANG_<s>S in
    top_stuck_causes (read-only watchdog; the stored row is not mutated).
    """
    import json as _json
    one_shot = {}
    for r in conn.execute(
            "SELECT COALESCE(model,'') model, COUNT(*) total, "
            "SUM(CASE WHEN outcome='done' THEN 1 ELSE 0 END) done "
            "FROM agent_runs GROUP BY model").fetchall():
        total = r["total"] or 0
        done = r["done"] or 0
        one_shot[r["model"]] = {
            "total": total, "done": done,
            "pct": round(100.0 * done / total, 1) if total else 0.0,
        }

    phase_totals = {}
    for r in conn.execute(
            "SELECT phase_durations_json FROM agent_runs "
            "WHERE phase_durations_json IS NOT NULL").fetchall():
        try:
            d = _json.loads(r["phase_durations_json"] or "{}")
        except Exception:
            d = {}
        for k, v in (d or {}).items():
            try:
                phase_totals[k] = phase_totals.get(k, 0.0) + float(v)
            except (TypeError, ValueError):
                pass
    total_phase = sum(phase_totals.values())
    phase_time_pct = {
        k: round(100.0 * v / total_phase, 1) if total_phase else 0.0
        for k, v in phase_totals.items()
    }

    top_stuck = [dict(r) for r in conn.execute(
        "SELECT stall_reason, COUNT(*) count FROM agent_runs "
        "WHERE stall_reason IS NOT NULL AND stall_reason != '' "
        "GROUP BY stall_reason ORDER BY count DESC LIMIT 10").fetchall()]

    if silent_hang_s:
        silent = float(silent_hang_s)
        label = f"SILENT_HANG_{int(silent)}S"
        stale = 0
        now_epoch = time.time()
        for r in conn.execute(
                "SELECT heartbeat_at, started_at, stall_reason FROM agent_runs "
                "WHERE finished_at IS NULL").fetchall():
            if str(r["stall_reason"] or "").strip():
                continue
            hb = r["heartbeat_at"] or r["started_at"]
            if not hb:
                continue
            try:
                ts = datetime.strptime(str(hb), "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc).timestamp()
            except Exception:
                continue
            if (now_epoch - ts) > silent:
                stale += 1
        if stale:
            merged = {x["stall_reason"]: x["count"] for x in top_stuck}
            merged[label] = merged.get(label, 0) + stale
            top_stuck = [{"stall_reason": k, "count": v} for k, v in sorted(
                merged.items(), key=lambda kv: (-kv[1], kv[0]))[:10]]

    rr = conn.execute(
        "SELECT COUNT(*) total, "
        "SUM(CASE WHEN retry_count > 0 THEN 1 ELSE 0 END) retried "
        "FROM agent_runs").fetchone()
    total_runs = rr["total"] or 0
    retry_waste_ratio = (round((rr["retried"] or 0) / total_runs, 3)
                         if total_runs else 0.0)

    spend_by_track = [dict(r) for r in conn.execute(
        "SELECT COALESCE(tr.name, ar.track_id, 'untracked') track, "
        "COUNT(DISTINCT ar.run_id) runs, COALESCE(SUM(cl.cost), 0) spend "
        "FROM agent_runs ar "
        "LEFT JOIN tracks tr ON tr.id = ar.track_id "
        "LEFT JOIN (SELECT task_id, SUM(cost_usd) cost FROM cost_ledger "
        "           GROUP BY task_id) cl ON cl.task_id = ar.task_id "
        "GROUP BY ar.track_id ORDER BY spend DESC").fetchall()]

    return {
        "one_shot_by_model": one_shot,
        "phase_time_pct": phase_time_pct,
        "top_stuck_causes": top_stuck,
        "retry_waste_ratio": retry_waste_ratio,
        "runs_spend_by_track": spend_by_track,
    }


# ---- team state: members / presence ---------------------------------------

def _affinities_list(raw) -> list:
    import json as _json
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            v = _json.loads(raw)
            if isinstance(v, list):
                return [str(x).strip() for x in v if str(x).strip()]
        except Exception:
            return [s.strip() for s in raw.split(",") if s.strip()]
    return []


def _member_row(row) -> dict:
    d = dict(row)
    d["affinities"] = _affinities_list(d.get("affinities_json"))
    return d


def seed_members(conn, members: list[dict]) -> None:
    """Idempotently seed registered members from config (data only)."""
    import json as _json
    for m in members or []:
        pid = (m.get("person_id") or m.get("id") or "").strip()
        if not pid:
            continue
        role = m.get("role", "member")
        if role not in ("lead", "member"):
            role = "member"
        aff = _affinities_list(m.get("affinities") or m.get("affinity") or [])
        ts = now()
        conn.execute(
            "INSERT OR IGNORE INTO members(person_id,display_name,role,status,"
            "last_seen,affinities_json,branch_prefix,pool_contribution_usd,"
            "created_at,updated_at) VALUES(?,?,?,?,NULL,?,?,0.0,?,?)",
            (pid, m.get("display_name") or pid, role, "offline",
             _json.dumps(aff), m.get("branch_prefix") or "", ts, ts))
    conn.commit()


def seed_automations(conn, automations: list[dict]) -> None:
    """Idempotently seed scheduled automations from config."""
    for auto in automations or []:
        name = (auto.get("name") or "").strip()
        if not name:
            continue
        existing = find_automation_by_name(conn, name)
        ts = now()
        if existing is None:
            aid = gen_id("auto")
            conn.execute(
                "INSERT INTO automations(id,name,schedule,command,status,purpose,"
                "timezone,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (aid, name, auto.get("schedule", ""), auto.get("command", ""),
                 auto.get("status", "active"), auto.get("purpose", ""),
                 auto.get("timezone", "UTC"), ts, ts))
        else:
            conn.execute(
                "UPDATE automations SET schedule=?, command=?, status=?, purpose=?, "
                "timezone=?, updated_at=? WHERE name=?",
                (auto.get("schedule", ""), auto.get("command", ""),
                 auto.get("status", "active"), auto.get("purpose", ""),
                 auto.get("timezone", "UTC"), ts, name))
    conn.commit()


def get_member(conn, person_id) -> dict | None:
    if not person_id:
        return None
    row = conn.execute("SELECT * FROM members WHERE person_id=?",
                       (person_id,)).fetchone()
    return _member_row(row) if row else None


def list_members(conn) -> list[dict]:
    return [_member_row(r) for r in conn.execute(
        "SELECT * FROM members ORDER BY CASE role WHEN 'lead' THEN 0 ELSE 1 END,"
        " display_name, person_id").fetchall()]


def upsert_member(conn, *, person_id, display_name=None, role=None,
                  status=None, last_seen=None, affinities=None,
                  branch_prefix=None, pool_contribution_usd=None) -> dict:
    import json as _json
    pid = (person_id or "").strip()
    if not pid:
        raise ValueError("person_id is required")
    if role is not None and role not in ("lead", "member"):
        raise ValueError("role must be lead|member")
    existing = get_member(conn, pid)
    ts = now()
    if existing is None:
        conn.execute(
            "INSERT INTO members(person_id,display_name,role,status,last_seen,"
            "affinities_json,branch_prefix,pool_contribution_usd,created_at,"
            "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (pid, display_name or pid, role or "member", status or "offline",
             last_seen, _json.dumps(_affinities_list(affinities or [])),
             branch_prefix or "",
             float(pool_contribution_usd or 0.0), ts, ts))
    else:
        fields, vals = [], []
        if display_name is not None:
            fields.append("display_name=?"); vals.append(display_name or pid)
        if role is not None:
            fields.append("role=?"); vals.append(role)
        if status is not None:
            fields.append("status=?"); vals.append(status)
        if last_seen is not None:
            fields.append("last_seen=?"); vals.append(last_seen)
        if affinities is not None:
            fields.append("affinities_json=?")
            vals.append(_json.dumps(_affinities_list(affinities)))
        if branch_prefix is not None:
            fields.append("branch_prefix=?"); vals.append(branch_prefix)
        if pool_contribution_usd is not None:
            fields.append("pool_contribution_usd=?")
            vals.append(float(pool_contribution_usd or 0.0))
        if fields:
            fields.append("updated_at=?"); vals.append(ts); vals.append(pid)
            conn.execute(f"UPDATE members SET {', '.join(fields)} "
                         "WHERE person_id=?", vals)
    conn.commit()
    return get_member(conn, pid)


def set_presence(conn, person_id, status="online", *, touch=True) -> dict | None:
    pid = (person_id or "").strip()
    if not pid:
        raise ValueError("person_id is required")
    m = get_member(conn, pid)
    if m is None:
        m = upsert_member(conn, person_id=pid, display_name=pid, role="member")
    ts = now() if touch else m.get("last_seen")
    conn.execute(
        "UPDATE members SET status=?, last_seen=?, updated_at=? WHERE person_id=?",
        (status or "online", ts, now(), pid))
    conn.commit()
    return get_member(conn, pid)


# ---- team state: locks ----------------------------------------------------

def _lock_now_iso(epoch: float | None = None) -> str:
    epoch = time.time() if epoch is None else float(epoch)
    secs = int(epoch)
    ms = int(round((epoch - secs) * 1000))
    if ms >= 1000:
        secs += 1
        ms -= 1000
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(secs)) + f".{ms:03d}Z"


def expire_locks(conn, now_ts=None) -> int:
    cur = conn.execute("DELETE FROM locks WHERE expires_at <= ?",
                       (now_ts or _lock_now_iso(),))
    conn.commit()
    return cur.rowcount


def active_locks(conn, project_id="__all__"):
    """Active (non-expired) locks; pass project_id to scope to one project."""
    expire_locks(conn)
    if project_id == "__all__":
        rows = conn.execute("SELECT * FROM locks ORDER BY acquired_at, id").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM locks WHERE project_id=? ORDER BY acquired_at, id",
            (project_id or "",)).fetchall()
    return [dict(r) for r in rows]


def get_active_lock(conn, resource_key, project_id=None) -> dict | None:
    expire_locks(conn)
    row = conn.execute(
        "SELECT * FROM locks WHERE resource_key=? AND project_id=?",
        (resource_key, project_id or "")).fetchone()
    return dict(row) if row else None


def insert_lock(conn, *, resource_key, kind, owner_person_id, task_id=None,
                project_id="", acquired_at, expires_at, run_id=None,
                renewed_at=None) -> dict:
    conn.execute(
        "INSERT INTO locks(resource_key,kind,owner_person_id,task_id,run_id,"
        "project_id,acquired_at,expires_at,renewed_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (resource_key, kind, owner_person_id, task_id, run_id, project_id or "",
         acquired_at, expires_at, renewed_at or acquired_at))
    conn.commit()
    return get_active_lock(conn, resource_key, project_id) or {}


def renew_lock(conn, resource_key, owner_person_id, *, expires_at,
               project_id=None, acquired_at=None, task_id=None,
               renewed_at=None) -> int:
    sets = ["expires_at=?", "renewed_at=?"]
    vals = [expires_at, renewed_at or now()]
    if acquired_at is not None:
        sets.append("acquired_at=?"); vals.append(acquired_at)
    if task_id is not None:
        sets.append("task_id=?"); vals.append(task_id)
    vals.extend([resource_key, project_id or "", owner_person_id])
    cur = conn.execute(
        f"UPDATE locks SET {', '.join(sets)} WHERE resource_key=? AND "
        "project_id=? AND owner_person_id=?", vals)
    conn.commit()
    return cur.rowcount


def release_lock(conn, resource_key, *, owner_person_id=None,
                 project_id=None, force=False) -> int:
    expire_locks(conn)
    if force or owner_person_id is None:
        cur = conn.execute(
            "DELETE FROM locks WHERE resource_key=? AND project_id=?",
            (resource_key, project_id or ""))
    else:
        cur = conn.execute(
            "DELETE FROM locks WHERE resource_key=? AND project_id=? AND "
            "owner_person_id=?",
            (resource_key, project_id or "", owner_person_id))
    conn.commit()
    return cur.rowcount


def bind_lock_task(conn, resource_keys, task_id, *, project_id=None) -> int:
    n = 0
    for key in resource_keys or []:
        cur = conn.execute(
            "UPDATE locks SET task_id=? WHERE resource_key=? AND project_id=?",
            (task_id, key, project_id or ""))
        n += cur.rowcount
    conn.commit()
    return n


def bind_lock_run(conn, *, task_id=None, run_id=None, project_id=None) -> int:
    """Attach a run_id (and optionally task_id) to leases held for a task."""
    if not (task_id or run_id):
        return 0
    sets, vals = [], []
    if run_id is not None:
        sets.append("run_id=?"); vals.append(run_id)
    if task_id is not None:
        sets.append("task_id=?"); vals.append(task_id)
    clauses, cvals = [], []
    if task_id is not None:
        clauses.append("task_id=?"); cvals.append(task_id)
    if run_id is not None:
        clauses.append("run_id=?"); cvals.append(run_id)
    where = "(" + " OR ".join(clauses) + ")"
    if project_id is not None and project_id != "__all__":
        where += " AND project_id=?"
        cvals.append(project_id or "")
    cur = conn.execute(f"UPDATE locks SET {', '.join(sets)} WHERE {where}",
                       [*vals, *cvals])
    conn.commit()
    return cur.rowcount


def release_locks_for(conn, *, task_id=None, run_id=None, owner_person_id=None,
                      project_id="__all__") -> int:
    clauses, vals = [], []
    if task_id is not None:
        clauses.append("task_id=?"); vals.append(task_id)
    if run_id is not None:
        clauses.append("run_id=?"); vals.append(run_id)
    if owner_person_id is not None:
        clauses.append("owner_person_id=?"); vals.append(owner_person_id)
    if not clauses:
        return 0
    where = "(" + " OR ".join(clauses) + ")"
    if project_id != "__all__":
        where += " AND project_id=?"
        vals.append(project_id or "")
    expire_locks(conn)
    cur = conn.execute(f"DELETE FROM locks WHERE {where}", vals)
    conn.commit()
    return cur.rowcount


def renew_locks_for_run(conn, run_id, *, ttl_s=900.0, now_ts=None,
                        project_id="__all__") -> int:
    """Heartbeat-renew every active lease bound to a live run."""
    now_ts = time.time() if now_ts is None else float(now_ts)
    now_ts_iso = _lock_now_iso(now_ts)
    expires = _lock_now_iso(now_ts + float(ttl_s))
    expire_locks(conn, now_ts_iso)
    where, vals = "run_id=?", [run_id]
    if project_id != "__all__":
        where += " AND project_id=?"; vals.append(project_id or "")
    cur = conn.execute(
        f"UPDATE locks SET expires_at=?, renewed_at=? WHERE {where}",
        [expires, now_ts_iso, *vals])
    conn.commit()
    return cur.rowcount


# ---- team state: assignments ----------------------------------------------

def create_assignment(conn, *, track_id, sub_track_id=None, title,
                      suggested_person_id=None, claimed_by=None,
                      score=0.0, reason="", status="suggested") -> str:
    aid = gen_id("asg")
    ts = now()
    conn.execute(
        "INSERT INTO assignments(id,track_id,sub_track_id,title,"
        "suggested_person_id,claimed_by,score,reason,status,created_at,"
        "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (aid, track_id, sub_track_id, title, suggested_person_id, claimed_by,
         float(score or 0.0), reason or "", status or "suggested", ts, ts))
    conn.commit()
    return aid


def update_assignment(conn, assignment_id, **fields) -> None:
    allowed = ("track_id", "sub_track_id", "title", "suggested_person_id",
               "claimed_by", "score", "reason", "status")
    data = {k: v for k, v in fields.items() if k in allowed}
    if not data:
        return
    data["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in data)
    conn.execute(f"UPDATE assignments SET {cols} WHERE id=?",
                 (*data.values(), assignment_id))
    conn.commit()


def get_assignment(conn, assignment_id) -> dict | None:
    row = conn.execute("SELECT * FROM assignments WHERE id=?",
                       (assignment_id,)).fetchone()
    return dict(row) if row else None


def list_assignments(conn, status=None) -> list[dict]:
    if status:
        rows = conn.execute(
            "SELECT * FROM assignments WHERE status=? ORDER BY score DESC, "
            "created_at", (status,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM assignments ORDER BY CASE status "
            "WHEN 'claimed' THEN 0 WHEN 'assigned' THEN 1 ELSE 2 END, "
            "score DESC, created_at").fetchall()
    return [dict(r) for r in rows]


# ---- team state: shared cost pool ledger ----------------------------------

def create_automation(conn, *, name, schedule, purpose="", status="active") -> str:
    """Register a scheduled automation (idempotent by name)."""
    aid = gen_id("auto")
    ts = now()
    conn.execute(
        "INSERT OR IGNORE INTO automations(id,name,schedule,status,purpose,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
        (aid, name, schedule, status, purpose, ts, ts))
    conn.commit()
    return aid


def get_automation(conn, automation_id) -> dict | None:
    row = conn.execute("SELECT * FROM automations WHERE id=?",
                       (automation_id,)).fetchone()
    return dict(row) if row else None


def find_automation_by_name(conn, name) -> dict | None:
    row = conn.execute("SELECT * FROM automations WHERE name=?",
                       (name,)).fetchone()
    return dict(row) if row else None


def list_automations(conn, status=None) -> list[dict]:
    if status:
        rows = conn.execute(
            "SELECT * FROM automations WHERE status=? ORDER BY created_at DESC",
            (status,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM automations ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]


def update_automation(conn, automation_id, **fields) -> None:
    allowed = ("name", "schedule", "status", "purpose", "updated_at")
    data = {k: v for k, v in fields.items() if k in allowed}
    if not data:
        return
    data["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in data)
    conn.execute(f"UPDATE automations SET {cols} WHERE id=?",
                 (*data.values(), automation_id))
    conn.commit()


def record_automation_run(conn, *, automation_id, run_id, task_id=None,
                          exit_code=None, output="") -> None:
    """Record last_run_date + status for dedup logic."""
    conn.execute(
        "UPDATE automations SET updated_at=? WHERE id=?",
        (now(), automation_id))
    conn.commit()


def add_pool_entry(conn, *, kind, person_id=None, track_id=None, model=None,
                   amount_usd=0.0, note="", project_id="") -> int:
    if kind not in ("contribution", "burn"):
        raise ValueError("pool ledger kind must be contribution|burn")
    cur = conn.execute(
        "INSERT INTO pool_ledger(kind,person_id,track_id,model,amount_usd,note,"
        "project_id,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (kind, person_id, track_id, model, float(amount_usd or 0.0),
         note or "", project_id or "", now()))
    conn.commit()
    return cur.lastrowid


def contribute_pool(conn, *, person_id, amount_usd, note="", project_id="") -> dict:
    amt = float(amount_usd or 0.0)
    if amt <= 0:
        raise ValueError("contribution amount_usd must be > 0")
    eid = add_pool_entry(conn, kind="contribution", person_id=person_id,
                         amount_usd=amt, note=note, project_id=project_id)
    conn.execute(
        "UPDATE members SET pool_contribution_usd = "
        "COALESCE(pool_contribution_usd,0)+?, updated_at=? WHERE person_id=?",
        (amt, now(), person_id))
    conn.commit()
    return {"id": eid, "kind": "contribution", "person_id": person_id,
            "amount_usd": amt, "note": note, "project_id": project_id or ""}


def list_pool_entries(conn, limit=200) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM pool_ledger ORDER BY id DESC LIMIT ?",
        (int(limit),)).fetchall()]


def pool_summary(conn) -> dict:
    contrib = conn.execute(
        "SELECT COALESCE(SUM(amount_usd),0) t FROM pool_ledger "
        "WHERE kind='contribution'").fetchone()["t"]
    burn = conn.execute(
        "SELECT COALESCE(SUM(amount_usd),0) t FROM pool_ledger "
        "WHERE kind='burn'").fetchone()["t"]

    per = {}
    for m in list_members(conn):
        per[m["person_id"]] = {
            "person_id": m["person_id"], "display_name": m.get("display_name"),
            "role": m.get("role"), "contributed_usd": 0.0, "burn_usd": 0.0,
        }
    for r in conn.execute(
            "SELECT person_id, kind, SUM(amount_usd) t FROM pool_ledger "
            "GROUP BY person_id, kind").fetchall():
        pid = r["person_id"] or ""
        row = per.setdefault(pid, {"person_id": pid, "display_name": pid or "unattributed",
                                   "role": "member", "contributed_usd": 0.0,
                                   "burn_usd": 0.0})
        if r["kind"] == "contribution":
            row["contributed_usd"] = round(float(r["t"] or 0.0), 6)
        elif r["kind"] == "burn":
            row["burn_usd"] = round(float(r["t"] or 0.0), 6)
    by_member = []
    for row in per.values():
        row["net_usd"] = round(row["contributed_usd"] - row["burn_usd"], 6)
        by_member.append(row)
    by_member.sort(key=lambda x: (-x["contributed_usd"], x["person_id"]))

    burn_by_track = [dict(r) for r in conn.execute(
        "SELECT COALESCE(tr.name, pl.track_id, 'untracked') track, "
        "SUM(pl.amount_usd) cost, COUNT(*) n FROM pool_ledger pl "
        "LEFT JOIN tracks tr ON tr.id = pl.track_id "
        "WHERE pl.kind='burn' GROUP BY pl.track_id "
        "ORDER BY cost DESC").fetchall()]
    burn_by_model = [dict(r) for r in conn.execute(
        "SELECT COALESCE(NULLIF(pl.model,''),'unknown') model, "
        "SUM(pl.amount_usd) cost, COUNT(*) n FROM pool_ledger pl "
        "WHERE pl.kind='burn' GROUP BY model ORDER BY cost DESC").fetchall()]

    return {
        "contributed_usd": round(float(contrib or 0.0), 6),
        "burn_usd": round(float(burn or 0.0), 6),
        "balance_usd": round(float(contrib or 0.0) - float(burn or 0.0), 6),
        "by_member": by_member,
        "burn_by_track": burn_by_track,
        "burn_by_model": burn_by_model,
        "entries": list_pool_entries(conn),
    }


# ---- decisions ledger ---------------------------------------------------

def record_decision(conn, *, actor, track_id=None, topic, decision,
                    status="open", project_id=None, person_id=None) -> str:
    did = gen_id("dec")
    conn.execute(
        "INSERT INTO decisions(id,actor,track_id,topic,decision,status,"
        "person_id,project_id,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (did, actor, track_id, topic, decision, status or "open",
         person_id, project_id, now()))
    conn.commit()
    return did


def resolve_decision(conn, decision_id, *, status="resolved") -> None:
    conn.execute("UPDATE decisions SET status=? WHERE id=?", (status, decision_id))
    conn.commit()


def list_decisions(conn, *, status=None, track_id=None, limit=50,
                   project_id=None) -> list[dict]:
    clauses, params = [], []
    if status:
        clauses.append("status=?"); params.append(status)
    if track_id:
        clauses.append("track_id=?"); params.append(track_id)
    if project_id:
        clauses.append("project_id IS ?"); params.append(project_id)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(int(limit))
    return [dict(r) for r in conn.execute(
        f"SELECT * FROM decisions{where} ORDER BY created_at DESC LIMIT ?",
        params).fetchall()]


def recent_open_decisions(conn, limit=10) -> list[dict]:
    """Return most recent open decisions for brain prompt injection."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM decisions WHERE status='open' "
        "ORDER BY created_at DESC LIMIT ?", (int(limit),)).fetchall()]


# ---- durable goals / checkpoints / escalations ---------------------------

def create_goal(conn, *, title="", direction="", track_id=None,
                sub_track_id=None, project_id="", created_by="",
                acceptance_criteria=None, max_waves=6, max_continuations=3,
                runner="", branch="", namespace="", files=None,
                created_at=None, stage="") -> str:
    import json as _json
    gid = gen_id("goal")
    ts = created_at or now()
    criteria = acceptance_criteria if isinstance(acceptance_criteria, list) else (
        [acceptance_criteria] if acceptance_criteria else [])
    scope = files if isinstance(files, list) else []
    current_stage = stage or "implement"
    conn.execute(
        "INSERT INTO goals(id,project_id,track_id,sub_track_id,title,direction,"
        "acceptance_criteria_json,status,created_by,wave_index,max_waves,"
        "max_continuations,current_stage,stage,runner,branch,namespace,scope_json,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?,?)",
        (gid, project_id or "", track_id, sub_track_id, title or direction[:80],
         direction or title, _json.dumps(criteria), "active", created_by or "",
         int(max_waves or 6), int(max_continuations or 3), current_stage,
         stage or "", runner or "", branch or "", namespace or "",
         _json.dumps(scope), ts, ts))
    conn.commit()
    return gid


def get_goal(conn, goal_id) -> dict | None:
    if not goal_id:
        return None
    row = conn.execute("SELECT * FROM goals WHERE id=?", (goal_id,)).fetchone()
    return dict(row) if row else None


def list_goals(conn, *, status=None, project_id=None, track_id=None,
               limit=100) -> list[dict]:
    clauses, params = [], []
    if status:
        clauses.append("status=?"); params.append(status)
    if project_id:
        clauses.append("project_id=?"); params.append(project_id)
    if track_id:
        clauses.append("track_id=?"); params.append(track_id)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(int(limit))
    return [dict(r) for r in conn.execute(
        f"SELECT * FROM goals{where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
        params).fetchall()]


def update_goal(conn, goal_id, **fields) -> None:
    allowed = ("status", "wave_index", "current_stage", "cost_used_usd",
               "turns_used", "closed_at", "max_continuations", "max_waves",
               "runner", "branch", "namespace", "scope_json", "title",
               "direction", "acceptance_criteria_json")
    data = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not data:
        return
    data["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in data)
    conn.execute(f"UPDATE goals SET {cols} WHERE id=?",
                 (*data.values(), goal_id))
    conn.commit()


def create_checkpoint(conn, *, goal_id, task_id=None, run_id=None,
                      kind="handoff", summary="", state=None,
                      created_at=None) -> str:
    import json as _json
    cid = gen_id("ckpt")
    seq_row = conn.execute(
        "SELECT COALESCE(MAX(seq), -1) + 1 AS n FROM goal_checkpoints "
        "WHERE goal_id=?", (goal_id,)).fetchone()
    seq = int(seq_row["n"] if seq_row else 0)
    state_json = state if isinstance(state, str) else _json.dumps(state or {})
    conn.execute(
        "INSERT INTO goal_checkpoints(id,goal_id,task_id,run_id,seq,kind,"
        "summary,state_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (cid, goal_id, task_id, run_id, seq, kind or "handoff",
         summary or "", state_json, created_at or now()))
    conn.commit()
    return cid


def list_checkpoints(conn, goal_id, *, limit=200) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM goal_checkpoints WHERE goal_id=? "
        "ORDER BY seq ASC, rowid ASC LIMIT ?", (goal_id, int(limit))).fetchall()]


def latest_checkpoint(conn, goal_id) -> dict | None:
    row = conn.execute(
        "SELECT * FROM goal_checkpoints WHERE goal_id=? "
        "ORDER BY seq DESC, rowid DESC LIMIT 1", (goal_id,)).fetchone()
    return dict(row) if row else None


def count_goal_continuations(conn, goal_id) -> int:
    row = conn.execute(
        "SELECT COUNT(*) n FROM tasks WHERE goal_id=? AND segment_index > 0",
        (goal_id,)).fetchone()
    return int(row["n"] or 0) if row else 0


def list_goal_tasks(conn, goal_id) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM tasks WHERE goal_id=? "
        "ORDER BY COALESCE(segment_index,0), created_at, rowid",
        (goal_id,)).fetchall()]


def create_escalation(conn, *, goal_id=None, task_id=None, kind="hard_gate",
                      question="", options=None) -> str:
    import json as _json
    eid = gen_id("esc")
    conn.execute(
        "INSERT INTO escalations(id,goal_id,task_id,kind,question,options_json,"
        "status,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (eid, goal_id, task_id, kind or "hard_gate", question or "",
         _json.dumps(options or []), "open", now()))
    conn.commit()
    return eid


def list_escalations(conn, *, goal_id=None, status=None,
                     limit=100) -> list[dict]:
    clauses, params = [], []
    if goal_id:
        clauses.append("goal_id=?"); params.append(goal_id)
    if status:
        clauses.append("status=?"); params.append(status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(int(limit))
    return [dict(r) for r in conn.execute(
        f"SELECT * FROM escalations{where} ORDER BY created_at DESC LIMIT ?",
        params).fetchall()]


def answer_escalation(conn, escalation_id, *, answer="", answered_by="") -> None:
    conn.execute(
        "UPDATE escalations SET status='answered', answer=?, answered_by=?, "
        "answered_at=? WHERE id=? AND status='open'",
        (answer or "", answered_by or "", now(), escalation_id))
    conn.commit()


# ---- release train DAOs ---------------------------------------------------

def upsert_env_slot(conn, *, namespace, project_id="", cluster_ref="",
                    slot_kind="dev", capacity_units=1, enabled=True) -> dict:
    ts = now()
    existing = conn.execute(
        "SELECT * FROM env_slots WHERE project_id=? AND namespace=?",
        (project_id or "", namespace)).fetchone()
    if existing:
        conn.execute(
            "UPDATE env_slots SET cluster_ref=?, slot_kind=?, capacity_units=?, "
            "enabled=?, updated_at=? WHERE id=?",
            (cluster_ref or "", slot_kind or "dev", int(capacity_units or 1),
             1 if enabled else 0, ts, existing["id"]))
        sid = existing["id"]
    else:
        sid = gen_id("slot")
        conn.execute(
            "INSERT INTO env_slots(id,project_id,namespace,cluster_ref,slot_kind,"
            "capacity_units,used_units,enabled,updated_at) "
            "VALUES(?,?,?,?,?,?,0,?,?)",
            (sid, project_id or "", namespace, cluster_ref or "",
             slot_kind or "dev", int(capacity_units or 1),
             1 if enabled else 0, ts))
    conn.commit()
    row = conn.execute("SELECT * FROM env_slots WHERE id=?", (sid,)).fetchone()
    return dict(row)


def list_env_slots(conn, project_id=None) -> list[dict]:
    if project_id:
        rows = conn.execute(
            "SELECT * FROM env_slots WHERE project_id=? ORDER BY namespace",
            (project_id,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM env_slots ORDER BY project_id, namespace").fetchall()
    return [dict(r) for r in rows]


def get_env_slot(conn, namespace, project_id="") -> dict | None:
    row = conn.execute(
        "SELECT * FROM env_slots WHERE project_id=? AND namespace=?",
        (project_id or "", namespace)).fetchone()
    return dict(row) if row else None


def update_env_slot(conn, slot_id, **fields) -> None:
    allowed = ("capacity_units", "used_units", "enabled", "cluster_ref",
               "slot_kind")
    data = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not data:
        return
    data["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in data)
    conn.execute(f"UPDATE env_slots SET {cols} WHERE id=?",
                 (*data.values(), slot_id))
    conn.commit()


def create_release_train(conn, *, project_id="", namespace, window_start=None,
                         window_end=None, status="queued", batch_no=1) -> str:
    rid = gen_id("train")
    ts = now()
    conn.execute(
        "INSERT INTO release_trains(id,project_id,namespace,window_start,"
        "window_end,status,batch_no,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (rid, project_id or "", namespace, window_start, window_end, status,
         int(batch_no or 1), ts))
    conn.commit()
    return rid


def get_release_train(conn, train_id) -> dict | None:
    row = conn.execute("SELECT * FROM release_trains WHERE id=?",
                       (train_id,)).fetchone()
    return dict(row) if row else None


def list_release_trains(conn, *, project_id=None, status=None,
                        limit=100) -> list[dict]:
    clauses, params = [], []
    if project_id:
        clauses.append("project_id=?"); params.append(project_id)
    if status:
        clauses.append("status=?"); params.append(status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(int(limit))
    return [dict(r) for r in conn.execute(
        f"SELECT * FROM release_trains{where} "
        "ORDER BY created_at DESC, rowid DESC LIMIT ?", params).fetchall()]


def update_release_train(conn, train_id, **fields) -> None:
    allowed = ("status", "window_start", "window_end", "batch_no", "build_ref",
               "deploy_ref", "reason", "finished_at")
    data = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not data:
        return
    cols = ", ".join(f"{k}=?" for k in data)
    conn.execute(f"UPDATE release_trains SET {cols} WHERE id=?",
                 (*data.values(), train_id))
    conn.commit()


def create_train_item(conn, *, train_id, project_id="", namespace, pr_ref="",
                      task_id=None, track_id=None, requested_by="",
                      scope_json="[]", units=1, status="queued",
                      position=0) -> str:
    iid = gen_id("titem")
    ts = now()
    conn.execute(
        "INSERT INTO train_items(id,train_id,project_id,namespace,pr_ref,task_id,"
        "track_id,requested_by,scope_json,units,status,position,note,created_at,"
        "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (iid, train_id, project_id or "", namespace, pr_ref or "", task_id,
         track_id, requested_by or "", scope_json or "[]", int(units or 1),
         status or "queued", int(position or 0), "", ts, ts))
    conn.commit()
    return iid


def list_train_items(conn, *, train_id=None, status=None, namespace=None,
                     project_id=None, limit=500) -> list[dict]:
    clauses, params = [], []
    if train_id:
        clauses.append("train_id=?"); params.append(train_id)
    if status:
        clauses.append("status=?"); params.append(status)
    if namespace:
        clauses.append("namespace=?"); params.append(namespace)
    if project_id:
        clauses.append("project_id=?"); params.append(project_id)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(int(limit))
    return [dict(r) for r in conn.execute(
        f"SELECT * FROM train_items{where} "
        "ORDER BY position ASC, created_at ASC, rowid ASC LIMIT ?",
        params).fetchall()]


def update_train_item(conn, item_id, **fields) -> None:
    allowed = ("status", "train_id", "position", "units", "scope_json",
               "note", "task_id")
    data = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not data:
        return
    data["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in data)
    conn.execute(f"UPDATE train_items SET {cols} WHERE id=?",
                 (*data.values(), item_id))
    conn.commit()


def create_deploy_verification(conn, *, train_id, check_name, command_ref="",
                               expected="", observed="", passed=False,
                               run_id=None) -> str:
    vid = gen_id("ver")
    conn.execute(
        "INSERT INTO deploy_verifications(id,train_id,check_name,command_ref,"
        "expected,observed,passed,run_id,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (vid, train_id, check_name, command_ref or "", expected or "",
         observed or "", 1 if passed else 0, run_id, now()))
    conn.commit()
    return vid


def list_deploy_verifications(conn, *, train_id=None, limit=200) -> list[dict]:
    if train_id:
        rows = conn.execute(
            "SELECT * FROM deploy_verifications WHERE train_id=? "
            "ORDER BY created_at ASC, rowid ASC LIMIT ?",
            (train_id, int(limit))).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM deploy_verifications ORDER BY created_at DESC, rowid DESC "
            "LIMIT ?", (int(limit),)).fetchall()
    return [dict(r) for r in rows]


# ---- daemon node / job DAOs -----------------------------------------------

def _daemon_audit(conn, event: str, *, node_id=None, job_id=None,
                  person_id=None, detail="") -> None:
    conn.execute(
        "INSERT INTO daemon_audit(event,node_id,job_id,person_id,detail,ts) "
        "VALUES(?,?,?,?,?,?)",
        (event, node_id, job_id, person_id, detail or "", now()))
    conn.commit()


def register_daemon_node(conn, *, person_id: str, name: str, workspace: str,
                         token_hash: str) -> dict:
    ts = now()
    existing = conn.execute(
        "SELECT id FROM daemon_nodes WHERE person_id=? AND name=?",
        (person_id, name)).fetchone()
    if existing:
        node_id = existing["id"]
        conn.execute(
            "UPDATE daemon_nodes SET token_hash=?, workspace=?, status='online', "
            "last_seen=?, created_at=? WHERE id=?",
            (token_hash, workspace, ts, ts, node_id))
    else:
        node_id = gen_id("dn")
        conn.execute(
            "INSERT INTO daemon_nodes(id,person_id,name,workspace,token_hash,"
            "status,last_seen,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (node_id, person_id, name, workspace, token_hash, "online", ts, ts))
    conn.commit()
    _daemon_audit(conn, "register", node_id=node_id, person_id=person_id)
    row = conn.execute("SELECT * FROM daemon_nodes WHERE id=?",
                       (node_id,)).fetchone()
    return dict(row)


def touch_daemon_node(conn, node_id: str) -> bool:
    ts = now()
    cur = conn.execute(
        "UPDATE daemon_nodes SET last_seen=? WHERE id=? AND status != 'killed'",
        (ts, node_id))
    conn.commit()
    return cur.rowcount > 0


def kill_daemon_node(conn, node_id: str) -> bool:
    cur = conn.execute(
        "UPDATE daemon_nodes SET status='killed' WHERE id=?", (node_id,))
    conn.commit()
    _daemon_audit(conn, "kill", node_id=node_id)
    return cur.rowcount > 0


def get_daemon_node(conn, node_id: str, *, stale_ttl_s: int = 60) -> dict | None:
    row = conn.execute("SELECT * FROM daemon_nodes WHERE id=?",
                       (node_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    last = d.get("last_seen")
    online = False
    if last:
        try:
            ts = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc).timestamp()
            online = (time.time() - ts) <= stale_ttl_s
        except Exception:
            pass
    if d.get("status") not in ("online", "busy") or not online:
        d["status"] = "offline" if d.get("status") != "killed" else "killed"
    return d


def list_daemon_nodes(conn, person_id: str, *, stale_ttl_s: int = 60) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM daemon_nodes WHERE person_id=? ORDER BY created_at DESC",
        (person_id,)).fetchall()
    result = []
    for row in rows:
        d = dict(row)
        last = d.get("last_seen")
        online = False
        if last:
            try:
                ts = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc).timestamp()
                online = (time.time() - ts) <= stale_ttl_s
            except Exception:
                pass
        if d.get("status") not in ("online", "busy") or not online:
            d["status"] = "offline" if d.get("status") != "killed" else "killed"
        result.append(d)
    return result


def create_daemon_job(conn, *, node_id: str, person_id: str, command: str,
                      workspace: str = "", timeout_s: int = 60) -> dict:
    jid = gen_id("dj")
    ts = now()
    conn.execute(
        "INSERT INTO daemon_jobs(id,node_id,person_id,command,workspace,timeout_s,"
        "status,created_at) VALUES(?,?,?,?,?,?,'queued',?)",
        (jid, node_id, person_id, command, workspace or "", int(timeout_s), ts))
    conn.commit()
    _daemon_audit(conn, "dispatch", node_id=node_id, job_id=jid,
                  person_id=person_id, detail=command[:200])
    return dict(conn.execute("SELECT * FROM daemon_jobs WHERE id=?",
                             (jid,)).fetchone())


def claim_daemon_job(conn, *, node_id: str, person_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM daemon_jobs WHERE node_id=? AND person_id=? "
        "AND status='queued' ORDER BY created_at ASC LIMIT 1",
        (node_id, person_id)).fetchone()
    if not row:
        return None
    conn.execute(
        "UPDATE daemon_jobs SET status='claimed', claimed_at=? WHERE id=?",
        (now(), row["id"]))
    conn.commit()
    _daemon_audit(conn, "poll", node_id=node_id, job_id=row["id"],
                  person_id=person_id)
    return dict(conn.execute("SELECT * FROM daemon_jobs WHERE id=?",
                             (row["id"],)).fetchone())


def finish_daemon_job(conn, *, job_id: str, node_id: str, person_id: str,
                      exit_code: int, stdout: str, stderr: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM daemon_jobs WHERE id=? AND node_id=? AND person_id=? "
        "AND status='claimed'",
        (job_id, node_id, person_id)).fetchone()
    if not row:
        return None
    conn.execute(
        "UPDATE daemon_jobs SET status='done', exit_code=?, stdout=?, stderr=?, "
        "finished_at=? WHERE id=?",
        (int(exit_code), stdout or "", stderr or "", now(), job_id))
    conn.commit()
    _daemon_audit(conn, "result", node_id=node_id, job_id=job_id,
                  person_id=person_id, detail=f"exit_code={exit_code}")
    return dict(conn.execute("SELECT * FROM daemon_jobs WHERE id=?",
                             (job_id,)).fetchone())
