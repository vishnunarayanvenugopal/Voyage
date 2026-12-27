"""Dev-namespace release train & environment slot scheduler (100% generic).

All knobs (window, batch size, per-member fairness, slot budgets, verification
checks, optional build/deploy commands) come from ``config.team.train`` — no
program/product strings live in code.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

from . import db
from .locks import LockManager, _file_patterns_overlap

ACTIVE_TRAIN_STATUSES = ("queued", "deferred_capacity", "building", "deploying",
                         "verifying")


def cfg_of(config: dict | None) -> dict:
    return dict(((config or {}).get("team") or {}).get("train") or {})


def _now_iso(epoch: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ",
                         time.gmtime(time.time() if epoch is None else epoch))


def _cfg_int(cfg: dict, key: str, default: int) -> int:
    try:
        return int(cfg.get(key, default))
    except (TypeError, ValueError):
        return default


def _cfg_float(cfg: dict, key: str, default: float) -> float:
    try:
        return float(cfg.get(key, default))
    except (TypeError, ValueError):
        return default


def _slot_specs(config: dict) -> list[dict]:
    cfg = cfg_of(config)
    specs = cfg.get("slots") or []
    if specs:
        return [dict(s) for s in specs if isinstance(s, dict) and s.get("namespace")]
    names = []
    team = (config or {}).get("team") or {}
    policy = (config or {}).get("policy") or {}
    for ns in (team.get("env_roll_namespaces") or []) + (policy.get("dev_namespaces") or []):
        if ns and ns not in names:
            names.append(ns)
    cap = _cfg_int(cfg, "default_slot_capacity", 8)
    return [{"namespace": ns, "capacity_units": cap, "slot_kind": "dev"}
            for ns in names]


def _slot_spec_for(config: dict, namespace: str) -> dict:
    for spec in _slot_specs(config):
        if spec.get("namespace") == namespace:
            return spec
    return {}


def seed_slots(conn, config: dict | None, project_id: str | None = None) -> list[dict]:
    """Idempotently seed env_slots from config.team.train (non-destructive)."""
    cfg = cfg_of(config)
    out = []
    for spec in _slot_specs(config or {}):
        pid = spec.get("project_id", project_id or "")
        existing = db.get_env_slot(conn, spec["namespace"], pid or "")
        if existing:
            out.append(existing)
            continue
        cap = _cfg_int(spec, "capacity_units",
                       _cfg_int(cfg, "default_slot_capacity", 8))
        out.append(db.upsert_env_slot(
            conn, namespace=spec["namespace"], project_id=pid or "",
            cluster_ref=spec.get("cluster_ref", ""),
            slot_kind=spec.get("slot_kind", "dev"),
            capacity_units=cap,
            enabled=bool(spec.get("enabled", True))))
    return out


def _ensure_slot(conn, config: dict, namespace: str, project_id: str) -> dict:
    slot = db.get_env_slot(conn, namespace, project_id or "")
    if slot:
        return slot
    spec = _slot_spec_for(config, namespace)
    cap = _cfg_int(spec, "capacity_units",
                   _cfg_int(cfg_of(config), "default_slot_capacity", 8))
    return db.upsert_env_slot(
        conn, namespace=namespace, project_id=project_id or "",
        cluster_ref=spec.get("cluster_ref", ""),
        slot_kind=spec.get("slot_kind", "dev"), capacity_units=cap,
        enabled=bool(spec.get("enabled", True)))


def list_slots(conn, config: dict | None = None, project_id: str | None = None) -> list[dict]:
    if config is not None:
        try:
            seed_slots(conn, config, project_id)
        except Exception:
            pass
    return db.list_env_slots(conn, project_id or None)


def _scope_list(item: dict) -> list[str]:
    raw = item.get("scope_json")
    if isinstance(raw, list):
        vals = raw
    else:
        try:
            vals = json.loads(raw or "[]")
        except Exception:
            vals = []
    if not isinstance(vals, list):
        vals = []
    return [str(v).strip() for v in vals if str(v).strip()]


def _scopes_overlap(a: list[str], b: list[str]) -> bool:
    for x in a:
        for y in b:
            if _file_patterns_overlap(f"file:{x}", f"file:{y}"):
                return True
    return False


def _next_batch_no(conn, namespace: str, project_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(batch_no), 0) + 1 AS n FROM release_trains "
        "WHERE namespace=? AND project_id=?",
        (namespace, project_id or "")).fetchone()
    return int(row["n"] or 1) if row else 1


def enqueue(conn, config: dict | None, *, namespace: str, pr_ref: str = "",
            task_id: str | None = None, track_id: str | None = None,
            requested_by: str = "", files=None, scope_json=None, units: int = 1,
            project_id: str = "", now_ts: float | None = None) -> dict:
    """Queue a deploy item into the namespace's current open train window."""
    ns = (namespace or "").strip()
    if not ns:
        raise ValueError("namespace is required")
    cfg = cfg_of(config)
    seed_slots(conn, config, project_id)
    _ensure_slot(conn, config, ns, project_id)
    scope = files if isinstance(files, list) else scope_json
    if scope is None:
        scope_list = []
    elif isinstance(scope, str):
        try:
            scope_list = json.loads(scope)
            if not isinstance(scope_list, list):
                scope_list = [scope]
        except Exception:
            scope_list = [s.strip() for s in scope.split(",") if s.strip()]
    else:
        scope_list = [str(s).strip() for s in scope if str(s).strip()]
    now_ts = time.time() if now_ts is None else float(now_ts)
    open_train = conn.execute(
        "SELECT * FROM release_trains WHERE namespace=? AND project_id=? "
        "AND status IN ('queued','deferred_capacity') "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (ns, project_id or "")).fetchone()
    if open_train:
        train_id = open_train["id"]
        train = dict(open_train)
    else:
        window_s = _cfg_float(cfg, "window_s", 900.0)
        train_id = db.create_release_train(
            conn, project_id=project_id or "", namespace=ns,
            window_start=_now_iso(now_ts),
            window_end=_now_iso(now_ts + window_s), status="queued",
            batch_no=_next_batch_no(conn, ns, project_id or ""))
        train = db.get_release_train(conn, train_id) or {}
    pos_row = conn.execute(
        "SELECT COALESCE(MAX(position), 0) + 1 AS p FROM train_items "
        "WHERE train_id=?", (train_id,)).fetchone()
    position = int(pos_row["p"] or 1) if pos_row else 1
    item_id = db.create_train_item(
        conn, train_id=train_id, project_id=project_id or "", namespace=ns,
        pr_ref=pr_ref or "", task_id=task_id, track_id=track_id,
        requested_by=requested_by or "", scope_json=json.dumps(scope_list),
        units=max(1, int(units or 1)), status="queued", position=position)
    window_end = train.get("window_end")
    eta_s = 0.0
    if window_end:
        try:
            eta_s = max(0.0, _parse_ts(window_end) - now_ts)
        except Exception:
            eta_s = 0.0
    return {"ok": True, "queued": True, "train_id": train_id,
            "item_id": item_id, "namespace": ns, "position": position,
            "eta_s": round(eta_s, 1), "status": "queued"}


