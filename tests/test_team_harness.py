"""Wave 1 collaborative team harness: locks, assignment, pool, RBAC, routing."""
import time

from director import assign, db, telemetry
from director.locks import LockManager


# ---- schema + member seeding -----------------------------------------------

def test_team_state_tables_and_columns(harness):
    with harness.conn() as c:
        names = {r["name"] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for t in ("members", "locks", "assignments", "pool_ledger"):
            assert t in names
        mcols = {r["name"] for r in c.execute("PRAGMA table_info(members)").fetchall()}
        for col in ("person_id", "display_name", "role", "status", "last_seen",
                    "affinities_json", "pool_contribution_usd"):
            assert col in mcols
        lcols = {r["name"] for r in c.execute("PRAGMA table_info(locks)").fetchall()}
        for col in ("resource_key", "kind", "owner_person_id", "task_id",
                    "acquired_at", "expires_at"):
            assert col in lcols
        acols = {r["name"] for r in c.execute(
            "PRAGMA table_info(assignments)").fetchall()}
        for col in ("id", "track_id", "sub_track_id", "title",
                    "suggested_person_id", "claimed_by", "score", "reason",
                    "status"):
            assert col in acols
        pcols = {r["name"] for r in c.execute(
            "PRAGMA table_info(pool_ledger)").fetchall()}
        for col in ("kind", "person_id", "track_id", "model", "amount_usd"):
            assert col in pcols


def test_members_seeded_from_config(harness, cfg):
    s, body = harness.route("GET", "/api/team/members", None)
    assert s == 200
    ids = {m["person_id"] for m in body["members"]}
    for m in cfg["members"]:
        assert m["person_id"] in ids
    roles = {m["person_id"]: m["role"] for m in body["members"]}
    assert "lead" in roles.values() and "member" in roles.values()


def test_member_upsert_and_presence(harness):
    s, body = harness.route("POST", "/api/team/members", {
        "person_id": "member-b", "display_name": "Member B",
        "role": "member", "affinities": ["track-coverage"]})
    assert s == 200 and body["member"]["affinities"] == ["track-coverage"]
    s2, _ = harness.route("POST", "/api/team/members", {
        "person_id": "bad-role", "role": "superuser"})
    assert s2 == 400
    s3, p = harness.route("POST", "/api/team/presence", {
        "person_id": "member-b", "status": "online"})
    assert s3 == 200 and p["member"]["online"] is True
    assert p["member"]["presence"] == "online"
    assert p["member"]["last_seen"]
    s4, away = harness.route("POST", "/api/team/presence", {
        "person_id": "member-b", "status": "away"})
    assert s4 == 200 and away["member"]["presence"] == "away"


# ---- LockManager -----------------------------------------------------------

def test_lock_manager_branch_collision_and_renew(harness):
    with harness.conn() as c:
        lm = LockManager(c)
        r1 = lm.acquire("member-a", "branch:develop", kind="branch")
        assert r1["ok"] and r1["acquired"]
        r2 = lm.acquire("member-b", "branch:develop", kind="branch")
        assert not r2["ok"] and r2["blocked"] and r2["code"] == "lock_held"
        assert r2["held_by"] == "member-a"
        # Same owner re-acquiring renews rather than collides.
        r3 = lm.acquire("member-a", "branch:develop", kind="branch")
        assert r3["ok"] and r3["renewed"]
        assert len(lm.active(project_id="")) == 1


def test_lock_manager_worktree_and_file_patterns(harness):
    with harness.conn() as c:
        lm = LockManager(c)
        assert lm.acquire("member-a", "worktree:/tmp/wt-xyz", kind="worktree")["ok"]
        assert not lm.acquire("member-b", "worktree:/tmp/wt-xyz")["ok"]
        assert lm.acquire("member-a", "file:src/*.py", kind="file")["ok"]
        # overlapping glob is rejected, non-overlapping path is allowed
        assert not lm.acquire("member-b", "file:src/app.py", kind="file")["ok"]
        assert lm.acquire("member-b", "file:docs/readme.md", kind="file")["ok"]


def test_env_roll_lock_is_singleton_across_members(harness):
    with harness.conn() as c:
        lm = LockManager(c)
        r1 = lm.acquire("member-a", "env_roll:dev", kind="env_roll")
        assert r1["ok"] and r1["kind"] == "env_roll"
        # Another member is blocked even on a different env namespace.
        r2 = lm.acquire("member-b", "env_roll:staging", kind="env_roll")
        assert not r2["ok"] and r2["code"] == "lock_held"
        assert "environment rollout" in r2["reason"]
        # Even the same owner cannot hold two singleton rollout leases at once.
        r3 = lm.acquire("member-a", "env_roll:staging", kind="env_roll")
        assert not r3["ok"] and r3["code"] == "lock_held"
        # Releasing frees the singleton for the other member.
        assert lm.release("member-a", "env_roll:dev")["ok"]
        assert lm.acquire("member-b", "env_roll:staging", kind="env_roll")["ok"]


def test_lock_ttl_expiry_and_project_isolation(harness):
    with harness.conn() as c:
        lm = LockManager(c)
        assert lm.acquire("member-a", "branch:dev", ttl_s=0,
                          project_id="proj-alpha")["ok"]
        assert db.active_locks(c, "proj-alpha") == []  # expired immediately
        # Same resource key in another project (team) does not collide.
        assert lm.acquire("member-a", "branch:develop",
                          project_id="proj-alpha")["ok"]
        assert lm.acquire("member-b", "branch:develop",
                          project_id="proj-beta")["ok"]
        assert not lm.acquire("member-b", "branch:develop",
                              project_id="proj-alpha")["ok"]


# ---- dispatch + lock wiring ------------------------------------------------

def test_dispatch_collision_blocks_second_member_on_branch(harness):
    base = {"intent": "edit module", "track_id": "track-coverage",
            "runner": "claude_cli", "branch": "develop"}
    # Simulate member-a's active run holding the branch lease.
    with harness.conn() as c:
        assert LockManager(c).acquire("member-a", "branch:develop",
                                      kind="branch")["ok"]
    s2, d2 = harness.route("POST", "/api/dispatch", {**base, "actor": "member-b"})
    assert s2 == 200 and not d2["ok"] and d2["blocked"] is True
    assert d2["code"] == "lock_held" and d2["lock_held"] is True
    assert "member-a" in d2["reason"]
    # Same member can keep working on the same branch (renews then releases).
    s3, d3 = harness.route("POST", "/api/dispatch", {**base, "actor": "member-a"})
    assert s3 == 200 and d3["ok"]
    # Dry-run completion auto-releases the lease.
    with harness.conn() as c:
        assert not any(lk["resource_key"] == "branch:develop"
                       for lk in db.active_locks(c, harness.project_id or ""))


def test_dispatch_env_roll_collision_even_on_different_branch(harness):
    ns = harness.config["policy"]["dev_namespaces"][0]
    with harness.conn() as c:
        assert LockManager(c).acquire("member-a", f"env_roll:{ns}",
                                      kind="env_roll")["ok"]
    _, b = harness.route("POST", "/api/dispatch", {
        "intent": "roll env", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "member-b/roll", "namespace": ns,
        "actor": "member-b"})
    assert not b["ok"] and b["blocked"] is True and b["code"] == "lock_held"
    assert "environment rollout" in b["reason"]


def test_lock_release_rbac_and_retry(harness):
    with harness.conn() as c:
        assert LockManager(c).acquire("member-a", "branch:develop",
                                      kind="branch")["ok"]
    # A non-lead member cannot release someone else's lock.
    s, b = harness.route("POST", "/api/team/locks/release", {
        "resource_key": "branch:develop", "actor": "member-b"})
    assert s == 403 and b["code"] == "rbac_forbidden"
    # The owner can release it; the other member can then dispatch.
    s2, b2 = harness.route("POST", "/api/team/locks/release", {
        "resource_key": "branch:develop", "actor": "member-a"})
    assert s2 == 200 and b2["ok"] and b2["released"] == 1
    _, d2 = harness.route("POST", "/api/dispatch", {
        "intent": "edit module", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "develop", "actor": "member-b"})
    assert d2["ok"]


# ---- intelligent assignment + claim ----------------------------------------

def test_score_assignment_components():
    m_a = {"person_id": "m1", "affinities": ["track-alpha"]}
    m_b = {"person_id": "m2", "affinities": ["track-beta"]}
    cand = {"track_id": "track-alpha", "track_name": "Alpha Track",
            "title": "Do work", "status": "open"}
    hi = assign.score_assignment(m_a, cand, load=0)
    lo = assign.score_assignment(m_b, cand, load=0)
    assert hi["score"] > lo["score"]
    assert "affinity" in hi["reason"]
    loaded = assign.score_assignment(m_a, cand, load=3)
    assert loaded["components"]["load"] < 0
    assert loaded["score"] < hi["score"]
    blocked = {**cand, "status": "blocked"}
    assert assign.score_assignment(m_a, blocked, load=0)["score"] > hi["score"]
    cont = assign.score_assignment(m_a, cand, load=0, prior_owner="m1")
    assert cont["components"]["continuity"] > 0
    locked = assign.score_assignment(
        m_a, {**cand, "lock_key": "branch:track-alpha"}, load=0,
        locks=[{"owner_person_id": "m2", "resource_key": "branch:track-alpha"}])
    assert locked["components"]["lock_penalty"] < 0
    assert locked["lock_conflict"]["owner_person_id"] == "m2"


def test_suggest_ranks_affinity_and_top_move_per_member(harness):
    with harness.conn() as c:
        board = db.board(c)
        members = db.list_members(c)
        suggestions = assign.suggest(board, members, runs=[], locks=[], tasks=[])
    assert suggestions
    assert all("score" in s and "reason" in s for s in suggestions)
    top = assign.top_move_per_member(suggestions)
    assert set(top) == {m["person_id"] for m in members}
    # Top move matches a configured affinity track for each member.
    for m in members:
        pick = top[m["person_id"]]
        assert pick["track_id"] in m["affinities"]
        assert "affinity" in pick["reason"]


def test_get_assignments_and_claim_creates_task_and_lock(harness):
    s, body = harness.route("GET", "/api/team/assignments", None)
    assert s == 200 and body["assignments"] and body["suggestions"]
    sugg = next(x for x in body["suggestions"]
                if x["suggested_person_id"] == "member-b")
    s2, claim = harness.route("POST", "/api/team/assignments/claim", {
        "assignment_id": sugg["id"], "actor": "member-b"})
    assert s2 == 200 and claim["ok"]
    assert claim["assignment"]["status"] == "claimed"
    assert claim["assignment"]["claimed_by"] == "member-b"
    assert claim["task_id"] and claim["lock"]["owner_person_id"] == "member-b"
    assert claim["lock"]["resource_key"].startswith("branch:member-b/")
    with harness.conn() as c:
        task = db.get_task(c, claim["task_id"])
        assert task["person_id"] == "member-b" and task["status"] == "pending"
    # Re-claiming by the same member is idempotent (no duplicate task).
    s3, again = harness.route("POST", "/api/team/assignments/claim", {
        "assignment_id": sugg["id"], "actor": "member-b"})
    assert s3 == 200 and again["task_id"] is None


def test_claim_rbac_and_already_claimed_conflict(harness):
    with harness.conn() as c:
        aid = db.create_assignment(
            c, track_id="track-coverage", title="Claimed work",
            suggested_person_id="member-a", claimed_by="member-a",
            status="claimed")
    # A plain member cannot steal an already claimed assignment.
    s, b = harness.route("POST", "/api/team/assignments/claim", {
        "assignment_id": aid, "actor": "member-b"})
    assert s == 409 and b["code"] == "already_claimed"
    # A plain member cannot assign work to another member.
    s2, b2 = harness.route("POST", "/api/team/assignments/claim", {
        "track_id": "track-coverage", "title": "New",
        "actor": "member-b", "assignee": "member-a"})
    assert s2 == 403 and b2["code"] == "rbac_forbidden"
    # Lead can assign to another member.
    s3, b3 = harness.route("POST", "/api/team/assignments/claim", {
        "assignment_id": aid, "actor": "member-a",
        "assignee": "member-b"})
    assert s3 == 200 and b3["claimed_by"] == "member-b"
    assert b3["assignment"]["claimed_by"] == "member-b"


def test_claim_foreign_suggested_assignment_requires_lead(harness):
    _, body = harness.route("GET", "/api/team/assignments", None)
    sugg = next(x for x in body["suggestions"]
                if x["suggested_person_id"] == "member-a")
    # A plain member cannot claim a suggestion meant for another member.
    s, b = harness.route("POST", "/api/team/assignments/claim", {
        "assignment_id": sugg["id"], "actor": "member-b"})
    assert s == 403 and b["code"] == "rbac_forbidden"
    with harness.conn() as c:
        row = db.get_assignment(c, sugg["id"])
    assert row["status"] == "suggested" and not row["claimed_by"]
    # Lead can assign it to another member.
    s2, b2 = harness.route("POST", "/api/team/assignments/claim", {
        "assignment_id": sugg["id"], "actor": "member-a",
        "assignee": "member-b"})
    assert s2 == 200 and b2["ok"] and b2["claimed_by"] == "member-b"


# ---- cross-member stuck watchdog (Wave 2) -----------------------------------

def test_watchdog_view_flags_stall_and_silent_hang():
    now = time.time()
    hb = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 240))
    fresh = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    rows = [
        {"run_id": "r1", "heartbeat_at": hb, "started_at": hb, "stall_reason": None},
        {"run_id": "r2", "heartbeat_at": hb, "started_at": hb, "stall_reason": "KUBE_401"},
        {"run_id": "r3", "heartbeat_at": fresh, "started_at": fresh,
         "stall_reason": None},
    ]
    out = {r["run_id"]: r for r in telemetry.watchdog_view(
        rows, silent_hang_s=180, now_ts=now)}
    assert out["r1"]["stuck"] and out["r1"]["watchdog_reason"] == "SILENT_HANG_180S"
    assert out["r1"]["silent_hang"] is True
    assert out["r2"]["watchdog_reason"] == "KUBE_401"
    assert out["r2"]["silent_hang"] is False
    assert out["r3"]["stuck"] is False


