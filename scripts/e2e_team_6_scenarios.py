#!/usr/bin/env python3
"""Live 6-scenario E2E verification against the running harness HTTP server.

Covers:
  1. 2-member parallel track dispatch (separate tasks + locks + active runs)
  2. Dev-roll collision block (branch + singleton env lease, RBAC release)
  3. Intelligent assignment claim (affinity-ranked, task + lock, duplicate/foreign RBAC)
  4. Shared cost pool contribution/burn ledger (+ no shared keys stored)
  5. Protected-branch gate RBAC (gate reason prefix, member 403, lead 200)
  6. Telemetry stuck detection (stall line + silent heartbeat watchdog)
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from director import db as ddb  # noqa: E402

BASE = os.environ.get("DIRECTOR_URL", "http://127.0.0.1:8787").rstrip("/")
CFG = yaml.safe_load((ROOT / "config" / "program.yaml").read_text())

MEMBERS_CFG = CFG.get("members") or []
LEAD = next(m for m in MEMBERS_CFG if m.get("role") == "lead")
MEMBER = next(m for m in MEMBERS_CFG if m.get("role") != "lead")
LEAD_ID, MEMBER_ID = LEAD["person_id"], MEMBER["person_id"]
LEAD_PREFIX, MEMBER_PREFIX = LEAD.get("branch_prefix") or "", MEMBER.get("branch_prefix") or ""
TRACKS_CFG = CFG["tracks"]
LEAD_TRACK = next(t["id"] for t in TRACKS_CFG if t["id"] in LEAD.get("affinities", []))
MEMBER_TRACK = next(t["id"] for t in TRACKS_CFG if t["id"] in MEMBER.get("affinities", []))
TRACK_NAMES = {t["id"]: t["name"] for t in TRACKS_CFG}
DEV_NS = (CFG.get("policy", {}).get("dev_namespaces") or ["dev-ns"])[0]
SILENT_S = int(CFG.get("policy", {}).get("silent_hang_s", 180))
TEST_OWNERS = {LEAD_ID, MEMBER_ID}


def req(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(raw) if "json" in ctype else raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def iso_ago(seconds: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds))


def kill_run(ctx, rid):
    if rid and rid in ctx["runs"]:
        req("POST", f"/api/agents/{rid}/kill", {})
        ctx["runs"].discard(rid)


def release_lock(ctx, key, actor):
    ctx["locks"].pop(key, None)
    return req("POST", "/api/team/locks/release", {"resource_key": key, "actor": actor})


def register_lock(ctx, key, owner):
    if key:
        ctx["locks"][key] = owner or LEAD_ID


def register_run(ctx, resp):
    rid = resp.get("run_id") if isinstance(resp, dict) else None
    if rid:
        ctx["runs"].add(rid)
    return rid


def cleanup_ctx(ctx):
    for rid in list(ctx["runs"]):
        try:
            req("POST", f"/api/agents/{rid}/kill", {})
        except Exception:
            pass
    ctx["runs"].clear()
    for key, owner in list(ctx["locks"].items()):
        try:
            req("POST", "/api/team/locks/release", {"resource_key": key, "actor": owner})
        except Exception:
            pass
    ctx["locks"].clear()


def preflight_cleanup():
    _, locks = req("GET", "/api/team/locks")
    for lk in locks.get("locks") or []:
        if lk.get("owner_person_id") in TEST_OWNERS:
            req("POST", "/api/team/locks/release",
                {"resource_key": lk["resource_key"], "actor": lk["owner_person_id"]})
    _, ag = req("GET", "/api/agents")
    for a in ag.get("agents") or []:
        if a.get("person_id") in TEST_OWNERS:
            req("POST", f"/api/agents/{a['run_id']}/kill", {})


# ---------------------------------------------------------------- preflight UI
def preflight_ui():
    s, health = req("GET", "/healthz")
    check(s == 200 and health.get("ok"), f"healthz failed: {s} {health}")
    s, html = req("GET", "/")
    check(s == 200 and isinstance(html, str), f"index.html fetch failed: {s}")
    for marker in ("All Team", "api/team/members", "api/team/locks",
                   "api/team/assignments", "api/team/pool/contribute",
                   "Suggested Next Move", "claimAssignment", "releaseLock",
                   "contributePool", "Shared Cost Pool", "Stuck watchdog",
                   "watchdog", "presenceDot", "pd-online"):
        check(marker in html, f"Wave 2 UI marker missing from index.html: {marker}")
    # presence heartbeat -> online member view
    s, p = req("POST", "/api/team/presence", {"person_id": LEAD_ID, "status": "working"})
    check(s == 200 and p.get("ok") and p["member"]["online"] is True, f"presence failed: {s} {p}")
    s, mem = req("GET", "/api/team/members")
    row = next((m for m in mem["members"] if m["person_id"] == LEAD_ID), None)
    check(row and row["online"] is True and row["presence"] == "working",
          f"member presence view not live: {row}")
    return "UI markers + live presence OK"


# ------------------------------------------------------------ scenario 1
def scenario1(ctx):
    b1 = f"{LEAD_PREFIX}{LEAD_TRACK}"
    b2 = f"{MEMBER_PREFIX}{MEMBER_TRACK}"
    s1, d1 = req("POST", "/api/dispatch", {
        "intent": "sleep 30", "track_id": LEAD_TRACK, "runner": "bash",
        "branch": b1, "mode": "live", "actor": LEAD_ID})
    register_lock(ctx, f"branch:{b1}", LEAD_ID)
    r1 = register_run(ctx, d1)
    check(s1 == 200 and d1.get("ok") and d1.get("status") == "running"
          and d1.get("task_id") and r1, f"lead dispatch failed: {s1} {d1}")
    s2, d2 = req("POST", "/api/dispatch", {
        "intent": "sleep 30", "track_id": MEMBER_TRACK, "runner": "bash",
        "branch": b2, "mode": "live", "actor": MEMBER_ID})
    register_lock(ctx, f"branch:{b2}", MEMBER_ID)
    r2 = register_run(ctx, d2)
    check(s2 == 200 and d2.get("ok") and d2.get("status") == "running"
          and d2.get("task_id") and r2, f"member dispatch failed: {s2} {d2}")
    check(d1["task_id"] != d2["task_id"] and r1 != r2, "tasks/runs must be distinct")

    _, lks = req("GET", "/api/team/locks")
    by_key = {lk["resource_key"]: lk for lk in lks.get("locks") or []}
    for key, owner, task_id in ((f"branch:{b1}", LEAD_ID, d1["task_id"]),
                                (f"branch:{b2}", MEMBER_ID, d2["task_id"])):
        lk = by_key.get(key)
        check(lk and lk["owner_person_id"] == owner and lk.get("task_id") == task_id,
              f"missing/wrong lock {key}: {lk}")

    _, ag = req("GET", "/api/agents")
    agents = {a["run_id"]: a for a in ag.get("agents") or []}
    check(r1 in agents and r2 in agents, f"runs missing from /api/agents: {list(agents)}")
    check(agents[r1].get("person_id") == LEAD_ID and agents[r2].get("person_id") == MEMBER_ID,
          "agent runs not attributed to the right members")
    return f"runs {r1},{r2} active with separate locks/tasks"


# ------------------------------------------------------------ scenario 2
def scenario2(ctx):
    ns = DEV_NS
    s1, a = req("POST", "/api/dispatch", {
        "intent": "dev rollout e2e", "track_id": LEAD_TRACK, "runner": "claude_cli",
        "branch": "develop", "namespace": ns, "actor": LEAD_ID, "dry_run": True})
    register_lock(ctx, "branch:develop", LEAD_ID)
    register_lock(ctx, f"env_roll:{ns}", LEAD_ID)
    check(s1 == 200 and a.get("ok"), f"lead dev dispatch failed: {s1} {a}")
    _, lks = req("GET", "/api/team/locks")
    keys = {lk["resource_key"]: lk for lk in lks.get("locks") or []}
    check("branch:develop" in keys and f"env_roll:{ns}" in keys,
          f"expected branch + env_roll locks: {list(keys)}")

    s2, b_same = req("POST", "/api/dispatch", {
        "intent": "dev rollout e2e", "track_id": MEMBER_TRACK, "runner": "claude_cli",
        "branch": "develop", "namespace": ns, "actor": MEMBER_ID, "dry_run": True})
    check(s2 == 200 and b_same.get("blocked") is True and b_same.get("code") == "lock_held"
          and b_same.get("lock_held") is True and LEAD_ID in (b_same.get("reason") or ""),
          f"same-branch collision not blocked with holder: {s2} {b_same}")

    s3, b_env = req("POST", "/api/dispatch", {
        "intent": "other branch rollout", "track_id": MEMBER_TRACK, "runner": "claude_cli",
        "branch": f"{MEMBER_PREFIX}roll-check", "namespace": ns,
        "actor": MEMBER_ID, "dry_run": True})
    check(s3 == 200 and b_env.get("blocked") is True and b_env.get("code") == "lock_held"
          and "environment rollout" in (b_env.get("reason") or "")
          and LEAD_ID in (b_env.get("reason") or ""),
          f"env singleton collision not blocked with holder: {s3} {b_env}")

    s4, rbac = req("POST", "/api/team/locks/release",
                   {"resource_key": "branch:develop", "actor": MEMBER_ID})
    check(s4 == 403 and rbac.get("code") == "rbac_forbidden",
          f"non-lead foreign release should be 403: {s4} {rbac}")

    s5, rel1 = release_lock(ctx, "branch:develop", LEAD_ID)
    s6, rel2 = release_lock(ctx, f"env_roll:{ns}", LEAD_ID)
    check(s5 == 200 and rel1.get("ok") and s6 == 200 and rel2.get("ok"),
          f"lead release failed: {rel1} {rel2}")

    s7, b_ok = req("POST", "/api/dispatch", {
        "intent": "dev rollout after release", "track_id": MEMBER_TRACK,
        "runner": "claude_cli", "branch": "develop", "actor": MEMBER_ID, "dry_run": True})
    register_lock(ctx, "branch:develop", MEMBER_ID)
    check(s7 == 200 and b_ok.get("ok") and not b_ok.get("blocked"),
          f"dispatch still blocked after release: {s7} {b_ok}")
    return f"branch + env_roll({ns}) collisions blocked by {LEAD_ID}; release unblocked"


# ------------------------------------------------------------ scenario 3
def scenario3(ctx):
    s, body = req("GET", "/api/team/assignments")
    check(s == 200 and body.get("suggestions"), f"assignments unavailable: {s} {body}")
    sug = body["suggestions"]
    tops = {}
    for item in sug:
        tops.setdefault(item.get("suggested_person_id"), item)
    for m in (LEAD, MEMBER):
        pid = m["person_id"]
        top = tops.get(pid)
        check(top and top.get("track_id") in m.get("affinities", [])
              and "affinity" in (top.get("reason") or ""),
              f"top suggestion not affinity-ranked for {pid}: {top}")
    top_m = tops[MEMBER_ID]
    s1, claim = req("POST", "/api/team/assignments/claim", {
        "assignment_id": top_m["id"], "actor": MEMBER_ID, "assignee": MEMBER_ID})
    if claim.get("lock"):
        register_lock(ctx, claim["lock"]["resource_key"], claim["lock"].get("owner_person_id"))
    check(s1 == 200 and claim.get("ok") and claim.get("claimed_by") == MEMBER_ID
          and claim["assignment"].get("status") == "claimed" and claim.get("task_id"),
          f"member claim failed: {s1} {claim}")
    lock = claim.get("lock") or {}
    check(lock.get("owner_person_id") == MEMBER_ID
          and lock.get("resource_key", "").startswith(f"branch:{MEMBER_PREFIX}"),
          f"claim lock wrong: {lock}")
    _, tasks = req("GET", "/api/tasks")
    task = next((t for t in tasks.get("tasks", []) if t["id"] == claim["task_id"]), None)
    check(task and task.get("status") == "pending" and task.get("person_id") == MEMBER_ID,
          f"claim task not pending for member: {task}")

    s2, dup = req("POST", "/api/team/assignments/claim", {
        "assignment_id": top_m["id"], "actor": MEMBER_ID, "assignee": MEMBER_ID})
    check(s2 == 200 and dup.get("ok") and dup.get("task_id") is None,
          f"duplicate claim not idempotent: {s2} {dup}")

    top_l = tops[LEAD_ID]
    s3, foreign = req("POST", "/api/team/assignments/claim", {
        "assignment_id": top_l["id"], "actor": MEMBER_ID, "assignee": MEMBER_ID})
    if foreign.get("lock"):
        register_lock(ctx, foreign["lock"]["resource_key"], foreign["lock"].get("owner_person_id"))
    check(s3 == 403 and foreign.get("code") == "rbac_forbidden",
          f"foreign claim of another member's suggestion should be 403 rbac_forbidden: {s3} {foreign}")

    s4, foreign_assign = req("POST", "/api/team/assignments/claim", {
        "assignment_id": top_l["id"], "actor": MEMBER_ID, "assignee": LEAD_ID})
    if foreign_assign.get("lock"):
        register_lock(ctx, foreign_assign["lock"]["resource_key"],
                      foreign_assign["lock"].get("owner_person_id"))
    check(s4 == 403 and foreign_assign.get("code") == "rbac_forbidden",
          f"non-lead assign-to-other should be 403: {s4} {foreign_assign}")

    s5, leadclaim = req("POST", "/api/team/assignments/claim", {
        "assignment_id": top_l["id"], "actor": LEAD_ID, "assignee": LEAD_ID})
    if leadclaim.get("lock"):
        register_lock(ctx, leadclaim["lock"]["resource_key"],
                      leadclaim["lock"].get("owner_person_id"))
    check(s5 == 200 and leadclaim.get("ok") and leadclaim.get("claimed_by") == LEAD_ID,
          f"lead self-claim failed: {s5} {leadclaim}")

    s6, steal = req("POST", "/api/team/assignments/claim", {
        "assignment_id": top_l["id"], "actor": MEMBER_ID, "assignee": MEMBER_ID})
    if steal.get("lock"):
        register_lock(ctx, steal["lock"]["resource_key"], steal["lock"].get("owner_person_id"))
    check(s6 == 409 and steal.get("code") == "already_claimed",
          f"stealing claimed assignment should be 409 already_claimed: {s6} {steal}")

    unique_title = f"E2E lead assignment {int(time.time() * 1000)}"
    s7, assign = req("POST", "/api/team/assignments/claim", {
        "track_id": MEMBER_TRACK, "title": unique_title,
        "actor": LEAD_ID, "assignee": MEMBER_ID})
    if assign.get("lock"):
        register_lock(ctx, assign["lock"]["resource_key"], assign["lock"].get("owner_person_id"))
    check(s7 == 200 and assign.get("ok") and assign.get("claimed_by") == MEMBER_ID,
          f"lead assign-to-member failed: {s7} {assign}")
    return f"top={top_m['track_id']} claimed -> task+lock; dup/foreign/lead RBAC OK"


# ------------------------------------------------------------ scenario 4
def scenario4(ctx):
    s, pool0 = req("GET", "/api/team/pool")
    check(s == 200, f"pool get failed: {s}")
    c0, b0 = pool0["contributed_usd"], pool0["burn_usd"]
    s1, p1 = req("POST", "/api/team/pool/contribute", {
        "person_id": LEAD_ID, "amount_usd": 50.0, "note": "e2e topup"})
    check(s1 == 200 and p1.get("ok") and abs(p1["contributed_usd"] - (c0 + 50.0)) < 1e-6,
          f"lead contribution failed: {s1} {p1}")
    s2, p2 = req("POST", "/api/team/pool/contribute", {
        "person_id": MEMBER_ID, "amount_usd": 20.0, "note": "e2e topup"})
    check(s2 == 200 and p2.get("ok") and abs(p2["contributed_usd"] - (c0 + 70.0)) < 1e-6,
          f"member contribution failed: {s2} {p2}")

    model_tag = f"e2e-model-{int(time.time() * 1000)}"
    track_name = TRACK_NAMES.get(MEMBER_TRACK, MEMBER_TRACK)
    base_model_burn = next((r["cost"] for r in pool0.get("burn_by_model", [])
                            if r.get("model") == model_tag), 0.0)
    base_track_burn = next((r["cost"] for r in pool0.get("burn_by_track", [])
                           if r.get("track") == track_name), 0.0)
    with ddb.connect(ddb.db_path()) as conn:
        ddb.record_cost(conn, task_id=None, runner="bash", category="llm",
                        model=model_tag, cost_usd=12.5, person_id=MEMBER_ID,
                        track_id=MEMBER_TRACK)
    s3, pool = req("GET", "/api/team/pool")
    check(s3 == 200, f"pool read failed: {s3}")
    check(abs(pool["contributed_usd"] - (c0 + 70.0)) < 1e-6,
          f"contributed mismatch: {pool['contributed_usd']} != {c0 + 70.0}")
    check(abs(pool["burn_usd"] - (b0 + 12.5)) < 1e-6,
          f"burn mismatch: {pool['burn_usd']} != {b0 + 12.5}")
    check(abs(pool["balance_usd"] - (pool["contributed_usd"] - pool["burn_usd"])) < 1e-6,
          f"balance mismatch: {pool['balance_usd']}")
    by_m = {r["person_id"]: r for r in pool.get("by_member", [])}
    check(by_m[MEMBER_ID]["burn_usd"] >= 12.5
          and abs(by_m[MEMBER_ID]["net_usd"] - (by_m[MEMBER_ID]["contributed_usd"]
                                                - by_m[MEMBER_ID]["burn_usd"])) < 1e-6,
          f"member pool row wrong: {by_m.get(MEMBER_ID)}")
    check(by_m[LEAD_ID]["contributed_usd"] >= 50.0,
          f"lead contribution missing: {by_m.get(LEAD_ID)}")
    mb = next((r["cost"] for r in pool.get("burn_by_model", [])
               if r.get("model") == model_tag), 0.0)
    check(abs((mb - base_model_burn) - 12.5) < 1e-6,
          f"burn_by_model delta wrong: {mb} vs {base_model_burn}")
    tb = next((r["cost"] for r in pool.get("burn_by_track", [])
               if r.get("track") == track_name), 0.0)
    check(abs((tb - base_track_burn) - 12.5) < 1e-6,
          f"burn_by_track delta wrong: {tb} vs {base_track_burn}")

    # No shared keys/credentials stored anywhere in the ledger or member views.
    allowed_entry_keys = {"id", "kind", "person_id", "track_id", "model",
                          "amount_usd", "note", "project_id", "created_at"}
    for e in pool.get("entries", []):
        check(set(e.keys()) <= allowed_entry_keys,
              f"unexpected pool ledger fields: {set(e.keys()) - allowed_entry_keys}")
    blob = json.dumps(pool).lower()
    for bad in ("api_key", "apikey", "bearer", "password", "private_key", "cred_ref"):
        check(bad not in blob, f"pool payload leaked credential field: {bad}")
    _, members = req("GET", "/api/team/members")
    mblob = json.dumps(members).lower()
    for bad in ("api_key", "apikey", "bearer", "password", "private_key", "cred_ref"):
        check(bad not in mblob, f"members payload leaked credential field: {bad}")
    return f"contributed +70, burn +12.5 ({model_tag}), balance consistent, zero keys"


# ------------------------------------------------------------ scenario 5
def scenario5(ctx):
    s, gate = req("POST", "/api/dispatch", {
        "intent": "promote e2e release", "track_id": MEMBER_TRACK,
        "runner": "claude_cli", "branch": "main", "actor": MEMBER_ID,
        "dry_run": True})
    register_lock(ctx, "branch:main", MEMBER_ID)
    check(s == 200 and gate.get("ok") and gate.get("requires_gate") is True
          and gate.get("status") == "blocked"
          and (gate.get("gate_reason") or "").startswith("[MAIN-GATE]"),
          f"main gate dispatch wrong: {s} {gate}")
    task_id = gate["task_id"]

    s1, b1 = req("POST", "/api/gate/approve", {"task_id": task_id, "actor": MEMBER_ID})
    check(s1 == 403 and b1.get("code") == "rbac_forbidden",
          f"non-lead approve should be 403 rbac_forbidden: {s1} {b1}")
    s2, b2 = req("POST", "/api/gate/approve", {"task_id": task_id, "actor": "e2e-ghost"})
    check(s2 == 403, f"unknown actor approve should be 403: {s2} {b2}")
    s3, b3 = req("POST", "/api/gate/approve", {"task_id": task_id, "actor": LEAD_ID})
    check(s3 == 200 and b3.get("ok") and b3.get("status") == "running",
          f"lead approve failed: {s3} {b3}")
    _, tasks = req("GET", "/api/tasks")
    task = next((t for t in tasks.get("tasks", []) if t["id"] == task_id), None)
    check(task and task.get("status") == "running", f"task not running after gate: {task}")
    return f"{gate['gate_reason'][:32]}…; member 403, lead 200 running"


# ------------------------------------------------------------ scenario 6
def scenario6(ctx):
    s0, kp0 = req("GET", "/api/agents/kpis")
    base_kube = next((c["count"] for c in kp0.get("top_stuck_causes", [])
                      if c["stall_reason"] == "KUBE_401"), 0)
    b1 = f"{LEAD_PREFIX}e2e-watchdog-stall"
    cmd = 'bash -c "echo HTTP 401 Unauthorized; sleep 30"'
    s1, d1 = req("POST", "/api/dispatch", {
        "intent": cmd, "track_id": LEAD_TRACK, "runner": "bash",
        "branch": b1, "mode": "live", "actor": LEAD_ID})
    register_lock(ctx, f"branch:{b1}", LEAD_ID)
    rid1 = register_run(ctx, d1)
    check(s1 == 200 and d1.get("ok") and rid1, f"stall run dispatch failed: {s1} {d1}")

    found = None
    deadline = time.time() + 10
    while time.time() < deadline:
        _, ag = req("GET", "/api/agents")
        found = next((a for a in ag.get("agents", []) if a["run_id"] == rid1), None)
        if found and found.get("stall_reason") == "KUBE_401":
            break
        time.sleep(0.25)
    check(found and found.get("stall_reason") == "KUBE_401" and found.get("stuck") is True,
          f"stall line not classified/surfaced: {found}")
    _, ag = req("GET", "/api/agents")
    wd = next((a for a in ag.get("watchdog", []) if a["run_id"] == rid1), None)
    check(wd and wd.get("watchdog_reason") == "KUBE_401"
          and wd.get("person_id") == LEAD_ID,
          f"watchdog missing stalled run: {wd}")
    s2, log = req("GET", f"/api/agents/{rid1}/log")
    lines = log.get("lines") or []
    check(s2 == 200 and any("401" in str(e.get("line") or "") for e in lines),
          f"run log missing stall line: {s2} {len(lines)} lines")
    _, kp1 = req("GET", "/api/agents/kpis")
    kube = next((c["count"] for c in kp1.get("top_stuck_causes", [])
                 if c["stall_reason"] == "KUBE_401"), 0)
    check(kube >= base_kube + 1,
          f"KUBE_401 not surfaced in top_stuck_causes: {kp1.get('top_stuck_causes')}")
    s3, killed = req("POST", f"/api/agents/{rid1}/kill", {})
    check(s3 == 200 and killed.get("ok"), f"kill stalled run failed: {s3} {killed}")
    ctx["runs"].discard(rid1)

    # Silent-hang watchdog: active run whose heartbeat is older than silent_hang_s.
    b2 = f"{LEAD_PREFIX}e2e-watchdog-silent"
    s4, d2 = req("POST", "/api/dispatch", {
        "intent": "sleep 30", "track_id": LEAD_TRACK, "runner": "bash",
        "branch": b2, "mode": "live", "actor": LEAD_ID})
    register_lock(ctx, f"branch:{b2}", LEAD_ID)
    rid2 = register_run(ctx, d2)
    check(s4 == 200 and d2.get("ok") and rid2, f"silent run dispatch failed: {s4} {d2}")
    time.sleep(0.5)
    stale_ts = iso_ago(SILENT_S + 45)
    with ddb.connect(ddb.db_path()) as conn:
        conn.execute("UPDATE agent_runs SET heartbeat_at=?, started_at=? WHERE run_id=?",
                     (stale_ts, stale_ts, rid2))
        conn.commit()
    _, ag2 = req("GET", "/api/agents")
    wd2 = next((a for a in ag2.get("watchdog", []) if a["run_id"] == rid2), None)
    label = f"SILENT_HANG_{SILENT_S}S"
    check(wd2 and wd2.get("stuck") is True and wd2.get("watchdog_reason") == label,
          f"silent hang watchdog failed: {wd2}")
    _, kp2 = req("GET", "/api/agents/kpis")
    silent = next((c["count"] for c in kp2.get("top_stuck_causes", [])
                   if c["stall_reason"] == label), 0)
    check(silent >= 1, f"{label} missing from kpis: {kp2.get('top_stuck_causes')}")
    s5, killed2 = req("POST", f"/api/agents/{rid2}/kill", {})
    check(s5 == 200 and killed2.get("ok"), f"kill silent run failed: {s5} {killed2}")
    ctx["runs"].discard(rid2)
    return f"KUBE_401 log+watchdog+kpi; {label} stale heartbeat flagged; kill OK"


SCENARIOS = [
    ("1. 2-member parallel track dispatch", scenario1),
    ("2. Dev-roll collision block", scenario2),
    ("3. Intelligent assignment claim", scenario3),
    ("4. Cost pool contribution/burn", scenario4),
    ("5. [MAIN-GATE] RBAC", scenario5),
    ("6. Telemetry stuck detection", scenario6),
]


def main():
    print(f"E2E target: {BASE}")
    try:
        detail = preflight_ui()
        print(f"  [PREFLIGHT] PASS — {detail}")
    except Exception as e:
        print(f"  [PREFLIGHT] FAIL — {e}")
        return 1
    preflight_cleanup()
    passed = 0
    results = []
    for name, fn in SCENARIOS:
        ctx = {"runs": set(), "locks": {}}
        try:
            detail = fn(ctx)
            results.append((name, True, detail))
            passed += 1
            print(f"  [PASS] {name} — {detail}")
        except Exception as e:
            results.append((name, False, str(e)))
            print(f"  [FAIL] {name} — {e}")
        finally:
            cleanup_ctx(ctx)
    try:
        req("POST", "/api/team/presence", {"person_id": LEAD_ID, "status": "offline"})
    except Exception:
        pass
    print(f"\nSCORECARD: {passed}/{len(SCENARIOS)} PASS")
    for name, ok, detail in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    return 0 if passed == len(SCENARIOS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
