"""Local context pack retriever: SQLite FTS5 index + token-budgeted search.

100% generic and stdlib-only. A markdown pack on disk (default ``team-context/``)
is delta-indexed by content hash into a single SQLite FTS5 virtual table,
``context_chunks``. Retrieval filters by metadata (track / kind), ranks with
BM25, and enforces a hard token budget capped at 25k so retrieved context can
never blow the assembled Goldilocks prompt ceiling.

Post-task handoff lessons/decisions/pitfalls are written back into the same
FTS5 table under ``memory/tasks/<task_id>.md`` so memory compounds for the
whole team. All domain content lives in the pack files and their manifest,
never in code.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

MAX_CONTEXT_TOKENS = 25_000
MEMORY_PATH_PREFIX = "memory/"
DEFAULT_TOP_K = 4
DEFAULT_CHUNK_CHARS = 1400

# Directory name -> canonical chunk kind.
KIND_BY_DIR = {
    "rules": "rule",
    "architecture": "architecture",
    "runbooks": "runbook",
    "lessons": "lesson",
    "tracks": "track",
    "users": "user_rule",    # per-user rules: team-context/users/<actor>/rules.md
    "team": "rule",          # mandatory team rules
}
KIND_ALIASES = {
    "rule": "rule", "rules": "rule",
    "architecture": "architecture", "architectures": "architecture",
    "runbook": "runbook", "runbooks": "runbook",
    "lesson": "lesson", "lessons": "lesson",
    "pitfall": "pitfall", "pitfalls": "pitfall",
    "decision": "decision", "decisions": "decision",
    "handoff": "lesson",
    "track": "track", "tracks": "track",
    "user_rule": "user_rule", "user_rules": "user_rule",
}

SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS context_chunks USING fts5(
    chunk_id UNINDEXED,
    path UNINDEXED,
    kind UNINDEXED,
    track_id UNINDEXED,
    scope UNINDEXED,
    tier UNINDEXED,
    title,
    body,
    hash UNINDEXED,
    updated_at UNINDEXED,
    tokenize = 'porter unicode61'
);
"""


def default_root() -> Path:
    env = os.environ.get("DIRECTOR_TEAM_CONTEXT")
    return Path(env) if env else (ROOT / "team-context")


