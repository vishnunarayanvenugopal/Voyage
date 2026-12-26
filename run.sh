#!/usr/bin/env bash
# One-command launch: init fresh DB (if missing), seed tracks, serve the Web UI.
set -euo pipefail
cd "$(dirname "$0")"

PORT="${DIRECTOR_PORT:-8787}"
[ -f director.db ] || python3 scripts/init_db.py
echo "Serving Director Work Harness on http://127.0.0.1:${PORT}"
exec python3 -m director.server
