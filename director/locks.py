"""Advisory resource locks for multi-member collaboration.

Leases are keyed by `kind:value` resource keys (branch / worktree / file /
env_roll). `env_roll` is a singleton lease: at most one active rollout lease
exists per project, so two members can never roll an environment at once or
edit the same branch/worktree concurrently. Expired leases auto-release on
the next operation, so a crashed laptop cannot pin a resource forever.
"""
from __future__ import annotations

import fnmatch
import time
from datetime import datetime, timezone

from . import db

KINDS = ("branch", "worktree", "file", "env_roll")
DEFAULT_TTL_S = 900
DEFAULT_ENV_ROLL_TTL_S = 600


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def parse_resource(resource_key: str, kind: str | None = None) -> tuple[str, str]:
    """Return (kind, normalized_key) from a resource key or (value, kind)."""
    key = (resource_key or "").strip()
    if not key:
        raise ValueError("resource_key is required")
    if ":" in key:
        prefix, rest = key.split(":", 1)
        if prefix in KINDS:
            return prefix, f"{prefix}:{rest.strip()}"
    k = (kind or "branch").strip()
    if k not in KINDS:
        raise ValueError(f"unknown lock kind: {k}")
    return k, f"{k}:{key}"


def _file_value(key: str) -> str:
    return key.split(":", 1)[1] if ":" in key else key


def _file_patterns_overlap(a: str, b: str) -> bool:
    va, vb = _file_value(a), _file_value(b)
    return (va == vb or fnmatch.fnmatch(va, vb) or fnmatch.fnmatch(vb, va))


def resources_conflict(kind_a: str, key_a: str, kind_b: str, key_b: str) -> bool:
    """Pure conflict predicate between two lock resources."""
    if key_a == key_b:
        return True
    if kind_a == "env_roll" and kind_b == "env_roll":
        return True  # singleton environment rollout lease
    if kind_a == "file" and kind_b == "file":
        return _file_patterns_overlap(key_a, key_b)
    return False


