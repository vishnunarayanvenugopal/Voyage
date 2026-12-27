"""Agent run telemetry: stall classifier, DB sink + KPI aggregation.

All product-specific stall patterns/silent thresholds come from
`config.policy` (or `DEFAULT_STALL` fallback) — never hardcoded product data.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone

from . import db

DEFAULT_STALL = {
    "KUBE_401": r"(?i)401|unauthorized|forbidden",
    "MACOS_TCC_HANG": r"(?i)osascript|tcc|accessibility",
    "HEADLESS_CONFIRM_STOP": r"\[y/N\]|\(y/n\)|press enter",
    "CI_WAIT": r"(?i)waiting for|queued|in_progress",
    "POLICY_BLOCK": r"(?i)blocked by policy|shim",
}
DEFAULT_SILENT_HANG_S = 180
SUMMARY_MAX_LEN = 140


def _clip(text, max_len=SUMMARY_MAX_LEN) -> str:
    """Collapse whitespace and clamp to max_len characters."""
    s = " ".join(str(text or "").split())
    if len(s) <= max_len:
        return s
    if max_len <= 1:
        return s[:max_len]
    return s[:max_len - 1].rstrip() + "…"


def _try_json_obj(line):
    s = (line or "").strip()
    if not s or s[0] not in "{[":
        return None
    try:
        return json.loads(s)
    except Exception:
        return None


def _input_hint(inp) -> str:
    if not isinstance(inp, dict):
        return ""
    for key in ("command", "cmd", "filePath", "file_path", "path", "pattern",
                "query", "url", "description", "prompt"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _tool_summary(name, inp) -> str:
    hint = _input_hint(inp)
    if name and hint:
        return f"{name}: {hint}"
    return str(name or hint or "")


def _summarize_obj(obj) -> str:
    """Best-effort human-readable summary of a streamed JSON event object."""
    if isinstance(obj, list):
        for item in obj:
            s = _summarize_obj(item)
            if s:
                return s
        return ""
    if not isinstance(obj, dict):
        return ""

    part = obj.get("part")
    if isinstance(part, dict):
        ptype = str(part.get("type") or "").replace("-", "_")
        if ptype in ("text", "reasoning", "thinking", "error"):
            for key in ("text", "message", "error"):
                val = part.get(key)
                if isinstance(val, str) and val.strip():
                    return val
        if ptype == "tool":
            name = part.get("tool") or part.get("name") or ""
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            inp = state.get("input") or part.get("input") or {}
            s = _tool_summary(name, inp)
            if s:
                return s
            return str(name or "tool")
        if ptype in ("step_start", "step_finish"):
            return ptype
        if isinstance(part.get("text"), str) and part["text"].strip():
            return part["text"]

    content = obj.get("content")
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in ("text", "output_text", "input_text", "thinking"):
                val = block.get("text") or block.get("thinking") or ""
                if isinstance(val, str) and val.strip():
                    return val
            if btype == "tool_use":
                s = _tool_summary(block.get("name"), block.get("input"))
                if s:
                    return s
            if btype == "tool_result":
                c = block.get("content")
                if isinstance(c, str) and c.strip():
                    return c
                if isinstance(c, list):
                    s = _summarize_obj(c)
                    if s:
                        return s

    msg = obj.get("message")
    if isinstance(msg, str) and msg.strip():
        return msg
    if isinstance(msg, dict):
        s = _summarize_obj(msg)
        if s:
            return s

    delta = obj.get("delta")
    if isinstance(delta, dict):
        for key in ("text", "thinking"):
            val = delta.get(key)
            if isinstance(val, str) and val.strip():
                return val

    if obj.get("tool") or obj.get("name"):
        inp = obj.get("input") or obj.get("args") or obj.get("arguments")
        if inp:
            s = _tool_summary(obj.get("tool") or obj.get("name"), inp)
            if s:
                return s

    for key in ("text", "result", "error", "output", "summary", "reason"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return f"error: {val}" if key == "error" else val
        if isinstance(val, dict):
            s = _summarize_obj(val)
            if s:
                return s

    etype = obj.get("type")
    if isinstance(etype, str) and etype.strip():
        return etype.strip().replace("_", " ").replace("-", " ")
    return ""


def summarize_line(line, max_len=SUMMARY_MAX_LEN) -> str:
    """Concise <=max_len human-readable summary for heartbeat `last_line`."""
    raw = line or ""
    obj = _try_json_obj(raw)
    if obj is None:
        return _clip(raw, max_len)
    summary = _summarize_obj(obj)
    if not summary:
        try:
            summary = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            summary = raw
    return _clip(summary, max_len)


def _collect_tool_error(state, out) -> None:
    if not isinstance(state, dict):
        return
    status = str(state.get("status") or "").lower()
    meta = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
    inner = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else meta
    exit_code = None
    for m in (inner, meta, state):
        if isinstance(m, dict) and "exit" in m:
            try:
                exit_code = int(m.get("exit"))
            except (TypeError, ValueError):
                pass
            break
    err = state.get("error")
    failed = status in ("error", "failed", "failure")
    if isinstance(err, str) and err.strip():
        out.append(err)
        failed = True
    if isinstance(exit_code, int) and exit_code != 0:
        failed = True
    # Only surface a tool's output when it actually failed; successful tool
    # payloads often quote unrelated file contents that look like HTTP errors.
    if failed and isinstance(state.get("output"), str):
        out.append(state["output"])


def _collect_stall_text(obj, out) -> None:
    """Collect only real error / stderr / text output from a JSON event."""
    if isinstance(obj, list):
        for item in obj:
            _collect_stall_text(item, out)
        return
    if not isinstance(obj, dict):
        return
    for key in ("error", "errors", "stderr"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            out.append(val)
        elif isinstance(val, dict):
            msg = val.get("message") or val.get("text") or val.get("data")
            if isinstance(msg, str) and msg.strip():
                out.append(msg)
        elif isinstance(val, list):
            for v in val:
                if isinstance(v, str) and v.strip():
                    out.append(v)
                elif isinstance(v, dict):
                    m = v.get("message") or v.get("text")
                    if isinstance(m, str) and m.strip():
                        out.append(m)

    part = obj.get("part")
    if isinstance(part, dict):
        ptype = str(part.get("type") or "").replace("-", "_")
        if ptype in ("text", "reasoning", "thinking"):
            t = part.get("text")
            if isinstance(t, str):
                out.append(t)
        elif ptype == "tool":
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            _collect_tool_error(state, out)
        elif ptype == "error":
            t = part.get("error") or part.get("text") or part.get("message")
            if isinstance(t, str):
                out.append(t)

    content = obj.get("content")
    etype = str(obj.get("type") or "")
    if isinstance(content, str):
        if etype in ("error", "stderr", "text", "result"):
            out.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                out.append(block)
            elif isinstance(block, dict):
                btype = block.get("type")
                if btype == "text":
                    t = block.get("text")
                    if isinstance(t, str):
                        out.append(t)
                elif btype == "tool_result":
                    if block.get("is_error"):
                        c = block.get("content")
                        if isinstance(c, str):
                            out.append(c)
                        elif isinstance(c, list):
                            _collect_stall_text(c, out)
                elif btype == "error":
                    t = block.get("text") or block.get("message") or block.get("error")
                    if isinstance(t, str):
                        out.append(t)

    msg = obj.get("message")
    if isinstance(msg, dict):
        _collect_stall_text(msg, out)
    elif isinstance(msg, str) and etype in ("error", "stderr"):
        out.append(msg)

    if etype in ("text", "result", "error") or (not etype and "text" in obj):
        t = obj.get("text") or obj.get("result")
        if isinstance(t, str):
            out.append(t)


def _stall_text(line) -> str:
    raw = line or ""
    obj = _try_json_obj(raw)
    if obj is None:
        return raw
    out: list[str] = []
    _collect_stall_text(obj, out)
    return " ".join(x for x in out if x)


def _pattern_matches(pat, text) -> bool:
    """Regex search that rejects numeric tokens embedded inside other words/numbers."""
    try:
        for m in re.finditer(pat, text or ""):
            matched = m.group(0)
            if matched.isdigit():
                start, end = m.span()
                before = text[start - 1] if start > 0 else ""
                after = text[end] if end < len(text) else ""
                if ((before.isalnum() or before == "_")
                        or (after.isalnum() or after == "_")):
                    continue
            return True
    except re.error:
        return False
    return False


def classify_stall(last_line, idle_s, exit_code, patterns, silent_s,
                   stream=None) -> str | None:
    """Return a stall cause name for a stuck line / idle run, else None."""
    text = _stall_text(last_line)
    for name, pat in (patterns or {}).items():
        if _pattern_matches(pat, text):
            return name
    if silent_s and idle_s is not None and idle_s > float(silent_s):
        return f"SILENT_HANG_{int(silent_s)}S"
    return None


def heartbeat_age_s(ts, *, now_ts=None) -> float | None:
    """Seconds since an ISO-8601 UTC timestamp, or None if unparseable."""
    if not ts:
        return None
    try:
        epoch = datetime.strptime(str(ts), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except Exception:
        return None
    now = time.time() if now_ts is None else now_ts
    return max(0.0, now - epoch)


def watchdog_view(runs, silent_hang_s=DEFAULT_SILENT_HANG_S, *,
                  now_ts=None) -> list[dict]:
    """Read-side cross-member watchdog annotation for active runs.

    Pure and non-mutating: flags runs carrying a classified stall_reason or
    whose heartbeat has gone silent longer than silent_hang_s, so the UI/API
    can surface reroute/kill targets without waiting for another log line.
    """
    silent = float(silent_hang_s or DEFAULT_SILENT_HANG_S)
    out = []
    for row in runs or []:
        d = dict(row)
        reason = str(d.get("stall_reason") or "").strip()
        idle = heartbeat_age_s(d.get("heartbeat_at") or d.get("started_at"),
                               now_ts=now_ts)
        stale = bool(idle is not None and idle > silent)
        if not reason and stale:
            reason = f"SILENT_HANG_{int(silent)}S"
        d["idle_s"] = round(idle, 1) if idle is not None else None
        d["stuck"] = bool(reason)
        d["watchdog_reason"] = reason
        d["silent_hang"] = bool(d["stuck"] and stale
                                and not str(d.get("stall_reason") or "").strip())
        d["silent_hang_s"] = silent
        out.append(d)
    return out


class DBSink:
    """TelemetrySink backed by the harness DB. Records runs, lines, phases."""

    def __init__(self, harness, *, track_id="", sub_track_id="", task_id="",
                 task_title="", runner_id="", model="", intent="",
                 silent_hang_s=None, stall_patterns=None, person_id=None,
                 project_id=None):
        self.h = harness
        self.track_id = track_id or ""
        self.sub_track_id = sub_track_id or ""
        self.task_id = task_id or ""
        self.task_title = task_title or ""
        self.runner_id = runner_id or ""
        self.model = model or ""
        self.intent = intent or ""
        self.silent_hang_s = silent_hang_s
        self.stall_patterns = stall_patterns
        self.person_id = (person_id if person_id is not None
                          else getattr(harness, "person_id", None))
        self.project_id = (project_id if project_id is not None
                           else getattr(harness, "project_id", None))
        self.run_id: str | None = None
        self._started_at = time.monotonic()
        self._phase_start = self._started_at
        self._last_activity = self._started_at
        self._last_event_ts = 0.0
        self._current_phase = "starting"
        self._durations: dict[str, float] = {}
        self.log_bytes = 0
        self.last_line = ""
        self._last_lease_renew = 0.0

    # --- TelemetrySink protocol -----------------------------------------
    def on_start(self, *, runner_id=None, model=None, track_id=None,
                 sub_track_id=None, task_title=None, **_) -> str:
        if runner_id:
            self.runner_id = runner_id
        if model:
            self.model = model
        if track_id:
            self.track_id = track_id
        if sub_track_id is not None and sub_track_id != "":
            self.sub_track_id = sub_track_id
        if task_title:
            self.task_title = task_title
        # Idempotent: a run may be pre-registered (on_start) so it is visible
        # immediately in active-run views before the worker actually starts;
        # a later on_start from the runner reuses that same run_id.
        if self.run_id:
            rid = self.run_id
            with self.h.conn() as c:
                if model:
                    self.model = model
                    db.set_run_model(c, rid, model)
                db.set_phase(c, rid, self._current_phase)
            return rid
        self._started_at = time.monotonic()
        self._phase_start = self._started_at
        self._last_activity = self._started_at
        with self.h.conn() as c:
            rid = db.start_run(
                c, task_id=self.task_id or None, track_id=self.track_id or None,
                sub_track_id=self.sub_track_id or None,
                runner_id=self.runner_id, model=self.model,
                phase=self._current_phase, person_id=self.person_id,
                project_id=self.project_id)
            db.add_event(c, run_id=rid, kind="start",
                         line=f"{self.runner_id} ({self.model}) started")
            if self.task_id:
                try:
                    db.bind_lock_run(c, task_id=self.task_id, run_id=rid,
                                     project_id=getattr(self.h, "project_id", None))
                except Exception:
                    pass
        self.run_id = rid
        return rid

    def on_line(self, run_id, stream, line) -> None:
        redact = getattr(getattr(self.h, "policy", None), "redact", None)
        safe = redact(line) if callable(redact) else (line or "")
        now = time.monotonic()
        idle = now - self._last_activity
        policy = self.h.config.get("policy", {}) if hasattr(self.h, "config") else {}
        patterns = self.stall_patterns or policy.get("stall_patterns") or DEFAULT_STALL
        silent_s = (self.silent_hang_s if self.silent_hang_s is not None
                    else policy.get("silent_hang_s", DEFAULT_SILENT_HANG_S))
        stall = classify_stall(safe, idle, None, patterns, silent_s,
                               stream=stream)
        summary = summarize_line(safe)
        self._last_activity = now
        self.last_line = summary
        self.log_bytes += len(safe) + 1
        with self.h.conn() as c:
            db.heartbeat(c, run_id, last_line=summary, log_bytes=self.log_bytes,
                         stall_reason=stall)
            # Heartbeat lease renewal: a healthy run never loses its leases.
            if (now - self._last_lease_renew) >= 15.0:
                team = ((getattr(self.h, "config", {}) or {}).get("team") or {})
                try:
                    ttl = float(team.get("lock_ttl_s", 900) or 900)
                    db.renew_locks_for_run(c, run_id, ttl_s=ttl)
                except Exception:
                    pass
                self._last_lease_renew = now
            if (now - self._last_event_ts) >= 0.25 or self._last_event_ts == 0.0:
                db.add_event(c, run_id=run_id, kind="line", line=safe,
                             stream=stream, phase=self._current_phase)
                self._last_event_ts = now

    def on_phase(self, run_id, phase, phase_durations_json=None) -> None:
        now = time.monotonic()
        if self._current_phase:
            self._durations[self._current_phase] = (
                self._durations.get(self._current_phase, 0.0)
                + (now - self._phase_start))
        self._current_phase = phase
        self._phase_start = now
        payload = phase_durations_json or json.dumps(
            {k: round(v, 3) for k, v in self._durations.items()})
        with self.h.conn() as c:
            db.set_phase(c, run_id, phase, payload)
            db.add_event(c, run_id=run_id, kind="phase", phase=phase,
                         line=f"phase -> {phase}")

    def on_finish(self, run_id, exit_code, pr_url="", outcome=None,
                  duration_s=None) -> None:
        if outcome is None:
            outcome = "done" if exit_code == 0 else "failed"
        now = time.monotonic()
        self._durations[self._current_phase] = (
            self._durations.get(self._current_phase, 0.0)
            + (now - self._phase_start))
        dur = duration_s if duration_s is not None else (now - self._started_at)
        payload = json.dumps({k: round(v, 3) for k, v in self._durations.items()})
        with self.h.conn() as c:
            db.set_phase(c, run_id, self._current_phase, payload)
            updated = db.finish_run(
                c, run_id, exit_code=exit_code, outcome=outcome,
                pr_url=pr_url or "", duration_s=dur)
            if updated and outcome == "done":
                deliverable = (self.task_title or self.last_line or "agent run")[:160]
                db.create_ack(c, deliverable=deliverable,
                              proof_link=pr_url or "")
            db.add_event(c, run_id=run_id, kind="finish",
                         line=f"exit={exit_code} outcome={outcome}")
            try:
                db.release_locks_for(c, run_id=run_id, project_id="__all__")
            except Exception:
                pass
        live_runs = getattr(self.h, "live_runs", None)
        if isinstance(live_runs, dict):
            live_runs.pop(run_id, None)

    # --- handle registry ------------------------------------------------
    def attach_handle(self, run_id, handle) -> None:
        live_runs = getattr(self.h, "live_runs", None)
        if isinstance(live_runs, dict):
            live_runs[run_id] = handle


def kpis(rows, events=None) -> dict:
    """Aggregate 5 agent-telemetry KPIs from agent_runs rows (+events)."""
    rows = list(rows or [])
    model_stats: dict[str, dict] = {}
    phase_totals: dict[str, float] = {}
    stuck: dict[str, int] = {}
    track_stats: dict[str, dict] = {}
    retried = 0

    for r in rows:
        model = r.get("model") or ""
        ms = model_stats.setdefault(model, {"total": 0, "done": 0})
        ms["total"] += 1
        if r.get("outcome") == "done":
            ms["done"] += 1

        try:
            durs = json.loads(r.get("phase_durations_json") or "{}")
        except Exception:
            durs = {}
        for k, v in (durs or {}).items():
            try:
                phase_totals[k] = phase_totals.get(k, 0.0) + float(v)
            except (TypeError, ValueError):
                pass

        stall = r.get("stall_reason")
        if stall:
            stuck[stall] = stuck.get(stall, 0) + 1

        if (r.get("retry_count") or 0) > 0:
            retried += 1

        track = r.get("track") or r.get("track_id") or "untracked"
        ts = track_stats.setdefault(track, {"track": track, "runs": 0, "spend": 0.0})
        ts["runs"] += 1
        ts["spend"] += float(r.get("spend") or 0.0)

    one_shot = {
        m: {"total": s["total"], "done": s["done"],
            "pct": round(100.0 * s["done"] / s["total"], 1) if s["total"] else 0.0}
        for m, s in model_stats.items()
    }
    total_phase = sum(phase_totals.values())
    phase_pct = {
        k: round(100.0 * v / total_phase, 1) if total_phase else 0.0
        for k, v in phase_totals.items()
    }
    total = len(rows)
    return {
        "one_shot_by_model": one_shot,
        "phase_time_pct": phase_pct,
        "top_stuck_causes": [
            {"stall_reason": k, "count": v}
            for k, v in sorted(stuck.items(), key=lambda kv: -kv[1])
        ],
        "retry_waste_ratio": round(retried / total, 3) if total else 0.0,
        "runs_spend_by_track": sorted(
            track_stats.values(), key=lambda x: -x["spend"]),
    }
