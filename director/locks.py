"""Atomic, renewable, scoped resource leases for multi-member collaboration.

Leases are keyed by `kind:value` resource keys (branch / worktree / file /
env_roll). Acquisition runs inside a `BEGIN IMMEDIATE` SQLite transaction with
a unique `(project_id, resource_key)` index, so concurrent dispatches racing
for the same key have exactly one winner. Leases carry a TTL, can be renewed
via `renew` / `renew_many` heartbeats, and expire lazily on the next operation.
"""
from __future__ import annotations

import fnmatch
import re
import time

from . import db

KINDS = ("branch", "worktree", "file", "env_roll")
DEFAULT_TTL_S = 900
DEFAULT_ENV_ROLL_TTL_S = 600


def _iso(epoch: float) -> str:
    """Millisecond-precision UTC ISO timestamp for lease expiry/renewal."""
    secs = int(epoch)
    ms = int(round((float(epoch) - secs) * 1000))
    if ms >= 1000:
        secs += 1
        ms -= 1000
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(secs)) + f".{ms:03d}Z"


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
    val = key.split(":", 1)[1] if ":" in key else key
    val = val.strip().replace("\\", "/")
    while val.startswith("./"):
        val = val[2:]
    return val.rstrip("/") if val not in ("/", "") else val


def _glob_to_regex(pattern: str) -> re.Pattern:
    """Translate a gitignore-style glob (with ** / * / ?) into a regex."""
    p = pattern.strip().lstrip("/")
    out = ["^"]
    i = 0
    while i < len(p):
        c = p[i]
        if c == "*":
            if i + 1 < len(p) and p[i + 1] == "*":
                i += 2
                if i < len(p) and p[i] == "/":
                    out.append("(?:.*/)?")
                    i += 1
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    out.append("$")
    return re.compile("".join(out))


def _has_glob(s: str) -> bool:
    return any(ch in s for ch in "*?[")


def _file_patterns_overlap(a: str, b: str) -> bool:
    va, vb = _file_value(a), _file_value(b)
    if not va or not vb:
        return va == vb
    if va == vb:
        return True
    # Literal vs glob: glob match (supports ** and path separators).
    if _has_glob(va) and not _has_glob(vb):
        return bool(_glob_to_regex(va).match(vb)) or vb.startswith(va.rstrip("*/") + "/")
    if _has_glob(vb) and not _has_glob(va):
        return bool(_glob_to_regex(vb).match(va)) or va.startswith(vb.rstrip("*/") + "/")
    if _has_glob(va) and _has_glob(vb):
        # Conservative pattern-pattern overlap: compare static directory prefix
        # and best-effort fnmatch in both directions.
        if fnmatch.fnmatch(va, vb) or fnmatch.fnmatch(vb, va):
            return True
        pa = va.split("*", 1)[0].split("?", 1)[0]
        pb = vb.split("*", 1)[0].split("?", 1)[0]
        da = pa.rsplit("/", 1)[0] if "/" in pa else ""
        db_ = pb.rsplit("/", 1)[0] if "/" in pb else ""
        if da == db_ and (da or "/" not in va) and (db_ or "/" not in vb):
            return True
        if pa and pb and (pa.startswith(pb) or pb.startswith(pa)):
            # e.g. src/** vs src/*.py
            root = pa if len(pa) <= len(pb) else pb
            other = vb if root == pa else va
            if len(root) >= 2 and (root.endswith("/") or other.startswith(root)):
                return True
        return False
    # Both literals: equal, directory prefix, or one is a directory of other.
    if va.endswith("/") or vb.endswith("/"):
        a_dir = va if va.endswith("/") else va + "/"
        b_dir = vb if vb.endswith("/") else vb + "/"
        return a_dir.startswith(b_dir) or b_dir.startswith(a_dir)
    return va.startswith(vb + "/") or vb.startswith(va + "/")


def _worktrees_overlap(a: str, b: str) -> bool:
    va = _file_value(a).rstrip("/")
    vb = _file_value(b).rstrip("/")
    if not va or not vb:
        return va == vb
    return va == vb or va.startswith(vb + "/") or vb.startswith(va + "/")