class LockManager:
    """Acquire / renew / release / inspect advisory resource leases."""

    def __init__(self, conn, *, default_ttl_s: float = DEFAULT_TTL_S,
                 env_roll_ttl_s: float = DEFAULT_ENV_ROLL_TTL_S):
        self.conn = conn
        self.default_ttl_s = float(default_ttl_s or DEFAULT_TTL_S)
        self.env_roll_ttl_s = float(env_roll_ttl_s or DEFAULT_ENV_ROLL_TTL_S)
        self._now_epoch = time.time

    # --- helpers --------------------------------------------------------
    def _project(self, project_id) -> str:
        return project_id or ""

    def _ttl_for(self, kind: str, ttl_s) -> float:
        if ttl_s is not None:
            return float(ttl_s)
        return self.env_roll_ttl_s if kind == "env_roll" else self.default_ttl_s

    def _reason_for(self, requester: str, existing: dict) -> str:
        holder = existing.get("owner_person_id") or "unknown"
        if existing.get("kind") == "env_roll" and requester != holder:
            return (f"lock held: environment rollout lease is held by {holder} "
                    f"({existing.get('resource_key')})")
        if existing.get("kind") == "env_roll":
            return (f"lock held: singleton environment rollout lease is already "
                    f"held on {existing.get('resource_key')}")
        return (f"lock held: {existing.get('resource_key')} is held by {holder}")

    # --- introspection --------------------------------------------------
    def active(self, project_id="__all__") -> list[dict]:
        return db.active_locks(self.conn, project_id)

    def held_by(self, resource_key: str, project_id=None) -> dict | None:
        return db.get_active_lock(self.conn, resource_key, project_id)

    def conflicts(self, owner_person_id: str, resource_keys,
                  *, project_id=None) -> list[dict]:
        """Return active locks that collide with the requester's resources."""
        keys = []
        for item in resource_keys or []:
            if isinstance(item, (tuple, list)) and len(item) == 2:
                keys.append(parse_resource(item[1], item[0]))
            else:
                keys.append(parse_resource(item))
        existing = db.active_locks(self.conn, self._project(project_id))
        out = []
        for kind, key in keys:
            for lk in existing:
                same_key = lk["resource_key"] == key
                conflict = resources_conflict(kind, key, lk["kind"],
                                              lk["resource_key"])
                if not conflict:
                    continue
                if same_key and lk["owner_person_id"] == owner_person_id:
                    continue  # same owner re-acquire renews
                if lk["kind"] == "env_roll" and kind == "env_roll" and \
                        lk["owner_person_id"] == owner_person_id and same_key:
                    continue
                out.append(lk)
        # de-dupe by lock id
        seen, uniq = set(), []
        for lk in out:
            k = lk.get("id", lk.get("resource_key"))
            if k not in seen:
                seen.add(k)
                uniq.append(lk)
        return uniq

    # --- mutations ------------------------------------------------------
    def acquire(self, owner_person_id: str, resource_key: str, *,
                kind: str | None = None, task_id=None, ttl_s=None,
                project_id=None) -> dict:
        owner = (owner_person_id or "").strip()
        if not owner:
            raise ValueError("owner_person_id is required")
        kind, key = parse_resource(resource_key, kind)
        proj = self._project(project_id)
        now_epoch = self._now_epoch()
        now_ts = _iso(now_epoch)
        expires = _iso(now_epoch + max(self._ttl_for(kind, ttl_s), 0.0))
        db.expire_locks(self.conn, now_ts)

        existing = db.active_locks(self.conn, proj)
        for lk in existing:
            same_key = lk["resource_key"] == key
            if same_key and lk["owner_person_id"] == owner:
                # Renew the existing lease for the same owner.
                db.renew_lock(self.conn, key, owner, expires_at=expires,
                              project_id=proj, acquired_at=lk["acquired_at"],
                              task_id=task_id)
                row = db.get_active_lock(self.conn, key, proj) or lk
                return {"ok": True, "acquired": True, "renewed": True,
                        "lock": row, **row}
            if resources_conflict(kind, key, lk["kind"], lk["resource_key"]):
                return {
                    "ok": False, "blocked": True, "code": "lock_held",
                    "reason": self._reason_for(owner, lk),
                    "held_by": lk["owner_person_id"], "lock": lk,
                    "conflicts": [lk],
                }

        row = db.insert_lock(
            self.conn, resource_key=key, kind=kind, owner_person_id=owner,
            task_id=task_id, project_id=proj, acquired_at=now_ts,
            expires_at=expires)
        return {"ok": True, "acquired": True, "renewed": False,
                "lock": row, **row}

    def acquire_many(self, owner_person_id: str, resource_keys, *,
                     task_id=None, ttl_s=None, project_id=None) -> dict:
        conflicts = self.conflicts(owner_person_id, resource_keys,
                                   project_id=project_id)
        if conflicts:
            first = conflicts[0]
            return {
                "ok": False, "blocked": True, "code": "lock_held",
                "reason": self._reason_for(owner_person_id, first),
                "held_by": first["owner_person_id"], "lock": first,
                "conflicts": conflicts,
            }
        locks = []
        for key in resource_keys or []:
            res = self.acquire(owner_person_id, key, task_id=task_id,
                               ttl_s=ttl_s, project_id=project_id)
            if not res.get("ok"):
                return res
            locks.append(res["lock"])
        return {"ok": True, "locks": locks}

    def renew(self, owner_person_id: str, resource_key: str, *,
              ttl_s=None, project_id=None) -> dict:
        kind, key = parse_resource(resource_key)
        proj = self._project(project_id)
        now_epoch = self._now_epoch()
        db.expire_locks(self.conn, _iso(now_epoch))
        lk = db.get_active_lock(self.conn, key, proj)
        if lk is None:
            return {"ok": False, "code": "not_found",
                    "reason": f"no active lock on {key}"}
        if lk["owner_person_id"] != owner_person_id:
            return {"ok": False, "blocked": True, "code": "lock_held",
                    "reason": self._reason_for(owner_person_id, lk),
                    "held_by": lk["owner_person_id"], "lock": lk}
        expires = _iso(now_epoch + max(self._ttl_for(kind, ttl_s), 0.0))
        db.renew_lock(self.conn, key, owner_person_id, expires_at=expires,
                      project_id=proj, acquired_at=lk["acquired_at"])
        return {"ok": True, "renewed": True,
                "lock": db.get_active_lock(self.conn, key, proj)}

    def release(self, owner_person_id: str | None, resource_key: str, *,
                force: bool = False, project_id=None) -> dict:
        kind, key = parse_resource(resource_key)
        proj = self._project(project_id)
        db.expire_locks(self.conn, _iso(self._now_epoch()))
        lk = db.get_active_lock(self.conn, key, proj)
        if lk is None:
            return {"ok": False, "code": "not_found",
                    "reason": f"no active lock on {key}", "released": 0}
        if not force and lk["owner_person_id"] != owner_person_id:
            return {"ok": False, "blocked": True, "code": "forbidden",
                    "reason": f"lock {key} is owned by {lk['owner_person_id']}",
                    "held_by": lk["owner_person_id"], "lock": lk,
                    "released": 0}
        n = db.release_lock(self.conn, key, owner_person_id=owner_person_id,
                            project_id=proj, force=force)
        return {"ok": True, "released": n, "resource_key": key, "lock": lk}


def resource_for_branch(branch: str) -> str:
    return f"branch:{(branch or '').strip()}"


def resource_for_worktree(path: str) -> str:
    return f"worktree:{(path or '').strip()}"


def resource_for_file(pattern: str) -> str:
    return f"file:{(pattern or '').strip()}"


def resource_for_env_roll(env: str = "default") -> str:
    return f"env_roll:{(env or 'default').strip()}"
