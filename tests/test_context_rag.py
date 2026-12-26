"""Local team-context pack + SQLite FTS5 retriever (L3) tests."""
import json
import sqlite3
from pathlib import Path

import pytest

from director import context_rag
from director.app import Harness
from director.context_loader import assemble

REPO_ROOT = Path(__file__).resolve().parent.parent


def _pack(tmp_path) -> Path:
    root = tmp_path / "team-context"
    (root / "rules").mkdir(parents=True)
    (root / "architecture").mkdir()
    (root / "runbooks").mkdir()
    (root / "lessons").mkdir()
    (root / "tracks" / "track-alpha").mkdir(parents=True)
    (root / "tracks" / "track-beta").mkdir(parents=True)
    docs = {
        "rules/gates.md": "# Gate Rules\n\nProtected branches require explicit approval.\n",
        "architecture/map.md": "# System Map\n\nThe context_chunks table stores markdown chunks for retrieval.\n",
        "runbooks/deploy.md": "# Deploy Runbook\n\nRun the canary rollout checklist before promotion.\n",
        "lessons/canary.md": "# Lesson\n\nCanary rollout drift was caught by the smoke probe.\n",
        "tracks/track-alpha/notes.md": "# Alpha Notes\n\nAlpha canary rollout uses staged traffic slices.\n",
        "tracks/track-beta/notes.md": "# Beta Notes\n\nBeta canary rollout uses blue green swaps.\n",
    }
    for rel, body in docs.items():
        (root / rel).write_text(body, encoding="utf-8")
    manifest = {"version": 1, "docs": [
        {"path": rel, "kind": context_rag.KIND_BY_DIR[rel.split("/")[0]],
         "track_id": rel.split("/")[1] if rel.startswith("tracks/") else "",
         "scope": "global", "tier": "durable"}
        for rel in docs
    ]}
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def _harness(tmp_path, root=None):
    return Harness(db_path=str(tmp_path / "rag.db"), context_root=root)


def test_fts5_table_created_and_initial_sync(tmp_path):
    root = _pack(tmp_path)
    h = _harness(tmp_path, root)
    with h.conn() as c:
        row = c.execute(
            "SELECT sql FROM sqlite_master WHERE name='context_chunks'").fetchone()
        assert row and "fts5" in row["sql"].lower()
        assert c.execute("SELECT COUNT(*) FROM context_chunks").fetchone()[0] > 0
    s, body = h.route("POST", "/api/context/sync", {})
    assert s == 200 and body["ok"]
    assert body["files"] == 6
    assert body["indexed"] == 0 and body["skipped"] == 6   # delta: unchanged
    assert body["chunks_total"] >= 6


def test_delta_reindex_and_remove(tmp_path):
    root = _pack(tmp_path)
    h = _harness(tmp_path, root)
    (root / "rules" / "gates.md").write_text(
        "# Gate Rules\n\nUpdated: approvals also cover rollback steps.\n",
        encoding="utf-8")
    (root / "runbooks" / "deploy.md").unlink()
    with h.conn() as c:
        res = context_rag.sync(c, root=root)
    assert res["indexed"] == 1
    assert res["removed"] == 1
    assert res["skipped"] == 4
    with h.conn() as c:
        assert c.execute(
            "SELECT COUNT(*) FROM context_chunks WHERE path=?",
            ("runbooks/deploy.md",)).fetchone()[0] == 0
        hit = context_rag.retrieve(c, "rollback approvals", track_id=None)
        assert hit["chunks"] and "rollback" in hit["chunks"][0]["body"]


def test_retrieve_returns_ranked_chunks_and_tokens(tmp_path):
    root = _pack(tmp_path)
    h = _harness(tmp_path, root)
    s, body = h.route("POST", "/api/context/query",
                      {"query": "canary rollout checklist", "top_k": 3})
    assert s == 200 and body["ok"]
    assert body["chunks"]
    assert any("canary" in c["body"].lower() for c in body["chunks"])
    assert body["tokens"] == sum(c["tokens"] for c in body["chunks"])
    assert body["tokens"] <= body["budget"] <= context_rag.MAX_CONTEXT_TOKENS


def test_track_filtered_retrieval_excludes_other_tracks(tmp_path):
    root = _pack(tmp_path)
    h = _harness(tmp_path, root)
    with h.conn() as c:
        res = context_rag.retrieve(c, "canary rollout", track_id="track-alpha",
                                   top_k=10)
        assert res["chunks"]
        assert all(c["track_id"] in ("track-alpha", "") for c in res["chunks"])
        assert all("track-beta" not in c["path"] for c in res["chunks"])
        assert any(c["track_id"] == "track-alpha" for c in res["chunks"])
        # kind filter applies after metadata normalization
        kind_res = context_rag.retrieve(c, "canary rollout", kind="runbooks")
        assert kind_res["chunks"]
        assert all(c["kind"] == "runbook" for c in kind_res["chunks"])


def test_token_budget_cap_and_40k_ceiling(tmp_path):
    root = _pack(tmp_path)
    h = _harness(tmp_path, root)
    with h.conn() as c:
        tiny = context_rag.retrieve(c, "canary rollout", token_budget=25, top_k=10)
        assert tiny["tokens"] <= 25
        assert tiny["budget"] == 25
        huge = context_rag.retrieve(c, "canary rollout", token_budget=10**9,
                                    top_k=10)
        assert huge["budget"] == context_rag.MAX_CONTEXT_TOKENS == 40_000
        assert huge["tokens"] <= 40_000


def test_l3_wired_and_shed_first_under_ceiling(tmp_path):
    root = _pack(tmp_path)
    h = _harness(tmp_path, root)
    ctx = assemble(h, "canary rollout checklist status", recent_turns=[])
    assert "[L3 retrieved]" in ctx.text
    assert "canary" in ctx.text.lower()
    assert ctx.within_ceiling
    assert ctx.tokens <= 40_000
    # under ceiling pressure L3 is shed before older turns are dropped
    turns = [{"role": "user", "content": "x" * 800} for _ in range(2)]
    tight = assemble(h, "canary rollout checklist status", recent_turns=turns,
                     ceiling=500)
    assert tight.tokens <= 500
    assert tight.within_ceiling
    assert "shed_l3_retrieved" in tight.shed
    assert "dropped_oldest_turn" in tight.shed


def test_get_search_endpoint_and_validation(tmp_path):
    root = _pack(tmp_path)
    h = _harness(tmp_path, root)
    s, body = h.route("GET", "/api/context/search?q=canary&track_id=track-alpha&top_k=2", None)
    assert s == 200 and body["ok"]
    assert 1 <= len(body["chunks"]) <= 2
    assert "tokens" in body
    s2, _ = h.route("GET", "/api/context/search", None)
    assert s2 == 400


@pytest.mark.skip(reason="team-context/ not included in public export")
def test_default_team_context_pack_exists_and_retrieves(tmp_path):
    root = REPO_ROOT / "team-context"
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["docs"]) >= 4
    for sub in ("rules", "architecture", "runbooks", "lessons", "tracks"):
        assert (root / sub).is_dir()
    h = Harness(db_path=str(tmp_path / "default.db"))
    s, body = h.route("POST", "/api/context/sync", {})
    assert s == 200 and body["files"] >= 4 and body["skipped"] == body["files"]
    s2, res = h.route("POST", "/api/context/query",
                      {"query": "context budget ceiling shedding", "top_k": 3})
    assert s2 == 200 and res["chunks"]
    assert res["tokens"] <= 40_000