def test_agents_watchdog_and_kpis_surface_silent_active_run(harness, cfg):
    lead = next(m for m in cfg["members"] if m.get("role") == "lead")
    with harness.conn() as c:
        rid = db.start_run(c, run_id="run-wd-silent",
                           track_id=cfg["tracks"][0]["id"],
                           runner_id="bash", model="bash",
                           person_id=lead["person_id"])
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                            time.gmtime(time.time() - 300))
        c.execute("UPDATE agent_runs SET heartbeat_at=?, started_at=? "
                  "WHERE run_id=?", (old, old, rid))
        c.commit()
    s, body = harness.route("GET", "/api/agents", None)
    assert s == 200
    wd = next(a for a in body["watchdog"] if a["run_id"] == "run-wd-silent")
    assert wd["stuck"] is True
    assert wd["watchdog_reason"] == "SILENT_HANG_180S"
    assert wd["member_name"] == (lead.get("display_name") or lead["person_id"])
    s2, kp = harness.route("GET", "/api/agents/kpis", None)
    assert s2 == 200
    assert any(c["stall_reason"] == "SILENT_HANG_180S"
               for c in kp["top_stuck_causes"])


# ---- shared cost pool ledger ----------------------------------------------

def test_pool_contributions_and_burn_ledger(harness):
    s1, p1 = harness.route("POST", "/api/team/pool/contribute", {
        "person_id": "member-a", "amount_usd": 50.0, "note": "top up"})
    assert s1 == 200 and p1["contributed_usd"] == 50.0
    s2, p2 = harness.route("POST", "/api/team/pool/contribute", {
        "person_id": "member-b", "amount_usd": 20.0})
    assert s2 == 200 and p2["contributed_usd"] == 70.0
    assert p2["balance_usd"] == 70.0

    with harness.conn() as c:
        db.record_cost(c, task_id=None, runner="claude_cli", category="llm",
                       model="m-1", cost_usd=12.5, person_id="member-b",
                       track_id="track-coverage")
    s3, pool = harness.route("GET", "/api/team/pool", None)
    assert s3 == 200
    assert pool["contributed_usd"] == 70.0 and pool["burn_usd"] == 12.5
    assert pool["balance_usd"] == 57.5
    mb = next(x for x in pool["by_member"]
              if x["person_id"] == "member-b")
    assert mb["contributed_usd"] == 20.0 and mb["burn_usd"] == 12.5
    assert mb["net_usd"] == 7.5
    assert any(x["model"] == "m-1" for x in pool["burn_by_model"])
    assert pool["burn_by_track"]

    _, members = harness.route("GET", "/api/team/members", None)
    ma = next(m for m in members["members"]
              if m["person_id"] == "member-a")
    assert ma["pool_contribution_usd"] == 50.0

    # Invalid contribution rejected.
    s4, _ = harness.route("POST", "/api/team/pool/contribute", {
        "person_id": "member-a", "amount_usd": -5})
    assert s4 == 400


