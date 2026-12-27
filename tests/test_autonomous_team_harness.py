"""Autonomous team harness: atomic leases, gate resume, release train,
durable goals/segment continuation, post-task memory write-back, 25k ceiling."""
from __future__ import annotations

import json
import os
import threading
import time

from director import context_loader, context_rag, db
from director.app import Harness
from director.config import ORG_CONFIG, load_config
from director.locks import LockManager


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


# ---- 25k Goldilocks ceiling everywhere ------------------------------------

def test_ceiling_is_25k_everywhere(cfg):
    assert cfg["policy"]["context_ceiling_tokens"] == 25_000
    assert context_rag.MAX_CONTEXT_TOKENS == 25_000
    assert context_loader.HARD_MAX_TOKENS == 25_000
    org = load_config()
    assert org["policy"]["context_ceiling_tokens"] <= 25_000
    assert ORG_CONFIG.exists()
    # L0 safety patterns survive the unscoped org+program merge.
    assert any("keychain://" in p for p in cfg["policy"]["secret_patterns"])


# ---- atomic renewable auto-released scoped leases -------------------------

def test_atomic_lock_race_has_exactly_one_winner(tmp_path):
    path = str(tmp_path / "race.db")
    c = db.connect(path)
    db.init_db(c)
    c.close()
    results = []
    barrier = threading.Barrier(20)

    def racer(i):
        conn = db.connect(path)
        try:
            barrier.wait(timeout=5)
            res = LockManager(conn).acquire(f"member-{i}", "file:src/app.py")
            results.append(res)
        finally:
            conn.close()

    threads = [threading.Thread(target=racer, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [r for r in results if r.get("ok")]
    losers = [r for r in results if not r.get("ok")]
    assert len(results) == 20
    assert len(winners) == 1
    assert len(losers) == 19
    assert all(r.get("code") == "lock_held" for r in losers)
    with db.connect(path) as conn:
        assert len(db.active_locks(conn, "")) == 1


def test_lease_renewal_and_expiry(harness):
    with harness.conn() as c:
        lm = LockManager(c, default_ttl_s=5)
        res = lm.acquire("member-a", "file:src/a.py", task_id="t-1",
                         run_id="run-1", ttl_s=0.4)
        assert res["ok"]
        time.sleep(0.2)
        renewed = lm.renew_many("member-a", run_id="run-1", ttl_s=2.0)
        assert renewed["renewed"] == 1
        assert renewed["locks"][0]["renewed_at"]
        time.sleep(0.3)
        assert len(lm.active()) == 1  # survived past original 0.4s TTL
        assert lm.release_for_task("t-1") == 1
        assert lm.active() == []
        # Without renewal, a lease expires after its TTL.
        assert lm.acquire("member-b", "file:src/b.py", ttl_s=0.15)["ok"]
        time.sleep(0.25)
        assert lm.active() == []


def test_scoped_file_and_worktree_overlap(harness):
    with harness.conn() as c:
        lm = LockManager(c)
        assert lm.acquire("member-a", "file:src/**", kind="file")["ok"]
        assert lm.acquire("member-b", "file:docs/readme.md", kind="file")["ok"]
        assert lm.acquire("member-a", "worktree:/tmp/wt-1",
                          kind="worktree")["ok"]
        overlap = lm.acquire("member-b", "worktree:/tmp/wt-1/sub", kind="worktree")
        assert not overlap["ok"] and overlap["code"] == "lock_held"


def test_disjoint_globs_same_branch_allowed_and_overlap_blocks_no_task(harness):
    base = {"track_id": "track-coverage", "runner": "claude_cli",
            "branch": "develop"}
    s1, d1 = harness.route("POST", "/api/dispatch", {
        **base, "intent": "edit a", "files": ["src/a.py"], "actor": "member-a"})
    s2, d2 = harness.route("POST", "/api/dispatch", {
        **base, "intent": "edit b", "files": ["src/b.py"], "actor": "member-b"})
    assert s1 == 200 and d1["ok"]
    assert s2 == 200 and d2["ok"]
    # Dry-run completion auto-releases leases.
    with harness.conn() as c:
        assert db.active_locks(c, harness.project_id or "") == []
        before = len(db.list_tasks(c))
    # Hold member-a's footprint, then overlapping dispatch is rejected.
    with harness.conn() as c:
        assert LockManager(c).acquire("member-a", "file:src/a.py",
                                      task_id="t-live")["ok"]
    s3, d3 = harness.route("POST", "/api/dispatch", {
        **base, "intent": "edit a again", "files": ["src/a.py"],
        "actor": "member-b"})
    assert s3 == 200 and not d3["ok"] and d3["blocked"] and d3["code"] == "lock_held"
    assert d3["held_by"] == "member-a" and "member-a" in d3["reason"]
    with harness.conn() as c:
        assert len(db.list_tasks(c)) == before  # no task created on conflict


def test_dry_run_and_gate_blocked_release_all_leases(harness):
    s, d = harness.route("POST", "/api/dispatch", {
        "intent": "ordinary work", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "develop", "actor": "member-a"})
    assert s == 200 and d["ok"]
    with harness.conn() as c:
        assert db.active_locks(c, harness.project_id or "") == []
    _, gate = harness.route("POST", "/api/dispatch", {
        "intent": "promote release", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "main", "actor": "member-b"})
    assert gate["requires_gate"] and gate["status"] == "blocked"
    with harness.conn() as c:
        assert db.active_locks(c, harness.project_id or "") == []


def test_wip_caps_block_dispatch(harness):
    per_member = int(harness.config["team"]["max_active_runs_per_member"])
    with harness.conn() as c:
        for _ in range(per_member):
            db.start_run(c, task_id=None, runner_id="bash", model="bash",
                         person_id="member-b")
    s, d = harness.route("POST", "/api/dispatch", {
        "intent": "overflow work", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "develop",
        "files": ["src/new.py"], "actor": "member-b"})
    assert s == 200 and not d["ok"] and d["blocked"]
    assert d["code"] == "wip_cap" and d["limit"] == "max_active_runs_per_member"
    # Global cap applies across members.
    harness.config["team"]["max_total_active_runs"] = 1
    with harness.conn() as c:
        assert not db.active_runs(c) or True
    with harness.conn() as c:
        db.start_run(c, task_id=None, runner_id="bash", model="bash",
                     person_id="member-a")
    s2, d2 = harness.route("POST", "/api/dispatch", {
        "intent": "global overflow", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "develop",
        "files": ["src/other.py"], "actor": "member-a"})
    assert not d2["ok"] and d2["blocked"] and d2["code"] == "wip_cap"


# ---- gate approval resumes work -------------------------------------------

def test_gate_approve_resumes_approved_task(harness):
    _, gate = harness.route("POST", "/api/dispatch", {
        "intent": "promote release", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "main", "actor": "member-b"})
    assert gate["requires_gate"] and gate["status"] == "blocked"
    task_id = gate["task_id"]
    s1, denied = harness.route("POST", "/api/gate/approve", {
        "task_id": task_id, "actor": "member-b"})
    assert s1 == 403 and denied["code"] == "rbac_forbidden"
    s2, approved = harness.route("POST", "/api/gate/approve", {
        "task_id": task_id, "actor": "member-a",
        "approval_note": "lead signed off"})
    assert s2 == 200 and approved["ok"]
    assert approved["status"] == "running"
    assert approved["resumed_task_id"]
    assert approved["resumed"]["ok"]
    with harness.conn() as c:
        row = c.execute("SELECT handoff_id FROM tasks WHERE id=?",
                        (task_id,)).fetchone()
        ho = c.execute("SELECT status FROM handoffs WHERE id=?",
                       (row["handoff_id"],)).fetchone()
        resumed = db.get_task(c, approved["resumed_task_id"])
    assert ho["status"] == "approved"
    assert "[GATE-APPROVED]" in resumed["intent"]
    assert resumed["id"] != task_id
    assert resumed["branch"] == "main"


# ---- dev-namespace release train + slots ----------------------------------

def test_release_train_batches_once_and_defers_on_capacity(harness):
    ns = harness.config["policy"]["dev_namespaces"][0]
    enqueued = []
    for i in range(5):
        s, b = harness.route("POST", "/api/train/enqueue", {
            "namespace": ns, "pr_ref": f"pr-{i}",
            "requested_by": f"member-{i}", "files": [f"src/f{i}.py"]})
        assert s == 200 and b["queued"] and b["train_id"]
        enqueued.append(b)
    assert len({b["train_id"] for b in enqueued}) == 1
    s, st = harness.route("GET", "/api/train/status", None)
    assert s == 200 and st["queue_len"] == 5
    s, slots = harness.route("GET", "/api/train/slots", None)
    assert s == 200 and any(x["namespace"] == ns for x in slots["slots"])

    s, adv = harness.route("POST", "/api/train/advance", {"namespace": ns})
    assert s == 200 and adv["ok"] and adv["advanced"]
    assert adv["batched"] == 5
    assert adv["builds"] == 1 and adv["deploys"] == 1
    assert adv["verification_batches"] == 1 and adv["verifications"] >= 1
    assert adv["status"] == "done"
    assert adv["build_ref"] and adv["deploy_ref"]
    with harness.conn() as c:
        for it in db.list_train_items(c, train_id=adv["train_id"]):
            assert it["status"] == "verified"
        vers = db.list_deploy_verifications(c, train_id=adv["train_id"])
        assert vers and all(v["passed"] == 1 for v in vers)
        slot = db.get_env_slot(c, ns, "")
        assert slot["used_units"] == 0

    # Capacity over-limit defers with a structured reason (no build/deploy).
    with harness.conn() as c:
        slot = db.get_env_slot(c, ns, "")
        db.update_env_slot(c, slot["id"], capacity_units=0)
        tr = db.create_release_train(
            c, namespace=ns, window_start=db.now(), window_end=db.now(),
            batch_no=99)
        db.create_train_item(c, train_id=tr, namespace=ns, pr_ref="pr-big",
                             requested_by="member-a", units=1)
    s, deferred = harness.route("POST", "/api/train/advance", {
        "namespace": ns, "train_id": tr})
    assert s == 200 and not deferred["advanced"]
    assert deferred["status"] == "deferred_capacity"
    assert deferred["deferred_reason"] == "insufficient_slot_capacity"


# ---- durable goals + segment-clock continuation + boot resume -------------

def _hang_run(harness, task_id, now, age_s=1200):
    with harness.conn() as c:
        rid = db.start_run(c, task_id=task_id, track_id="track-coverage",
                           runner_id="claude_cli", model="m")
        c.execute(
            "UPDATE agent_runs SET started_at=?, heartbeat_at=?, outcome=NULL, "
            "finished_at=NULL WHERE run_id=?",
            (_iso(now - age_s), _iso(now - 5), rid))
        c.commit()
    return rid


def test_durable_goal_segment_continuation_and_cap(harness):
    now = time.time()
    with harness.conn() as c:
        gid = db.create_goal(
            c, title="long task", direction="finish the long work",
            track_id="track-coverage", max_continuations=2, branch="develop",
            files=["src/a.py"])
        tid = db.create_task(
            c, track_id="track-coverage", sub_track_id=None,
            title="long work", intent="finish the long work",
            runner="claude_cli", status="running", goal_id=gid,
            branch="develop", scope_json=json.dumps(["src/a.py"]))
    _hang_run(harness, tid, now)
    res = harness.monitor.tick(now_ts=now)
    assert res["kicks"] == 1 and res["actions"][0]["anomaly"] == "too_long"
    for th in list(harness.bg_threads.values()):
        th.join(timeout=5)
    with harness.conn() as c:
        tasks = db.list_goal_tasks(c, gid)
        ckpts = db.list_checkpoints(c, gid)
        assert any(t["segment_index"] == 1 for t in tasks)
        child = next(t for t in tasks if t["segment_index"] == 1)
        assert child["goal_id"] == gid
        assert "[MONITOR-KICK #1]" in child["intent"]
        # Continuation inherits the parent's scope footprint + branch.
        assert child["branch"] == "develop"
        assert "src/a.py" in json.loads(child["scope_json"] or "[]")
        assert ckpts and ckpts[0]["kind"] in ("kill", "too_long", "partial")
        assert db.get_goal(c, gid)["status"] == "active"
        db.update_task(c, child["id"], status="blocked")
        db.record_handoff(c, task_id=child["id"], runner="claude_cli",
                          summary="NOT MET blocked", status="blocked")
    now2 = time.time()
    _hang_run(harness, child["id"], now2)
    res2 = harness.monitor.tick(now_ts=now2)
    assert res2["kicks"] == 1  # second hop (>1 generation) allowed
    for th in list(harness.bg_threads.values()):
        th.join(timeout=5)
    with harness.conn() as c:
        tasks = db.list_goal_tasks(c, gid)
        assert any(t["segment_index"] == 2 for t in tasks)
        assert db.count_goal_continuations(c, gid) == 2
        seg2 = next(t for t in tasks if t["segment_index"] == 2)
        db.update_task(c, seg2["id"], status="blocked")
        db.record_handoff(c, task_id=seg2["id"], runner="claude_cli",
                          summary="still blocked", status="blocked")
    # Cap reached: no third continuation; goal is escalated instead.
    now3 = time.time()
    _hang_run(harness, seg2["id"], now3)
    res3 = harness.monitor.tick(now_ts=now3)
    assert res3["kicks"] == 0
    with harness.conn() as c:
        goal = db.get_goal(c, gid)
        assert goal["status"] == "escalated"
        assert db.count_goal_continuations(c, gid) == 2
        esc = db.list_escalations(c, goal_id=gid)
        assert any(e["kind"] == "budget" and e["status"] == "open" for e in esc)


def test_reconcile_orphans_resumes_interrupted_goal(harness):
    now = time.time()
    with harness.conn() as c:
        gid = db.create_goal(c, title="resumable goal",
                             direction="resume after crash",
                             track_id="track-coverage", max_continuations=2)
        tid = db.create_task(
            c, track_id="track-coverage", sub_track_id=None,
            title="resumable work", intent="resume after crash",
            runner="claude_cli", status="running", goal_id=gid)
    rid = _hang_run(harness, tid, now, age_s=120)
    reaped = harness.monitor.reconcile_orphans(now_ts=now,
                                                enforce_in_tests=True)
    assert rid in reaped
    with harness.conn() as c:
        ckpts = db.list_checkpoints(c, gid)
        assert any(k["kind"] == "boot" for k in ckpts)
        tasks = db.list_goal_tasks(c, gid)
        assert any(t["segment_index"] == 1 and "[BOOT-RESUME]" in t["intent"]
                   for t in tasks)
        assert db.get_goal(c, gid)["status"] == "active"


# ---- auto-compounding post-task memory write-back -------------------------

def test_post_task_memory_write_back_and_pack_sync_preserves(harness):
    s, d = harness.route("POST", "/api/dispatch", {
        "intent": "stabilize quantum flux pipeline", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "develop", "actor": "member-a"})
    assert s == 200 and d["ok"]
    with harness.conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT path, kind, body FROM context_chunks "
            "WHERE path LIKE 'memory/%'").fetchall()]
        assert rows
        assert any(r["path"] == f"memory/tasks/{d['task_id']}.md" for r in rows)
        assert any("quantum flux" in (r["body"] or "") for r in rows)
        count_before = c.execute(
            "SELECT COUNT(*) n FROM context_chunks WHERE path LIKE 'memory/%'"
        ).fetchone()["n"]
    s2, search = harness.route(
        "GET", "/api/context/search?q=quantum+flux+pipeline", None)
    assert s2 == 200 and search["chunks"]
    assert any(str(ch["path"]).startswith("memory/")
               for ch in search["chunks"])
    s3, synced = harness.route("POST", "/api/context/sync", {})
    assert s3 == 200 and synced["ok"]
    with harness.conn() as c:
        after = c.execute(
            "SELECT COUNT(*) n FROM context_chunks WHERE path LIKE 'memory/%'"
        ).fetchone()["n"]
    assert after == count_before  # pack sync never wipes written-back memory
    # Blocked handoff produces a structured pitfall chunk; explicit decision
    # marker produces a decision chunk.
    with harness.conn() as c:
        context_rag.record_task_memory(
            c, task_id="task-blocked-1", track_id="track-coverage",
            title="flaky deploy", summary="decided to rollback; blocker found",
            whats_done="attempted deploy", whats_next="avoid the same retry loop",
            status="blocked", runner="bash")
        kinds = {r["kind"] for r in c.execute(
            "SELECT kind FROM context_chunks WHERE path LIKE 'memory/%' "
            "AND path LIKE '%task-blocked-1%'").fetchall()}
    assert "pitfall" in kinds and "decision" in kinds