def _parse_ts(value) -> float:
    from datetime import datetime, timezone
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _run_cmd(cmd: str, timeout_s: float) -> tuple[bool, str]:
    if not cmd or os.environ.get("CAPTAIN_DISABLE_LIVE"):
        return True, ""
    try:
        proc = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                              timeout=timeout_s)
        out = (proc.stdout or proc.stderr or "").strip()[:500]
        return proc.returncode == 0, out
    except Exception as exc:
        return False, str(exc)[:500]


def advance(conn, config: dict | None, *, namespace: str | None = None,
            train_id: str | None = None, project_id: str = "",
            actor: str = "release-train", now_ts: float | None = None) -> dict:
    """Advance the next eligible release train by exactly one window."""
    cfg = cfg_of(config)
    if not cfg.get("enabled", True):
        return {"ok": True, "advanced": False, "status": "disabled",
                "reason": "train_disabled"}
    now_ts = time.time() if now_ts is None else float(now_ts)
    seed_slots(conn, config, project_id)
    if train_id:
        train = db.get_release_train(conn, train_id)
    else:
        clauses = ["status IN ('queued','deferred_capacity')"]
        params: list = []
        if namespace:
            clauses.append("namespace=?"); params.append(namespace)
        if project_id:
            clauses.append("project_id=?"); params.append(project_id)
        row = conn.execute(
            f"SELECT * FROM release_trains WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1", params).fetchone()
        train = dict(row) if row else None
    if not train:
        return {"ok": True, "advanced": False, "status": "idle",
                "reason": "no_queued_train"}
    if train.get("status") not in ACTIVE_TRAIN_STATUSES and not train_id:
        return {"ok": True, "advanced": False, "status": train.get("status"),
                "reason": "train_not_active", "train_id": train["id"]}
    tid = train["id"]
    ns = train["namespace"]
    proj = train.get("project_id") or project_id or ""
    items = [it for it in db.list_train_items(
        conn, train_id=tid, status="queued", project_id=proj or None)
        if it.get("namespace") == ns]
    if not items:
        db.update_release_train(conn, tid, status="done",
                                finished_at=_now_iso(now_ts), reason="empty")
        return {"ok": True, "advanced": False, "train_id": tid,
                "namespace": ns, "status": "done", "reason": "no_queued_items",
                "builds": 0, "deploys": 0, "verifications": 0}

    slot = _ensure_slot(conn, config, ns, proj)
    if not int(slot.get("enabled", 1)):
        db.update_release_train(conn, tid, status="deferred_capacity",
                                reason="slot_disabled")
        return {"ok": True, "advanced": False, "train_id": tid,
                "namespace": ns, "status": "deferred_capacity",
                "deferred": True, "deferred_reason": "slot_disabled",
                "reason": "slot_disabled"}
    batch_size = max(1, _cfg_int(cfg, "batch_size", 5))
    max_units = max(0, _cfg_int(cfg, "max_batch_units", batch_size))
    max_per_member = max(1, _cfg_int(cfg, "max_items_per_member_per_window",
                                     batch_size))
    capacity = int(slot.get("capacity_units") or 0)
    spec_cap = _slot_spec_for(config or {}, ns).get("capacity_units")
    if spec_cap is not None:
        try:
            capacity = min(capacity, int(spec_cap))
        except (TypeError, ValueError):
            pass
    base_used = int(slot.get("used_units") or 0)
    available = max(0, capacity - base_used)
    unit_budget = min(max_units, available)
    if unit_budget <= 0:
        db.update_release_train(conn, tid, status="deferred_capacity",
                                reason="insufficient_slot_capacity")
        return {"ok": True, "advanced": False, "train_id": tid,
                "namespace": ns, "status": "deferred_capacity",
                "deferred": True, "deferred_reason": "insufficient_slot_capacity",
                "reason": "insufficient_slot_capacity",
                "capacity_units": capacity, "used_units": base_used,
                "max_batch_units": max_units}

    # Fair round-robin selection by requested_by, stagger overlapping scopes.
    selected: list[dict] = []
    member_counts: dict[str, int] = {}
    total_units = 0
    queued_order: list[dict] = list(items)
    while queued_order and len(selected) < batch_size:
        pick_idx = None
        for idx, it in enumerate(queued_order):
            member = (it.get("requested_by") or "anonymous").strip() or "anonymous"
            units = max(1, int(it.get("units") or 1))
            if member_counts.get(member, 0) >= max_per_member:
                continue
            if total_units + units > unit_budget:
                continue
            scope = _scope_list(it)
            if any(_scopes_overlap(scope, _scope_list(sel)) for sel in selected):
                continue
            pick_idx = idx
            break
        if pick_idx is None:
            break
        it = queued_order.pop(pick_idx)
        member = (it.get("requested_by") or "anonymous").strip() or "anonymous"
        member_counts[member] = member_counts.get(member, 0) + 1
        total_units += max(1, int(it.get("units") or 1))
        selected.append(it)
    if not selected:
        # Determine whether capacity or scope overlap prevented progress.
        first_units = max(1, int(items[0].get("units") or 1))
        reason = ("insufficient_slot_capacity"
                  if first_units > unit_budget else "scope_conflict_deferred")
        status = ("deferred_capacity" if reason == "insufficient_slot_capacity"
                  else "queued")
        db.update_release_train(conn, tid, status=status, reason=reason)
        return {"ok": True, "advanced": False, "train_id": tid,
                "namespace": ns, "status": status, "deferred": True,
                "deferred_reason": reason, "reason": reason,
                "capacity_units": capacity, "used_units": base_used,
                "max_batch_units": max_units}

    # Hold the exclusive environment deploy lease for the whole window.
    lm = LockManager(conn)
    lock_res = lm.acquire(actor, f"env_roll:{ns}", kind="env_roll",
                          project_id=proj or None,
                          ttl_s=_cfg_float(cfg, "window_s", 900.0) + 60.0)
    if not lock_res.get("ok"):
        db.update_release_train(conn, tid, status="deferred_capacity",
                                reason="env_roll_lock_held")
        return {"ok": True, "advanced": False, "train_id": tid,
                "namespace": ns, "status": "deferred_capacity",
                "deferred": True, "deferred_reason": "env_roll_lock_held",
                "reason": "env_roll_lock_held",
                "held_by": lock_res.get("held_by")}
    batch_no = int(train.get("batch_no") or 1)
    timeout_s = _cfg_float(cfg, "command_timeout_s", 300.0)
    try:
        db.update_release_train(conn, tid, status="building",
                                window_start=_now_iso(now_ts),
                                window_end=_now_iso(
                                    now_ts + _cfg_float(cfg, "window_s", 900.0)),
                                reason="")
        db.update_env_slot(conn, slot["id"],
                           used_units=base_used + total_units)
        # Exactly ONE build for the whole batch.
        build_ok, build_out = _run_cmd(str(cfg.get("build_command") or ""),
                                       timeout_s)
        build_ref = f"build-{tid}-{batch_no}"
        db.update_release_train(conn, tid, build_ref=build_ref,
                                status="deploying" if build_ok else "failed")
        if not build_ok:
            for it in selected:
                db.update_train_item(conn, it["id"], status="failed",
                                     note=f"build failed: {build_out}")
            db.update_release_train(conn, tid, status="failed",
                                    reason=f"build_failed: {build_out}",
                                    finished_at=_now_iso(now_ts))
            return {"ok": False, "advanced": True, "train_id": tid,
                    "namespace": ns, "status": "failed", "batched": len(selected),
                    "builds": 1, "deploys": 0, "verifications": 0,
                    "reason": f"build_failed: {build_out}"}
        # Exactly ONE deploy for the whole batch.
        deploy_ok, deploy_out = _run_cmd(str(cfg.get("deploy_command") or ""),
                                         timeout_s)
        deploy_ref = f"deploy-{tid}-{batch_no}"
        if not deploy_ok:
            for it in selected:
                db.update_train_item(conn, it["id"], status="failed",
                                     note=f"deploy failed: {deploy_out}")
            db.update_release_train(conn, tid, deploy_ref=deploy_ref,
                                    status="failed",
                                    reason=f"deploy_failed: {deploy_out}",
                                    finished_at=_now_iso(now_ts))
            return {"ok": False, "advanced": True, "train_id": tid,
                    "namespace": ns, "status": "failed", "batched": len(selected),
                    "builds": 1, "deploys": 1, "verifications": 0,
                    "reason": f"deploy_failed: {deploy_out}"}
        db.update_release_train(conn, tid, deploy_ref=deploy_ref,
                                status="verifying")
        for it in selected:
            db.update_train_item(conn, it["id"], status="deployed")
        # One verification batch covering every deployed item.
        checks = cfg.get("verification_checks") or ["smoke"]
        if isinstance(checks, str):
            checks = [checks]
        ver_ids, ver_out = [], []
        all_passed = True
        for check in checks:
            name = str(check)
            ok = True
            observed = "ok"
            if cfg.get("verification_command") and not os.environ.get(
                    "CAPTAIN_DISABLE_LIVE"):
                ok, out = _run_cmd(str(cfg["verification_command"]), timeout_s)
                observed = out or ("ok" if ok else "failed")
            vid = db.create_deploy_verification(
                conn, train_id=tid, check_name=name,
                command_ref=str(cfg.get("verification_command") or ""),
                expected="pass", observed=observed, passed=ok)
            ver_ids.append(vid)
            ver_out.append({"id": vid, "check_name": name, "passed": ok,
                            "observed": observed})
            all_passed = all_passed and ok
        final_item_status = "verified" if all_passed else "failed"
        for it in selected:
            db.update_train_item(conn, it["id"], status=final_item_status)
        # One verification task per batch (results also persisted above).
        verification_task_id = None
        try:
            v_checks = ", ".join(str(x) for x in checks)
            verification_task_id = db.create_task(
                conn, track_id=selected[0].get("track_id"), sub_track_id=None,
                title=f"Verify deploy {deploy_ref} [{ns}]",
                intent=(f"Post-deploy verification for {deploy_ref} "
                        f"({len(selected)} item(s); checks={v_checks})."),
                runner=str(cfg.get("verifier_runner") or "bash"),
                status=("done" if all_passed else "blocked"),
                person_id=selected[0].get("requested_by") or None,
                project_id=proj or None)
        except Exception:
            verification_task_id = None
        final_status = "done" if all_passed else "rolled_back"
        db.update_release_train(
            conn, tid, status=final_status, reason="",
            finished_at=_now_iso(now_ts))
        return {
            "ok": True, "advanced": True, "train_id": tid, "namespace": ns,
            "status": final_status, "batch_no": batch_no,
            "batched": len(selected), "deployed": len(selected),
            "verified": len(selected) if all_passed else 0,
            "builds": 1, "deploys": 1,
            "verifications": len(ver_ids),
            "verification_batches": 1,
            "verification_task_id": verification_task_id,
            "build_ref": build_ref, "deploy_ref": deploy_ref,
            "item_ids": [it["id"] for it in selected],
            "items": [db_train_item(conn, it["id"]) for it in selected],
            "verification_results": ver_out,
            "budget_used_units": total_units,
        }
    finally:
        try:
            db.update_env_slot(conn, slot["id"], used_units=base_used)
        except Exception:
            pass
        try:
            lm.release(actor, f"env_roll:{ns}", force=True,
                       project_id=proj or None)
        except Exception:
            pass


