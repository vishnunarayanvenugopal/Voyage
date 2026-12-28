"""Lightweight periodic agent monitor & auto-kicker (100% generic).

All thresholds, model aliases, runner ids and match patterns come from the
`monitor` section of config/program.yaml. The scanner is deterministic over
agent_runs / agent_events / tasks; an optional lightweight runner diagnosis is
used only in live mode for active-run anomalies.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone

from . import db, notify, train
from .runners import _resolve_model
from .telemetry import heartbeat_age_s

_LIFECYCLE_KINDS = {"start", "finish", "phase", "kill", "reroute", "monitor_kick"}
_ERROR_HINT = re.compile(
    r"(?i)error|fail|exception|traceback|denied|unauthor|forbidden|timeout|"
    r"timed out|refused|blocked|stall|stuck|abort|panic|fatal")


def _match_any(patterns, text):
    """Return the first pattern matching text (case-insensitive literal/regex)."""
    hay = str(text or "")
    low = hay.lower()
    for pat in patterns or []:
        p = str(pat)
        if not p:
            continue
        if p.lower() in low:
            return p
        try:
            if re.search(p, hay, re.IGNORECASE):
                return p
        except re.error:
            pass
    return None


def _norm_line(line) -> str:
    return " ".join(str(line or "").split()).lower()


def _cfg_float(cfg, key, default=0.0):
    raw = (cfg or {}).get(key)
    if raw in (None, ""):
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _parse_ts(value):
    """Parse an ISO-8601 UTC timestamp (or numeric epoch) into epoch seconds."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def _age_s(value, now_ts):
    ts = _parse_ts(value)
    if ts is None:
        return None
    return max(0.0, float(now_ts) - ts)


def _fmt_elapsed(seconds) -> str:
    secs = max(0, int(float(seconds or 0)))
    if secs >= 3600:
        return f"{secs // 3600}h {(secs % 3600) // 60}m"
    if secs >= 60:
        return f"{secs // 60}m {secs % 60}s"
    return f"{secs}s"


