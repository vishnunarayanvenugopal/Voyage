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

from . import db, notify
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
        self.orphan_patterns = list(self.cfg.get("orphan_patterns") or [])
        self.unmet_target_patterns = list(self.cfg.get("unmet_target_patterns") or [])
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
            "orphan_patterns": list(self.orphan_patterns),
            "unmet_target_patterns": list(self.unmet_target_patterns),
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

    # ---- kick / auto-reroute ------------------------------------------
    def _pick_kick_runner(self, task, handoff, runners, runner):
        """Reroute to the default worker runner when the previous runner failed."""
        default = self.h._default_worker_runner()
        if runner == default or default not in runners:
            return runner
        summary = str((handoff or {}).get("summary") or "").lower()
        runner_failed = (
            ("exit=" in summary and "exit=0" not in summary)
            or "access token is missing" in summary
            or "unexpectedstatus: 500" in summary
            or "not configured" in summary
        )
        return default if runner_failed else runner

    def _kick(self, task, anomaly, run_id=None):
        if not task or not task.get("id"):
            return None
        task_id = task["id"]
        with self.h.conn() as c:
            fresh = db.get_task(c, task_id)
            handoff = self._latest_handoff(c, task_id)
        if not fresh:
            return None
        if self._is_kick_task(fresh):
            # Never fork a kick of a kick (unbounded kick-tree storm when the
            # follow-up hands back status=blocked). Still reap a hung run.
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

        if anomaly.get("kill") and run_id:
            try:
                self.h._kill_run(run_id, outcome="killed")
            except Exception:
                pass

        diagnosis = self._diagnose(anomaly, fresh)
        new_count = kick_count + 1
        runners = set(self.h.registry.ids())
        runner = (fresh.get("runner") if fresh.get("runner") in runners
                  else self.h._default_worker_runner())
        runner = self._pick_kick_runner(fresh, handoff, runners, runner)
        original = fresh.get("intent") or fresh.get("title") or ""
        intent = (f"[MONITOR-KICK #{new_count}] {diagnosis}\n\n"
                  f"Original task ({task_id}): {original}")
        kicked_task = None
        try:
            res = self.h.dispatch(
                intent=intent, track_id=fresh.get("track_id"),
                sub_track_id=fresh.get("sub_track_id"), runner=runner,
                branch="", dry_run=False, async_bg=True,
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
                        project_id=fresh.get("project_id") or self.h.project_id)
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

        with self.h.conn() as c:
            active = db.active_runs(c)
            blocked_tasks = [t for t in db.list_tasks(
                c, scope=getattr(self.h, "scope", None))
                if t.get("status") == "blocked"]
            finished = [dict(r) for r in c.execute(
                "SELECT * FROM agent_runs WHERE finished_at IS NOT NULL "
                "AND task_id IS NOT NULL "
                "ORDER BY finished_at DESC, rowid DESC LIMIT 200").fetchall()]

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
        }
