"""Pure-function intelligent work assignment scoring.

No DB access here: callers pass the team board, members, active runs, active
locks and tasks. Every suggestion is deterministic and explainable, combining:
  - load balance (fewer active runs / leases scores higher),
  - track affinity (member preferences vs track id/name),
  - dependency unblocking (blocked / next-move work scores higher),
  - continuity (prior owner of the track or handoff scores higher).
"""
from __future__ import annotations

import json
import re

WEIGHTS = {
    "affinity": 4.0,
    "load": 1.5,
    "unblock": 2.0,
    "continuity": 2.5,
    "lock_penalty": 6.0,
}

OPEN_STATUSES = ("pending", "blocked", "open", "todo")


def _tokens(text) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", str(text or "").lower())
            if len(w) > 2}


def member_affinities(member: dict) -> list[str]:
    raw = (member or {}).get("affinities")
    if raw is None:
        raw = (member or {}).get("affinities_json")
    if isinstance(raw, list):
        return [str(x).strip().lower() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw)
            if isinstance(val, list):
                return [str(x).strip().lower() for x in val if str(x).strip()]
        except Exception:
            return [s.strip().lower() for s in raw.split(",") if s.strip()]
    return []


def _affinity_score(member: dict, candidate: dict) -> tuple[float, list[str]]:
    affs = member_affinities(member)
    if not affs:
        return 0.0, []
    track_id = str(candidate.get("track_id") or "").strip().lower()
    track_name = str(candidate.get("track_name") or "").strip().lower()
    cand_tokens = _tokens(f"{track_id} {track_name}")
    matched = []
    full = False
    for a in affs:
        if a and (a == track_id or a == track_name):
            matched.append(a)
            full = True
            continue
        a_tokens = _tokens(a)
        overlap = a_tokens & cand_tokens
        if overlap and (a in cand_tokens or track_id in a or track_name in a
                        or len(overlap) >= 2):
            matched.append(a)
    if full:
        return 1.0, sorted(set(matched))
    if matched:
        return 0.6, sorted(set(matched))
    return 0.0, []


def _lock_covers_candidate(lock: dict, candidate: dict) -> bool:
    key = str(lock.get("resource_key") or "")
    cand_key = str(candidate.get("lock_key") or "")
    if cand_key and (key == cand_key or key.split(":", 1)[-1] == cand_key):
        return True
    branch = str(candidate.get("branch") or "")
    if branch and key == f"branch:{branch}":
        return True
    tid = str(candidate.get("track_id") or "")
    return bool(tid and tid in key)


def score_assignment(member: dict, candidate: dict, *, load: int = 0,
                     continuity: bool = False,
                     locks: list[dict] | None = None,
                     prior_owner: str | None = None) -> dict:
    """Score one (member, next-move) pair with an explainable breakdown."""
    person = (member or {}).get("person_id") or (member or {}).get("id") or ""
    aff_ratio, matched = _affinity_score(member, candidate)
    affinity_part = round(WEIGHTS["affinity"] * aff_ratio, 3)

    load_val = float(load or 0)
    load_part = round(-WEIGHTS["load"] * load_val, 3)

    blocked = (str(candidate.get("status") or "").lower() == "blocked"
               or bool(candidate.get("unblock"))
               or bool(candidate.get("unblocks")))
    unblock_part = WEIGHTS["unblock"] if blocked else 0.0

    candidate_owner = (candidate.get("owner_person_id")
                       or candidate.get("last_owner_person_id")
                       or prior_owner)
    is_continuity = bool(continuity or (candidate_owner and
                                        candidate_owner == person))
    continuity_part = WEIGHTS["continuity"] if is_continuity else 0.0

    lock_penalty = 0.0
    conflict = None
    for lk in locks or []:
        owner = lk.get("owner_person_id")
        if owner and owner != person and _lock_covers_candidate(lk, candidate):
            lock_penalty = -WEIGHTS["lock_penalty"]
            conflict = lk
            break

    total = (affinity_part + load_part + unblock_part + continuity_part
             + lock_penalty)
    reasons = []
    if matched:
        reasons.append(f"affinity({','.join(matched)})")
    if load_val:
        reasons.append(f"load({load_val:g})")
    if unblock_part:
        reasons.append("unblocks-dependency")
    if continuity_part:
        reasons.append("continuity")
    if conflict:
        reasons.append(f"locked-by:{conflict.get('owner_person_id')}")
    if not reasons:
        reasons.append("available")
    return {
        "score": round(total, 3),
        "reason": " + ".join(reasons),
        "components": {
            "affinity": affinity_part,
            "load": load_part,
            "unblock": unblock_part,
            "continuity": continuity_part,
            "lock_penalty": lock_penalty,
        },
        "lock_conflict": conflict,
    }