def estimate_tokens(text: str) -> int:
    return max(1, len(text or "") // 4)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def _row_dict(cur, row) -> dict:
    if isinstance(row, sqlite3.Row):
        return {k: row[k] for k in row.keys()}
    return {d[0]: row[i] for i, d in enumerate(cur.description)}


# ---- markdown chunking -----------------------------------------------------

def chunk_markdown(text: str, *, max_chars: int = DEFAULT_CHUNK_CHARS):
    """Split markdown into (title, body) chunks by heading, then paragraph."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    sections: list[tuple[str, str]] = []
    title, buf = "", []
    for ln in lines:
        if ln.lstrip().startswith("#"):
            if buf or title:
                sections.append((title, "\n".join(buf).strip()))
            title = ln.lstrip("#").strip()
            buf = []
        else:
            buf.append(ln)
    if buf or title:
        sections.append((title, "\n".join(buf).strip()))

    chunks: list[tuple[str, str]] = []
    for title, body in sections:
        body = body.strip()
        if not body:
            if title:
                chunks.append((title, title))
            continue
        paras = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
        cur = ""
        for para in paras:
            while len(para) > max_chars:
                if cur:
                    chunks.append((title, cur))
                    cur = ""
                chunks.append((title, para[:max_chars]))
                para = para[max_chars:]
            if cur and len(cur) + 2 + len(para) > max_chars:
                chunks.append((title, cur))
                cur = para
            else:
                cur = f"{cur}\n\n{para}" if cur else para
        if cur:
            chunks.append((title, cur))
    return chunks


# ---- pack discovery + manifest --------------------------------------------

def _load_manifest(root: Path) -> dict:
    p = root / "manifest.json"
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    docs = data.get("docs") if isinstance(data, dict) else None
    if not isinstance(docs, list):
        return {}
    return {d.get("path"): d for d in docs if isinstance(d, dict) and d.get("path")}


def discover_docs(root: Path, manifest: dict | None = None):
    """Return metadata for every markdown doc under the pack root."""
    root = Path(root)
    if not root.exists():
        return []
    manifest = manifest if manifest is not None else _load_manifest(root)
    out = []
    for p in sorted(root.rglob("*.md")):
        if any(part.startswith(".") for part in p.relative_to(root).parts):
            continue
        rel = p.relative_to(root).as_posix()
        parts = rel.split("/")
        meta = manifest.get(rel, {})
        kind = (meta.get("kind") or KIND_BY_DIR.get(parts[0], "rule")).lower()
        kind = KIND_ALIASES.get(kind, kind)
        track_id = meta.get("track_id")
        if track_id is None:
            track_id = parts[1] if (parts[0] == "tracks" and len(parts) > 2) else ""
        # Per-user rules: team-context/users/<actor>/... → scope = user:<actor>
        if parts[0] == "users" and len(parts) > 1:
            scope = meta.get("scope") or f"user:{parts[1]}"
        else:
            scope = meta.get("scope") or (f"track:{track_id}" if track_id else "global")
        out.append({
            "path": rel,
            "abspath": p,
            "kind": kind,
            "track_id": track_id or "",
            "scope": scope,
            "tier": meta.get("tier") or "durable",
            "layer": meta.get("layer") or kind,
        })
    return out


def _write_manifest(root: Path, docs_meta: list[dict], hashes: dict[str, str],
                    updates: dict[str, str]) -> bool:
    """Keep manifest hashes/timestamps in sync after indexing. Best-effort."""
    mpath = root / "manifest.json"
    if not mpath.exists():
        return False
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False
    entries = data.get("docs") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return False
    by_path = {m["path"]: m for m in docs_meta}
    new_entries = []
    for e in entries:
        if not isinstance(e, dict) or e.get("path") not in by_path:
            continue
        pat = e["path"]
        e = dict(e)
        if hashes.get(pat):
            e["hash"] = hashes[pat]
        if pat in updates:
            e["updated_at"] = updates[pat]
            e["layer"] = by_path[pat]["layer"]
            e["kind"] = by_path[pat]["kind"]
            e["track_id"] = by_path[pat]["track_id"]
            e["scope"] = by_path[pat]["scope"]
            e["tier"] = by_path[pat]["tier"]
        new_entries.append(e)
    seen = {e["path"] for e in new_entries}
    for m in docs_meta:
        if m["path"] not in seen:
            new_entries.append({
                "path": m["path"], "layer": m["layer"], "kind": m["kind"],
                "track_id": m["track_id"], "scope": m["scope"],
                "tier": m["tier"], "hash": hashes.get(m["path"], ""),
                "updated_at": updates.get(m["path"], _now_iso()),
            })
    merged = dict(data)
    merged["docs"] = new_entries
    if new_entries != entries:
        mpath.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        return True
    return False


# ---- delta sync: pack -> FTS5 ---------------------------------------------

def sync(conn: sqlite3.Connection, root: str | Path | None = None) -> dict:
    """Delta-index the markdown pack into the FTS5 table (hash-gated)."""
    ensure_schema(conn)
    root = Path(root) if root else default_root()
    stats = {
        "ok": True, "root": str(root), "exists": root.exists(),
        "files": 0, "indexed": 0, "skipped": 0, "removed": 0,
        "chunks_added": 0, "chunks_total": 0, "manifest_updated": False,
    }
    if not root.exists():
        stats["ok"] = False
        return stats

    manifest = _load_manifest(root)
    docs = discover_docs(root, manifest)
    cur = conn.execute(
        "SELECT path, hash FROM context_chunks WHERE path NOT LIKE 'memory/%' "
        "GROUP BY path, hash")
    existing = {r[0]: r[1] for r in cur.fetchall()}
    current_paths = set()

    hashes: dict[str, str] = {}
    updates: dict[str, str] = {}
    for d in docs:
        path = d["path"]
        current_paths.add(path)
        try:
            text = d["abspath"].read_text(encoding="utf-8")
        except OSError:
            continue
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        hashes[path] = sha
        if existing.get(path) == sha:
            stats["skipped"] += 1
            continue

        stamp = datetime.fromtimestamp(
            d["abspath"].stat().st_mtime, tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute("DELETE FROM context_chunks WHERE path = ?", (path,))
        pieces = chunk_markdown(text)
        for i, (title, body) in enumerate(pieces):
            conn.execute(
                "INSERT INTO context_chunks(chunk_id, path, kind, track_id, scope,"
                " tier, title, body, hash, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"{path}#{i}", path, d["kind"], d["track_id"], d["scope"],
                 d["tier"], title or path, body, sha, stamp),
            )
        stats["indexed"] += 1
        stats["chunks_added"] += len(pieces)
        updates[path] = _now_iso()

    for path in set(existing) - current_paths:
        conn.execute("DELETE FROM context_chunks WHERE path = ?", (path,))
        stats["removed"] += 1

    conn.commit()
    stats["files"] = len(docs)
    stats["chunks_total"] = conn.execute(
        "SELECT COUNT(*) FROM context_chunks").fetchone()[0]
    stats["manifest_updated"] = _write_manifest(root, docs, hashes, updates)
    return stats


# ---- auto-compounding memory write-back (post-task) -----------------------

_DECISION_MARKER = re.compile(
    r"(?i)\b(decision|decided|chose|chosen|rationale|trade-?off)\b")
_PITFALL_MARKER = re.compile(
    r"(?i)\b(pitfall|blocker|blocked|failed|error|avoid|do not repeat|"
    r"risk|caveat|gotcha)\b")


def write_back(conn: sqlite3.Connection, *,
               path: str,
               kind: str = "lesson",
               title: str = "",
               body: str = "",
               track_id: str = "",
               scope: str | None = None,
               tier: str = "durable",
               redact=None) -> dict:
    """Insert/replace structured memory chunks into the FTS5 table.

    Rows live under ``memory/`` so markdown pack syncs never delete them.
    Idempotent per ``path``: existing rows for the path are replaced.
    """
    ensure_schema(conn)
    text = body or ""
    if redact:
        text = redact(text)
    sha = hashlib.sha256((kind + "\n" + text).encode("utf-8")).hexdigest()
    stamp = _now_iso()
    conn.execute("DELETE FROM context_chunks WHERE path = ?", (path,))
    pieces = chunk_markdown(text) if text.strip() else [(title or path, text)]
    count = 0
    for i, (ctitle, cbody) in enumerate(pieces):
        if not (cbody or "").strip():
            continue
        conn.execute(
            "INSERT INTO context_chunks(chunk_id, path, kind, track_id, scope,"
            " tier, title, body, hash, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (f"{path}#{i}", path, _normalize_kind(kind) or kind,
             track_id or "", scope or (f"track:{track_id}" if track_id else "global"),
             tier, ctitle or title or path, cbody, sha, stamp))
        count += 1
    conn.commit()
    return {"ok": True, "path": path, "chunks": count, "hash": sha,
            "kind": kind}


def record_task_memory(conn: sqlite3.Connection, *, task_id: str,
                       run_id: str | None = None, track_id: str = "",
                       person_id: str | None = None,
                       project_id: str | None = None,
                       title: str = "", summary: str = "",
                       whats_done: str = "", whats_next: str = "",
                       status: str = "", runner: str = "",
                       redact=None) -> dict:
    """Deterministic post-task handoff write-back into context_chunks (FTS5).

    Produces structured sections: handoff summary (lesson), pitfalls/blockers,
    and an explicit decision chunk when a choice/decision marker is present.
    """
    stamp = _now_iso()
    status_l = str(status or "").lower()
    kind = "pitfall" if status_l in ("blocked", "failed", "error") else "lesson"
    body_lines = [
        f"# {title or task_id}",
        "",
        f"Task: {task_id} (status={status or 'unknown'}"
        + (f", runner={runner}" if runner else "")
        + (f", track={track_id}" if track_id else "") + ")",
        "",
        "## Summary",
        (summary or "(no summary)").strip(),
        "",
        "## What Was Done",
        (whats_done or "(not recorded)").strip(),
        "",
        "## What Next / Pitfalls",
        (whats_next or "(not recorded)").strip(),
    ]
    if status_l in ("blocked", "failed", "error"):
        body_lines.append("")
        body_lines.append("## Blocker")
        body_lines.append(f"Run ended with status={status_l}; see pitfalls above.")
    body = "\n".join(body_lines)
    res = write_back(
        conn, path=f"{MEMORY_PATH_PREFIX}tasks/{task_id}.md", kind=kind,
        title=title or task_id, body=body, track_id=track_id or "",
        tier="evidence", redact=redact)
    # Structured pitfall chunk for next-step/blocker retrieval.
    next_blob = " ".join(str(x or "") for x in (whats_next, summary))
    if status_l in ("blocked", "failed", "error") or _PITFALL_MARKER.search(next_blob):
        pbody = (
            f"# Pitfalls — {title or task_id}\n\n"
            f"status={status or 'unknown'}\n"
            f"next: {(whats_next or '').strip()}\n\n"
            f"evidence: {(summary or '').strip()[:1200]}"
        )
        write_back(conn, path=f"{MEMORY_PATH_PREFIX}pitfalls/{task_id}.md",
                   kind="pitfall", title=title or task_id, body=pbody,
                   track_id=track_id or "", tier="evidence", redact=redact)
    # Explicit decision chunk when the handoff records a choice/rationale.
    decision_blob = "\n".join(x for x in (summary, whats_done, whats_next) if x)
    if _DECISION_MARKER.search(decision_blob):
        dbody = (
            f"# Decision — {title or task_id}\n\n"
            f"{(summary or whats_done or whats_next).strip()[:1600]}"
        )
        write_back(conn, path=f"{MEMORY_PATH_PREFIX}decisions/{task_id}.md",
                   kind="decision", title=title or task_id, body=dbody,
                   track_id=track_id or "", redact=redact)
    # Touch manifest-free metadata in return only; DB rows are durable.
    return {"ok": True, "task_id": task_id, "run_id": run_id,
            "path": res.get("path"), "kind": kind, "written_at": stamp}


# ---- retrieval: FTS5 BM25 + metadata filter + token budget ----------------

def _fts_query(query: str) -> str:
    tokens: list[str] = []
    seen = set()
    for tok in re.findall(r"[A-Za-z0-9_]+", (query or "").lower()):
        if len(tok) < 2 or tok in seen:
            continue
        seen.add(tok)
        tokens.append(tok)
        if len(tokens) >= 48:
            break
    return " OR ".join(f'"{t}"' for t in tokens)


def _normalize_kind(kind: str | None) -> str | None:
    if not kind:
        return None
    k = str(kind).strip().lower()
    return KIND_ALIASES.get(k, k) or None


def retrieve(conn: sqlite3.Connection, query: str, *, track_id: str | None = None,
             kind: str | None = None, top_k: int = DEFAULT_TOP_K,
             token_budget: int | None = None) -> dict:
    """Search indexed chunks. Result token count is strictly <= budget <= 25k.

    A ``track_id`` filter matches that track's overlay plus global docs
    (track_id empty or 'global'); it never returns another track's overlay.
    """
    ensure_schema(conn)
    if token_budget is None:
        budget = MAX_CONTEXT_TOKENS
    else:
        budget = max(0, min(int(token_budget), MAX_CONTEXT_TOKENS))
    k = max(1, min(int(top_k or DEFAULT_TOP_K), 20))
    kind_norm = _normalize_kind(kind)
    out = {
        "query": query, "chunks": [], "tokens": 0, "budget": budget,
        "top_k": k, "track_id": track_id or None, "kind": kind_norm,
    }
    fts = _fts_query(query)
    if not fts or budget <= 0:
        return out

    sql = (
        "SELECT chunk_id, path, kind, track_id, scope, tier, title, body, "
        "bm25(context_chunks) AS rank FROM context_chunks "
        "WHERE context_chunks MATCH ?"
    )
    params: list = [fts]
    if track_id:
        sql += " AND (track_id = ? OR track_id IN ('', 'global'))"
        params.append(track_id)
    if kind_norm:
        sql += " AND kind = ?"
        params.append(kind_norm)
    sql += " ORDER BY rank LIMIT ?"
    params.append(k)

    cur = conn.execute(sql, params)
    rows = [_row_dict(cur, r) for r in cur.fetchall()]

    total = 0
    for row in rows:
        remaining = budget - total
        if remaining <= 0:
            break
        body = row.get("body") or ""
        toks = estimate_tokens(body)
        if toks > remaining:
            if remaining < 40:
                continue
            cut = max(1, remaining * 4 - 12)
            body = body[:cut].rstrip() + " \u2026[trimmed]"
            toks = estimate_tokens(body)
        out["chunks"].append({
            "chunk_id": row.get("chunk_id"),
            "path": row.get("path"),
            "kind": row.get("kind"),
            "track_id": row.get("track_id") or "",
            "scope": row.get("scope") or "global",
            "tier": row.get("tier") or "durable",
            "title": row.get("title") or row.get("path"),
            "body": body,
            "score": round(-float(row.get("rank") or 0.0), 4),
            "tokens": toks,
        })
        total += toks
    out["tokens"] = total
    return out


def render_l3(chunks: list[dict], tokens: int | None = None) -> str:
    """Render retrieved chunks as the [L3 retrieved] context block."""
    if not chunks:
        return ""
    total = tokens if tokens is not None else sum(c.get("tokens", 0) for c in chunks)
    lines = [f"[L3 retrieved] {len(chunks)} chunk(s), ~{total} tokens "
             "(SQLite FTS5 team-context)"]
    for ch in chunks:
        lines.append(
            f"### {ch['title']} ({ch['kind']}, {ch['path']}, "
            f"track={ch['track_id'] or 'global'})\n{ch['body']}"
        )
    return "\n\n".join(lines)