class AgentMonitor:
    """Scans for stuck/looping/premature/blocked work and kicks it forward."""

    def __init__(self, harness, cfg=None):
        self.h = harness
        self.cfg = dict(cfg or {})
        self.enabled = bool(self.cfg.get("enabled", False))
        self.interval_s = float(self.cfg.get("interval_s") or 0)
        self.runner = self.cfg.get("runner") or ""
        self.model_alias = self.cfg.get("model_alias") or ""
        raw_max = self.cfg.get("max_run_s")
        self.max_run_s = float(raw_max) if raw_max is not None else None
        raw_silent = self.cfg.get("silent_hang_s")
        self.silent_hang_s = float(raw_silent) if raw_silent is not None else None
        self.loop_repeat_threshold = int(self.cfg.get("loop_repeat_threshold") or 0)
        self.max_kicks_per_task = int(self.cfg.get("max_kicks_per_task") or 0)
        team_cfg = ((getattr(harness, "config", {}) or {}).get("team") or {})
        try:
            self.max_continuations = int(
                self.cfg.get("max_continuations")
                or team_cfg.get("max_continuations") or 3)
        except (TypeError, ValueError):
            self.max_continuations = 3
        if self.max_continuations <= 0:
            self.max_continuations = 3
        raw_conc = self.cfg.get("max_concurrent_workers")
        try:
            self.max_concurrent_workers = (
                int(raw_conc) if raw_conc not in (None, "") else 2)
        except (TypeError, ValueError):
            self.max_concurrent_workers = 2
        if self.max_concurrent_workers < 0:
            self.max_concurrent_workers = 2
        # In test mode (no live execution), disable the concurrency guard
        # so that tests can verify kick behavior without being throttled
        if os.environ.get("CAPTAIN_DISABLE_LIVE"):
            self.max_concurrent_workers = 0
        self.orphan_patterns = list(self.cfg.get("orphan_patterns") or [])
        self.unmet_target_patterns = list(self.cfg.get("unmet_target_patterns") or [])
        self.max_load_per_cpu = _cfg_float(self.cfg, "max_load_per_cpu", 0.0)
        self.max_kick_age_s = _cfg_float(self.cfg, "max_kick_age_s", 0.0)
        self.orphan_grace_s = _cfg_float(self.cfg, "orphan_grace_s", 15.0)
        self.milestone_pulse_s = _cfg_float(self.cfg, "milestone_pulse_s", 0.0)
        self.quota_cooldown_s = _cfg_float(self.cfg, "quota_cooldown_s", 1800.0)
        self.quota_patterns = list(self.cfg.get("quota_patterns") or [])
        # runner_id -> cooldown_until epoch seconds (quota circuit-breaker)
        self.runner_cooldowns: dict[str, float] = {}
        # run_id -> last milestone pulse epoch seconds
        self._last_pulse_ts: dict[str, float] = {}
        self.last_tick = None
        self.total_kicks = 0
        self.recent_actions = deque(maxlen=50)
        self._stop = threading.Event()
        self._thread = None
        self._thread_lock = threading.Lock()
        self._tick_lock = threading.Lock()
        # idle/stall alerts: track last-seen state to notify once per state change
        self._idle_alerted: set[str] = set()   # track_ids currently alerted idle
        self._stall_alerted: set[str] = set()  # task_ids currently alerted stalled
        # concurrency guard bookkeeping for the current tick
        self._tick_active = False
        self._tick_initial_live = 0
        self._tick_kicks = 0

    # ---- lifecycle / status -------------------------------------------
    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "interval_s": self.interval_s,
            "last_tick": self.last_tick,
            "total_kicks": self.total_kicks,
            "recent_actions": list(self.recent_actions),
            "runner": self.runner,
            "model_alias": self.model_alias,
            "max_run_s": self.max_run_s,
            "silent_hang_s": self.silent_hang_s,
            "loop_repeat_threshold": self.loop_repeat_threshold,
            "max_kicks_per_task": self.max_kicks_per_task,
            "max_continuations": self.max_continuations,
            "max_concurrent_workers": self.max_concurrent_workers,
            "orphan_patterns": list(self.orphan_patterns),
            "unmet_target_patterns": list(self.unmet_target_patterns),
            "max_load_per_cpu": self.max_load_per_cpu,
            "max_kick_age_s": self.max_kick_age_s,
            "orphan_grace_s": self.orphan_grace_s,
            "milestone_pulse_s": self.milestone_pulse_s,
            "quota_cooldown_s": self.quota_cooldown_s,
            "quota_patterns": list(self.quota_patterns),
            "load_paused": self._load_paused(),
            "runner_cooldowns": self._active_cooldowns(),
            "running": bool(self._thread and self._thread.is_alive()),
        }

    def toggle(self, enabled: bool) -> dict:
        self.enabled = bool(enabled)
        out = {"ok": True}
        out.update(self.status())
        return out

    def start(self) -> None:
        with self._thread_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="director-monitor", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        th = self._thread
        if th and th.is_alive():
            th.join(timeout=timeout)

    def _loop(self) -> None:
        while not self._stop.is_set():
            wait_s = self.interval_s if self.interval_s > 0 else 1.0
            if self._stop.wait(wait_s):
                break
            if not self.enabled:
                continue
            try:
                self.tick()
            except Exception:
                pass

    # ---- deterministic scanners ---------------------------------------
    def _latest_handoff(self, c, task_id):
        if not task_id:
            return None
        row = c.execute(
            "SELECT * FROM handoffs WHERE task_id=? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
        return dict(row) if row else None

    def _latest_run(self, c, task_id):
        if not task_id:
            return None
        row = c.execute(
            "SELECT * FROM agent_runs WHERE task_id=? "
            "ORDER BY COALESCE(finished_at, heartbeat_at, started_at) DESC, "
            "rowid DESC LIMIT 1", (task_id,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _is_kick_task(task) -> bool:
        """True when the task is itself a monitor-kick follow-up."""
        if not task:
            return False
        blob = " ".join(str(task.get(k) or "") for k in ("title", "intent"))
        return "[MONITOR-KICK" in blob.upper()

    def _goal_can_continue(self, task) -> bool:
        """Bounded segment continuation for durable goal-linked tasks.

        Legacy non-goal kick tasks keep the 1-hop ban; goal-linked tasks may
        continue up to ``min(goal.max_continuations, monitor.max_continuations)``
        segments, after which the goal is escalated (never silently dropped).
        """
        goal_id = (task or {}).get("goal_id")
        if not goal_id:
            return False
        with self.h.conn() as c:
            goal = db.get_goal(c, goal_id)
            if not goal or goal.get("status") not in (
                    "active", "verifying", "done"):
                return False
            try:
                goal_limit = int(goal.get("max_continuations")
                                 or self.max_continuations)
            except (TypeError, ValueError):
                goal_limit = self.max_continuations
            limit = max(1, min(goal_limit, self.max_continuations))
            used = db.count_goal_continuations(c, goal_id)
            if used >= limit:
                db.create_escalation(
                    c, goal_id=goal_id, task_id=task.get("id"), kind="budget",
                    question=(f"continuation cap reached ({used}/{limit}) for "
                              f"goal {goal.get('title') or goal_id}"))
                db.update_goal(c, goal_id, status="escalated")
                return False
            if goal.get("status") == "done":
                db.update_goal(c, goal_id, status="active")
            return True

    def _goal_scope(self, task) -> tuple[list[str], str, str, int]:
        files = []
        try:
            files = self.h._normalize_files(None, (task or {}).get("scope_json"))
        except Exception:
            files = []
        branch = str((task or {}).get("branch") or "")
        namespace = str((task or {}).get("namespace") or "")
        seg = int((task or {}).get("segment_index") or 0)
        return files, branch, namespace, seg

    def _is_protected(self, task, handoff=None) -> bool:
        """Never auto-kick gated work ([MAIN-GATE] / requires_gate=True)."""
        if not task:
            return False
        if task.get("requires_gate"):
            return True
        blob = " ".join(str(task.get(k) or "") for k in
                        ("title", "intent", "whats_done", "whats_next"))
        if "[MAIN-GATE]" in blob.upper():
            return True
        if handoff is None and task.get("id"):
            with self.h.conn() as c:
                handoff = self._latest_handoff(c, task.get("id"))
        if handoff:
            if str(handoff.get("gate_kind") or "").strip():
                return True
            summary = str(handoff.get("summary") or "")
            if "[MAIN-GATE]" in summary.upper():
                return True
            if "gate required" in summary.lower():
                return True
        return False

    def _is_error_line(self, line: str, kind: str) -> bool:
        if kind in ("error", "stall"):
            return True
        if _ERROR_HINT.search(line):
            return True
        pol = (getattr(self.h, "config", {}) or {}).get("policy") or {}
        for pat in (pol.get("stall_patterns") or {}).values():
            try:
                if re.search(str(pat), line, re.IGNORECASE):
                    return True
            except re.error:
                pass
        return False

    def _loop_line(self, c, run_id):
        if self.loop_repeat_threshold <= 0:
            return None
        rows = c.execute(
            "SELECT kind, line FROM agent_events WHERE run_id=? "
            "ORDER BY id DESC LIMIT 200", (run_id,)).fetchall()
        counts: dict[str, int] = {}
        for r in rows:
            kind = str(r["kind"] or "")
            if kind in _LIFECYCLE_KINDS:
                continue
            line = _norm_line(r["line"])
            if not line or line.startswith("phase ->"):
                continue
            if not self._is_error_line(line, kind):
                continue
            counts[line] = counts.get(line, 0) + 1
        for line, count in counts.items():
            if count >= self.loop_repeat_threshold:
                return line, count
        return None

    def _scan_active_run(self, c, run, now_ts):
        run_id = run.get("run_id")
        loop = self._loop_line(c, run_id)
        if loop:
            line, count = loop
            return {
                "type": "loop",
                "kill": True,
                "live": True,
                "detail": (f"looping on repeated error line '{line[:120]}' "
                           f"x{count} (threshold={self.loop_repeat_threshold})"),
            }
        last_line = str(run.get("last_line") or "")
        orphan = _match_any(self.orphan_patterns, last_line)
        if orphan:
            return {
                "type": "orphan",
                "kill": True,
                "live": True,
                "detail": (f"orphan run last_line matches '{orphan}': "
                           f"{last_line[:140]}"),
            }
        idle = heartbeat_age_s(run.get("heartbeat_at") or run.get("started_at"),
                               now_ts=now_ts)
        if (self.silent_hang_s is not None and idle is not None
                and idle > self.silent_hang_s):
            return {
                "type": "silent_hang",
                "kill": True,
                "live": True,
                "detail": (f"silent hang: no heartbeat for {idle:.0f}s "
                           f"(threshold={self.silent_hang_s:.0f}s)"),
            }
        elapsed = heartbeat_age_s(run.get("started_at"), now_ts=now_ts) or 0.0
        duration = max(elapsed, float(run.get("duration_s") or 0.0))
        if self.max_run_s is not None and duration > self.max_run_s:
            return {
                "type": "too_long",
                "kill": True,
                "live": True,
                "detail": (f"run too long: {duration:.0f}s "
                           f"(max_run_s={self.max_run_s:.0f})"),
            }
        return None

    def _blocked_reason(self, task, handoff, run) -> str:
        parts = []
        if run and run.get("stall_reason"):
            parts.append(f"stall={run['stall_reason']}")
        if handoff:
            if handoff.get("status"):
                parts.append(f"handoff status={handoff['status']}")
            summary = " ".join(str(handoff.get("summary") or "").split())
            if summary:
                parts.append(summary[:180])
        for key in ("whats_done", "whats_next"):
            val = " ".join(str(task.get(key) or "").split())
            if val:
                parts.append(val[:140])
        return "; ".join(parts) or "status=blocked"

    def _diagnose(self, anomaly, task) -> str:
        base = f"Monitor kick [{anomaly.get('type')}]: {anomaly.get('detail')}. "
        base += "Close the exact gap and finish with a concise handoff."
        llm = self._maybe_llm_diagnosis(base, anomaly)
        return llm or base

    def _recent_error_lines(self, c, run_id=None, task_id=None, limit=5):
        """Latest distinct error-ish human lines from agent_events."""
        rows = []
        if run_id:
            rows = c.execute(
                "SELECT kind, line FROM agent_events WHERE run_id=? "
                "ORDER BY id DESC LIMIT 200", (run_id,)).fetchall()
        if not rows and task_id:
            row = c.execute(
                "SELECT run_id FROM agent_runs WHERE task_id=? "
                "ORDER BY COALESCE(finished_at, started_at) DESC, rowid DESC "
                "LIMIT 1", (task_id,)).fetchone()
            if row and row["run_id"]:
                rows = c.execute(
                    "SELECT kind, line FROM agent_events WHERE run_id=? "
                    "ORDER BY id DESC LIMIT 200", (row["run_id"],)).fetchall()
        out: list[str] = []
        for row in rows:
            kind = str(row["kind"] or "")
            if kind in _LIFECYCLE_KINDS:
                continue
            line = " ".join(str(row["line"] or "").split())
            if not line or line.startswith("phase ->"):
                continue
            if self._is_json_line(line):
                continue
            if not self._is_error_line(line, kind):
                continue
            snippet = line[:200]
            if snippet not in out:
                out.append(snippet)
            if len(out) >= limit:
                break
        return out

    def _maybe_llm_diagnosis(self, base, anomaly):
        """Optional 1-line live diagnosis via the configured lightweight runner."""
        if os.environ.get("CAPTAIN_DISABLE_LIVE"):
            return None
        if not anomaly.get("live"):
            return None
        if not self.runner or self.runner not in self.h.registry.ids():
            return None
        try:
            spec = self.h.registry.get(self.runner).spec
            _alias, model = _resolve_model(spec, self.model_alias)
            bin_ = spec.get("bin")
            if not bin_:
                return None
            env = dict(os.environ)
            for k, v in (spec.get("env") or {}).items():
                env[str(k)] = str(v)
            prompt = ("You are a lightweight monitor. Reply with ONE short line "
                      "diagnosing this agent anomaly and the exact next gap to "
                      f"close:\n{base}")
            proc = subprocess.run(
                [str(bin_), "-p", "--model", str(model), prompt],
                capture_output=True, text=True, timeout=30,
                env=env, cwd=spec.get("cwd") or None)
            lines = [ln.strip() for ln in (proc.stdout or "").splitlines()
                     if ln.strip()]
            if not lines:
                return None
            line = " ".join(lines[-1].split())
            redact = getattr(getattr(self.h, "policy", None), "redact", None)
            if callable(redact):
                line = redact(line)
            return line[:240] or None
        except Exception:
            return None

    # ---- orphan reconciliation ----------------------------------------
    def _close_orphan_task(self, c, task, rid, age) -> None:
        """Close a non-goal task left 'running' after its worker died."""
        tid = task.get("id")
        if not tid or task.get("status") != "running" or task.get("goal_id"):
            return
        db.record_handoff(
            c, task_id=tid, runner=task.get("runner") or "",
            summary=(f"[orphan reconciled] run {rid or '-'} interrupted "
                     f"after {age:.0f}s with no live handle."),
            status="blocked",
            person_id=task.get("person_id"), project_id=task.get("project_id"))
        db.update_task(
            c, tid, status="blocked",
            whats_done="Run interrupted (orphan reconciled).",
            whats_next="Inspect the run log and retry/reroute.")
        db.release_locks_for(c, task_id=tid)

    def reconcile_orphans(self, now_ts=None, *, enforce_in_tests=False) -> list[str]:
        """Close unfinished runs that have no live handle (crashed workers).

        Skipped in hermetic test mode unless ``enforce_in_tests`` is set so
        synthetic active runs used by unit tests are not reaped.
        """
        if os.environ.get("CAPTAIN_DISABLE_LIVE") and not enforce_in_tests:
            return []
        now_ts = time.time() if now_ts is None else float(now_ts)
        live = set((getattr(self.h, "live_runs", {}) or {}).keys())
        reconciled: list[str] = []
        resume_tasks: list[tuple[dict, str]] = []
        finished_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts))
        with self.h.conn() as c:
            rows = c.execute(
                "SELECT run_id, started_at, task_id FROM agent_runs "
                "WHERE finished_at IS NULL").fetchall()
            for row in rows:
                rid = row["run_id"]
                if not rid or rid in live:
                    continue
                age = _age_s(row["started_at"], now_ts)
                if age is None or age <= self.orphan_grace_s:
                    continue
                cur = c.execute(
                    "UPDATE agent_runs SET finished_at=?, exit_code=?, "
                    "outcome=?, duration_s=? "
                    "WHERE run_id=? AND finished_at IS NULL",
                    (finished_iso, -1, "interrupted", float(age), rid))
                if cur.rowcount:
                    c.execute(
                        "INSERT INTO agent_events(run_id,ts,kind,phase,line,stream) "
                        "VALUES(?,?,?,?,?,?)",
                        (rid, finished_iso, "orphan_reconciled", "monitor",
                         f"orphan reconciled after {age:.0f}s with no live handle",
                         "monitor"))
                    reconciled.append(rid)
                    tid = row["task_id"]
                    task = db.get_task(c, tid) if tid else None
                    if task and task.get("goal_id"):
                        goal = db.get_goal(c, task["goal_id"])
                        if goal and goal.get("status") in ("active", "verifying"):
                            db.create_checkpoint(
                                c, goal_id=task["goal_id"], task_id=tid,
                                run_id=rid, kind="boot",
                                summary=(f"boot reconcile: interrupted run {rid} "
                                         f"after {age:.0f}s"),
                                state={"status": "interrupted", "run_id": rid,
                                       "files": self._goal_scope(task)[0],
                                       "segment_index": int(
                                           task.get("segment_index") or 0)})
                            resume_tasks.append((task, rid))
                    elif task and task.get("status") == "running":
                        # Crashed non-goal worker: close the dangling task too
                        # so it does not linger as 'running' forever.
                        self._close_orphan_task(c, task, rid, age)
            # Sweep tasks already left dangling by an earlier reconcile/boot:
            # status='running' with no unfinished run and no live handle.
            dangling = c.execute(
                "SELECT * FROM tasks t WHERE t.status='running' "
                "AND t.goal_id IS NULL "
                "AND EXISTS (SELECT 1 FROM agent_runs r WHERE r.task_id=t.id) "
                "AND NOT EXISTS (SELECT 1 FROM agent_runs r "
                "                WHERE r.task_id=t.id AND r.finished_at IS NULL)"
            ).fetchall()
            for row in dangling:
                task = dict(row)
                age = _age_s(task.get("updated_at") or task.get("created_at"),
                             now_ts)
                if age is None or age <= self.orphan_grace_s:
                    continue
                self._close_orphan_task(c, task, None, age)
            c.commit()
        for task, rid in resume_tasks:
            try:
                self._resume_goal_task(task, rid)
            except Exception:
                pass
        return reconciled

    def _resume_goal_task(self, task: dict, run_id: str | None = None) -> str | None:
        """Create the next segment for an interrupted goal-linked task."""
        if not task or not task.get("goal_id"):
            return None
        if not self._goal_can_continue(task):
            return None
        goal_id = task["goal_id"]
        files, branch, namespace, parent_seg = self._goal_scope(task)
        child_seg = parent_seg + 1
        original = task.get("intent") or task.get("title") or ""
        intent = (f"[BOOT-RESUME] Resuming interrupted goal segment "
                  f"#{parent_seg + 1} after orphan reconciliation.\n\n"
                  f"Original task ({task.get('id')}): {original}")
        hermetic = bool(os.environ.get("CAPTAIN_DISABLE_LIVE"))
        try:
            res = self.h.dispatch(
                intent=intent, track_id=task.get("track_id"),
                sub_track_id=task.get("sub_track_id"),
                runner=task.get("runner") or self.h._default_worker_runner(),
                branch=branch, namespace=namespace,
                files=files if files else None,
                dry_run=hermetic,
                mode=("dry_run" if hermetic else "live"),
                async_bg=(not hermetic),
                goal_id=goal_id, segment_index=child_seg,
                actor=task.get("person_id") or self.h.person_id)
            if isinstance(res, dict) and res.get("ok"):
                with self.h.conn() as c:
                    db.update_goal(c, goal_id, wave_index=child_seg,
                                   status="active")
                return res.get("task_id")
        except Exception:
            pass
        return None

    # ---- host load circuit-breaker ------------------------------------
    def _load_paused(self) -> bool:
        if self.max_load_per_cpu <= 0:
            return False
        if os.environ.get("CAPTAIN_DISABLE_LIVE"):
            return False
        try:
            load1 = float(os.getloadavg()[0])
            cpus = os.cpu_count() or 4
            return load1 > (cpus * self.max_load_per_cpu)
        except Exception:
            return False

    # ---- runner quota cooldown circuit-breaker ------------------------
    def is_quota_text(self, text) -> bool:
        if not self.quota_patterns:
            return False
        return bool(_match_any(self.quota_patterns, text))

    def note_quota(self, runner_id, now_ts=None) -> float | None:
        """Place runner on cooldown when a quota/rate-limit message is seen."""
        if not runner_id or self.quota_cooldown_s <= 0:
            return None
        now_ts = time.time() if now_ts is None else float(now_ts)
        until = now_ts + self.quota_cooldown_s
        prev = self.runner_cooldowns.get(runner_id)
        if prev is None or until > prev:
            self.runner_cooldowns[runner_id] = until
        return until

    def _active_cooldowns(self, now_ts=None) -> dict[str, float]:
        now_ts = time.time() if now_ts is None else float(now_ts)
        return {r: until for r, until in self.runner_cooldowns.items()
                if until > now_ts}

    def record_reroute(self, old_runner, new_runner, reason) -> dict | None:
        ts = db.now()
        line = f"runner reroute: {old_runner} -> {new_runner} ({reason})"
        try:
            with self.h.conn() as c:
                db.add_event(c, run_id=f"reroute-{old_runner}", kind="reroute",
                             phase="dispatch", line=line, stream="monitor")
        except Exception:
            pass
        action = {"ts": ts, "kind": "reroute", "from": old_runner,
                  "to": new_runner, "reason": reason, "line": line}
        self.recent_actions.append(action)
        return action

    def reroute_if_cooldown(self, runner, *, now_ts=None, record=True):
        """Return (runner, rerouted_from) shifting off a cooled-down runner."""
        now_ts = time.time() if now_ts is None else float(now_ts)
        active = self._active_cooldowns(now_ts)
        if not runner or runner not in active:
            return runner, None
        try:
            ids = list(self.h.registry.ids())
        except Exception:
            ids = []
        tier = ((getattr(self.h, "config", {}) or {}).get("program") or {}
                ).get("tiering") or {}
        candidates: list[str] = []
        for key in ("worker_runner", "plan_runner"):
            cand = tier.get(key)
            if (cand and cand != runner and cand not in active
                    and cand not in candidates
                    and (not ids or cand in ids)):
                candidates.append(cand)
        for cand in ids:
            if (cand != runner and cand not in active
                    and cand not in candidates):
                candidates.append(cand)
        if not candidates:
            return runner, None
        chosen = candidates[0]
        if record:
            self.record_reroute(runner, chosen, "quota cooldown active")
        return chosen, runner

    def _quota_runner_from(self, run=None, task=None, handoff=None):
        for src, key in ((handoff, "runner"), (run, "runner_id"),
                         (task, "runner")):
            if src and src.get(key):
                return src.get(key)
        return None

    def _scan_quota_cooldown(self, run=None, task=None, handoff=None,
                             extra_text="", now_ts=None) -> bool:
        text = "\n".join(str(x or "") for x in (
            (handoff or {}).get("summary"),
            (handoff or {}).get("status"),
            (run or {}).get("last_line"),
            (run or {}).get("stall_reason"),
            (task or {}).get("whats_done"),
            (task or {}).get("whats_next"),
            extra_text))
        if not self.is_quota_text(text):
            return False
        runner_id = self._quota_runner_from(run=run, task=task, handoff=handoff)
        if runner_id:
            self.note_quota(runner_id, now_ts=now_ts)
            return True
        return False

    # ---- milestone progress pulse -------------------------------------
    @staticmethod
    def _is_json_line(line) -> bool:
        text = str(line or "").strip()
        if not text:
            return False
        if text[0] in "{[":
            return True
        return False

    def _latest_human_line(self, c, run) -> str:
        """Latest clean human-readable status line (never raw JSON)."""
        rid = run.get("run_id")
        candidates = []
        if rid:
            rows = c.execute(
                "SELECT kind, line FROM agent_events WHERE run_id=? "
                "ORDER BY id DESC LIMIT 60", (rid,)).fetchall()
            for row in rows:
                kind = str(row["kind"] or "")
                if kind in _LIFECYCLE_KINDS or kind in (
                        "monitor_kick", "milestone_pulse", "orphan_reconciled"):
                    continue
                candidates.append(row["line"])
        candidates.append(run.get("last_line"))
        for raw in candidates:
            line = " ".join(str(raw or "").split())
            if not line or line.startswith("phase ->"):
                continue
            if self._is_json_line(line):
                continue
            try:
                import json as _json
                val = _json.loads(line)
                if isinstance(val, (dict, list)):
                    continue
            except Exception:
                pass
            return line[:200]
        return "working (no status line yet)"

    def _maybe_pulse(self, c, run, now_ts, task) -> dict | None:
        if self.milestone_pulse_s <= 0:
            return None
        rid = run.get("run_id")
        if not rid:
            return None
        base = self._last_pulse_ts.get(rid)
        if base is None:
            base = _parse_ts(run.get("started_at"))
            if base is None:
                base = _parse_ts(run.get("heartbeat_at"))
        if base is None:
            return None
        elapsed = max(0.0, float(now_ts) - float(base))
        if elapsed < self.milestone_pulse_s:
            return None
        task_title = (task or {}).get("title") or run.get("task_id") or rid
        phase = run.get("phase") or "working"
        status_line = self._latest_human_line(c, run)
        started = _parse_ts(run.get("started_at"))
        total_elapsed = (max(0.0, float(now_ts) - started)
                         if started is not None else elapsed)
        person_id = ((task or {}).get("person_id") or run.get("person_id")
                     or getattr(self.h, "person_id", None))
        project_id = ((task or {}).get("project_id") or run.get("project_id")
                      or getattr(self.h, "project_id", None))
        content = notify.format_milestone_pulse(
            task_title=task_title, phase=phase, elapsed_s=total_elapsed,
            status_line=status_line)
        thread_id = notify.notify_milestone_pulse(
            c, run_id=rid, task_id=(task or {}).get("id"),
            task_title=task_title, person_id=person_id,
            project_id=project_id, phase=phase,
            elapsed_s=total_elapsed, status_line=status_line,
            content=content)
        self._last_pulse_ts[rid] = float(now_ts)
        return {"ts": db.now(), "run_id": rid,
                "task_id": (task or {}).get("id"), "thread_id": thread_id,
                "phase": phase, "elapsed_s": round(total_elapsed, 1),
                "status_line": status_line, "content": content}

    # ---- concurrency guard --------------------------------------------
    def _live_worker_count(self) -> int:
        """Number of currently live (unfinished) agent runs across the host."""
        try:
            with self.h.conn() as c:
                row = c.execute(
                    "SELECT COUNT(*) n FROM agent_runs "
                    "WHERE finished_at IS NULL").fetchone()
                return int(row["n"] or 0)
        except Exception:
            return 0

    def _can_kick(self) -> bool:
        """Never start more workers than max_concurrent_workers (0 = unlimited)."""
        if self._load_paused():
            return False
        if self.max_concurrent_workers < 0:
            return False
        if self.max_concurrent_workers == 0:
            return True
        live = self._live_worker_count()
        if self._tick_active:
            effective = max(live, self._tick_initial_live + self._tick_kicks)
        else:
            effective = live
        return effective < self.max_concurrent_workers

    # ---- kick / auto-reroute ------------------------------------------
    def _pick_kick_runner(self, task, handoff, runners, runner):
        """Reroute off cooled-down or previously failed runners."""
        alt, _old = self.reroute_if_cooldown(runner, record=False)
        if alt != runner:
            return alt
        summary = str((handoff or {}).get("summary") or "").lower()
        runner_failed = (
            ("exit=" in summary and "exit=0" not in summary)
            or "access token is missing" in summary
            or "unexpectedstatus: 500" in summary
            or "not configured" in summary
        )
        if not runner_failed:
            return runner
        active = self._active_cooldowns()
        # Try to find an alternative runner that's NOT the failed one
        alternatives = [r for r in runners
                        if r != runner and r not in active]
        if not alternatives:
            return runner
        # Prefer configured tiering fallbacks, then first healthy alternative
        tier = (self.h.config.get("program") or {}).get("tiering") or {}
        for key in ("worker_runner", "plan_runner"):
            pick = tier.get(key)
            if pick and pick in alternatives:
                return pick
        return alternatives[0] if alternatives else runner

    def _kick(self, task, anomaly, run_id=None):
        if not task or not task.get("id"):
            return None
        if not self._can_kick():
            return None
        task_id = task["id"]
        with self.h.conn() as c:
            fresh = db.get_task(c, task_id)
            handoff = self._latest_handoff(c, task_id)
        if not fresh:
            return None
        goal_id = fresh.get("goal_id")
        if self._is_kick_task(fresh):
            # Legacy non-goal kick follow-ups keep the 1-hop ban; goal-linked
            # segments may continue up to the bounded max_continuations cap.
            if not self._goal_can_continue(fresh):
                if anomaly.get("kill") and run_id:
                    try:
                        self.h._kill_run(run_id, outcome="killed")
                    except Exception:
                        pass
                return None
        if self._is_protected(fresh, handoff):
            return None
        kick_count = int(fresh.get("kick_count") or 0)
        if self.max_kicks_per_task <= 0 or kick_count >= self.max_kicks_per_task:
            return None
        if goal_id and not self._is_kick_task(fresh):
            if not self._goal_can_continue(fresh):
                if anomaly.get("kill") and run_id:
                    try:
                        self.h._kill_run(run_id, outcome="killed")
                    except Exception:
                        pass
                return None

        if anomaly.get("kill") and run_id:
            try:
                self.h._kill_run(run_id, outcome="killed")
            except Exception:
                pass

        diagnosis = self._diagnose(anomaly, fresh)
        new_count = kick_count + 1
        runners = set(self.h.registry.ids())
        requested_runner = (fresh.get("runner") if fresh.get("runner") in runners
                            else self.h._default_worker_runner())
        runner = self._pick_kick_runner(fresh, handoff, runners,
                                        requested_runner)
        if runner != requested_runner:
            reason = ("quota cooldown active"
                      if requested_runner in self._active_cooldowns()
                      else "previous runner failed")
            self.record_reroute(requested_runner, runner, reason)
        with self.h.conn() as c:
            err_lines = self._recent_error_lines(c, run_id=run_id,
                                                 task_id=task_id)
        anomaly_type = anomaly.get("type") or "unknown"
        cc_lines = [
            "[COURSE-CORRECTION]",
            f"Anomaly: {anomaly_type} — {anomaly.get('detail') or ''}".strip(),
            "Recent error lines:",
        ]
        if err_lines:
            cc_lines.extend(f"- {line}" for line in err_lines)
        else:
            cc_lines.append("- (none captured; see diagnosis above)")
        cc_lines.append(
            "Directive: Do not repeat the failing approach. Change strategy, "
            "verify deliverables with concrete evidence, and only exit after "
            "the deliverables are confirmed.")
        original = fresh.get("intent") or fresh.get("title") or ""
        intent = (f"[MONITOR-KICK #{new_count}] {diagnosis}\n\n"
                  + "\n".join(cc_lines)
                  + f"\n\nOriginal task ({task_id}): {original}")
        goal_files, goal_branch, goal_ns, parent_seg = self._goal_scope(fresh)
        child_seg = parent_seg + 1 if goal_id else 0
        if goal_id:
            redact = getattr(getattr(self.h, "policy", None), "redact", None)
            summary_txt = diagnosis
            if callable(redact):
                summary_txt = redact(summary_txt)
            try:
                with self.h.conn() as c:
                    db.create_checkpoint(
                        c, goal_id=goal_id, task_id=task_id, run_id=run_id,
                        kind=("kill" if anomaly.get("kill") else
                              ("too_long" if anomaly_type == "too_long"
                               else "partial")),
                        summary=summary_txt[:1200],
                        state={"anomaly": anomaly_type,
                               "detail": anomaly.get("detail") or "",
                               "error_lines": err_lines,
                               "next_actions": [diagnosis],
                               "files": goal_files,
                               "segment_index": parent_seg})
                    db.update_goal(c, goal_id, wave_index=child_seg)
            except Exception:
                pass
        kicked_task = None
        try:
            res = self.h.dispatch(
                intent=intent, track_id=fresh.get("track_id"),
                sub_track_id=fresh.get("sub_track_id"), runner=runner,
                branch=goal_branch, dry_run=False,
                async_bg=True, namespace=goal_ns,
                files=goal_files if goal_files else None,
                goal_id=goal_id, segment_index=child_seg,
                actor=fresh.get("person_id") or self.h.person_id)
            if isinstance(res, dict) and res.get("ok"):
                kicked_task = res.get("task_id")
        except Exception:
            kicked_task = None
        if not kicked_task:
            try:
                with self.h.conn() as c:
                    kicked_task = db.create_task(
                        c, track_id=fresh.get("track_id"),
                        sub_track_id=fresh.get("sub_track_id"),
                        title=intent[:80], intent=intent, runner=runner,
                        status="pending",
                        person_id=fresh.get("person_id") or self.h.person_id,
                        project_id=fresh.get("project_id") or self.h.project_id,
                        branch=goal_branch,
                        namespace=goal_ns,
                        scope_json=goal_files if goal_files else [],
                        goal_id=goal_id, segment_index=child_seg)
            except Exception:
                kicked_task = None

        ts = db.now()
        wait_s = 0.0
        if run_id:
            with self.h.conn() as c:
                run = self._latest_run(c, task_id)
                if run:
                    wait_s = heartbeat_age_s(run.get("started_at") or run.get("heartbeat_at"),
                                             now_ts=time.time()) or 0.0
        action = {
            "ts": ts,
            "task_id": task_id,
            "run_id": run_id,
            "anomaly": anomaly.get("type"),
            "diagnosis": diagnosis,
            "kicked_task_id": kicked_task,
            "runner": runner,
            "kick_count": new_count,
        }
        with self.h.conn() as c:
            db.update_task(c, task_id, kick_count=new_count,
                           whats_next=diagnosis[:500])
            db.add_event(
                c, run_id=run_id or task_id, kind="monitor_kick",
                phase="monitor",
                line=f"{diagnosis} | kicked_task={kicked_task}",
                stream="monitor")
            db.record_bottleneck_metric(
                c, task_id=task_id, track_id=fresh.get("track_id"),
                run_id=run_id, anomaly=anomaly.get("type"), wait_s=wait_s,
                runner=runner, kick_count=new_count, diagnosis=diagnosis)
        self.total_kicks += 1
        if self._tick_active:
            self._tick_kicks += 1
        self.recent_actions.append(action)
        return action

    # ---- scheduled automations ----------------------------------------
    def _parse_cron(self, cron_expr: str, now_dt: datetime) -> bool:
        """Check if cron expr (min hour dom month dow) matches now_dt.
        Cron: 0=Sun, 1=Mon...6=Sat; Python weekday: 0=Mon...6=Sun."""
        parts = cron_expr.split()
        if len(parts) != 5:
            return False
        try:
            cron_min, cron_hour, cron_dom, cron_month, cron_dow = parts
            now_min = now_dt.minute
            now_hour = now_dt.hour
            now_dom = now_dt.day
            now_month = now_dt.month
            py_dow = now_dt.weekday()
            cron_dow_now = (py_dow + 1) % 7
            cron_dow_set = set()
            if "-" in cron_dow:
                for part in cron_dow.split(","):
                    if "-" in part:
                        s, e = part.split("-")
                        for i in range(int(s), int(e) + 1):
                            cron_dow_set.add(i)
                    else:
                        cron_dow_set.add(int(part))
            elif "," in cron_dow:
                for part in cron_dow.split(","):
                    cron_dow_set.add(int(part))
            elif cron_dow == "*":
                cron_dow_set = set(range(7))
            else:
                cron_dow_set.add(int(cron_dow))
            dow_match = cron_dow_now in cron_dow_set
            min_match = cron_min == "*" or int(cron_min) == now_min
            hour_match = cron_hour == "*" or int(cron_hour) == now_hour
            dom_match = cron_dom == "*" or int(cron_dom) == now_dom
            month_match = cron_month == "*" or int(cron_month) == now_month
            return min_match and hour_match and dom_match and month_match and dow_match
        except (ValueError, IndexError):
            return False

    def _run_automation(self, conn, automation: dict) -> dict | None:
        """Execute a single automation, track last_run_date for once-per-day dedup."""
        auto_id = automation.get("id")
        cmd = automation.get("command")
        tz_name = automation.get("timezone") or "UTC"
        if not cmd or not auto_id:
            return None
        try:
            tz = timezone.utc if tz_name.upper() == "UTC" else timezone.utc
            if tz_name == "Asia/Kolkata":
                from zoneinfo import ZoneInfo
                tz = ZoneInfo("Asia/Kolkata")
            now_dt = datetime.now(tz)
            last_run = automation.get("last_run_date")
            last_run_dt = None
            if last_run:
                try:
                    last_run_dt = datetime.fromisoformat(last_run.replace("Z", "+00:00"))
                    if tz_name != "UTC":
                        from zoneinfo import ZoneInfo
                        last_run_dt = last_run_dt.astimezone(ZoneInfo(tz_name))
                except (ValueError, Exception):
                    pass
            today = now_dt.date().isoformat()
            last_today = last_run_dt.date().isoformat() if last_run_dt else None
            if last_today == today:
                return None
            proc = subprocess.run(cmd, shell=True, capture_output=True,
                                 text=True, timeout=600)
            ts = db.now()
            db.update_automation(conn, auto_id, updated_at=ts)
            conn.execute(
                "UPDATE automations SET last_run_date=? WHERE id=?",
                (now_dt.isoformat(), auto_id))
            conn.commit()
            return {
                "automation_id": auto_id,
                "automation_name": automation.get("name"),
                "ts": ts,
                "exit_code": proc.returncode,
                "output_lines": len((proc.stdout or "").splitlines()),
                "error": proc.stderr[:200] if proc.stderr else None,
            }
        except Exception as e:
            return {"automation_id": auto_id, "ts": db.now(),
                    "error": str(e)[:200]}

    # ---- one deterministic sweep --------------------------------------
    def tick(self, *, now_ts=None) -> dict:
        with self._tick_lock:
            return self._tick_locked(now_ts=now_ts)

    def _tick_locked(self, *, now_ts=None) -> dict:
        now_ts = time.time() if now_ts is None else float(now_ts)
        actions = []
        seen_tasks = set()
        automation_runs = []
        self._tick_active = True
        self._tick_kicks = 0
        self._tick_initial_live = self._live_worker_count()
        try:
            gov = getattr(self.h, "governance", None)
            if gov is not None:
                with self.h.conn() as gc:
                    gov.expire_and_escalate(gc, now_ts=now_ts)
        except Exception:
            pass
        try:
            now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
            with self.h.conn() as c:
                for auto in db.list_automations(c, status="active"):
                    if self._parse_cron(auto.get("schedule", ""), now_dt):
                        result = self._run_automation(c, auto)
                        if result:
                            automation_runs.append(result)
        except Exception:
            pass

        reconciled = []
        try:
            reconciled = self.reconcile_orphans(now_ts=now_ts)
        except Exception:
            reconciled = []
        train_advanced = []
        try:
            with self.h.conn() as c:
                tr = train.tick(c, getattr(self.h, "config", {}) or {},
                                now_ts=now_ts,
                                project_id=getattr(self.h, "project_id", None) or "")
            train_advanced = tr.get("advanced") or []
        except Exception:
            train_advanced = []

        with self.h.conn() as c:
            active = db.active_runs(c)
            blocked_tasks = [t for t in db.list_tasks(
                c, scope=getattr(self.h, "scope", None))
                if t.get("status") == "blocked"]
            finished = [dict(r) for r in c.execute(
                "SELECT * FROM agent_runs WHERE finished_at IS NOT NULL "
                "AND task_id IS NOT NULL "
                "ORDER BY finished_at DESC, rowid DESC LIMIT 200").fetchall()]

        # 0a: 5-minute milestone progress pulse per active run
        pulses = []
        if self.milestone_pulse_s > 0 and active:
            with self.h.conn() as c:
                for run in active:
                    tid = run.get("task_id")
                    task = db.get_task(c, tid) if tid else None
                    try:
                        p = self._maybe_pulse(c, run, now_ts, task)
                    except Exception:
                        p = None
                    if p:
                        pulses.append(p)
            active_ids = {r.get("run_id") for r in active}
            self._last_pulse_ts = {
                k: v for k, v in self._last_pulse_ts.items()
                if k in active_ids}

        # 0b: quota / rate-limit pattern detection -> runner cooldown
        with self.h.conn() as c:
            for run in finished:
                tid = run.get("task_id")
                task = db.get_task(c, tid) if tid else None
                handoff = self._latest_handoff(c, tid) if tid else None
                try:
                    self._scan_quota_cooldown(
                        run=run, task=task, handoff=handoff, now_ts=now_ts)
                except Exception:
                    pass
            for task in blocked_tasks:
                tid = task.get("id")
                if not tid:
                    continue
                handoff = self._latest_handoff(c, tid)
                run = self._latest_run(c, tid)
                try:
                    self._scan_quota_cooldown(
                        run=run, task=task, handoff=handoff, now_ts=now_ts)
                except Exception:
                    pass

        # 1 + 2: active runs (too long / silent / orphan / looping)
        for run in active:
            rid = run.get("run_id")
            tid = run.get("task_id")
            if tid and tid in seen_tasks:
                continue
            with self.h.conn() as c:
                task = db.get_task(c, tid) if tid else None
                handoff = self._latest_handoff(c, tid) if tid else None
            if task and self._is_protected(task, handoff):
                continue
            with self.h.conn() as c:
                anomaly = self._scan_active_run(c, run, now_ts)
            if not anomaly:
                continue
            if task:
                action = self._kick(task, anomaly, run_id=rid)
                if action:
                    actions.append(action)
                    seen_tasks.add(tid)
            else:
                # No task linked: still kill + record the anomaly.
                try:
                    self.h._kill_run(rid, outcome="killed")
                except Exception:
                    pass
                wait_s = heartbeat_age_s(run.get("started_at") or run.get("heartbeat_at"),
                                         now_ts=now_ts) if run else 0.0
                with self.h.conn() as c:
                    db.add_event(c, run_id=rid, kind="monitor_kick",
                                 phase="monitor",
                                 line=f"Monitor kick [{anomaly['type']}]: "
                                      f"{anomaly['detail']}",
                                 stream="monitor")
                    db.record_bottleneck_metric(
                        c, task_id=tid, track_id=run.get("track_id"), run_id=rid,
                        anomaly=anomaly.get("type"), wait_s=wait_s or 0.0, runner=None,
                        kick_count=None, diagnosis=anomaly.get("detail"))
                actions.append({"ts": db.now(), "task_id": None, "run_id": rid,
                                "anomaly": anomaly.get("type"),
                                "diagnosis": anomaly.get("detail"),
                                "kicked_task_id": None, "runner": None,
                                "kick_count": None})
                self.total_kicks += 1
                self.recent_actions.append(actions[-1])

        # 3: premature stop / unmet target on latest finished run per task
        seen_finished = set()
        for run in finished:
            tid = run.get("task_id")
            if not tid or tid in seen_finished:
                continue
            seen_finished.add(tid)
            if tid in seen_tasks:
                continue
            with self.h.conn() as c:
                task = db.get_task(c, tid)
                handoff = self._latest_handoff(c, tid)
            if not task or self._is_protected(task, handoff):
                continue
            text = "\n".join(str(x or "") for x in (
                (handoff or {}).get("summary"),
                f"status={(handoff or {}).get('status') or ''}",
                run.get("last_line"),
                task.get("whats_done"), task.get("whats_next")))
            pat = _match_any(self.unmet_target_patterns, text)
            if not pat:
                continue
            anomaly = {
                "type": "premature_stop",
                "kill": False,
                "live": False,
                "pattern": pat,
                "detail": (f"run finished with unmet target '{pat}' in "
                           f"handoff/summary"),
            }
            action = self._kick(task, anomaly, run_id=run.get("run_id"))
            if action:
                actions.append(action)
                seen_tasks.add(tid)

        # 3b: generic stub/fake-success detector (live mode only)
        for run in finished:
            tid = run.get("task_id")
            if not tid or tid in seen_finished or tid in seen_tasks:
                continue
            with self.h.conn() as c:
                task = db.get_task(c, tid)
                handoff = self._latest_handoff(c, tid)
            if not task or task.get("status") != "done" or not handoff:
                continue
            stub_check = handoff.get("summary", "")
            stub_summary = " ".join(str(x or "") for x in [
                handoff.get("summary"), handoff.get("status"),
                task.get("whats_done")])
            stub_low = stub_summary.lower()
            if ("dry_run" in stub_low or "dry run" in stub_low or
                    "planned work for:" in stub_low or
                    "nothing executed" in stub_low or
                    "unconfigured" in stub_low or "not configured" in stub_low):
                seen_tasks.add(tid)
                anomaly = {
                    "type": "fake_success_or_stub",
                    "kill": False,
                    "live": False,
                    "detail": "task marked done but contains stub/dry-run/unexecuted markers",
                }
                action = self._kick(task, anomaly, run_id=run.get("run_id"))
                if action:
                    actions.append(action)

        # 4: blocked non-gate work (KUBE_401 / HEADLESS_CONFIRM_STOP etc.)
        for task in blocked_tasks:
            tid = task.get("id")
            if not tid or tid in seen_tasks:
                continue
            with self.h.conn() as c:
                fresh = db.get_task(c, tid)
                handoff = self._latest_handoff(c, tid)
                run = self._latest_run(c, tid)
            if not fresh or self._is_protected(fresh, handoff):
                continue
            if self.max_kick_age_s > 0:
                ref_ts = fresh.get("updated_at") or fresh.get("created_at")
                age = _age_s(ref_ts, now_ts)
                if age is not None and age > self.max_kick_age_s:
                    continue
            reason = self._blocked_reason(fresh, handoff, run)
            anomaly = {
                "type": "blocked_non_gate",
                "kill": False,
                "live": False,
                "detail": f"blocked non-gate task: {reason}",
            }
            action = self._kick(fresh, anomaly,
                                run_id=(run or {}).get("run_id") or tid)
            if action:
                actions.append(action)
                seen_tasks.add(tid)

        # 4b: idle-track / stalled-path intimation (once per state change, no spam)
        idle_alerts: list[dict] = []
        stall_alerts: list[dict] = []
        try:
            with self.h.conn() as c:
                board = db.board(c, scope=getattr(self.h, "scope", None))
                all_tasks = db.list_tasks(c, scope=getattr(self.h, "scope", None))
            configured_track_ids = {t["id"] for t in board}
            # idle tracks: defined in config but zero active work
            active_track_ids = {
                t["track_id"] for t in all_tasks
                if t.get("status") in ("running", "pending", "blocked")
                and t.get("track_id")
            }
            now_idle = configured_track_ids - active_track_ids
            # alert newly-idle tracks
            for tid in now_idle - self._idle_alerted:
                tname = next((t["name"] for t in board if t["id"] == tid), tid)
                alert = {
                    "type": "idle_track",
                    "track_id": tid,
                    "track_name": tname,
                    "detail": f"track '{tname}' is idle with 0 active work",
                    "ts": db.now(),
                }
                idle_alerts.append(alert)
                try:
                    notify.notify_idle_track(self.h.conn(), tid, tname)
                except Exception:
                    pass
            self._idle_alerted = now_idle  # reset to current idle set
            # stalled paths: tasks done/awaiting_ack with no whats_next
            done_no_next = {
                t["id"] for t in all_tasks
                if t.get("status") in ("done", "awaiting_ack")
                and not (t.get("whats_next") or "").strip()
                and t.get("id")
            }
            for tid in done_no_next - self._stall_alerted:
                task = next((t for t in all_tasks if t["id"] == tid), None)
                if not task:
                    continue
                alert = {
                    "type": "stalled_path",
                    "task_id": tid,
                    "track_id": task.get("track_id"),
                    "detail": (f"task '{(task.get('title') or tid)[:80]}' "
                               f"finished with no next step"),
                    "ts": db.now(),
                }
                stall_alerts.append(alert)
                try:
                    notify.notify_stalled_path(self.h.conn(), tid,
                                               task.get("title") or tid)
                except Exception:
                    pass
            self._stall_alerted |= done_no_next
        except Exception:
            pass

        # 5: notify completed (done/awaiting_ack) tasks
        with self.h.conn() as c:
            done_tasks = [t for t in db.list_tasks(
                c, scope=getattr(self.h, "scope", None))
                if t.get("status") in ("done", "awaiting_ack", "blocked") and
                   t.get("id") not in seen_tasks]
            for task in done_tasks:
                notify.notify_task_completion(c, task.get("id"),
                                             status=task.get("status"))

        self.last_tick = db.now()
        live_workers = self._live_worker_count()
        self._tick_active = False
        return {
            "ok": True,
            "last_tick": self.last_tick,
            "kicks": len(actions),
            "actions": actions,
            "automation_runs": automation_runs,
            "idle_alerts": idle_alerts,
            "stall_alerts": stall_alerts,
            "enabled": self.enabled,
            "interval_s": self.interval_s,
            "total_kicks": self.total_kicks,
            "live_workers": live_workers,
            "max_concurrent_workers": self.max_concurrent_workers,
            "reconciled_orphans": reconciled,
            "train_advanced": train_advanced,
            "pulses": pulses,
            "load_paused": self._load_paused(),
            "runner_cooldowns": self._active_cooldowns(now_ts),
        }