def test_cost_rollup_includes_by_member(harness):
    harness.route("POST", "/api/team/pool/contribute", {
        "person_id": "member-a", "amount_usd": 10.0})
    with harness.conn() as c:
        db.record_cost(c, task_id=None, runner="claude_cli", category="llm",
                       model="m-2", cost_usd=2.0, person_id="member-a")
    s, body = harness.route("GET", "/api/cost", None)
    assert s == 200 and any(r["person_id"] == "member-a"
                            for r in body["by_member"])


# ---- protected gate RBAC ---------------------------------------------------

def test_main_gate_requires_lead_role(harness):
    _, gate = harness.route("POST", "/api/dispatch", {
        "intent": "promote release", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "main", "actor": "member-b"})
    assert gate["requires_gate"] is True and gate["status"] == "blocked"
    assert gate["gate_kind"] == "main_gate"
    assert gate["gate_reason"].startswith("[MAIN-GATE]")

    # Plain member self-approval is rejected.
    s1, b1 = harness.route("POST", "/api/gate/approve", {
        "task_id": gate["task_id"], "actor": "member-b"})
    assert s1 == 403 and b1["code"] == "rbac_forbidden"
    # Unknown actor fails closed.
    s2, _ = harness.route("POST", "/api/gate/approve", {
        "task_id": gate["task_id"], "actor": "ghost"})
    assert s2 == 403
    # Lead approval succeeds and marks the handoff approved.
    s3, b3 = harness.route("POST", "/api/gate/approve", {
        "task_id": gate["task_id"], "actor": "member-a"})
    assert s3 == 200 and b3["status"] == "running"
    with harness.conn() as c:
        row = c.execute("SELECT handoff_id FROM tasks WHERE id=?",
                        (gate["task_id"],)).fetchone()
        ho = c.execute("SELECT status FROM handoffs WHERE id=?",
                       (row["handoff_id"],)).fetchone()
    assert ho["status"] == "approved"


# ---- route_runner parity fix ----------------------------------------------

def test_route_runner_coding_words_not_downgraded_to_bash(harness):
    from director import chat
    cfg = harness.config
    worker = cfg["program"]["tiering"]["worker_runner"]
    light = cfg["program"]["tiering"]["light_runner"]
    assert chat.route_runner(
        cfg, "implement a CI guard for the pipeline") == worker
    assert chat.route_runner(
        cfg, "fix the CI pipeline status check") == worker
    assert chat.route_runner(
        cfg, "build a new pipeline monitor") == worker
    # Pure ops messages still route to the light runner.
    assert chat.route_runner(cfg, "check ci pipeline status") == light