def resources_conflict(kind_a: str, key_a: str, kind_b: str, key_b: str) -> bool:
    """Pure conflict predicate between two lock resources."""
    if key_a == key_b:
        return True
    if kind_a == "env_roll" and kind_b == "env_roll":
        return True  # singleton environment rollout lease
    if kind_a == "file" and kind_b == "file":
        return _file_patterns_overlap(key_a, key_b)
    if kind_a == "worktree" and kind_b == "worktree":
        return _worktrees_overlap(key_a, key_b)
    return False


class LockManager:
    """Acquire / renew / release / inspect atomic scoped resource leases."""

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

    def _begin(self) -> None:
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")

    def _tx_active(self, project_id):
        """Active rows inside an open transaction (expired rows purged)."""
        now_ts = _iso(self._now_epoch())
        self.conn.execute("DELETE FROM locks WHERE expires_at <= ?", (now_ts,))
        if project_id == "__all__":
            rows = self.conn.execute(
                "SELECT * FROM locks ORDER BY acquired_at, id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM locks WHERE project_id=? "
                "ORDER BY acquired_at, id", (project_id or "",)).fetchall()
        return [dict(r) for r in rows]

    def _normalize_keys(self, resource_keys) -> list[tuple[str, str]]:
        keys = []
        for item in resource_keys or []:
            if isinstance(item, (tuple, list)) and len(item) == 2:
                keys.append(parse_resource(item[1], item[0]))
            else:
                keys.append(parse_resource(item))
        return keys

    # --- introspection --------------------------------------------------
    def active(self, project_id="__all__") -> list[dict]:
        return db.active_locks(self.conn, project_id)

    def held_by(self, resource_key: str, project_id=None) -> dict | None:
        return db.get_active_lock(self.conn, resource_key, project_id)

    def conflicts(self, owner_person_id: str, resource_keys,
                  *, project_id=None) -> list[dict]:
        """Return active locks that collide with the requester's resources."""
        keys = self._normalize_keys(resource_keys)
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
                if (lk["kind"] == "env_roll" and kind == "env_roll"
                        and lk["owner_person_id"] == owner_person_id
                        and same_key):
                    continue
                out.append(lk)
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
                project_id=None, run_id=None) -> dict:
        owner = (owner_person_id or "").strip()
        if not owner:
            raise ValueError("owner_person_id is required")
        res = self.acquire_many(owner, [(kind or "", resource_key)], kind=kind,
                                task_id=task_id, ttl_s=ttl_s,
                                project_id=project_id, run_id=run_id,
                                _single_raw=True)
        return res

    def acquire_many(self, owner_person_id: str, resource_keys, *,
                     kind: str | None = None, task_id=None, ttl_s=None,
                     project_id=None, run_id=None,
                     _single_raw: bool = False) -> dict:
        owner = (owner_person_id or "").strip()
        if not owner:
            raise ValueError("owner_person_id is required")
        if _single_raw:
            # acquire() passed a raw key that may already include its prefix.
            key_arg = resource_keys[0][1] if resource_keys else ""
            item = (kind or "").strip()
            if item and ":" in (key_arg or "") and key_arg.split(":", 1)[0] in KINDS:
                pairs = [parse_resource(key_arg)]
            else:
                pairs = [parse_resource(key_arg, item or None)]
        else:
            pairs = self._normalize_keys(resource_keys)
        if not pairs:
            return {"ok": True, "acquired": True, "renewed": False,
                    "locks": [], "lock": None}
        proj = self._project(project_id)
        now_epoch = self._now_epoch()
        now_ts = _iso(now_epoch)
        try:
            self._begin()
            rows = self._tx_active(proj)
            acquired_rows = []
            all_renewed = True
            for kind_, key in pairs:
                expires = _iso(now_epoch + max(self._ttl_for(kind_, ttl_s), 0.0))
                conflict = None
                renewed = None
                for lk in rows:
                    same_key = lk["resource_key"] == key
                    if same_key and lk["owner_person_id"] == owner:
                        renewed = lk
                        break
                    if resources_conflict(kind_, key, lk["kind"],
                                          lk["resource_key"]):
                        conflict = lk
                        break
                if conflict is not None:
                    self.conn.rollback()
                    return {
                        "ok": False, "blocked": True, "code": "lock_held",
                        "reason": self._reason_for(owner, conflict),
                        "held_by": conflict["owner_person_id"], "lock": conflict,
                        "conflicts": [conflict],
                    }
                if renewed is not None:
                    self.conn.execute(
                        "UPDATE locks SET expires_at=?, renewed_at=?, "
                        "task_id=COALESCE(?, task_id), "
                        "run_id=COALESCE(?, run_id) WHERE id=?",
                        (expires, now_ts, task_id, run_id, renewed["id"]))
                    row = dict(self.conn.execute(
                        "SELECT * FROM locks WHERE id=?",
                        (renewed["id"],)).fetchone())
                    # Update in-memory list so later keys see new expiry.
                    for idx, lk in enumerate(rows):
                        if lk["id"] == renewed["id"]:
                            rows[idx] = row
                    acquired_rows.append(row)
                else:
                    try:
                        cur = self.conn.execute(
                            "INSERT INTO locks(resource_key,kind,owner_person_id,"
                            "task_id,run_id,project_id,acquired_at,expires_at,"
                            "renewed_at) VALUES(?,?,?,?,?,?,?,?,?)",
                            (key, kind_, owner, task_id, run_id, proj or "",
                             now_ts, expires, now_ts))
                    except Exception as exc:  # unique index race fallback
                        self.conn.rollback()
                        lk = db.get_active_lock(self.conn, key, proj)
                        if lk and lk["owner_person_id"] == owner:
                            return {"ok": True, "acquired": True,
                                    "renewed": True, "lock": lk, **lk,
                                    "locks": [lk]}
                        return {"ok": False, "blocked": True,
                                "code": "lock_held",
                                "reason": (f"lock held: {key} is held by "
                                           f"{(lk or {}).get('owner_person_id', 'unknown')}"),
                                "held_by": (lk or {}).get("owner_person_id"),
                                "lock": lk, "conflicts": [lk] if lk else []}
                    row = dict(self.conn.execute(
                        "SELECT * FROM locks WHERE id=?", (cur.lastrowid,)).fetchone())
                    rows.append(row)
                    acquired_rows.append(row)
                    all_renewed = False
            self.conn.commit()
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass
            raise
        if _single_raw:
            if not acquired_rows:
                return {"ok": True, "acquired": True, "renewed": False,
                        "locks": [], "lock": None}
            row = acquired_rows[0]
            return {"ok": True, "acquired": True, "renewed": all_renewed,
                    "lock": row, **row, "locks": acquired_rows}
        return {"ok": True, "locks": acquired_rows,
                "renewed": all_renewed}

    def renew(self, owner_person_id: str, resource_key: str, *,
              ttl_s=None, project_id=None) -> dict:
        kind, key = parse_resource(resource_key)
        proj = self._project(project_id)
        now_epoch = self._now_epoch()
        try:
            self._begin()
            rows = self._tx_active(proj)
            lk = next((r for r in rows if r["resource_key"] == key), None)
            if lk is None:
                self.conn.rollback()
                return {"ok": False, "code": "not_found",
                        "reason": f"no active lock on {key}"}
            if lk["owner_person_id"] != owner_person_id:
                self.conn.rollback()
                return {"ok": False, "blocked": True, "code": "lock_held",
                        "reason": self._reason_for(owner_person_id, lk),
                        "held_by": lk["owner_person_id"], "lock": lk}
            expires = _iso(now_epoch + max(self._ttl_for(kind, ttl_s), 0.0))
            self.conn.execute(
                "UPDATE locks SET expires_at=?, renewed_at=? WHERE id=?",
                (expires, _iso(now_epoch), lk["id"]))
            row = dict(self.conn.execute("SELECT * FROM locks WHERE id=?",
                                         (lk["id"],)).fetchone())
            self.conn.commit()
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass
            raise
        return {"ok": True, "renewed": True, "lock": row}

    def renew_many(self, owner_person_id: str | None = None, *,
                   run_id: str | None = None, task_id: str | None = None,
                   ttl_s=None, project_id="__all__") -> dict:
        """Heartbeat renewal for every lease owned by a run/task/owner."""
        now_epoch = self._now_epoch()
        now_ts = _iso(now_epoch)
        try:
            self._begin()
            rows = self._tx_active(self._project(project_id)
                                   if project_id != "__all__" else "__all__")
            renewed = []
            for lk in rows:
                if owner_person_id and lk["owner_person_id"] != owner_person_id:
                    continue
                if run_id is not None:
                    lr = lk.get("run_id") or ""
                    if lr and lr != run_id:
                        continue
                    if not lr and not owner_person_id:
                        continue
                if task_id is not None:
                    lt = lk.get("task_id") or ""
                    if lt and lt != task_id:
                        continue
                    if not lt and not owner_person_id:
                        continue
                if run_id is None and task_id is None and not owner_person_id:
                    continue
                expires = _iso(now_epoch + max(self._ttl_for(lk["kind"], ttl_s), 0.0))
                self.conn.execute(
                    "UPDATE locks SET expires_at=?, renewed_at=? WHERE id=?",
                    (expires, now_ts, lk["id"]))
                row = dict(self.conn.execute(
                    "SELECT * FROM locks WHERE id=?", (lk["id"],)).fetchone())
                renewed.append(row)
            self.conn.commit()
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass
            raise
        return {"ok": True, "renewed": len(renewed), "locks": renewed,
                "lock": renewed[0] if renewed else None}

    def heartbeat(self, owner_person_id: str | None = None, *,
                  run_id: str | None = None, task_id: str | None = None,
                  ttl_s=None, project_id="__all__") -> dict:
        """Heartbeat alias: renew all leases bound to a live run/task/owner."""
        return self.renew_many(owner_person_id, run_id=run_id, task_id=task_id,
                               ttl_s=ttl_s, project_id=project_id)

    def release(self, owner_person_id: str | None, resource_key: str, *,
                force: bool = False, project_id=None) -> dict:
        kind, key = parse_resource(resource_key)
        proj = self._project(project_id)
        now_iso = _iso(self._now_epoch())
        try:
            self._begin()
            self.conn.execute("DELETE FROM locks WHERE expires_at <= ?", (now_iso,))
            row = self.conn.execute(
                "SELECT * FROM locks WHERE resource_key=? AND project_id=?",
                (key, proj)).fetchone()
            if row is None:
                self.conn.rollback()
                return {"ok": False, "code": "not_found",
                        "reason": f"no active lock on {key}", "released": 0}
            lk = dict(row)
            if not force and lk["owner_person_id"] != owner_person_id:
                self.conn.rollback()
                return {"ok": False, "blocked": True, "code": "forbidden",
                        "reason": f"lock {key} is owned by {lk['owner_person_id']}",
                        "held_by": lk["owner_person_id"], "lock": lk,
                        "released": 0}
            if force or owner_person_id is None:
                cur = self.conn.execute("DELETE FROM locks WHERE id=?",
                                        (lk["id"],))
            else:
                cur = self.conn.execute(
                    "DELETE FROM locks WHERE id=? AND owner_person_id=?",
                    (lk["id"], owner_person_id))
            self.conn.commit()
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass
            raise
        return {"ok": True, "released": cur.rowcount, "resource_key": key,
                "lock": lk}

    def release_many(self, owner_person_id: str | None, resource_keys, *,
                     force: bool = False, project_id=None) -> dict:
        released = 0
        for item in resource_keys or []:
            key = item[1] if isinstance(item, (tuple, list)) and len(item) == 2 else item
            res = self.release(owner_person_id, key, force=force,
                               project_id=project_id)
            released += int(res.get("released") or 0)
        return {"ok": True, "released": released}

    def release_for_task(self, task_id, *, run_id=None, project_id="__all__") -> int:
        n = db.release_locks_for(self.conn, task_id=task_id, project_id=project_id)
        if run_id:
            n += db.release_locks_for(self.conn, run_id=run_id,
                                      project_id=project_id)
        return n


def resource_for_branch(branch: str) -> str:
    return f"branch:{(branch or '').strip()}"


def resource_for_worktree(path: str) -> str:
    return f"worktree:{(path or '').strip()}"


def resource_for_file(pattern: str) -> str:
    return f"file:{(pattern or '').strip()}"


def resource_for_env_roll(env: str = "default") -> str:
    return f"env_roll:{(env or 'default').strip()}"