def collect_candidates(board: list[dict] | None,
                       tasks: list[dict] | None = None) -> list[dict]:
    """Derive candidate next moves from the board + open tasks."""
    out = []
    seen = set()

    def add(cand):
        key = (cand.get("track_id"), cand.get("task_id") or cand.get("title"))
        if key in seen:
            return
        seen.add(key)
        out.append(cand)

    for t in board or []:
        base = {"track_id": t.get("id"), "track_name": t.get("name") or "",
                "sub_track_id": None}
        for w in t.get("whats_next") or []:
            title = w.get("title") if isinstance(w, dict) else str(w)
            if str(title or "").strip():
                add({**base, "title": str(title).strip(),
                     "status": "suggested", "source": "whats_next"})
        for wo in t.get("working_on") or []:
            st = str(wo.get("status") or "pending").lower()
            if st in OPEN_STATUSES:
                add({**base, "title": wo.get("title") or "Next move",
                     "task_id": wo.get("id"), "status": st, "source": "task",
                     "owner_person_id": wo.get("person_id")})

    for task in tasks or []:
        st = str(task.get("status") or "").lower()
        if st not in OPEN_STATUSES:
            continue
        tr = next((t for t in (board or [])
                   if t.get("id") == task.get("track_id")), {})
        add({"track_id": task.get("track_id"),
             "track_name": tr.get("name") or "",
             "sub_track_id": task.get("sub_track_id"),
             "title": task.get("title") or "Next move",
             "task_id": task.get("id"), "status": st, "source": "task",
             "owner_person_id": task.get("person_id")})

    # Ensure every track has at least one move so an idle board still suggests.
    for t in board or []:
        if not any(c.get("track_id") == t.get("id") for c in out):
            add({"track_id": t.get("id"), "track_name": t.get("name") or "",
                 "sub_track_id": None,
                 "title": f"Advance {t.get('name') or t.get('id')}",
                 "status": "open", "source": "track"})
    return out


def suggest(board: list[dict], members: list[dict], runs: list[dict] | None = None,
            locks: list[dict] | None = None,
            tasks: list[dict] | None = None) -> list[dict]:
    """Ranked 'Suggested Next Move for <member>' across the team."""
    candidates = collect_candidates(board, tasks)
    runs = runs or []
    locks = locks or []

    load_by_member: dict[str, float] = {}
    history_tracks: dict[str, set] = {}
    for r in runs:
        pid = r.get("person_id")
        if pid and r.get("finished_at") is None:
            load_by_member[pid] = load_by_member.get(pid, 0.0) + 1.0
        if pid and r.get("track_id"):
            history_tracks.setdefault(pid, set()).add(r["track_id"])
    for lk in locks:
        pid = lk.get("owner_person_id")
        if pid:
            load_by_member[pid] = load_by_member.get(pid, 0.0) + 0.5
    for task in tasks or []:
        pid = task.get("person_id")
        if pid and task.get("track_id") and \
                str(task.get("status") or "").lower() not in ("failed",):
            history_tracks.setdefault(pid, set()).add(task["track_id"])

    ranked = []
    for m in members or []:
        pid = m.get("person_id") or m.get("id")
        if not pid:
            continue
        load = load_by_member.get(pid, 0.0)
        for cand in candidates:
            prior = cand.get("track_id") in history_tracks.get(pid, set())
            scored = score_assignment(m, cand, load=load, continuity=prior,
                                      locks=locks)
            if scored.get("lock_conflict"):
                continue  # skip work another member currently holds
            ranked.append({
                "suggested_person_id": pid,
                "member_id": pid,
                "display_name": m.get("display_name") or pid,
                "track_id": cand.get("track_id"),
                "track_name": cand.get("track_name") or "",
                "sub_track_id": cand.get("sub_track_id"),
                "task_id": cand.get("task_id"),
                "title": cand.get("title") or "Next move",
                "score": scored["score"],
                "reason": scored["reason"],
                "components": scored["components"],
                "status": "suggested",
            })
    ranked.sort(key=lambda s: (-s["score"], s["display_name"],
                               s["track_id"] or "", s["title"] or ""))
    return ranked


def top_move_per_member(suggestions: list[dict]) -> dict[str, dict]:
    """First (highest-ranked) suggestion for each member."""
    out: dict[str, dict] = {}
    for s in suggestions:
        pid = s.get("suggested_person_id")
        if pid and pid not in out:
            out[pid] = s
    return out