def db_train_item(conn, item_id: str) -> dict:
    row = conn.execute("SELECT * FROM train_items WHERE id=?",
                       (item_id,)).fetchone()
    return dict(row) if row else {}


def status(conn, config: dict | None = None, *, project_id: str | None = None) -> dict:
    cfg = cfg_of(config)
    if config is not None:
        try:
            seed_slots(conn, config, project_id)
        except Exception:
            pass
    slots = db.list_env_slots(conn, project_id or None)
    if not slots and config is not None:
        slots = db.list_env_slots(conn, None)
    trains = db.list_release_trains(conn, project_id=project_id or None, limit=50)
    current = next((t for t in trains if t.get("status") in ACTIVE_TRAIN_STATUSES),
                   trains[0] if trains else None)
    queue = [it for it in db.list_train_items(
        conn, status="queued", project_id=project_id or None, limit=500)]
    verifications = db.list_deploy_verifications(conn, limit=50)
    return {
        "ok": True,
        "enabled": bool(cfg.get("enabled", True)),
        "config": {
            "window_s": _cfg_float(cfg, "window_s", 900.0),
            "tick_s": _cfg_float(cfg, "tick_s", 60.0),
            "batch_size": _cfg_int(cfg, "batch_size", 5),
            "max_items_per_member_per_window": _cfg_int(
                cfg, "max_items_per_member_per_window", 5),
            "max_batch_units": _cfg_int(cfg, "max_batch_units", 5),
            "verification_checks": list(cfg.get("verification_checks") or []),
        },
        "slots": slots,
        "current": current,
        "queue": queue,
        "queue_len": len(queue),
        "trains": trains,
        "verifications": verifications,
        "last_verification_results": verifications[:10],
    }


def tick(conn, config: dict | None, *, now_ts: float | None = None,
         project_id: str = "") -> dict:
    """Monitor-thread hook: advance trains whose window/batch is due."""
    cfg = cfg_of(config)
    if not cfg.get("enabled", True):
        return {"ok": True, "skipped": True, "advanced": []}
    now_ts = time.time() if now_ts is None else float(now_ts)
    batch_size = max(1, _cfg_int(cfg, "batch_size", 5))
    trains = db.list_release_trains(conn, project_id=project_id or None,
                                    limit=50)
    advanced = []
    for tr in trains:
        if tr.get("status") not in ("queued", "deferred_capacity"):
            continue
        items = db.list_train_items(conn, train_id=tr["id"], status="queued")
        if not items:
            continue
        window_due = now_ts >= _parse_ts(tr.get("window_start") or
                                         tr.get("created_at"))
        if window_due or len(items) >= batch_size:
            res = advance(conn, config, namespace=tr["namespace"],
                          train_id=tr["id"], project_id=tr.get("project_id") or "",
                          now_ts=now_ts)
            advanced.append(res)
    return {"ok": True, "advanced": advanced}
