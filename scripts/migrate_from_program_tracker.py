#!/usr/bin/env python3
"""Selectively import ONLY open/active items from the legacy program_tracker.db.

The old DB is opened READ-ONLY (mode=ro) and never mutated. Done/deferred/merged
and already-acked rows are skipped. Idempotent: re-running does not duplicate.
"""
import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from director import db
from director.config import load_config

LEGACY_DEFAULT = "./program_tracker.db"

# status fragments that mean "closed / not actionable" -> skip
CLOSED = ("DONE", "DEFERRED", "MERGED", "INFO", "EXCLUDED")


def _is_open(status: str) -> bool:
    s = (status or "").upper()
    return not any(frag in s for frag in CLOSED)


def _open_ro(path: str) -> sqlite3.Connection:
    uri = f"file:{Path(path).resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has(src, table) -> bool:
    return src.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def migrate(legacy_path: str, dry_run: bool = False) -> dict:
    cfg = load_config()
    src = _open_ro(legacy_path)
    dst = db.connect()
    db.init_db(dst)
    db.seed_tracks(dst, cfg["tracks"])

    # map legacy track names to configured track ids (fuzzy, best-effort)
    track_ids = [t["id"] for t in cfg["tracks"]]
    counts = {"todos": 0, "tasks": 0, "acks": 0, "skipped": 0}

    if _has(src, "todos"):
        for r in src.execute("SELECT * FROM todos").fetchall():
            if r["vishnu_acked"] or not _is_open(r["status"]):
                counts["skipped"] += 1
                continue
            lid = f"mig-{r['id']}"
            if dst.execute("SELECT 1 FROM todos WHERE id=?", (lid,)).fetchone():
                continue
            if not dry_run:
                dst.execute(
                    "INSERT INTO todos(id,priority,category,title,link,status,acked,"
                    "created_at,updated_at) VALUES(?,?,?,?,?,?,0,?,?)",
                    (lid, r["priority"], r["category"], r["title"], r["link"],
                     r["status"], r["created_at"], db.now()))
            counts["todos"] += 1

    if _has(src, "agent_tasks"):
        for r in src.execute("SELECT * FROM agent_tasks").fetchall():
            if r["vishnu_acked"] or not _is_open(r["status"]):
                counts["skipped"] += 1
                continue
            lid = f"mig-{r['task_id']}"
            if dst.execute("SELECT 1 FROM tasks WHERE id=?", (lid,)).fetchone():
                continue
            tid = track_ids[sum(ord(c) for c in (r["track"] or "x")) % len(track_ids)]
            title = (r["whats_done"] or r["track"] or r["task_id"])[:120]
            if not dry_run:
                dst.execute(
                    "INSERT INTO tasks(id,track_id,sub_track_id,title,intent,runner,"
                    "status,whats_done,whats_next,handoff_id,cost_usd,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?)",
                    (lid, tid, None, title, f"[imported: {r['track']}]", "claude_cli",
                     "awaiting_ack", r["whats_done"], r["whats_next"],
                     None, r["updated_at"] or db.now(), db.now()))
            counts["tasks"] += 1

    if _has(src, "acks"):
        for r in src.execute("SELECT * FROM acks").fetchall():
            if r["vishnu_acked"] or not _is_open(r["status"]):
                counts["skipped"] += 1
                continue
            lid = f"mig-{r['ack_id']}"
            if dst.execute("SELECT 1 FROM acks WHERE id=?", (lid,)).fetchone():
                continue
            if not dry_run:
                dst.execute(
                    "INSERT INTO acks(id,deliverable,proof_link,status,action,acked,"
                    "created_at) VALUES(?,?,?,?,'',0,?)",
                    (lid, r["deliverable"], r["proof_link"], "awaiting_ack",
                     r["created_at"] or db.now()))
            counts["acks"] += 1

    if not dry_run:
        dst.commit()
    src.close()
    dst.close()
    return counts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--legacy", default=LEGACY_DEFAULT)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    c = migrate(args.legacy, dry_run=args.dry_run)
    tag = "[dry-run] " if args.dry_run else ""
    print(f"{tag}Imported open/active items from {args.legacy}:")
    print(f"  todos={c['todos']}  tasks={c['tasks']}  acks={c['acks']}  skipped={c['skipped']}")
    print(f"  (legacy DB opened read-only; not mutated)")


if __name__ == "__main__":
    main()
