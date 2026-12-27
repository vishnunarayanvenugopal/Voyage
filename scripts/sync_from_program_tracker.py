#!/usr/bin/env python3
"""Idempotent one-way sync: program_tracker.db -> director.db.

Imports live state from the legacy tracker (opened READ-ONLY, never mutated):
  - unacked To-Dos            -> todos      (stable key `mig-<id>`)
  - unacked Agent Handoffs    -> tasks      (stable key `mig-<task_id>`)
  - unacked ACKs              -> acks       (stable key `mig-<ack_id>`)
  - Active Automations        -> automations (source `automations` table if
                                 present, else conservative todo derivation)

Guarantees:
  - Idempotent: re-running upserts by stable key, zero duplicates.
  - NO AUTO-DELETE: destination rows are never deleted, even when a row is
    removed/acked in the source or no longer referenced. Removal requires
    explicit Captain confirmation.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from director import db  # noqa: E402
from director.config import load_config  # noqa: E402

DEFAULT_SOURCE = str(ROOT.parent / "program_tracker.db")
DEFAULT_DEST = str(ROOT / "director.db")

AUTOMATION_CATEGORIES = {
    "automation", "automations", "watch", "watcher", "cron", "cronjob",
    "scheduler", "monitor", "monitoring",
}


def _open_ro(path: str) -> sqlite3.Connection:
    uri = f"file:{Path(path).resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has(src: sqlite3.Connection, table: str) -> bool:
    return src.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone() is not None


def _map_task_status(raw: str) -> str:
    s = (raw or "").upper()
    if "BLOCK" in s:
        return "blocked"
    if "DONE" in s or "MERGED" in s:
        return "done"
    if "AWAIT" in s:
        return "awaiting_ack"
    if any(k in s for k in ("RUNNING", "IN-PROGRESS", "IN_PROGRESS", "LIVE")):
        return "running"
    return "pending"


def _tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower())
            if len(w) > 2}


def _map_track_id(cfg: dict, raw_track: str) -> str:
    """Deterministically map a free-form track label to a configured track id."""
    tracks = cfg.get("tracks") or []
    if not tracks:
        return ""
    tt = _tokens(raw_track)
    best_id, best_score = None, 0
    for t in tracks:
        blob = " ".join(
            [t.get("name", ""), t.get("description", "")]
            + [st.get("name", "") for st in (t.get("sub_tracks") or [])])
        score = len(tt & _tokens(blob))
        if score > best_score:
            best_id, best_score = t["id"], score
    if best_id:
        return best_id
    raw = raw_track or "x"
    return tracks[sum(ord(c) for c in raw) % len(tracks)]["id"]


def _is_automation_todo(r: sqlite3.Row) -> bool:
    cat = (r["category"] or "").strip().lower()
    st = (r["status"] or "").strip().upper()
    return cat in AUTOMATION_CATEGORIES or "AUTOMATION" in st


def _counts() -> dict:
    return {
        "todos": {"inserted": 0, "updated": 0},
        "tasks": {"inserted": 0, "updated": 0},
        "acks": {"inserted": 0, "updated": 0},
        "automations": {"inserted": 0, "updated": 0},
        "skipped_source_acked": 0,
        "deleted": 0,  # hard guarantee: always zero
    }


def sync(source_path: str = DEFAULT_SOURCE, dest_path: str = DEFAULT_DEST,
         dry_run: bool = False) -> dict:
    """Sync live state from source into dest. Never deletes destination rows."""
    cfg = load_config()
    src = _open_ro(source_path)
    dest = db.connect(dest_path)
    db.init_db(dest)
    db.seed_tracks(dest, cfg["tracks"])
    counts = _counts()
    ts = db.now()

    try:
        # ---- To-Dos ---------------------------------------------------------
        if _has(src, "todos"):
            for r in src.execute("SELECT * FROM todos ORDER BY id").fetchall():
                if r["vishnu_acked"]:
                    counts["skipped_source_acked"] += 1
                    continue
                rid = f"mig-{r['id']}"
                exists = dest.execute(
                    "SELECT 1 FROM todos WHERE id=?", (rid,)).fetchone()
                if exists:
                    dest.execute(
                        "UPDATE todos SET priority=?,category=?,title=?,link=?,"
                        "status=?,updated_at=? WHERE id=?",
                        (r["priority"], r["category"], r["title"], r["link"],
                         r["status"], r["updated_at"] or ts, rid))
                    counts["todos"]["updated"] += 1
                else:
                    dest.execute(
                        "INSERT INTO todos(id,priority,category,title,link,"
                        "status,acked,created_at,updated_at) "
                        "VALUES(?,?,?,?,?,?,0,?,?)",
                        (rid, r["priority"], r["category"], r["title"],
                         r["link"], r["status"],
                         r["created_at"] or ts, r["updated_at"] or ts))
                    counts["todos"]["inserted"] += 1

        # ---- Agent Handoffs / tasks ----------------------------------------
        if _has(src, "agent_tasks"):
            for r in src.execute(
                    "SELECT * FROM agent_tasks ORDER BY task_id").fetchall():
                if r["vishnu_acked"]:
                    counts["skipped_source_acked"] += 1
                    continue
                rid = f"mig-{r['task_id']}"
                track_id = _map_track_id(cfg, r["track"])
                status = _map_task_status(r["status"])
                title = (r["whats_done"] or r["track"] or r["task_id"])[:120]
                intent = f"[synced: {r['track']}] ({r['status']})"
                updated = r["updated_at"] or ts
                exists = dest.execute(
                    "SELECT 1 FROM tasks WHERE id=?", (rid,)).fetchone()
                if exists:
                    dest.execute(
                        "UPDATE tasks SET track_id=?,title=?,intent=?,status=?,"
                        "whats_done=?,whats_next=?,handoff_id=?,updated_at=? "
                        "WHERE id=?",
                        (track_id, title, intent, status, r["whats_done"],
                         r["whats_next"], r["handoff_link"], updated, rid))
                    counts["tasks"]["updated"] += 1
                else:
                    dest.execute(
                        "INSERT INTO tasks(id,track_id,sub_track_id,title,"
                        "intent,runner,status,whats_done,whats_next,handoff_id,"
                        "cost_usd,created_at,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?)",
                        (rid, track_id, None, title, intent, "claude_cli",
                         status, r["whats_done"], r["whats_next"],
                         r["handoff_link"], updated, updated))
                    counts["tasks"]["inserted"] += 1

        # ---- ACKs (unacked only) -------------------------------------------
        if _has(src, "acks"):
            for r in src.execute("SELECT * FROM acks ORDER BY ack_id").fetchall():
                if r["vishnu_acked"]:
                    counts["skipped_source_acked"] += 1
                    continue
                rid = f"mig-{r['ack_id']}"
                exists = dest.execute(
                    "SELECT 1 FROM acks WHERE id=?", (rid,)).fetchone()
                if exists:
                    # Never overwrite a local ack decision.
                    dest.execute(
                        "UPDATE acks SET deliverable=?,proof_link=?,status=?,"
                        "created_at=? WHERE id=?",
                        (r["deliverable"], r["proof_link"], r["status"],
                         r["created_at"] or ts, rid))
                    counts["acks"]["updated"] += 1
                else:
                    dest.execute(
                        "INSERT INTO acks(id,deliverable,proof_link,status,"
                        "action,acked,created_at) VALUES(?,?,?,?,'',0,?)",
                        (rid, r["deliverable"], r["proof_link"],
                         r["status"], r["created_at"] or ts))
                    counts["acks"]["inserted"] += 1

        # ---- Active Automations --------------------------------------------
        automations = []
        if _has(src, "automations"):
            for r in src.execute("SELECT * FROM automations").fetchall():
                d = dict(r)
                aid = (d.get("id") or d.get("automation_id")
                       or d.get("name") or d.get("title"))
                automations.append({
                    "id": f"mig-{aid}",
                    "name": d.get("name") or d.get("title") or str(aid),
                    "schedule": d.get("schedule") or d.get("schedule_mode")
                    or d.get("mode") or "",
                    "status": d.get("status") or "active",
                    "purpose": d.get("purpose") or d.get("description") or "",
                })
        if _has(src, "todos"):
            for r in src.execute(
                    "SELECT * FROM todos WHERE vishnu_acked=0 ORDER BY id"
            ).fetchall():
                if not _is_automation_todo(r):
                    continue
                automations.append({
                    "id": f"mig-auto-{r['id']}",
                    "name": r["title"],
                    "schedule": r["category"] or "",
                    "status": "active",
                    "purpose": r["status"] or "",
                })
        for a in automations:
            exists = dest.execute(
                "SELECT 1 FROM automations WHERE id=?", (a["id"],)).fetchone()
            if exists:
                dest.execute(
                    "UPDATE automations SET name=?,schedule=?,status=?,purpose=?,"
                    "updated_at=? WHERE id=?",
                    (a["name"], a["schedule"], a["status"], a["purpose"],
                     ts, a["id"]))
                counts["automations"]["updated"] += 1
            else:
                dest.execute(
                    "INSERT INTO automations(id,name,schedule,status,purpose,"
                    "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                    (a["id"], a["name"], a["schedule"], a["status"],
                     a["purpose"], ts, ts))
                counts["automations"]["inserted"] += 1

        if dry_run:
            dest.rollback()
        else:
            dest.commit()
    finally:
        src.close()
        dest.close()
    counts["dry_run"] = bool(dry_run)
    return counts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Idempotent sync program_tracker.db -> director.db "
                    "(no auto-delete)")
    ap.add_argument("--source", default=DEFAULT_SOURCE,
                    help="legacy program_tracker.db (opened read-only)")
    ap.add_argument("--dest", default=DEFAULT_DEST,
                    help="director.db destination")
    ap.add_argument("--dry-run", action="store_true",
                    help="compute counts, then roll back all writes")
    ap.add_argument("--json", action="store_true", help="print JSON summary")
    args = ap.parse_args(argv)

    c = sync(args.source, args.dest, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(c, indent=2, sort_keys=True))
    else:
        tag = "[dry-run] " if args.dry_run else ""
        print(f"{tag}Synced {args.source} -> {args.dest} (source read-only)")
        for k in ("todos", "tasks", "acks", "automations"):
            print(f"  {k}: +{c[k]['inserted']} new, {c[k]['updated']} updated")
        print(f"  skipped (acked in source): {c['skipped_source_acked']}")
        print(f"  deleted: {c['deleted']} (no auto-delete guaranteed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
