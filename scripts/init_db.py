#!/usr/bin/env python3
"""Create a fresh director.db with the clean schema + seed tracks from config."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from director import db
from director.config import load_config


def main():
    cfg = load_config()
    conn = db.connect()
    db.init_db(conn)
    db.seed_tracks(conn, cfg["tracks"])
    n_t = conn.execute("SELECT COUNT(*) c FROM tracks").fetchone()["c"]
    n_s = conn.execute("SELECT COUNT(*) c FROM sub_tracks").fetchone()["c"]
    conn.close()
    print(f"Initialized {db.db_path()} — {n_t} tracks, {n_s} sub-tracks seeded.")


if __name__ == "__main__":
    main()
