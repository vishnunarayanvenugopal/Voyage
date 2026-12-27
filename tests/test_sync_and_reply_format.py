"""Hermetic tests for the program_tracker -> director sync + Reply-Format Builder."""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

from director import chat, db
from director.app import Harness

ROOT = Path(__file__).resolve().parent.parent


def _load_sync_module():
    path = ROOT / "scripts" / "sync_from_program_tracker.py"
    spec = importlib.util.spec_from_file_location("sync_from_program_tracker", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sync_mod = _load_sync_module()


def _make_source(path: Path) -> None:
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE todos (
      id TEXT PRIMARY KEY, priority TEXT, category TEXT, title TEXT NOT NULL,
      link TEXT, status TEXT, vishnu_acked INTEGER DEFAULT 0,
      created_at TEXT, updated_at TEXT);
    CREATE TABLE agent_tasks (
      task_id TEXT PRIMARY KEY, track TEXT, status TEXT, whats_done TEXT,
      whats_next TEXT, handoff_link TEXT, vishnu_acked INTEGER DEFAULT 0,
      updated_at TEXT);
    CREATE TABLE acks (
      ack_id TEXT PRIMARY KEY, deliverable TEXT NOT NULL, proof_link TEXT,
      status TEXT, vishnu_acked INTEGER DEFAULT 0, created_at TEXT);
    CREATE TABLE automations (
      id TEXT PRIMARY KEY, name TEXT, schedule TEXT, status TEXT,
      purpose TEXT);
    """)
    c.executemany(
        "INSERT INTO todos VALUES(?,?,?,?,?,?,?,?,?)",
        [("TODO-A", "P0", "Dev", "Alpha todo", "https://example.test/a",
          "OPEN", 0, "2026-12-24T00:00:00Z", "2026-12-24T00:00:00Z"),
         ("TODO-B-ACKED", "P1", "Dev", "Already acked", "", "OPEN", 1,
          "2026-12-24T00:00:00Z", "2026-12-24T00:00:00Z"),
         ("TODO-C", "P2", "automation", "Nightly Watch", "file:///tmp/w.md",
          "ACTIVE", 0, "2026-12-24T00:00:00Z", "2026-12-24T00:00:00Z")])
    c.executemany(
        "INSERT INTO agent_tasks VALUES(?,?,?,?,?,?,?,?)",
        [("task-1", "coverage", "RUNNING-UNACKED", "did coverage work",
          "verify dev", "file:///tmp/h1.md", 0, "2026-12-24T01:00:00Z"),
         ("task-2", "docs", "AWAITING_ACK", "wrote docs", "ack it", "", 1,
          "2026-12-24T01:00:00Z"),
         ("task-3", "harness", "DONE", "built harness", "review handoff",
          "https://example.test/pr/1", 0, "2026-12-24T02:00:00Z")])
    c.executemany(
        "INSERT INTO acks VALUES(?,?,?,?,?,?)",
        [("ACK-1", "Deliverable one", "https://example.test/1",
          "AWAITING_ACK", 0, "2026-12-24T03:00:00Z"),
         ("ACK-2", "Deliverable two", "", "AWAITING VISHNU ACK", 0,
          "2026-12-24T03:01:00Z"),
         ("ACK-3", "Already acked", "", "ACKED", 1, "2026-12-24T03:02:00Z")])
    c.execute("INSERT INTO automations VALUES(?,?,?,?,?)",
              ("AUTO-1", "Daily Brief", "cron 30 9 * * 1-5", "active",
               "Sends the daily brief"))
    c.commit()
    c.close()


def _counts(dest: Path, table: str) -> int:
    c = sqlite3.connect(dest)
    try:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        c.close()


# ---- sync tests ------------------------------------------------------------

def test_sync_imports_live_rows_and_is_idempotent(tmp_path):
    src = tmp_path / "program_tracker.db"
    dest = tmp_path / "director.db"
    _make_source(src)

    c1 = sync_mod.sync(str(src), str(dest))
    assert c1["todos"] == {"inserted": 2, "updated": 0}
    assert c1["tasks"] == {"inserted": 2, "updated": 0}
    assert c1["acks"] == {"inserted": 2, "updated": 0}
    assert c1["automations"] == {"inserted": 2, "updated": 0}
    assert c1["deleted"] == 0
    assert _counts(dest, "todos") == 2
    assert _counts(dest, "tasks") == 2
    assert _counts(dest, "acks") == 2
    assert _counts(dest, "automations") == 2

    # second run: no duplicates, everything upserted in place
    c2 = sync_mod.sync(str(src), str(dest))
    assert c2["todos"] == {"inserted": 0, "updated": 2}
    assert c2["tasks"] == {"inserted": 0, "updated": 2}
    assert c2["acks"] == {"inserted": 0, "updated": 2}
    assert c2["automations"] == {"inserted": 0, "updated": 2}
    assert c2["deleted"] == 0
    assert _counts(dest, "todos") == 2
    assert _counts(dest, "tasks") == 2
    assert _counts(dest, "acks") == 2
    assert _counts(dest, "automations") == 2


def test_sync_never_deletes_destination_rows(tmp_path):
    src = tmp_path / "program_tracker.db"
    dest = tmp_path / "director.db"
    _make_source(src)
    sync_mod.sync(str(src), str(dest))

    # Remove a row in source and ack another -> sync must not delete anything.
    c = sqlite3.connect(src)
    c.execute("DELETE FROM todos WHERE id='TODO-A'")
    c.execute("UPDATE acks SET vishnu_acked=1 WHERE ack_id='ACK-1'")
    c.commit()
    c.close()

    c3 = sync_mod.sync(str(src), str(dest))
    assert c3["deleted"] == 0
    assert _counts(dest, "todos") == 2      # TODO-A still present
    assert _counts(dest, "acks") == 2       # ACK-1 still present
    d = sqlite3.connect(dest)
    ids = {r[0] for r in d.execute("SELECT id FROM todos").fetchall()}
    d.close()
    assert {"mig-TODO-A", "mig-TODO-C"} <= ids


def test_sync_preserves_local_ack_and_reads_source_only(tmp_path):
    src = tmp_path / "program_tracker.db"
    dest = tmp_path / "director.db"
    _make_source(src)
    sync_mod.sync(str(src), str(dest))

    # Local ack decision on a synced row survives the next sync.
    d = sqlite3.connect(dest)
    d.execute("UPDATE acks SET acked=1 WHERE id='mig-ACK-1'")
    d.commit()
    d.close()
    sync_mod.sync(str(src), str(dest))
    d = sqlite3.connect(dest)
    assert d.execute(
        "SELECT acked FROM acks WHERE id='mig-ACK-1'").fetchone()[0] == 1
    d.close()

    # Source rows were never mutated by the sync.
    s = sqlite3.connect(src)
    assert s.execute("SELECT COUNT(*) FROM todos").fetchone()[0] == 3
    assert s.execute("SELECT COUNT(*) FROM acks").fetchone()[0] == 3
    s.close()


def test_sync_dry_run_writes_nothing(tmp_path):
    src = tmp_path / "program_tracker.db"
    dest = tmp_path / "director.db"
    _make_source(src)
    c = sync_mod.sync(str(src), str(dest), dry_run=True)
    assert c["dry_run"] is True and c["todos"]["inserted"] == 2
    assert _counts(dest, "todos") == 0
    assert _counts(dest, "acks") == 0


# ---- Reply-Format Builder tests -------------------------------------------

def _seed_live_state(h: Harness) -> None:
    with h.conn() as c:
        c.execute(
            "INSERT INTO tasks(id,track_id,sub_track_id,title,intent,runner,"
            "status,whats_done,whats_next,handoff_id,cost_usd,created_at,"
            "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?)",
            ("task-r", "track-custom-harness", None, "Build reply format",
             "format", "claude_cli", "running", "partial", "Ship footer",
             None, "2026-12-26T00:00:00Z", "2026-12-26T00:00:00Z"))
        c.execute(
            "INSERT INTO tasks(id,track_id,sub_track_id,title,intent,runner,"
            "status,whats_done,whats_next,handoff_id,cost_usd,created_at,"
            "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?)",
            ("task-a", "track-custom-harness", None, "Prior work",
             "x", "claude_cli", "awaiting_ack", "done thing", "Ack it",
             "file:///tmp/prior.md",
             "2026-12-26T00:00:00Z", "2026-12-26T00:00:00Z"))
        c.execute(
            "INSERT INTO tasks(id,track_id,sub_track_id,title,intent,runner,"
            "status,whats_done,whats_next,handoff_id,cost_usd,created_at,"
            "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?)",
            ("task-d", "track-coverage", None, "Coverage thing", "x",
             "claude_cli", "done", "covered", "Review",
             None, "2026-12-26T00:00:00Z", "2026-12-26T00:00:00Z"))
        c.execute(
            "INSERT INTO acks(id,deliverable,proof_link,status,action,acked,"
            "created_at) VALUES(?,?,?,?,'',?,?)",
            ("ack-1", "Unacked one", "https://example.test/1",
             "awaiting_ack", 0, "2026-12-26T00:00:00Z"))
        c.execute(
            "INSERT INTO acks(id,deliverable,proof_link,status,action,acked,"
            "created_at) VALUES(?,?,?,?,'',?,?)",
            ("ack-2", "Unacked two", "", "awaiting_ack", 0,
             "2026-12-26T00:00:01Z"))
        c.execute(
            "INSERT INTO acks(id,deliverable,proof_link,status,action,acked,"
            "created_at) VALUES(?,?,?,?,'',?,?)",
            ("ack-3", "Already acked", "", "awaiting_ack", 1,
             "2026-12-26T00:00:02Z"))
        c.execute(
            "INSERT INTO todos(id,priority,category,title,link,status,acked,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,0,?,?)",
            ("TODO-1", "P0", "Dev", "Alpha todo", "https://example.test/t",
             "OPEN", "2026-12-26T00:00:00Z", "2026-12-26T00:00:00Z"))
        c.execute(
            "INSERT INTO todos(id,priority,category,title,link,status,acked,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,0,?,?)",
            ("TODO-2", "P1", "Dev", "Beta todo", "", "OPEN",
             "2026-12-26T00:00:00Z", "2026-12-26T00:00:00Z"))
        c.execute(
            "INSERT INTO todos(id,priority,category,title,link,status,acked,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,1,?,?)",
            ("TODO-3", "P1", "Dev", "Acked todo", "", "OPEN",
             "2026-12-26T00:00:00Z", "2026-12-26T00:00:00Z"))
        c.execute(
            "INSERT INTO automations(id,name,schedule,status,purpose,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("auto-1", "Daily Brief", "cron 30 9 * * 1-5", "active",
             "Sends brief", "2026-12-26T00:00:00Z", "2026-12-26T00:00:00Z"))
        c.execute(
            "INSERT INTO automations(id,name,schedule,status,purpose,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("auto-2", "Disabled Watch", "cron * * * *", "disabled",
             "Off", "2026-12-26T00:00:00Z", "2026-12-26T00:00:00Z"))


def test_reply_format_builder_has_strict_contract(tmp_path):
    h = Harness(db_path=str(tmp_path / "fmt.db"))
    _seed_live_state(h)
    with h.conn() as c:
        out = chat.build_reply_format(c, db.board(c))
        again = chat.build_reply_format(c, db.board(c))
    assert out == again, "builder must be deterministic"

    # 6-column 8-track table
    header = ("| Work Track | Sub-Tracks | Status | # Agents | "
              "What Agents Are Working On / Worked On | What's Next |")
    assert header in out
    assert "### 🧭 Work Tracks (8-Track Operating Board)" in out
    tracks_section = out.split("### 🧭 Work Tracks")[1].split(
        "### 🔔 Awaiting Your Ack")[0]
    track_rows = [ln for ln in tracks_section.splitlines()
                  if ln.startswith("| **") and ". " in ln.split("|")[1]]
    assert len(track_rows) == 8
    for name in ("Custom Harness", "Agentic Test Pipeline",
                 "Coverage Enhancement", "Test Case Refinement",
                 "Scalability & Reliability", "Functional Test Migration",
                 "Process & Executive", "Product Repo Sync"):
        assert f". {name}**" in out
    # statuses derived from live tasks
    assert "🔵 AGENTS IN PROGRESS" in out
    assert "🟢 DONE" in out

    # Awaiting Ack count (2 unacked, 1 acked ignored)
    assert "### 🔔 Awaiting Your Ack / Closure" in out
    assert "- **`2` unacked deliverables**" in out

    # exactly 3 collapsible <details> blocks with grounded content
    assert out.count("<details>") == 3 and out.count("</details>") == 3
    assert "<summary>📡 Active Automations (1)</summary>" in out
    assert "Daily Brief" in out and "Disabled Watch" not in out
    assert "<summary>🤖 Agent Handoff Status (3)</summary>" in out
    assert "Build reply format" in out and "Ship footer" in out
    assert "task-a" in out and "Prior work" in out
    assert "<summary>✅ To-Do & Follow-Up Table (2)</summary>" in out
    assert "Alpha todo" in out and "Beta todo" in out
    assert "Acked todo" not in out


def test_chat_reply_appends_format_footer(tmp_path):
    h = Harness(db_path=str(tmp_path / "fmt2.db"))
    _seed_live_state(h)
    s, body = h.route("POST", "/api/chat", {"content": "hi"})
    assert s == 200 and body["ok"]
    content = body["assistant"]["content"]
    with h.conn() as c:
        footer = chat.build_reply_format(c, db.board(c))
    assert content.endswith(footer)
    assert content.count("<details>") == 3


def test_live_brain_reply_also_gets_format_footer(tmp_path, monkeypatch):
    h = Harness(db_path=str(tmp_path / "fmt3.db"))
    _seed_live_state(h)
    monkeypatch.delenv("CAPTAIN_DISABLE_LIVE", raising=False)
    monkeypatch.setattr(chat, "live_reply",
                        lambda config, system, content, runner=None: "Live answer.")
    with h.conn() as c:
        board = db.board(c)
    text, _inferred, _action = chat.reply(h, board, "hello")
    assert text.startswith("Live answer.")
    assert "### 🧭 Work Tracks (8-Track Operating Board)" in text
    assert text.count("<details>") == 3
    assert "- **`2` unacked deliverables**" in text


def test_synced_state_renders_in_reply_format(tmp_path):
    src = tmp_path / "program_tracker.db"
    dest = tmp_path / "director.db"
    _make_source(src)
    sync_mod.sync(str(src), str(dest))
    h = Harness(db_path=str(dest))
    with h.conn() as c:  # noqa: SIM117
        out = chat.build_reply_format(c, db.board(c))
    assert "- **`2` unacked deliverables**" in out
    assert "did coverage work" in out
    assert "Alpha todo" in out
    assert "Daily Brief" in out
