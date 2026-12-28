"""Thin orchestrator core: wires config + DB + Policy Gate + Runner registry.

`Harness.dispatch(method, path, body)` is a pure request router used by both
the HTTP server and the tests (no network needed to exercise the API).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import access as access_mod
from . import assign, context_rag, db, governance, mcp_hub, monitor, notify, telemetry, train, workspaces
from .config import config_dir, discover_projects, load_config, load_scoped_config
from .locks import LockManager, parse_resource
from .policy import PolicyGate
from .runners import Handoff, RunHandle, RunnerRegistry, _resolve_model

ROOT = Path(__file__).resolve().parent.parent

VALID_MODES = ("live", "shadow", "dry_run")

# Generic shadow-mode fallback used when config.policy.shadow_preamble is unset.
# Keeps shadow runs isolated from remotes and live environments.
DEFAULT_SHADOW_PREAMBLE = (
    "SHADOW MODE (isolated dry replica) for run {run_id}:\n"
    "- Work only inside an isolated temporary git worktree at "
    "/tmp/wt-shadow-{run_id} (create it if it does not exist).\n"
    "- Make edits and run local tests inside that worktree only.\n"
    "- Do NOT push to any git remote and do NOT open or update PRs/MRs.\n"
    "- Do NOT mutate live clusters, namespaces, or shared environments.\n"
    "- Finish with a concise handoff: changes, test results, and risks."
)


def estimate_tokens(text: str) -> int:
    return max(1, len(text or "") // 4)  # ~4 chars/token heuristic


def _clip_log(text, max_len: int = 300) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip() + "…"


def _tool_hint(inp) -> str:
    if not isinstance(inp, dict):
        return ""
    for key in ("description", "command", "cmd", "filePath", "file_path",
                "path", "pattern", "query", "url", "prompt"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return _clip_log(val, 240)
    return ""


def _format_stream_event(obj) -> list[str]:
    """Turn a streamed JSON event object into clean human-readable lines."""
    if isinstance(obj, list):
        out = []
        for item in obj:
            out.extend(_format_stream_event(item))
        return out
    if not isinstance(obj, dict):
        return []
    etype = str(obj.get("type") or "").strip()
    # part-based CLI stream events: {"part": {...}}
    part = obj.get("part")
    if isinstance(part, dict):
        ptype = str(part.get("type") or "").replace("-", "_")
        if ptype in ("step_start", "step_finish", "snapshot", "patch",
                     "thinking", "reasoning"):
            return []
        if ptype in ("text", "error"):
            val = part.get("text") or part.get("error") or ""
            if isinstance(val, str) and val.strip():
                prefix = "⚠ " if ptype == "error" else ""
                return [prefix + _clip_log(val, 300)]
            return []
        if ptype == "tool":
            name = part.get("tool") or part.get("name") or "tool"
            state = (part.get("state")
                     if isinstance(part.get("state"), dict) else {})
            hint = _tool_hint(state.get("input") or part.get("input") or {})
            line = f"⚙ {name}" + (f": {hint}" if hint else "")
            status = str(state.get("status") or "").lower()
            if status in ("error", "failed"):
                err = state.get("error")
                if isinstance(err, str) and err.strip():
                    line += f" — {_clip_log(err, 160)}"
            return [line]
        val = part.get("text")
        if isinstance(val, str) and val.strip():
            return [_clip_log(val, 300)]
        return []
    if etype == "system":
        subtype = str(obj.get("subtype") or "").strip()
        if subtype == "task_started":
            desc = _clip_log(obj.get("description") or "task", 240)
            return [f"▶ started: {desc}"]
        if subtype == "task_notification":
            status = obj.get("status") or ""
            summary = _clip_log(obj.get("summary") or "", 240)
            return [f"✓ task {status}: {summary}" if summary
                    else f"✓ task {status}"]
        if subtype in ("init", "session_start"):
            model = obj.get("model") or ""
            return [f"● session started{f' ({model})' if model else ''}"]
        if subtype == "thinking_tokens" or not subtype:
            return []
        return [f"· {subtype.replace('_', ' ')}"]
    if etype == "assistant":
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        content = msg.get("content")
        out = []
        if isinstance(content, str) and content.strip():
            out.append(_clip_log(content, 300))
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    txt = block.get("text")
                    if isinstance(txt, str) and txt.strip():
                        out.append(_clip_log(txt, 300))
                elif btype == "tool_use":
                    name = block.get("name") or "tool"
                    hint = _tool_hint(block.get("input") or {})
                    out.append(f"⚙ {name}" + (f": {hint}" if hint else ""))
        if not out:
            txt = obj.get("text")
            if isinstance(txt, str) and txt.strip():
                out.append(_clip_log(txt, 300))
        return out
    if etype == "user":
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        content = msg.get("content")
        out = []
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result":
                    c = block.get("content")
                    txt = c if isinstance(c, str) else ""
                    if not txt and isinstance(c, list):
                        txt = " ".join(
                            str(x.get("text") or "") for x in c
                            if isinstance(x, dict))
                    txt = _clip_log(txt, 240)
                    if txt:
                        prefix = ("⚠ result" if block.get("is_error")
                                  else "↳ result")
                        out.append(f"{prefix}: {txt}")
        return out
    if etype == "result":
        txt = obj.get("result") or obj.get("summary") or obj.get("subtype") or ""
        return [f"✓ {_clip_log(txt, 280)}"] if str(txt).strip() else []
    if etype == "rate_limit_event":
        info = (obj.get("rate_limit_info")
                if isinstance(obj.get("rate_limit_info"), dict) else {})
        status = info.get("status") or "limited"
        return [f"⚠ rate limit: {status}"]
    if etype == "error":
        err = obj.get("error") or obj.get("message") or "error"
        if isinstance(err, dict):
            err = err.get("message") or err.get("type") or "error"
        return [f"⚠ error: {_clip_log(err, 260)}"]
    # Generic JSON fallback: never emit raw JSON blobs.
    summary = (telemetry.summarize_line(
        json.dumps(obj, ensure_ascii=False), 240) or "").strip()
    if (not summary or summary.startswith(("{", "["))
            or summary.lower() in ("system", "step start", "step finish",
                                   "unknown")):
        return []
    return [summary]


def format_log_line(raw: str, max_len: int = 300) -> list[str]:
    """Convert a raw agent log line into clean human-readable text(s)."""
    s = (raw or "").strip()
    if not s:
        return []
    if s[0] in "{[":
        try:
            obj = json.loads(s)
        except Exception:
            return []  # never surface raw/partial JSON blobs
        return _format_stream_event(obj)
    return [_clip_log(s, max_len)]


def resolve_runner_model(spec: dict, alias: str | None = None) -> str:
    """Resolve a concrete model name from runner spec (handles models/default_model)."""
    spec = spec or {}
    if not (spec.get("models") or spec.get("default_model") or spec.get("model")):
        return str(alias or "")
    try:
        _alias, model = _resolve_model(spec, alias)
        if model:
            return str(model)
    except Exception:
        pass
    return str(alias or spec.get("model") or "")


def _run_sync(coro):
    """Run an async coroutine from sync code, even inside a running loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, coro).result()


class Harness:
    def __init__(self, *, config_path=None, db_path=None, seed=True,
                 person_id=None, project_id=None, home=None,
                 context_root=None):
        self.person_id = person_id
        self.project_id = project_id
        self.context_root = Path(context_root) if context_root else None
        self.scope = (person_id, project_id) if (person_id and project_id) else None
        if self.scope:
            self.config = load_scoped_config(person_id, project_id, home=home)
        else:
            self.config = load_config(config_path)
        if not (self.config.get("tracks") or []):
            try:
                _tpl = workspaces.resolve_project_template(
                    self.config.get("project") or {}, self.config)
                self.config["tracks"] = workspaces.seed_default_tracks(
                    _tpl, self.project_id or "")
            except Exception:
                pass
        self.db_path = str(db_path or db.db_path())
        self.governance = governance.GovernanceEngine(
            conn_source=self.conn, config_dir=config_dir())
        self.policy = PolicyGate(self.config["policy"],
                                 person_id=person_id, project_id=project_id,
                                 engine=self.governance)
        self.registry = RunnerRegistry(self.config["runners"], policy_gate=self.policy)
        self.live_runs: dict[str, RunHandle] = {}
        self.bg_threads: dict[str, threading.Thread] = {}
        self.monitor = monitor.AgentMonitor(self, self.config.get("monitor") or {})
        self._principal_local = threading.local()
        self.access = access_mod.AccessControl(
            self.conn, default_user=self.person_id,
            legacy_admin_check=self._is_admin_request)
        if seed:
            with self.conn() as c:
                db.init_db(c)
                self.access.seed_builtin_roles(c)
                db.seed_tracks(c, self.config["tracks"],
                               person_id=person_id, project_id=project_id)
                db.seed_members(c, self.config.get("members", []))
                try:
                    train.seed_slots(c, self.config, project_id)
                except Exception:
                    pass
                try:
                    context_rag.sync(c, root=self.context_root)
                except Exception:
                    pass  # context pack is optional; never block boot
        # Boot reconciliation: resume interrupted goals from durable checkpoints.
        try:
            self.monitor.reconcile_orphans(enforce_in_tests=True)
        except Exception:
            pass

    def conn(self):
        return db.connect(self.db_path)

    @property
    def _principal(self):
        return getattr(self._principal_local, "principal", None)

    @_principal.setter
    def _principal(self, value):
        self._principal_local.principal = value

    # ---- team collaboration helpers -----------------------------------
    def _lock_manager(self, conn) -> LockManager:
        team = self.config.get("team") or {}
        return LockManager(
            conn,
            default_ttl_s=team.get("lock_ttl_s", 900),
            env_roll_ttl_s=team.get("env_roll_ttl_s", 600))

    @staticmethod
    def _normalize_files(files, scope_json=None) -> list[str]:
        raw = files
        if raw is None and scope_json:
            if isinstance(scope_json, str):
                try:
                    raw = json.loads(scope_json)
                except Exception:
                    raw = [s for s in scope_json.split(",") if s.strip()]
            else:
                raw = scope_json
        if raw is None:
            return []
        if isinstance(raw, str):
            raw = [s for s in re.split(r"[,\n]", raw)]
        out = []
        for item in raw:
            val = str(item or "").strip()
            if val and val not in out:
                out.append(val)
        return out[:64]

    def _dispatch_resource_keys(self, branch, namespace,
                                env_roll=False, files=None,
                                worktree="") -> list[str]:
        keys = []
        b = (branch or "").strip()
        file_list = self._normalize_files(files)
        if file_list:
            # Footprint leases replace branch-wide mutexes: disjoint globs on
            # the same shared branch proceed in parallel.
            for f in file_list:
                keys.append(f"file:{f}")
        elif b:
            keys.append(f"branch:{b}")
        wt = (worktree or "").strip()
        if wt:
            keys.append(f"worktree:{wt}")
        policy = self.config.get("policy") or {}
        team = self.config.get("team") or {}
        env_names = (set(policy.get("dev_namespaces") or [])
                     | set(team.get("env_roll_namespaces") or []))
        ns = (namespace or "").strip()
        if ns and (env_roll or ns in env_names or ns.endswith("-dev")):
            keys.append(f"env_roll:{ns}")
        return keys

    # ---- governance + workspace template helpers ----------------------
    def _resolve_template(self, c, project_id: str | None) -> dict:
        templates = workspaces.load_templates(config_dir())
        pid = project_id or ""
        override = None
        try:
            if c is not None and pid:
                override = governance.get_project_template_override(c, pid)
        except Exception:
            override = None
        project_cfg: dict = {"id": pid}
        if override:
            project_cfg["template"] = override
        else:
            for entry in (self.config.get("projects") or []):
                if isinstance(entry, dict) and entry.get("id") == pid \
                        and entry.get("template"):
                    project_cfg["template"] = entry["template"]
                    break
            if not project_cfg.get("template"):
                try:
                    for p in self._list_projects():
                        if p.get("id") == pid and p.get("template"):
                            project_cfg["template"] = p.get("template")
                            break
                except Exception:
                    pass
        return workspaces.resolve_project_template(project_cfg, self.config,
                                                   templates)

    def _template_info(self, c, project_id: str | None,
                       project: dict | None = None) -> dict:
        tpl = self._resolve_template(c, project_id)
        term = workspaces.terminology(tpl)
        specs = workspaces.resource_specs(tpl)
        return {
            "template": tpl.get("id") or workspaces.DEFAULT_TEMPLATE_ID,
            "template_name": tpl.get("name") or tpl.get("id"),
            "terminology": term,
            "stages": tpl.get("stages") or [],
            "artifacts": tpl.get("artifacts") or [],
            "resources": specs,
            "enabled_panels": tpl.get("enabled_panels") or [],
            "labels": tpl.get("labels") or {},
        }

    def _active_wip_counts(self, c) -> tuple[int, dict[str, int]]:
        rows = c.execute(
            "SELECT person_id, task_id FROM agent_runs "
            "WHERE finished_at IS NULL").fetchall()
        wip: list[str | None] = []
        run_task_ids = set()
        for r in rows:
            pid = r["person_id"]
            tid = r["task_id"]
            if tid:
                run_task_ids.add(tid)
            if not pid and tid:
                t = db.get_task(c, tid)
                pid = (t or {}).get("person_id")
            wip.append(pid)
        for t in c.execute(
                "SELECT id, person_id FROM tasks "
                "WHERE status IN ('running','pending')").fetchall():
            if t["id"] in run_task_ids:
                continue
            wip.append(t["person_id"])
        per_member: dict[str, int] = {}
        for pid in wip:
            if pid:
                per_member[pid] = per_member.get(pid, 0) + 1
        return len(wip), per_member

    def _active_track_count(self, c) -> int:
        tracks: set[str] = set()
        try:
            for row in c.execute(
                    "SELECT DISTINCT track_id FROM tasks "
                    "WHERE status IN ('running','pending') "
                    "AND track_id IS NOT NULL AND track_id != ''").fetchall():
                tracks.add(row["track_id"])
            for row in c.execute(
                    "SELECT DISTINCT track_id FROM agent_runs "
                    "WHERE finished_at IS NULL AND track_id IS NOT NULL "
                    "AND track_id != ''").fetchall():
                tracks.add(row["track_id"])
        except Exception:
            pass
        return len(tracks)

    def _governance_dispatch_eval(self, c, *, eff_pid, branch="", namespace="",
                                  resources=None, est_tokens=0, est_cost=0.0,
                                  actor=None, approved=False, spec_brief=None,
                                  build_kind=None, subject_id=None) -> dict:
        try:
            tpl = self._resolve_template(c, eff_pid)
        except Exception:
            tpl = None
        proj_spend = 0.0
        ws_spend = 0.0
        try:
            proj_spend = float(db.cost_rollup(c, project_id=eff_pid or None)
                               .get("total_usd") or 0.0)
            ws_spend = float(db.cost_rollup(c).get("total_usd") or 0.0)
        except Exception:
            pass
        ctx = {
            "branch": branch or "",
            "namespace": namespace or "",
            "resources": resources if isinstance(resources, dict) else {},
            "template": tpl,
            "est_tokens": int(est_tokens or 0),
            "tokens": int(est_tokens or 0),
            "est_cost": float(est_cost or 0.0),
            "project_spend": proj_spend,
            "workspace_spend": ws_spend,
            "active_tracks": self._active_track_count(c),
            "approved": bool(approved),
            "spec_brief": spec_brief,
            "build_kind": build_kind,
        }
        return self.governance.evaluate(
            "dispatch", ctx, project_id=eff_pid or "", conn=c, actor=actor,
            subject_id=subject_id, log=True)

    @staticmethod
    def _gov_blocked_response(gov: dict) -> dict:
        primary = (gov or {}).get("primary") or {}
        return {
            "ok": False, "blocked": True, "code": "governance_blocked",
            "rule_id": primary.get("rule_id"),
            "reason": primary.get("reason") or "blocked by governance policy",
            "decisions": (gov or {}).get("decisions") or [],
            "warnings": (gov or {}).get("warnings") or [],
        }

    def _required_gate_approval_info(self, c, eff_pid, *, protected: bool,
                                     rule_id: str | None = "gate.protected_resource"):
        rule = self.governance.get_effective_rule(
            "gate.protected_resource", conn=c, project_id=eff_pid or "")
        required_cap = "gate.approve.protected" if protected else "gate.approve"
        if rule:
            params = rule.get("params") or {}
            if rule.get("mode") == "enforce":
                required_cap = params.get("required_capability") or required_cap
            else:
                required_cap = "gate.approve"
        sla_rule = rule.get("sla") if rule else None
        minutes = 240
        if isinstance(sla_rule, dict) and sla_rule.get("minutes"):
            minutes = int(sla_rule.get("minutes") or 240)
        return required_cap, min(max(minutes, 1), 100000)

    def _create_gate_approval(self, c, *, task_id, goal_id=None,
                              project_id=None, actor=None, summary="",
                              gate_kind="", branch="", namespace="",
                              resources=None, gov=None):
        eff_pid = project_id or self.project_id or ""
        protected = bool(
            gate_kind in ("main_gate", "protected_ns")
            or (gov and any(
                d.get("rule_id") == "gate.protected_resource"
                and d.get("outcome") == "gated"
                for d in (gov.get("decisions") or []))))
        rule_id = "gate.protected_resource" if protected else None
        required_cap, sla_minutes = self._required_gate_approval_info(
            c, eff_pid, protected=protected, rule_id=rule_id)
        kind = "protected_resource" if protected else "policy_gate"
        try:
            return governance.record_gate_approval(
                c, kind=kind, rule_id=rule_id, task_id=task_id,
                goal_id=goal_id, project_id=eff_pid,
                requested_by=actor or "", required_capability=required_cap,
                summary=summary or "", sla_minutes=sla_minutes,
                payload={"branch": branch or "", "namespace": namespace or "",
                         "resources": resources if isinstance(resources, dict) else {},
                         "gate_kind": gate_kind or ""})
        except Exception:
            return None

    def _wip_cap_blocked(self, c, actor, project_id=None) -> dict | None:
        """Global + per-member WIP caps (governance rule + config.team fallback)."""
        team = self.config.get("team") or {}
        tpol = team.get("policy") or {}
        mon = self.config.get("monitor") or {}
        rule = self.governance.get_effective_rule(
            "guardrail.wip_limit", conn=c, project_id=project_id or "")
        mode = (rule or {}).get("mode", "enforce")
        if mode == "off":
            return None
        params = (rule or {}).get("params") or {}
        try:
            cfg_total = int(team.get("max_total_active_runs")
                            or tpol.get("max_total_active_runs")
                            or mon.get("max_total_active_runs") or 0)
            cfg_member = int(team.get("max_active_runs_per_member")
                             or tpol.get("max_active_runs_per_member")
                             or mon.get("max_active_runs_per_member") or 0)
        except (TypeError, ValueError):
            cfg_total, cfg_member = 0, 0
        try:
            rule_total = int(params.get("max_total_active_runs") or 0)
            rule_member = int(params.get("max_active_runs_per_member") or 0)
        except (TypeError, ValueError):
            rule_total, rule_member = 0, 0
        max_total = rule_total if rule_total > 0 else cfg_total
        max_member = rule_member if rule_member > 0 else cfg_member
        if max_total <= 0 and max_member <= 0:
            return None
        total, per_member = self._active_wip_counts(c)
        blocked = None
        if max_total > 0 and total >= max_total:
            blocked = {
                "ok": False, "blocked": True,
                "code": "wip_limit" if rule_total > 0 else "wip_cap",
                "rule_id": "guardrail.wip_limit",
                "reason": (f"global WIP cap reached: {total}/{max_total} "
                           f"active runs"),
                "limit": "max_total_active_runs", "active": total,
                "cap": max_total,
            }
        elif max_member > 0 and actor:
            member = per_member.get(actor, 0)
            if member >= max_member:
                blocked = {
                    "ok": False, "blocked": True,
                    "code": "wip_limit" if rule_member > 0 else "wip_cap",
                    "rule_id": "guardrail.wip_limit",
                    "reason": (f"member WIP cap reached for {actor}: "
                               f"{member}/{max_member} active runs"),
                    "limit": "max_active_runs_per_member",
                    "active": member, "cap": max_member,
                }
        if not blocked:
            return None
        if mode == "advisory":
            try:
                self.governance.evaluate(
                    "dispatch",
                    {"active_total": total, "active_member": per_member.get(actor or "", 0),
                     "config_max_total": max_total, "config_max_member": max_member},
                    project_id=project_id or "", conn=c, actor=actor, log=True)
            except Exception:
                pass
            return None
        try:
            c.execute(
                "INSERT INTO governance_events "
                "(ts, rule_id, category, mode, outcome, subject_type, subject_id, "
                "project_id, actor, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (db.now(), "guardrail.wip_limit", "guardrail", "enforce",
                 "blocked", "dispatch", None, project_id or "", actor,
                 blocked["reason"]))
            c.commit()
        except Exception:
            pass
        return blocked

    def _write_task_memory(self, c, *, task_id, run_id=None, track_id=None,
                           title="", summary="", whats_done="", whats_next="",
                           status="", runner="", person_id=None,
                           project_id=None) -> None:
        """Auto-compounding post-task handoff write-back into FTS5 memory."""
        try:
            context_rag.record_task_memory(
                c, task_id=task_id, run_id=run_id, track_id=track_id or "",
                person_id=person_id, project_id=project_id,
                title=title or task_id, summary=summary or "",
                whats_done=whats_done or "", whats_next=whats_next or "",
                status=status or "", runner=runner or "",
                redact=self.policy.redact)
        except Exception:
            pass

    def _record_goal_checkpoint(self, c, *, task_id, run_id=None, status="",
                                summary="", whats_done="", whats_next="",
                                kind=None) -> None:
        """Persist durable goal checkpoint / state for goal-linked tasks."""
        try:
            task = db.get_task(c, task_id)
            if not task or not task.get("goal_id"):
                return
            goal_id = task["goal_id"]
            goal = db.get_goal(c, goal_id)
            if not goal:
                return
            ck = kind or ("kill" if status == "killed" else
                          ("partial" if status in ("blocked", "failed") else "handoff"))
            state = {
                "status": status or "",
                "whats_done": self.policy.redact(whats_done or ""),
                "whats_next": self.policy.redact(whats_next or ""),
                "files": self._normalize_files(None, task.get("scope_json")),
                "segment_index": task.get("segment_index") or 0,
            }
            db.create_checkpoint(
                c, goal_id=goal_id, task_id=task_id, run_id=run_id,
                kind=ck, summary=self.policy.redact(summary or "")[:1200],
                state=state)
            seg = int(task.get("segment_index") or 0)
            if status in ("done", "awaiting_ack") and seg == 0:
                db.update_goal(c, goal_id, status="done",
                               closed_at=db.now())
            elif status in ("blocked", "failed"):
                db.update_goal(c, goal_id, status="active")
            elif seg > 0:
                # A continuation segment finishing does not close the goal;
                # the monitor/controller decides whether more work remains.
                db.update_goal(c, goal_id, status="active")
        except Exception:
            pass

    def _maybe_create_task_goal(self, c, *, title, intent, track_id,
                                sub_track_id, runner, branch, namespace,
                                files, created_by="", project_id=None) -> str | None:
        """Attach a durable goal to top-level dispatches when configured."""
        team = self.config.get("team") or {}
        if not team.get("auto_goal", True):
            return None
        if "[MONITOR-KICK" in (intent or "").upper():
            return None
        mon = self.config.get("monitor") or {}
        try:
            max_cont = int(mon.get("max_continuations")
                           or team.get("max_continuations") or 3)
        except (TypeError, ValueError):
            max_cont = 3
        try:
            eff_pid = project_id if project_id else self.project_id
            return db.create_goal(
                c, title=(title or intent or "Task")[:120], direction=intent or "",
                track_id=track_id, sub_track_id=sub_track_id,
                project_id=eff_pid or "", created_by=created_by or "",
                max_waves=max_cont + 1, max_continuations=max_cont,
                runner=runner or "", branch=branch or "", namespace=namespace or "",
                files=files or [])
        except Exception:
            return None

    def _gate_kind(self, branch, namespace) -> str:
        p = self.config.get("policy") or {}
        b = (branch or "").strip()
        ns = (namespace or "").strip()
        if b and (b in (p.get("gate_required_for") or [])
                  or b in (p.get("protected_branches") or [])):
            return "main_gate"
        if ns and ns in (p.get("protected_namespaces") or []):
            return "protected_ns"
        return "gate"

    @staticmethod
    def _format_gate_reason(gate_kind: str, reason: str) -> str:
        if gate_kind == "main_gate":
            return f"[MAIN-GATE] {reason}"
        return reason or ""

    def _acquire_dispatch_locks(self, lm, actor, resources, project_id=None) -> dict:
        if not actor or not resources:
            return {"ok": True, "locks": []}
        return lm.acquire_many(actor, resources,
                               project_id=project_id if project_id else self.project_id)

    @staticmethod
    def _blocked_dispatch(vet) -> dict:
        out = {"ok": False, "blocked": True,
               "code": vet.code or "policy_blocked",
               "lock_held": vet.code == "lock_held",
               "reason": vet.reason}
        if vet.conflict:
            out["conflict"] = vet.conflict
            out["conflicts"] = [vet.conflict]
            held = vet.conflict.get("owner_person_id")
            if held:
                out["held_by"] = held
            out["lock"] = vet.conflict
        return out

    @staticmethod
    def _blocked_dispatch_lock(lock_res: dict) -> dict:
        out = {"ok": False, "blocked": True, "code": "lock_held",
               "lock_held": True,
               "reason": lock_res.get("reason") or "resource lock held",
               "held_by": lock_res.get("held_by")}
        if lock_res.get("lock"):
            out["conflict"] = lock_res["lock"]
            out["conflicts"] = lock_res.get("conflicts") or [lock_res["lock"]]
        return out

    def _member_view(self, m: dict | None) -> dict | None:
        if not m:
            return m
        team = self.config.get("team") or {}
        ttl = float(team.get("presence_ttl_s", 60))
        out = dict(m)
        online = False
        last = out.get("last_seen")
        if last:
            try:
                ts = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc).timestamp()
                online = (time.time() - ts) <= ttl
            except Exception:
                online = False
        out["online"] = online
        status = out.get("status") or "offline"
        if online and status in ("online", "busy", "away", "working"):
            out["presence"] = status
        elif status == "online":
            out["presence"] = "offline"
        else:
            out["presence"] = status
        return out

    def _load_track_context(self, track_id: str) -> str:
        """Load team-context/tracks/<track_id>/context.md if it exists."""
        root = self.context_root or ROOT / "team-context"
        path = root / "tracks" / track_id / "context.md"
        try:
            if path.exists():
                return path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
        return ""

    def _load_mandatory_rules(self) -> str:
        """Load team-context/team/mandatory_rules.md if it exists."""
        root = self.context_root or ROOT / "team-context"
        path = root / "team" / "mandatory_rules.md"
        try:
            if path.exists():
                return path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
        return ""

    @staticmethod
    def _enrich_llm_intent(intent: str, runner_spec: dict,
                           track_context: str, mandatory_rules: str) -> str:
        """Append track context + mandatory rules only for LLM/CLI runners."""
        rtype = (runner_spec or {}).get("type", "")
        if rtype == "bash":
            return intent
        enriched = intent
        if track_context:
            enriched = enriched + f"\n\n--- Track Context ---\n{track_context.strip()}"
        if mandatory_rules:
            enriched = enriched + f"\n\n--- Mandatory Rules ---\n{mandatory_rules.strip()}"
        return enriched

    def _sanitize_model_alias(self, runner: str, model_alias) -> None:
        """Return None if model_alias is incompatible with the target runner's models map."""
        if not model_alias:
            return model_alias
        try:
            target_models = self.registry.get(runner).spec.get("models") or {}
        except Exception:
            return None
        return model_alias if model_alias in target_models else None

    def _default_worker_runner(self) -> str:
        tier = (self.config.get("program") or {}).get("tiering") or {}
        pick = tier.get("worker_runner")
        if pick and pick in self.registry.ids():
            return pick
        ids = list(self.registry.ids())
        return ids[0] if ids else "worker"

    # ---- public config view (NEVER echoes secret values) --------------
    def config_view(self) -> dict:
        p = self.config["policy"]
        return {
            "program": self.config["program"],
            "runners": self.registry.catalog(),
            "policy": {
                "max_turns": p.get("max_turns"),
                "max_retries": p.get("max_retries"),
                "max_budget_usd_per_task": p.get("max_budget_usd_per_task"),
                "context_ceiling_tokens": p.get("context_ceiling_tokens"),
                "allowed_branches": p.get("allowed_branches"),
                "gate_required_for": p.get("gate_required_for"),
                "zero_secret_echo": p.get("zero_secret_echo"),
            },
        }

    # ---- core action: dispatch a worker -------------------------------
    def dispatch(self, *, intent, track_id, sub_track_id=None, runner,
                 branch="", dry_run=True, thread_id=None, namespace="",
                 model_alias=None, approval_reason="", async_bg=False,
                 mode="", actor=None, env_roll=False, files=None,
                 worktree="", goal_id=None, segment_index=None,
                 approved=False, project_id=None, resources=None,
                 spec_brief=None, build_kind=None, stage=None) -> dict:
        eff_pid = project_id if project_id else self.project_id
        effective_mode = mode if mode in VALID_MODES else (
            "dry_run" if dry_run else "live")
        if effective_mode in ("live", "shadow"):
            runner, _old = self.monitor.reroute_if_cooldown(runner)
            if _old is not None:
                model_alias = self._sanitize_model_alias(runner, model_alias)
            if not async_bg:
                return _run_sync(self.dispatch_live(
                    intent=intent, track_id=track_id, sub_track_id=sub_track_id,
                    runner=runner, branch=branch, thread_id=thread_id,
                    namespace=namespace, model_alias=model_alias,
                    approval_reason=approval_reason, mode=effective_mode,
                    actor=actor, env_roll=env_roll, files=files,
                    worktree=worktree, goal_id=goal_id,
                    segment_index=segment_index, approved=approved,
                    project_id=eff_pid, resources=resources,
                    spec_brief=spec_brief, build_kind=build_kind, stage=stage))
            return self._dispatch_bg(
                intent=intent, track_id=track_id, sub_track_id=sub_track_id,
                runner=runner, branch=branch, thread_id=thread_id,
                namespace=namespace, model_alias=model_alias,
                approval_reason=approval_reason, mode=effective_mode,
                actor=actor, env_roll=env_roll, files=files,
                worktree=worktree, goal_id=goal_id,
                segment_index=segment_index, approved=approved,
                project_id=eff_pid, resources=resources,
                spec_brief=spec_brief, build_kind=build_kind, stage=stage)
        intent = (intent or "").strip()
        if not intent:
            raise ValueError("intent is required")
        if runner not in self.registry.ids():
            raise ValueError(f"unknown runner: {runner}")

        actor = actor or self.person_id
        est = estimate_tokens(intent)
        cred_ref = self.registry.get(runner).spec.get("cred_ref")
        file_list = self._normalize_files(files)
        extra_resources = resources if isinstance(resources, dict) else {}
        with self.conn() as c:
            lm = self._lock_manager(c)
            wip = self._wip_cap_blocked(c, actor, eff_pid)
            if wip and not approved:
                return wip
            gov_res = self._governance_dispatch_eval(
                c, eff_pid=eff_pid, branch=branch, namespace=namespace,
                resources=extra_resources, est_tokens=est, actor=actor,
                approved=approved, spec_brief=spec_brief,
                build_kind=build_kind)
            if gov_res.get("final") == "block":
                return self._gov_blocked_response(gov_res)
            gov_gate = gov_res.get("final") == "gate"
            resources = self._dispatch_resource_keys(
                branch, namespace, env_roll, file_list, worktree)
            vet = self.policy.vet_dispatch(
                branch=branch, namespace=namespace, est_tokens=est, est_cost=0.0,
                person_id=self.person_id, project_id=eff_pid,
                cred_ref=cred_ref, actor=actor, lock_manager=lm,
                lock_resources=resources, lock_project_id=eff_pid)
            if not vet.allowed:
                return self._blocked_dispatch(vet)
            gate_blocked = bool((vet.requires_gate or gov_gate) and not approved)
            gate_kind = ""
            if gate_blocked:
                if vet.requires_gate:
                    gate_kind = self._gate_kind(branch, namespace)
                else:
                    gate_kind = "protected_resource"
            if gate_blocked:
                gate_reason = (self._format_gate_reason(gate_kind, vet.reason)
                               if vet.requires_gate else
                               ((gov_res.get("primary") or {}).get("reason")
                                or "governance gate required"))
            else:
                gate_reason = ""
            title = intent if len(intent) <= 80 else intent[:77] + "..."
            task_id = None
            if gate_blocked:
                if not goal_id:
                    goal_id = self._maybe_create_task_goal(
                        c, title=title, intent=intent, track_id=track_id,
                        sub_track_id=sub_track_id, runner=runner, branch=branch,
                        namespace=namespace, files=file_list,
                        created_by=actor or "", project_id=eff_pid)
                task_id = db.create_task(
                    c, track_id=track_id, sub_track_id=sub_track_id,
                    title=title, intent=intent, runner=runner,
                    status="blocked", person_id=actor or self.person_id,
                    project_id=eff_pid, requires_gate=True,
                    branch=branch, namespace=namespace, mode="dry_run",
                    scope_json=json.dumps(file_list), goal_id=goal_id,
                    segment_index=int(segment_index or 0),
                    stage=stage or "", resources=extra_resources)

            if gate_blocked:
                # Gate-blocked dispatches never hold resource leases.
                ho = Handoff(
                    runner=runner, status="blocked",
                    summary=f"[{runner}] gate required: {gate_reason}",
                    whats_done="Nothing executed (gate required).",
                    whats_next="Approve the gate to proceed.",
                    requires_gate=True)
                summary = self.policy.redact(ho.summary)
                hid = db.record_handoff(
                    c, task_id=task_id, runner=runner, summary=summary,
                    status="blocked", person_id=actor or self.person_id,
                    project_id=eff_pid, gate_kind=gate_kind)
                db.update_task(c, task_id, status="blocked",
                               whats_done=ho.whats_done,
                               whats_next=ho.whats_next,
                               requires_gate=1)
                if goal_id:
                    db.create_escalation(
                        c, goal_id=goal_id, task_id=task_id, kind="hard_gate",
                        question=gate_reason or "gate approval required")
                approval = self._create_gate_approval(
                    c, task_id=task_id, goal_id=goal_id, project_id=eff_pid,
                    actor=actor, summary=gate_reason, gate_kind=gate_kind,
                    branch=branch, namespace=namespace,
                    resources=extra_resources, gov=gov_res)
                result = {
                    "ok": True, "task_id": task_id, "handoff_id": hid,
                    "status": "blocked", "requires_gate": True,
                    "gate_reason": gate_reason, "gate_kind": gate_kind,
                    "summary": summary, "mode": "dry_run", "async_bg": False,
                }
                if approval:
                    result["approval_id"] = approval.get("id")
                if gov_res.get("warnings"):
                    result["warnings"] = gov_res["warnings"]
                if thread_id:
                    card = {"kind": "dispatch", "runner": runner,
                            "track_id": track_id, "status": "blocked",
                            "requires_gate": True,
                            "gate_reason": gate_reason, "task_id": task_id,
                            "handoff_id": hid, "summary": summary}
                    db.add_message(c, thread_id=thread_id, role="assistant",
                                   content=self._dispatch_blurb(result),
                                   card=card)
                return result

            lock_res = self._acquire_dispatch_locks(lm, actor, resources, project_id=eff_pid)
            if not lock_res.get("ok"):
                return self._blocked_dispatch_lock(lock_res)
            lock_keys = [lk["resource_key"]
                         for lk in lock_res.get("locks") or []]
            if not goal_id:
                goal_id = self._maybe_create_task_goal(
                    c, title=title, intent=intent, track_id=track_id,
                    sub_track_id=sub_track_id, runner=runner, branch=branch,
                    namespace=namespace, files=file_list, created_by=actor or "",
                    project_id=eff_pid)
            task_id = db.create_task(
                c, track_id=track_id, sub_track_id=sub_track_id, title=title,
                intent=intent, runner=runner, status="running",
                person_id=actor or self.person_id,
                project_id=eff_pid, requires_gate=False,
                branch=branch, namespace=namespace, mode="dry_run",
                scope_json=json.dumps(file_list), goal_id=goal_id,
                segment_index=int(segment_index or 0), stage=stage or "",
                resources=extra_resources)
            if lock_keys:
                db.bind_lock_task(c, lock_keys, task_id,
                                  project_id=eff_pid)
            try:
                r = self.registry.get(runner)
                ho = r.run(intent=intent, track=track_id,
                           sub_track=sub_track_id or "", dry_run=dry_run)
                summary = self.policy.redact(ho.summary)
                self._note_runner_quota(runner, summary, ho)
                hid = db.record_handoff(c, task_id=task_id, runner=runner,
                                        summary=summary, status=ho.status,
                                        person_id=actor or self.person_id,
                                        project_id=eff_pid,
                                        gate_kind="")
                db.record_cost(c, task_id=task_id, runner=runner,
                               category=ho.category, model=ho.model,
                               tokens_in=est, tokens_out=0,
                               cost_usd=ho.cost_usd,
                               person_id=actor or self.person_id,
                               project_id=eff_pid, track_id=track_id)
                task_status = ho.status
                db.update_task(c, task_id, status=task_status,
                               whats_done=ho.whats_done,
                               whats_next=ho.whats_next,
                               requires_gate=0)
                self._write_task_memory(
                    c, task_id=task_id, track_id=track_id, title=title,
                    summary=summary, whats_done=ho.whats_done,
                    whats_next=ho.whats_next, status=task_status,
                    runner=runner, person_id=actor, project_id=eff_pid)
                self._record_goal_checkpoint(
                    c, task_id=task_id, status=task_status, summary=summary,
                    whats_done=ho.whats_done, whats_next=ho.whats_next)
                result = {
                    "ok": True,
                    "task_id": task_id,
                    "handoff_id": hid,
                    "status": task_status,
                    "requires_gate": ho.requires_gate,
                    "gate_reason": "", "gate_kind": "",
                    "summary": summary,
                    "mode": "dry_run",
                    "async_bg": False,
                    "goal_id": goal_id,
                }
                if gov_res.get("warnings"):
                    result["warnings"] = gov_res["warnings"]
                if thread_id:
                    card = {"kind": "dispatch", "runner": runner,
                            "track_id": track_id,
                            "status": task_status,
                            "requires_gate": ho.requires_gate,
                            "gate_reason": "", "task_id": task_id,
                            "handoff_id": hid, "summary": summary}
                    db.add_message(c, thread_id=thread_id, role="assistant",
                                   content=self._dispatch_blurb(result),
                                   card=card)
                return result
            finally:
                # Auto-release leases on finish / error / dry-run exit.
                if lock_keys:
                    try:
                        db.release_locks_for(c, task_id=task_id,
                                             project_id="__all__")
                    except Exception:
                        try:
                            lm.release_many(actor, lock_keys, force=True,
                                            project_id=eff_pid)
                        except Exception:
                            pass

    def _note_runner_quota(self, runner, summary, handoff=None) -> None:
        """Put a runner on cooldown when its handoff reports quota exhaustion."""
        try:
            extra = " ".join(str(x or "") for x in (
                getattr(handoff, "whats_done", ""),
                getattr(handoff, "whats_next", "")))
            self.monitor._scan_quota_cooldown(
                handoff={"runner": runner, "summary": summary},
                extra_text=extra)
        except Exception:
            pass

    def _shadow_preamble(self, run_id) -> str:
        """Shadow-mode worker preamble from config, with a generic fallback."""
        pol = (self.config or {}).get("policy", {}) or {}
        tmpl = (pol.get("shadow_preamble") or DEFAULT_SHADOW_PREAMBLE).strip()
        return tmpl.replace("{run_id}", str(run_id or "local"))

    def _dispatch_bg(self, *, intent, track_id, sub_track_id=None, runner,
                     branch="", thread_id=None, namespace="", model_alias=None,
                     approval_reason="", mode="live", actor=None,
                     env_roll=False, files=None, worktree="", goal_id=None,
                     segment_index=None, approved=False, project_id=None,
                     resources=None, spec_brief=None, build_kind=None,
                     stage=None) -> dict:
        """Non-blocking live/shadow dispatch: register the run, return at once,
        finish the worker on a daemon thread."""
        eff_pid = project_id if project_id else self.project_id
        intent = (intent or "").strip()
        if not intent:
            raise ValueError("intent is required")
        if runner not in self.registry.ids():
            raise ValueError(f"unknown runner: {runner}")
        runner, _old = self.monitor.reroute_if_cooldown(runner)
        if _old is not None:
            model_alias = self._sanitize_model_alias(runner, model_alias)

        actor = actor or self.person_id
        est = estimate_tokens(intent)
        r = self.registry.get(runner)
        cred_ref = r.spec.get("cred_ref")
        file_list = self._normalize_files(files)
        extra_resources = resources if isinstance(resources, dict) else {}
        lock_keys = []
        with self.conn() as c:
            lm = self._lock_manager(c)
            wip = self._wip_cap_blocked(c, actor, eff_pid)
            if wip and not approved:
                return wip
            gov_res = self._governance_dispatch_eval(
                c, eff_pid=eff_pid, branch=branch, namespace=namespace,
                resources=extra_resources, est_tokens=est, actor=actor,
                approved=approved, spec_brief=spec_brief,
                build_kind=build_kind)
            if gov_res.get("final") == "block":
                return self._gov_blocked_response(gov_res)
            gov_gate = gov_res.get("final") == "gate"
            resources = self._dispatch_resource_keys(
                branch, namespace, env_roll, file_list, worktree)
            vet = self.policy.vet_dispatch(
                branch=branch, namespace=namespace, est_tokens=est, est_cost=0.0,
                person_id=self.person_id, project_id=eff_pid,
                cred_ref=cred_ref, actor=actor, lock_manager=lm,
                lock_resources=resources, lock_project_id=eff_pid)
            if not vet.allowed:
                return self._blocked_dispatch(vet)
            if (not (vet.requires_gate or gov_gate)) or approved:
                lock_res = self._acquire_dispatch_locks(lm, actor, resources, project_id=eff_pid)
                if not lock_res.get("ok"):
                    return self._blocked_dispatch_lock(lock_res)
                lock_keys = [lk["resource_key"]
                             for lk in lock_res.get("locks") or []]
        if (vet.requires_gate or gov_gate) and not approved:
            # Gate decisions are handled immediately (identical to sync path).
            return _run_sync(self.dispatch_live(
                intent=intent, track_id=track_id, sub_track_id=sub_track_id,
                runner=runner, branch=branch, thread_id=thread_id,
                namespace=namespace, model_alias=model_alias,
                approval_reason=approval_reason, mode=mode, actor=actor,
                env_roll=env_roll, files=file_list, worktree=worktree,
                goal_id=goal_id, segment_index=segment_index, approved=False,
                project_id=eff_pid, resources=extra_resources,
                spec_brief=spec_brief, build_kind=build_kind, stage=stage))

        policy = self.config.get("policy", {})
        if (not approval_reason and policy.get("standing_dev_approval")
                and branch in policy.get("dev_branches", [])
                and namespace in policy.get("dev_namespaces", [])):
            approval_reason = (f"standing dev approval: branch={branch} "
                               f"namespace={namespace}")

        title = intent if len(intent) <= 80 else intent[:77] + "..."
        try:
            with self.conn() as c:
                if not goal_id:
                    goal_id = self._maybe_create_task_goal(
                        c, title=title, intent=intent, track_id=track_id,
                        sub_track_id=sub_track_id, runner=runner,
                        branch=branch, namespace=namespace, files=file_list,
                        created_by=actor or "", project_id=eff_pid)
                task_id = db.create_task(
                    c, track_id=track_id, sub_track_id=sub_track_id,
                    title=title, intent=intent, runner=runner,
                    status="running", person_id=actor or self.person_id,
                    project_id=eff_pid, branch=branch,
                    namespace=namespace, mode=mode,
                    scope_json=json.dumps(file_list), goal_id=goal_id,
                    segment_index=int(segment_index or 0), stage=stage or "",
                    resources=extra_resources)
                if lock_keys:
                    db.bind_lock_task(c, lock_keys, task_id,
                                      project_id=eff_pid)

            model = resolve_runner_model(r.spec, model_alias)
            sink = telemetry.DBSink(
                self, track_id=track_id or "", sub_track_id=sub_track_id or "",
                task_id=task_id, task_title=title, runner_id=runner,
                model=model, intent=intent, person_id=actor,
                project_id=eff_pid)
            run_id = sink.on_start(
                runner_id=runner, model=model, track_id=track_id or "",
                sub_track_id=sub_track_id or "", task_title=title)
            with self.conn() as c:
                if lock_keys:
                    db.bind_lock_run(c, task_id=task_id, run_id=run_id,
                                     project_id=eff_pid)
        except Exception:
            try:
                with self.conn() as c:
                    db.release_locks_for(c, task_id=locals().get("task_id"),
                                         project_id="__all__")
            except Exception:
                pass
            raise

        th = threading.Thread(
            target=self._run_bg_thread,
            kwargs=dict(task_id=task_id, run_id=run_id, sink=sink, r=r,
                        runner=runner, intent=intent, track_id=track_id,
                        sub_track_id=sub_track_id, title=title, est=est,
                        branch=branch, namespace=namespace,
                        model_alias=model_alias,
                        approval_reason=approval_reason, thread_id=thread_id,
                        mode=mode, actor=actor, project_id=eff_pid),
            name=f"director-bg-{run_id}", daemon=True)
        self.bg_threads[run_id] = th
        th.start()
        bg_out = {"ok": True, "task_id": task_id, "run_id": run_id,
                  "status": "running", "live": True, "mode": mode,
                  "async_bg": True, "goal_id": goal_id}
        if gov_res.get("warnings"):
            bg_out["warnings"] = gov_res["warnings"]
        return bg_out

    def _run_bg_thread(self, **kw) -> None:
        try:
            asyncio.run(self._finish_live_run(**kw))
        except Exception:
            # Never leave a pre-registered run/task stuck in "running".
            try:
                run_id, sink = kw.get("run_id"), kw.get("sink")
                if run_id and sink is not None:
                    sink.on_finish(run_id, -1, outcome="failed")
                with self.conn() as c:
                    db.update_task(c, kw["task_id"], status="blocked",
                                   whats_done="Background run error.",
                                   whats_next="Inspect server log and retry.")
            except Exception:
                pass
        finally:
            try:
                with self.conn() as c:
                    db.release_locks_for(c, task_id=kw.get("task_id"),
                                         run_id=kw.get("run_id"),
                                         project_id="__all__")
            except Exception:
                pass

    async def _finish_live_run(self, **kw) -> dict:
        try:
            return await self._finish_live_run_core(**kw)
        finally:
            try:
                with self.conn() as c:
                    db.release_locks_for(c, task_id=kw.get("task_id"),
                                         run_id=kw.get("run_id"),
                                         project_id="__all__")
            except Exception:
                pass

    async def _finish_live_run_core(self, *, task_id, run_id, sink, r, runner,
                                    intent, track_id, sub_track_id, title, est,
                                    branch, namespace, model_alias,
                                    approval_reason, thread_id, mode,
                                    actor=None, project_id=None) -> dict:
        eff_pid = (project_id if project_id else getattr(sink, "project_id", None) or self.project_id)
        run_intent = intent
        if mode == "shadow":
            run_intent = self._shadow_preamble(run_id) + "\n\n" + intent
        track_context = self._load_track_context(track_id or "")
        mandatory_rules = self._load_mandatory_rules()
        run_intent = self._enrich_llm_intent(
            run_intent, r.spec, track_context, mandatory_rules)
        try:
            ho = await r.run_live(
                intent=run_intent, track=track_id, sub_track=sub_track_id or "",
                model_alias=model_alias, sink=sink,
                approval_reason=approval_reason, branch=branch,
                namespace=namespace)
        except asyncio.CancelledError:
            ho = Handoff(
                runner=runner, status="blocked",
                summary=f"[{r.label}] run killed.",
                whats_done="Run was killed.",
                whats_next="Reroute or re-dispatch.",
                model=resolve_runner_model(r.spec, model_alias),
                category=r.spec.get("cost_category", "compute"))
        except Exception as e:
            ho = Handoff(
                runner=runner, status="blocked",
                summary=f"[{r.label}] live run error: {e}",
                whats_done="Live run failed to start.",
                whats_next="Inspect logs and retry/reroute.",
                model=resolve_runner_model(r.spec, model_alias),
                category=r.spec.get("cost_category", "compute"))

        # Close out the pre-registered run if the backend returned without
        # finishing it (e.g. an unconfigured backend that never spawns).
        with self.conn() as c:
            row = db.get_run(c, run_id)
        if row is not None and row.get("finished_at") is None:
            done = ho.status == "done"
            outcome = ("done" if done
                       else ("blocked" if ho.status == "blocked" else "failed"))
            try:
                sink.on_finish(run_id, 0 if done else -1, outcome=outcome)
            except Exception:
                pass

        summary = self.policy.redact(ho.summary)
        self._note_runner_quota(runner, summary, ho)
        task_status = ho.status
        stub_diag = ho.verify_not_stub(intent)
        if stub_diag:
            task_status = "blocked"
            ho.whats_next = f"⚠ {stub_diag}. Inspect logs & retry/reroute."
        with self.conn() as c:
            hid = db.record_handoff(c, task_id=task_id, runner=runner,
                                    summary=summary, status=task_status,
                                    person_id=actor or self.person_id,
                                    project_id=eff_pid)
            db.record_cost(c, task_id=task_id, runner=runner,
                           category=ho.category, model=ho.model,
                           tokens_in=est, tokens_out=0, cost_usd=ho.cost_usd,
                           person_id=actor or self.person_id,
                           project_id=eff_pid, track_id=track_id)
            db.update_task(c, task_id, status=task_status,
                           whats_done=ho.whats_done, whats_next=ho.whats_next,
                           requires_gate=1 if ho.requires_gate else 0)
            self._write_task_memory(
                c, task_id=task_id, run_id=sink.run_id or run_id,
                track_id=track_id, title=title, summary=summary,
                whats_done=ho.whats_done, whats_next=ho.whats_next,
                status=task_status, runner=runner, person_id=actor,
                project_id=eff_pid)
            self._record_goal_checkpoint(
                c, task_id=task_id, run_id=sink.run_id or run_id,
                status=task_status, summary=summary,
                whats_done=ho.whats_done, whats_next=ho.whats_next)
            if task_status in ("done", "awaiting_ack", "blocked"):
                notify.notify_task_completion(c, task_id, thread_id=thread_id,
                                             status=task_status)
            result = {
                "ok": True, "task_id": task_id, "handoff_id": hid,
                "status": task_status, "requires_gate": ho.requires_gate,
                "gate_reason": "", "gate_kind": "", "summary": summary,
                "run_id": sink.run_id or run_id, "live": True, "mode": mode,
            }
            if thread_id:
                card = {"kind": "dispatch", "runner": runner,
                        "track_id": track_id, "status": task_status,
                        "requires_gate": ho.requires_gate, "gate_reason": "",
                        "task_id": task_id, "handoff_id": hid,
                        "summary": summary, "run_id": sink.run_id or run_id}
                db.add_message(c, thread_id=thread_id, role="assistant",
                               content=self._dispatch_blurb(result), card=card)
        return result

    async def dispatch_live(self, *, intent, track_id, sub_track_id=None,
                            runner, branch="", thread_id=None, namespace="",
                            model_alias=None, approval_reason="",
                            mode="live", actor=None, env_roll=False, files=None,
                            worktree="", goal_id=None, segment_index=None,
                            approved=False, project_id=None, resources=None,
                            spec_brief=None, build_kind=None, stage=None) -> dict:
        eff_pid = project_id if project_id else self.project_id
        intent = (intent or "").strip()
        if not intent:
            raise ValueError("intent is required")
        if runner not in self.registry.ids():
            raise ValueError(f"unknown runner: {runner}")

        actor = actor or self.person_id
        est = estimate_tokens(intent)
        runner, _old = self.monitor.reroute_if_cooldown(runner)
        if _old is not None:
            model_alias = self._sanitize_model_alias(runner, model_alias)
        if runner not in self.registry.ids():
            raise ValueError(f"unknown runner: {runner}")
        r = self.registry.get(runner)
        cred_ref = r.spec.get("cred_ref")
        file_list = self._normalize_files(files)
        extra_resources = resources if isinstance(resources, dict) else {}
        with self.conn() as c:
            lm = self._lock_manager(c)
            wip = self._wip_cap_blocked(c, actor, eff_pid)
            if wip and not approved:
                return wip
            gov_res = self._governance_dispatch_eval(
                c, eff_pid=eff_pid, branch=branch, namespace=namespace,
                resources=extra_resources, est_tokens=est, actor=actor,
                approved=approved, spec_brief=spec_brief,
                build_kind=build_kind)
            if gov_res.get("final") == "block":
                return self._gov_blocked_response(gov_res)
            gov_gate = gov_res.get("final") == "gate"
            resources = self._dispatch_resource_keys(
                branch, namespace, env_roll, file_list, worktree)
            vet = self.policy.vet_dispatch(
                branch=branch, namespace=namespace, est_tokens=est, est_cost=0.0,
                person_id=self.person_id, project_id=eff_pid,
                cred_ref=cred_ref, actor=actor, lock_manager=lm,
                lock_resources=resources, lock_project_id=eff_pid)
            if not vet.allowed:
                return self._blocked_dispatch(vet)
            gate_blocked = bool((vet.requires_gate or gov_gate) and not approved)
            gate_kind = ""
            if gate_blocked:
                gate_kind = (self._gate_kind(branch, namespace)
                             if vet.requires_gate else "protected_resource")
            gate_reason = ""
            if gate_blocked:
                gate_reason = (self._format_gate_reason(gate_kind, vet.reason)
                               if vet.requires_gate else
                               ((gov_res.get("primary") or {}).get("reason")
                                or "governance gate required"))
            title = intent if len(intent) <= 80 else intent[:77] + "..."
            task_id = None
            if gate_blocked:
                if not goal_id:
                    goal_id = self._maybe_create_task_goal(
                        c, title=title, intent=intent, track_id=track_id,
                        sub_track_id=sub_track_id, runner=runner,
                        branch=branch, namespace=namespace, files=file_list,
                        created_by=actor or "", project_id=eff_pid)
                task_id = db.create_task(
                    c, track_id=track_id, sub_track_id=sub_track_id,
                    title=title, intent=intent, runner=runner,
                    status="blocked", person_id=actor or self.person_id,
                    project_id=eff_pid, requires_gate=True,
                    branch=branch, namespace=namespace, mode=mode,
                    scope_json=json.dumps(file_list), goal_id=goal_id,
                    segment_index=int(segment_index or 0), stage=stage or "",
                    resources=extra_resources)

        if gate_blocked:
            ho = Handoff(
                runner=runner, status="blocked",
                summary=f"[{r.label}] gate required: {gate_reason}",
                whats_done="Nothing executed (gate required).",
                whats_next="Approve the gate to proceed.",
                model=resolve_runner_model(r.spec, model_alias) or "default",
                category=r.spec.get("cost_category", "llm"),
                requires_gate=True)
            with self.conn() as c:
                summary = self.policy.redact(ho.summary)
                hid = db.record_handoff(c, task_id=task_id, runner=runner,
                                        summary=summary, status=ho.status,
                                        person_id=actor or self.person_id,
                                        project_id=eff_pid,
                                        gate_kind=gate_kind)
                db.update_task(c, task_id, status="blocked",
                               whats_done=ho.whats_done,
                               whats_next=ho.whats_next, requires_gate=1)
                if goal_id:
                    db.create_escalation(
                        c, goal_id=goal_id, task_id=task_id, kind="hard_gate",
                        question=gate_reason or "gate approval required")
                approval = self._create_gate_approval(
                    c, task_id=task_id, goal_id=goal_id, project_id=eff_pid,
                    actor=actor, summary=gate_reason, gate_kind=gate_kind,
                    branch=branch, namespace=namespace,
                    resources=extra_resources, gov=gov_res)
            out = {"ok": True, "task_id": task_id, "handoff_id": hid,
                   "status": "blocked", "requires_gate": True,
                   "gate_reason": gate_reason, "gate_kind": gate_kind,
                   "summary": summary, "run_id": None, "live": True,
                   "mode": mode, "async_bg": False, "goal_id": goal_id}
            if approval:
                out["approval_id"] = approval.get("id")
            if gov_res.get("warnings"):
                out["warnings"] = gov_res["warnings"]
            return out

        lock_keys: list[str] = []
        with self.conn() as c:
            lm = self._lock_manager(c)
            lock_res = self._acquire_dispatch_locks(lm, actor, resources, project_id=eff_pid)
            if not lock_res.get("ok"):
                return self._blocked_dispatch_lock(lock_res)
            lock_keys = [lk["resource_key"]
                         for lk in lock_res.get("locks") or []]
            if not goal_id:
                goal_id = self._maybe_create_task_goal(
                    c, title=title, intent=intent, track_id=track_id,
                    sub_track_id=sub_track_id, runner=runner, branch=branch,
                    namespace=namespace, files=file_list, created_by=actor or "",
                    project_id=eff_pid)
            task_id = db.create_task(
                c, track_id=track_id, sub_track_id=sub_track_id, title=title,
                intent=intent, runner=runner, status="running",
                person_id=actor or self.person_id, project_id=eff_pid,
                requires_gate=False, branch=branch, namespace=namespace,
                mode=mode, scope_json=json.dumps(file_list), goal_id=goal_id,
                segment_index=int(segment_index or 0), stage=stage or "",
                resources=extra_resources)
            if lock_keys:
                db.bind_lock_task(c, lock_keys, task_id,
                                  project_id=eff_pid)

        run_id_ref = None
        try:
            policy = self.config.get("policy", {})
            if (not approval_reason and policy.get("standing_dev_approval")
                    and branch in policy.get("dev_branches", [])
                    and namespace in policy.get("dev_namespaces", [])):
                approval_reason = (f"standing dev approval: branch={branch} "
                                   f"namespace={namespace}")

            model = resolve_runner_model(r.spec, model_alias)
            sink = telemetry.DBSink(
                self, track_id=track_id or "", sub_track_id=sub_track_id or "",
                task_id=task_id, task_title=title, runner_id=runner,
                model=model, intent=intent, person_id=actor,
                project_id=eff_pid)
            run_intent = intent
            track_context = self._load_track_context(track_id or "")
            mandatory_rules = self._load_mandatory_rules()
            run_intent = self._enrich_llm_intent(
                run_intent, r.spec, track_context, mandatory_rules)
            if mode == "shadow":
                # Pre-register the run so the shadow worker has a run_id to name
                # its isolated worktree; the runner's on_start reuses it.
                run_id = sink.on_start(
                    runner_id=runner, model=model,
                    track_id=track_id or "", sub_track_id=sub_track_id or "",
                    task_title=title)
                run_id_ref = run_id
                with self.conn() as c:
                    if lock_keys:
                        db.bind_lock_run(c, task_id=task_id, run_id=run_id,
                                         project_id=eff_pid)
                run_intent = self._shadow_preamble(run_id) + "\n\n" + run_intent
            try:
                ho = await r.run_live(
                    intent=run_intent, track=track_id,
                    sub_track=sub_track_id or "",
                    model_alias=model_alias, sink=sink,
                    approval_reason=approval_reason, branch=branch,
                    namespace=namespace)
            except asyncio.CancelledError:
                ho = Handoff(
                    runner=runner, status="blocked",
                    summary=f"[{r.label}] run killed.",
                    whats_done="Run was killed.",
                    whats_next="Reroute or re-dispatch.",
                    model=resolve_runner_model(r.spec, model_alias),
                    category=r.spec.get("cost_category", "compute"))
            except Exception as e:
                ho = Handoff(
                    runner=runner, status="blocked",
                    summary=f"[{r.label}] live run error: {e}",
                    whats_done="Live run failed to start.",
                    whats_next="Inspect logs and retry/reroute.",
                    model=resolve_runner_model(r.spec, model_alias),
                    category=r.spec.get("cost_category", "compute"))
            run_id_ref = sink.run_id or run_id_ref

            summary = self.policy.redact(ho.summary)
            self._note_runner_quota(runner, summary, ho)
            task_status = ho.status
            stub_diag = ho.verify_not_stub(intent)
            if stub_diag:
                task_status = "blocked"
                ho.whats_next = f"⚠ {stub_diag}. Inspect logs & retry/reroute."
            with self.conn() as c:
                if lock_keys and run_id_ref:
                    db.bind_lock_run(c, task_id=task_id, run_id=run_id_ref,
                                     project_id=eff_pid)
                hid = db.record_handoff(c, task_id=task_id, runner=runner,
                                        summary=summary, status=task_status,
                                        person_id=actor or self.person_id,
                                        project_id=eff_pid)
                db.record_cost(c, task_id=task_id, runner=runner,
                               category=ho.category, model=ho.model,
                               tokens_in=est, tokens_out=0,
                               cost_usd=ho.cost_usd,
                               person_id=actor or self.person_id,
                               project_id=eff_pid, track_id=track_id)
                db.update_task(c, task_id, status=task_status,
                               whats_done=ho.whats_done,
                               whats_next=ho.whats_next,
                               requires_gate=1 if ho.requires_gate else 0)
                self._write_task_memory(
                    c, task_id=task_id, run_id=run_id_ref, track_id=track_id,
                    title=title, summary=summary, whats_done=ho.whats_done,
                    whats_next=ho.whats_next, status=task_status,
                    runner=runner, person_id=actor, project_id=eff_pid)
                self._record_goal_checkpoint(
                    c, task_id=task_id, run_id=run_id_ref,
                    status=task_status, summary=summary,
                    whats_done=ho.whats_done, whats_next=ho.whats_next)
                if task_status in ("done", "awaiting_ack", "blocked"):
                    notify.notify_task_completion(
                        c, task_id, thread_id=thread_id, status=task_status)
                result = {
                    "ok": True, "task_id": task_id, "handoff_id": hid,
                    "status": task_status, "requires_gate": ho.requires_gate,
                    "gate_reason": "", "gate_kind": "",
                    "summary": summary, "run_id": sink.run_id, "live": True,
                    "mode": mode, "async_bg": False, "goal_id": goal_id,
                }
                if gov_res.get("warnings"):
                    result["warnings"] = gov_res["warnings"]
                if thread_id:
                    card = {"kind": "dispatch", "runner": runner,
                            "track_id": track_id, "status": task_status,
                            "requires_gate": ho.requires_gate,
                            "gate_reason": result["gate_reason"],
                            "task_id": task_id, "handoff_id": hid,
                            "summary": summary, "run_id": sink.run_id}
                    db.add_message(c, thread_id=thread_id, role="assistant",
                                   content=self._dispatch_blurb(result),
                                   card=card)
            return result
        finally:
            try:
                with self.conn() as c:
                    db.release_locks_for(c, task_id=task_id, run_id=run_id_ref,
                                         project_id="__all__")
            except Exception:
                pass

    def _kill_run(self, run_id: str, outcome: str = "killed") -> dict | None:
        handle = self.live_runs.pop(run_id, None)
        if handle is not None:
            task = getattr(handle, "task", None)
            if task is not None:
                try:
                    if not task.done():
                        task.get_loop().call_soon_threadsafe(task.cancel)
                except Exception:
                    pass
            proc = getattr(handle, "proc", None)
            if proc is not None and getattr(proc, "returncode", None) is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        with self.conn() as c:
            row = db.get_run(c, run_id)
            if row is None:
                return None
            if row.get("finished_at") is None:
                db.finish_run(c, run_id, exit_code=-1, outcome=outcome,
                              pr_url=row.get("pr_url") or "",
                              duration_s=row.get("duration_s") or 0.0)
                db.add_event(c, run_id=run_id, kind="kill",
                             line=f"killed: outcome={outcome}")
            return db.get_run(c, run_id)

    def _next_tier_runner(self, current: str | None) -> str | None:
        tiering = (self.config.get("program") or {}).get("tiering") or {}
        order = [tiering.get(k) for k in
                 ("plan_runner", "worker_runner", "light_runner")
                 if tiering.get(k)]
        if not order:
            return current
        if current in order:
            return order[(order.index(current) + 1) % len(order)]
        return order[0]

    def _run_chat_action(self, action, thread_id, *, mode="dry_run",
                         actor=None, user_content: str = "",
                         project_id=None) -> dict | None:
        """Execute a structured dispatch action the live brain emitted.

        Validated against live tracks/runners; a bad or unknown target is skipped
        (never raises into the chat turn). Appends a dispatch card to the thread.
        In live/shadow mode this launches a non-blocking background run.
        The full user_content is preserved as the worker intent so context is not lost.
        """
        if not action or action.get("type") != "dispatch":
            return None
        track_id = action.get("track_id")
        runner = action.get("runner")
        chat_scope = self.scope or ((None, project_id) if project_id else None)
        with self.conn() as c:
            valid_tracks = {t["id"] for t in db.board(c, scope=chat_scope)}
        if track_id not in valid_tracks or runner not in self.registry.ids():
            return None
        eff = mode if mode in VALID_MODES else "dry_run"
        short_intent = action.get("intent") or "work the next move"
        full_intent = user_content.strip() if user_content else short_intent
        try:
            if eff in ("live", "shadow"):
                return self.dispatch(
                    intent=full_intent,
                    track_id=track_id,
                    sub_track_id=action.get("sub_track_id") or None,
                    runner=runner,
                    branch=action.get("branch", "develop") or "develop",
                    dry_run=False, thread_id=thread_id, async_bg=True, mode=eff,
                    actor=actor, project_id=project_id)
            return self.dispatch(
                intent=full_intent,
                track_id=track_id, sub_track_id=action.get("sub_track_id") or None,
                runner=runner, branch=action.get("branch", "develop") or "develop",
                dry_run=True, thread_id=thread_id, mode="dry_run", actor=actor,
                project_id=project_id)
        except (ValueError, KeyError):
            return None

    # ---- team assignment + pool view helpers -------------------------
    def _sync_assignments(self, c, scope=None) -> tuple[list[dict], list[dict]]:
        scope = scope if scope is not None else self.scope
        board = db.board(c, scope=scope)
        members = db.list_members(c)
        runs = db.active_runs(c)
        locks = db.active_locks(c)
        tasks = db.list_tasks(c, scope=scope)
        suggestions = assign.suggest(board, members, runs, locks, tasks=tasks)
        existing = db.list_assignments(c)
        index = {(a.get("suggested_person_id"), a.get("track_id"),
                  a.get("title")): a
                 for a in existing if a.get("status") == "suggested"}
        for s in suggestions:
            key = (s.get("suggested_person_id"), s.get("track_id"),
                   s.get("title"))
            row = index.get(key)
            if row:
                if (abs(float(row.get("score") or 0.0)
                        - float(s.get("score") or 0.0)) > 1e-9
                        or (row.get("reason") or "") != (s.get("reason") or "")):
                    db.update_assignment(c, row["id"], score=s["score"],
                                         reason=s["reason"])
                s["id"] = row["id"]
            else:
                aid = db.create_assignment(
                    c, track_id=s.get("track_id"),
                    sub_track_id=s.get("sub_track_id"),
                    title=s.get("title") or "Next move",
                    suggested_person_id=s.get("suggested_person_id"),
                    score=s.get("score") or 0.0,
                    reason=s.get("reason") or "", status="suggested")
                s["id"] = aid
        return db.list_assignments(c), suggestions

    def _get_topology(self, project_id: str | None = None) -> dict:
        """Live agent topology: nodes + directed edges grounded in director.db.

        When project_id is given, counts are scoped to that project so the
        graph reflects the selected project's work.
        """
        pid = (project_id or "").strip() or None
        with self.conn() as c:
            members = db.list_members(c)
            active_runs = (db.active_runs(c, project_id=pid) if pid
                           else db.active_runs(c))
            if pid:
                recent_runs = [dict(r) for r in c.execute(
                    "SELECT * FROM agent_runs WHERE finished_at IS NOT NULL "
                    "AND project_id IS ? ORDER BY finished_at DESC LIMIT 6",
                    (pid,)).fetchall()]
                handoff_count = c.execute(
                    "SELECT COUNT(*) n FROM handoffs WHERE project_id IS ?",
                    (pid,)).fetchone()["n"]
                decision_count = c.execute(
                    "SELECT COUNT(*) n FROM decisions WHERE project_id IS ?",
                    (pid,)).fetchone()["n"]
                task_count = c.execute(
                    "SELECT COUNT(*) n FROM tasks WHERE project_id IS ?",
                    (pid,)).fetchone()["n"]
                member_msg_counts = {
                    r["person_id"]: r["n"] for r in c.execute(
                        "SELECT ct.person_id, COUNT(*) n FROM chat_messages cm "
                        "JOIN chat_threads ct ON ct.id = cm.thread_id "
                        "WHERE cm.role='user' AND ct.person_id IS NOT NULL "
                        "AND ct.project_id IS ? GROUP BY ct.person_id",
                        (pid,)).fetchall()
                }
                runner_counts = {
                    r["runner_id"]: r["n"] for r in c.execute(
                        "SELECT runner_id, COUNT(*) n FROM agent_runs "
                        "WHERE project_id IS ? GROUP BY runner_id",
                        (pid,)).fetchall()
                }
            else:
                recent_runs = [dict(r) for r in c.execute(
                    "SELECT * FROM agent_runs WHERE finished_at IS NOT NULL "
                    "ORDER BY finished_at DESC LIMIT 6").fetchall()]
                handoff_count = c.execute(
                    "SELECT COUNT(*) n FROM handoffs").fetchone()["n"]
                decision_count = c.execute(
                    "SELECT COUNT(*) n FROM decisions").fetchone()["n"]
                task_count = c.execute(
                    "SELECT COUNT(*) n FROM tasks").fetchone()["n"]
                member_msg_counts = {
                    r["person_id"]: r["n"] for r in c.execute(
                        "SELECT ct.person_id, COUNT(*) n FROM chat_messages cm "
                        "JOIN chat_threads ct ON ct.id = cm.thread_id "
                        "WHERE cm.role='user' AND ct.person_id IS NOT NULL "
                        "GROUP BY ct.person_id").fetchall()
                }
                runner_counts = {
                    r["runner_id"]: r["n"] for r in c.execute(
                        "SELECT runner_id, COUNT(*) n FROM agent_runs "
                        "GROUP BY runner_id").fetchall()
                }

        mon = self.monitor.status()
        total_kicks = int(mon.get("total_kicks") or 0)
        mon_model = str((self.config.get("monitor") or {}).get("model") or "")

        nodes = [
            {"id": "orchestrator", "label": "Orchestrator Brain",
             "kind": "orchestrator",
             "duty": "Routes chat, vets policy, dispatches workers, manages gates",
             "model": str((self.config.get("program") or {}).get("name") or "VOYAGE"),
             "status": "active"},
            {"id": "rag", "label": "Team Context RAG", "kind": "rag",
             "duty": "FTS5 BM25 retrieval of team-context markdown pack",
             "model": "sqlite-fts5", "status": "active"},
            {"id": "monitor", "label": "Sonnet Monitor", "kind": "monitor",
             "duty": f"Periodic sweep — kicks stuck runs ({total_kicks} total kicks)",
             "model": mon_model or "monitor",
             "status": "active" if mon.get("enabled") else "idle"},
            {"id": "decision_ledger", "label": "Decision Ledger", "kind": "ledger",
             "duty": f"{decision_count} decision(s) logged (open/resolved)",
             "model": "sqlite", "status": "active"},
            {"id": "work_tracks", "label": "Work Tracks", "kind": "tracks",
             "duty": f"{task_count} task(s) across all tracks",
             "model": "sqlite", "status": "active"},
        ]

        for m in members:
            nodes.append({
                "id": f"crew_{m['person_id']}",
                "label": m.get("display_name") or m["person_id"],
                "kind": "crew",
                "duty": f"Role: {m.get('role','member')} · Status: {m.get('status','offline')}",
                "model": "",
                "status": m.get("status") or "offline",
                "person_id": m["person_id"],
            })

        seen: set = set()
        workers_added = []
        for run in (active_runs + recent_runs):
            rid = run["run_id"]
            if rid in seen or len(seen) >= 8:
                break
            seen.add(rid)
            workers_added.append(run)
            is_active = run.get("finished_at") is None
            nodes.append({
                "id": f"worker_{rid}",
                "label": run.get("runner_id") or "worker",
                "kind": "worker",
                "duty": (f"track={run.get('track_id','?')} "
                         f"phase={run.get('phase','?')}"),
                "model": run.get("model") or "",
                "status": "running" if is_active else (run.get("outcome") or "done"),
                "run_id": rid,
            })

        edges = [
            {"from": "orchestrator", "to": "rag",
             "flow_type": "RAG read", "count": max(task_count, 1)},
            {"from": "orchestrator", "to": "decision_ledger",
             "flow_type": "decision", "count": max(decision_count, 1)},
            {"from": "orchestrator", "to": "work_tracks",
             "flow_type": "handoff", "count": max(handoff_count, 1)},
            {"from": "monitor", "to": "orchestrator",
             "flow_type": "monitor kick", "count": max(total_kicks, 1)},
            {"from": "orchestrator", "to": "monitor",
             "flow_type": "check", "count": 1},
        ]

        for m in members:
            pid = m["person_id"]
            cnt = member_msg_counts.get(pid, 0)
            if cnt > 0:
                edges.append({"from": f"crew_{pid}", "to": "orchestrator",
                              "flow_type": "prompt", "count": cnt})

        for run in workers_added:
            rid = run["run_id"]
            edges.append({"from": "orchestrator", "to": f"worker_{rid}",
                         "flow_type": "dispatch", "count": 1})
            edges.append({"from": f"worker_{rid}", "to": "orchestrator",
                         "flow_type": "handoff",
                         "count": runner_counts.get(run.get("runner_id") or "", 1)})

        return {"ok": True, "nodes": nodes, "edges": edges}

    def _team_snapshot(self, c) -> dict:
        assignments, suggestions = self._sync_assignments(c)
        members = [self._member_view(m) for m in db.list_members(c)]
        return {
            "members": members,
            "locks": db.active_locks(c),
            "assignments": assignments,
            "suggestions": suggestions,
            "pool": db.pool_summary(c),
            "runs": db.active_runs(c),
            "board": db.board(c, scope=self.scope),
        }

    @staticmethod
    def _dispatch_blurb(result) -> str:
        if result.get("requires_gate"):
            return (f"⚠ **Gate required** — `{result['gate_reason']}`. "
                    f"Dispatch held as `{result['status']}` (task `{result['task_id']}`).")
        return (f"✓ Dispatched worker → **{result['status']}** "
                f"(task `{result['task_id']}`, handoff `{result['handoff_id']}`).")

    # ---- admin auth (Cf-Access email header OR bearer token) -----------
    @staticmethod
    def _is_admin_request(headers: dict | None) -> bool:
        h = {k.lower(): v for k, v in (headers or {}).items()}
        admin_emails = {
            e.strip().lower()
            for e in os.environ.get("DIRECTOR_ADMIN_EMAILS", "").split(",")
            if e.strip()
        }
        cf_email = h.get("cf-access-authenticated-user-email", "").strip().lower()
        if cf_email and admin_emails and cf_email in admin_emails:
            return True
        token = os.environ.get("DIRECTOR_MCP_ADMIN_TOKEN", "").strip()
        auth = h.get("authorization", "")
        if token and auth.startswith("Bearer ") and auth[7:].strip() == token:
            return True
        return False

    # ---- identity + actor helpers --------------------------------------
    def _me_person_id(self, headers: dict | None = None) -> str:
        """Authenticated identity, matching the /api/me person_id exactly."""
        principal = self._principal
        if principal is not None:
            return principal.user_id
        cf_email = ""
        if headers:
            h = {k.lower(): v for k, v in headers.items()}
            cf_email = h.get("cf-access-authenticated-user-email", "").strip()
        return (cf_email or self.person_id
                or os.environ.get("VOYAGE_DEFAULT_USER")
                or os.environ.get("DIRECTOR_DEFAULT_USER", "local")
                or "local")

    def _actor_can(self, c, principal, capability: str, actor: str | None,
                   project_id: str | None = None) -> bool:
        """Capability check for an effective actor (local-mode legacy roster
        fallback keeps single-user installs backward compatible)."""
        if principal is None:
            return False
        if self.access.mode != "local":
            return self.access.has(principal, capability, project_id)
        if actor and actor != principal.user_id:
            if not self.access.has_user_access_data(actor):
                m = db.get_member(c, actor)
                if not m:
                    return False
                role = (m.get("role") or "").strip().lower()
                if role == "lead" and capability in (
                        "gate.approve", "gate.approve.protected",
                        "work.override_locks", "work.manage"):
                    return True
                return False
            actor_principal = self.access.principal_for_user(actor)
            return self.access.has(actor_principal, capability, project_id)
        return self.access.has(principal, capability, project_id)

    def _chat_actor(self, body: dict, headers: dict | None = None) -> str:
        """Actor for chat/thread creation; defaults to the /api/me identity."""
        return (body.get("actor") or body.get("person_id")
                or body.get("member") or self._me_person_id(headers))

    def _project_for(self, body: dict | None = None) -> str | None:
        """Effective project for single-project chat/thread scoping."""
        if self.project_id:
            return self.project_id
        return ((body or {}).get("project_id") or "").strip() or None

    def _list_projects(self) -> list[dict]:
        """Configured projects + dynamically discovered config/projects/*.yaml."""
        out: list[dict] = []
        seen: set[str] = set()
        for p in (self.config.get("projects") or []):
            if not isinstance(p, dict):
                p = {"id": str(p)}
            pid = str(p.get("id") or "").strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            out.append({
                "id": pid,
                "name": str(p.get("name") or pid),
                "description": str(p.get("description") or ""),
                "template": p.get("template"),
            })
        for p in discover_projects():
            if p["id"] in seen:
                continue
            seen.add(p["id"])
            out.append(p)
        return out

    def _decide_approval_request(self, approval_id: str, body: dict,
                                 headers: dict | None = None):
        """Unified approval decision: approve resumes dispatch, deny blocks."""
        principal = self._principal
        decision = (body.get("decision") or body.get("action") or "approve")
        note = (body.get("note") or body.get("decision_note")
                or body.get("approval_note") or body.get("answer") or "")
        actor = (body.get("actor") or body.get("person_id")
                 or body.get("member")
                 or (principal.user_id if principal else self.person_id) or "")
        with self.conn() as c:
            appr = self.governance.get_approval(c, approval_id)
            if not appr:
                return 404, {"ok": False, "code": "not_found",
                             "error": "unknown approval request"}
            if appr.get("status") != "pending":
                return 409, {"ok": False, "code": "not_pending",
                             "error": f"approval is already {appr.get('status')}"}
            req_cap = appr.get("required_capability") or "gate.approve"
            if not self._actor_can(c, principal, req_cap, actor,
                                   appr.get("project_id") or None):
                return 403, {
                    "ok": False, "code": "rbac_forbidden",
                    "capability": req_cap,
                    "project_id": appr.get("project_id") or "",
                    "approval_id": approval_id,
                    "error": f"forbidden: requires {req_cap}",
                }
            status, res = self.governance.decide_approval(
                c, approval_id, decision, actor=actor, note=note)
            if status != 200:
                return status, res
            if res.get("decision") == "deny":
                return 200, {
                    "ok": True, "approval": res.get("approval"),
                    "decision": "deny", "status": "denied",
                    "task_id": appr.get("task_id"),
                    "gate_kind": (appr.get("payload") or {}).get("gate_kind") or "",
                }
            task_id = appr.get("task_id")
            payload = appr.get("payload") or {}
        if not task_id:
            return 200, {"ok": True, "approval": res.get("approval"),
                         "decision": "approve", "status": "approved"}
        with self.conn() as c:
            task = db.get_task(c, task_id)
        if not task:
            return 200, {"ok": True, "approval": res.get("approval"),
                         "decision": "approve", "status": "running",
                         "task_id": task_id}
        orig_intent = (task.get("intent") or task.get("title") or "").strip()
        approval_note = (note or "").strip()
        resume_intent = (
            f"[GATE-APPROVED] approved by {actor or 'system'}"
            + (f": {approval_note}" if approval_note else "")
            + f"\n\n{orig_intent}")
        orig_mode = (task.get("mode") or "").strip()
        if orig_mode not in VALID_MODES:
            orig_mode = ("dry_run" if os.environ.get("CAPTAIN_DISABLE_LIVE")
                         else "live")
        req_mode = (body.get("mode") or "").strip()
        if req_mode in VALID_MODES:
            orig_mode = req_mode
        resume_files = self._normalize_files(
            body.get("files"), task.get("scope_json"))
        resumed = None
        resume_error = None
        try:
            resumed = self.dispatch(
                intent=resume_intent,
                track_id=task.get("track_id"),
                sub_track_id=task.get("sub_track_id"),
                runner=(body.get("runner") or task.get("runner")
                        or self._default_worker_runner()),
                branch=(body.get("branch") or task.get("branch")
                        or payload.get("branch") or ""),
                namespace=(body.get("namespace") or task.get("namespace")
                           or payload.get("namespace") or ""),
                resources=(payload.get("resources") if isinstance(
                    payload.get("resources"), dict) else None),
                files=resume_files if resume_files else None,
                dry_run=(orig_mode == "dry_run"),
                mode=orig_mode, thread_id=body.get("thread_id"),
                actor=actor, approved=True, goal_id=task.get("goal_id"),
                segment_index=int(task.get("segment_index") or 0),
                async_bg=False)
        except Exception as exc:
            resume_error = str(exc)
        out = {
            "ok": True, "approval": res.get("approval"), "decision": "approve",
            "status": "running", "task_id": task_id, "approved_by": actor,
            "gate_kind": payload.get("gate_kind") or "",
            "resumed": resumed,
            "resumed_task_id": (resumed or {}).get("task_id"),
            "run_id": (resumed or {}).get("run_id"),
        }
        if resume_error:
            out["resume_error"] = resume_error
        return 200, out

    # ---- request router (shared by HTTP server + tests) ---------------
    def route(self, method: str, path: str, body: dict | None,
              headers: dict | None = None,
              remote_addr: str | None = None) -> tuple[int, dict]:
        body = body or {}
        method = (method or "GET").upper()
        try:
            principal = self.access.authenticate(headers or {}, remote_addr)
            if path.startswith("/api/"):
                if principal is None:
                    return 401, {
                        "ok": False,
                        "code": self.access.last_error_code or "unauthenticated",
                        "error": (self.access.last_error_message
                                  or "authentication required"),
                    }
                self._principal = principal
                project_id = self.access._project_from_request(body, path)
                if project_id is None and self.project_id:
                    project_id = self.project_id
                deny = self.access.authorize(
                    method, path, body, principal, project_id=project_id)
                if deny is not None:
                    return deny
            else:
                self._principal = principal
            if method == "GET":
                return self._get(path, headers=headers)
            if method == "POST":
                return self._post(path, body, headers=headers)
            if method in ("PUT", "DELETE"):
                return self._access_write(method, path, body, headers=headers)
            return 405, {"error": "method not allowed"}
        except (ValueError, KeyError) as e:
            return 400, {"error": str(e)}

    def _get_scope(self, query_params: dict):
        """Return effective scope tuple for GET requests.

        Prefers harness-level scope; falls back to ?project_id= query param
        for project-only filtering (person_id=None).
        """
        if self.scope:
            return self.scope
        qp_pid = (query_params.get("project_id") or "").strip()
        if qp_pid:
            return (None, qp_pid)
        return None

    def _get(self, path, *, headers: dict | None = None):
        query_params: dict = {}
        if "?" in path:
            from urllib.parse import parse_qs
            path, qs = path.split("?", 1)
            query_params = {k: v[0] for k, v in parse_qs(qs).items()}
        with self.conn() as c:
            if path == "/api/context/search":
                q = (query_params.get("q") or query_params.get("query") or "").strip()
                if not q:
                    return 400, {"error": "query is required"}
                res = context_rag.retrieve(
                    c, q,
                    track_id=query_params.get("track_id") or None,
                    kind=query_params.get("kind") or None,
                    top_k=int(query_params.get("top_k") or 4),
                    token_budget=(int(query_params["token_budget"])
                                  if query_params.get("token_budget") else None))
                return 200, {"ok": True, **res}
            if path == "/api/me":
                principal = self._principal
                cf_email = ""
                if headers:
                    h = {k.lower(): v for k, v in headers.items()}
                    cf_email = h.get("cf-access-authenticated-user-email", "").strip()
                person_id = (principal.user_id if principal is not None else
                             (cf_email or self.person_id
                              or os.environ.get("VOYAGE_DEFAULT_USER")
                              or os.environ.get("DIRECTOR_DEFAULT_USER", "local")
                              or "local"))
                email = (principal.email if principal is not None and principal.email
                         else (cf_email or None))
                return 200, {"ok": True, "person_id": person_id,
                             "email": email}
            if path == "/api/me/capabilities":
                project_ids = [p["id"] for p in self._list_projects()]
                return 200, self.access.me_capabilities(
                    self._principal, project_ids=project_ids)
            if path == "/api/me/tokens":
                return 200, self.access.list_tokens(
                    owner_user_id=self._principal.user_id)
            if path == "/api/admin/access/overview":
                projects = self._list_projects()
                return 200, self.access.overview(
                    project_ids=[p["id"] for p in projects], projects=projects)
            if path == "/api/admin/access/users":
                return 200, self.access.list_users()
            if path == "/api/admin/access/roles":
                return 200, self.access.list_roles()
            if path == "/api/admin/access/tokens":
                return 200, self.access.list_tokens()
            if path == "/api/admin/access/audit":
                return 200, self.access.list_audit(
                    limit=query_params.get("limit") or 100,
                    actor=query_params.get("actor") or None,
                    action=query_params.get("action") or None,
                    allowed=query_params.get("allowed"))
            if path == "/api/admin/access/matrix":
                return 200, self.access.admin_matrix(
                    project_id=(query_params.get("project_id") or "").strip()
                    or None)
            if path == "/api/projects":
                projects = self._list_projects()
                principal = self._principal
                if (principal is not None and self.access.mode != "local"
                        and not self.access.is_admin(principal)):
                    allowed = {m["project_id"] for m in
                               self.access.project_memberships_for(
                                   principal.user_id)}
                    projects = [p for p in projects if p.get("id") in allowed]
                enriched = []
                for p in projects:
                    item = dict(p)
                    try:
                        info = self._template_info(c, p.get("id"), p)
                        item.setdefault("template", info.get("template"))
                        item.update({
                            "template": info.get("template"),
                            "template_name": info.get("template_name"),
                            "terminology": info.get("terminology"),
                            "stages": info.get("stages"),
                            "artifacts": info.get("artifacts"),
                            "resources": info.get("resources"),
                            "enabled_panels": info.get("enabled_panels"),
                            "labels": info.get("labels"),
                        })
                    except Exception:
                        pass
                    enriched.append(item)
                return 200, {"ok": True, "projects": enriched}
            if path == "/api/config":
                return 200, self.config_view()
            if path == "/api/monitor/status":
                return 200, self.monitor.status()
            if path == "/api/train/status":
                qp_project = (query_params.get("project_id") or "").strip() or (
                    self.project_id or "")
                return 200, train.status(c, self.config, project_id=qp_project)
            if path == "/api/train/slots":
                qp_project = (query_params.get("project_id") or "").strip() or (
                    self.project_id or "")
                return 200, {"ok": True, "slots": train.list_slots(
                    c, self.config, project_id=qp_project),
                    "config": train.cfg_of(self.config)}
            if path == "/api/goals":
                qp_project = (query_params.get("project_id") or "").strip() or None
                return 200, {"ok": True, "goals": db.list_goals(
                    c, status=query_params.get("status") or None,
                    project_id=qp_project,
                    track_id=query_params.get("track_id") or None)}
            if path.startswith("/api/goals/"):
                gid = path.split("/")[3] if len(path.split("/")) >= 4 else ""
                goal = db.get_goal(c, gid)
                if not goal:
                    return 404, {"ok": False, "error": "unknown goal"}
                return 200, {
                    "ok": True, "goal": goal,
                    "tasks": db.list_goal_tasks(c, gid),
                    "checkpoints": db.list_checkpoints(c, gid),
                    "escalations": db.list_escalations(c, goal_id=gid),
                    "continuations": db.count_goal_continuations(c, gid),
                }
            if path == "/api/memory":
                q = (query_params.get("q") or "").strip()
                with_kind = query_params.get("kind") or None
                if q:
                    res = context_rag.retrieve(
                        c, q, kind=with_kind,
                        top_k=int(query_params.get("top_k") or 8),
                        token_budget=(int(query_params["token_budget"])
                                      if query_params.get("token_budget") else None))
                    chunks = [ch for ch in res.get("chunks") or []
                              if str(ch.get("path") or "").startswith(
                                  context_rag.MEMORY_PATH_PREFIX)]
                    return 200, {"ok": True, "chunks": chunks,
                                 "tokens": sum(ch.get("tokens", 0) for ch in chunks)}
                rows = [dict(r) for r in c.execute(
                    "SELECT chunk_id, path, kind, track_id, scope, title, body, "
                    "updated_at FROM context_chunks WHERE path LIKE 'memory/%' "
                    "ORDER BY updated_at DESC LIMIT 200").fetchall()]
                return 200, {"ok": True, "chunks": rows}
            if path == "/api/tracks":
                scope = self._get_scope(query_params)
                # Unscoped harness: idempotently seed configured project
                # tracks so each project loads its own distinct board.
                if scope and scope[0] is None and scope[1]:
                    qp = scope[1]
                    project_ids = {p.get("id") for p in self._list_projects()}
                    if qp in project_ids:
                        try:
                            scoped = load_scoped_config(
                                self.person_id or "local", qp)
                            db.seed_tracks(c, scoped.get("tracks") or [],
                                           person_id=None, project_id=qp)
                        except Exception:
                            pass
                rows = db.board(c, scope=scope)
                return 200, {"tracks": rows}
            if path == "/api/tasks":
                return 200, {"tasks": db.list_tasks(c, scope=self._get_scope(query_params))}
            if path.startswith("/api/tasks/") and path.endswith("/logs"):
                parts = path.split("/")
                if len(parts) == 5 and parts[3]:
                    try:
                        limit = int(query_params.get("limit") or 200)
                    except (TypeError, ValueError):
                        limit = 200
                    return self.task_logs(c, parts[3],
                                          limit=max(1, min(limit, 1000)))
            if path == "/api/handoffs":
                return 200, {"handoffs": db.handoff_feed(c, scope=self._get_scope(query_params))}
            if path == "/api/acks":
                return 200, {"acks": db.list_acks(c)}
            if path == "/api/todos":
                return 200, {"todos": db.list_todos(c)}
            if path == "/api/threads":
                actor = query_params.get("actor") or None
                qp_project = (query_params.get("project_id") or "").strip() or None
                return 200, {"threads": db.list_threads(
                    c, actor=actor, project_id=qp_project or self.project_id)}
            if path == "/api/threads/canonical":
                actor = (query_params.get("actor") or "").strip() or None
                qp_project = ((query_params.get("project_id") or "").strip()
                              or self.project_id or None)
                thread = db.find_project_thread(
                    c, actor or self._me_person_id(headers), qp_project)
                return 200, {"ok": True,
                             "thread_id": (thread or {}).get("id"),
                             "thread": thread}
            if path.startswith("/api/threads/") and path.endswith("/messages"):
                tid = path.split("/")[3]
                actor = query_params.get("actor") or None
                return 200, {"messages": db.get_messages(c, tid, actor=actor)}
            if path == "/api/decisions":
                status_f = query_params.get("status") or None
                track_f = query_params.get("track_id") or None
                qp_project = ((query_params.get("project_id") or "").strip()
                              or self.project_id or None)
                return 200, {"decisions": db.list_decisions(
                    c, status=status_f, track_id=track_f,
                    project_id=qp_project)}
            if path == "/api/agents":
                policy = self.config.get("policy") or {}
                silent_s = policy.get("silent_hang_s",
                                      telemetry.DEFAULT_SILENT_HANG_S)
                names = {m["person_id"]: (m.get("display_name")
                                          or m["person_id"])
                         for m in db.list_members(c)}
                agents_project = ((query_params.get("project_id") or "").strip()
                                  or self.project_id)
                active = telemetry.watchdog_view(
                    db.active_runs(c, project_id=agents_project),
                    silent_hang_s=silent_s)
                for a in active:
                    pid = a.get("person_id") or ""
                    a["member_name"] = names.get(pid, pid)
                watchdog = [a for a in active if a.get("stuck")]
                return 200, {"agents": active, "runs": active,
                             "watchdog": watchdog}
            if path == "/api/agents/kpis":
                policy = self.config.get("policy") or {}
                return 200, db.agent_kpis(
                    c, silent_hang_s=policy.get("silent_hang_s",
                                                telemetry.DEFAULT_SILENT_HANG_S))
            if path.startswith("/api/agents/") and path.endswith("/log"):
                parts = path.split("/")
                if len(parts) == 5:
                    rid = parts[3]
                    lines = db.run_log_tail(c, rid)
                    return 200, {"run_id": rid, "lines": lines, "log": lines}
            if path == "/api/cost":
                cost_project = ((query_params.get("project_id") or "").strip()
                                or self.project_id)
                roll = db.cost_rollup(c, project_id=cost_project)
                roll["budget_usd"] = self.config["program"].get("budget_usd", 0)
                roll["remaining_usd"] = roll["budget_usd"] - roll["total_usd"]
                return 200, roll
            if path == "/api/team/members":
                members = [self._member_view(m) for m in db.list_members(c)]
                return 200, {"members": members}
            if path == "/api/team/locks":
                locks_project = ((query_params.get("project_id") or "").strip()
                                 or self.project_id)
                return 200, {"locks": (
                    db.active_locks(c, project_id=locks_project)
                    if locks_project else db.active_locks(c))}
            if path == "/api/team/assignments":
                rows, suggestions = self._sync_assignments(
                    c, scope=self._get_scope(query_params))
                return 200, {"assignments": rows, "suggestions": suggestions}
            if path == "/api/team/pool":
                return 200, db.pool_summary(c)
            if path == "/api/team/graph":
                return 200, self._team_snapshot(c)
            if path == "/api/topology":
                qp_project = ((query_params.get("project_id") or "").strip()
                              or self.project_id or None)
                return 200, self._get_topology(project_id=qp_project)
            if path == "/api/telemetry":
                policy = self.config.get("policy") or {}
                silent_s = policy.get("silent_hang_s", telemetry.DEFAULT_SILENT_HANG_S)
                active = db.active_runs(c)
                events = [dict(r) for r in c.execute(
                    "SELECT * FROM agent_events ORDER BY id DESC LIMIT 200"
                ).fetchall()]
                kpis = db.agent_kpis(c, silent_hang_s=silent_s)
                bottlenecks = [dict(r) for r in c.execute(
                    "SELECT * FROM bottleneck_metrics ORDER BY id DESC LIMIT 50"
                ).fetchall()]
                return 200, {
                    "ok": True,
                    "active_runs": active,
                    "recent_events": events[:50],
                    "kpis": kpis,
                    "bottleneck_metrics": bottlenecks,
                }
            if path == "/api/voyage/overview":
                qp_project = (query_params.get("project_id") or "").strip() or None
                scope = (None, qp_project) if qp_project else self.scope
                active = db.active_runs(c)
                policy = self.config.get("policy") or {}
                silent_s = policy.get("silent_hang_s", telemetry.DEFAULT_SILENT_HANG_S)
                agents = telemetry.watchdog_view(active, silent_hang_s=silent_s)
                lanes = [a for a in agents if not a.get("finished_at")]
                stalls = [a for a in agents if a.get("stuck")]
                locks = db.active_locks(c)
                kpis = db.agent_kpis(c, silent_hang_s=silent_s)
                bm = [dict(r) for r in c.execute(
                    "SELECT * FROM bottleneck_metrics ORDER BY id DESC LIMIT 20"
                ).fetchall()]
                mon = self.monitor.status()
                return 200, {
                    "ok": True,
                    "project_id": qp_project,
                    "lanes": lanes,
                    "stalls": stalls,
                    "bottlenecks": bm,
                    "locks": locks,
                    "telemetry": {"runner_cooldowns": mon.get("runner_cooldowns", {}),
                                  "phase_time_pct": kpis.get("phase_time_pct", {}),
                                  "top_stuck_causes": kpis.get("top_stuck_causes", [])},
                    "stages": kpis.get("phase_time_pct", {}),
                }
            if path == "/api/mcp":
                principal = self._principal
                if not self._is_admin_request(headers):
                    if not (principal is not None
                            and principal.auth_method == "token") \
                            and self.access.mode == "local":
                        return 403, {"ok": False,
                                     "error": "forbidden: admin credentials required"}
                qp_pid = (query_params.get("project_id") or "").strip() or None
                return 200, mcp_hub.mcp_get_info(self, principal, qp_pid)
            if path == "/api/mcp/hub":
                qp_pid = ((query_params.get("project_id") or "").strip()
                          if "project_id" in query_params else None)
                return 200, mcp_hub.hub_summary(
                    c, self.access, self._principal, project_id=qp_pid)
            if path == "/api/mcp/servers":
                qp_pid = ((query_params.get("project_id") or "").strip()
                          if "project_id" in query_params else None)
                summary = mcp_hub.hub_summary(
                    c, self.access, self._principal, project_id=qp_pid)
                return 200, {"ok": True, "project_id": qp_pid or "",
                             "servers": summary.get("servers", [])}
            if path == "/api/mcp/tools":
                qp_pid = ((query_params.get("project_id") or "").strip()
                          if "project_id" in query_params else None)
                return 200, mcp_hub.unified_catalog(
                    c, self.access, self._principal, project_id=qp_pid)
            if path == "/api/mcp/audit":
                principal = self._principal
                can_audit = self.access.has(principal, "audit.read")
                user_filter = None if can_audit else (
                    principal.user_id if principal else None)
                since_raw = query_params.get("since_id")
                try:
                    since_id = int(since_raw) if since_raw not in (None, "") else None
                except (TypeError, ValueError):
                    since_id = None
                return 200, mcp_hub.list_audit(
                    c, limit=query_params.get("limit") or 100,
                    direction=query_params.get("direction") or None,
                    status=query_params.get("status") or None,
                    tool=query_params.get("tool") or None,
                    since_id=since_id, user_id=user_filter)
            m_srv_tools = re.match(r"^/api/mcp/servers/([^/]+)/tools$", path)
            if m_srv_tools:
                srv = mcp_hub.get_server(c, m_srv_tools.group(1))
                if not srv:
                    return 404, {"ok": False, "error": "unknown MCP server"}
                qp_pid = (query_params.get("project_id") or "").strip()
                if qp_pid and (srv.get("scope") == "project"
                               and srv.get("project_id") != qp_pid):
                    return 404, {"ok": False, "error": "unknown MCP server"}
                return 200, {"ok": True, "server_id": srv["id"],
                             "tools": mcp_hub.list_server_tools(c, srv["id"])}
            if path == "/api/governance/rules":
                qp_pid = (query_params.get("project_id") or "").strip()
                return 200, self.governance.list_rules(c, qp_pid)
            if path == "/api/governance/events":
                since_raw = query_params.get("since_id")
                try:
                    since_id = int(since_raw) if since_raw not in (None, "") else None
                except (TypeError, ValueError):
                    since_id = None
                return 200, self.governance.list_events(
                    c, limit=query_params.get("limit") or 100,
                    category=query_params.get("category") or None,
                    outcome=query_params.get("outcome") or None,
                    rule_id=query_params.get("rule_id") or None,
                    project_id=(query_params.get("project_id") or "").strip() or None,
                    since_id=since_id)
            if path == "/api/governance/approvals":
                try:
                    self.governance.expire_and_escalate(c)
                except Exception:
                    pass
                qp_pid = (query_params.get("project_id") or "").strip() or None
                status = query_params.get("status")
                if status is None:
                    status = "pending"
                if status == "all":
                    status = None
                return 200, self.governance.list_approvals(
                    c, status=status, project_id=qp_pid,
                    access=self.access, principal=self._principal)
            if path == "/api/governance/escalations":
                qp_pid = (query_params.get("project_id") or "").strip() or None
                rows = db.list_escalations(
                    c, status=query_params.get("status") or "open")
                if qp_pid:
                    rows = [r for r in rows if (r.get("project_id") or "") == qp_pid]
                return 200, {"ok": True, "escalations": rows}
            if path == "/api/governance/summary":
                qp_pid = (query_params.get("project_id") or "").strip()
                return 200, self.governance.summary(c, qp_pid)
            if path == "/api/governance/paused":
                qp_pid = (query_params.get("project_id") or "").strip()
                return 200, governance.list_paused_tracks(c, qp_pid)
            if path == "/api/governance/way-of-working/metrics":
                qp_pid = (query_params.get("project_id") or "").strip()
                return 200, governance.get_outcome_metric(c, qp_pid)
            if path == "/api/governance/way-of-working/author-hour":
                qp_pid = (query_params.get("project_id") or "").strip()
                return 200, governance.get_author_hour(c, qp_pid)
            if path == "/api/workspaces/templates":
                templates = workspaces.load_templates(config_dir())
                qp_pid = (query_params.get("project_id") or "").strip() or None
                tpl_list = []
                for tid, t in templates.items():
                    tpl_list.append({
                        "id": tid, "name": t.get("name") or tid,
                        "description": t.get("description") or "",
                        "terminology": workspaces.terminology(t),
                        "stages": t.get("stages") or [],
                        "resources": workspaces.resource_specs(t),
                        "artifacts": t.get("artifacts") or [],
                        "enabled_panels": t.get("enabled_panels") or [],
                        "labels": t.get("labels") or {},
                    })
                current = None
                if qp_pid:
                    current = self._template_info(c, qp_pid)
                return 200, {
                    "ok": True,
                    "templates": tpl_list,
                    "default": workspaces.DEFAULT_TEMPLATE_ID,
                    "current": current,
                }
            if path == "/api/daemon/policy":
                qp_pid = (query_params.get("project_id") or self.project_id
                          or "")
                return 200, self.governance.daemon_policy(c, qp_pid)
            if path == "/api/daemon/nodes":
                person_id = self._me_person_id(headers)
                nodes = db.list_daemon_nodes(c, person_id)
                return 200, {"ok": True, "nodes": nodes}
        return 404, {"error": "not found"}

    def task_logs(self, c, task_id: str, limit: int = 200):
        """Latest human-readable log lines for a task (agent_runs + agent_events)."""
        task = db.get_task(c, task_id)
        runs = [dict(r) for r in c.execute(
            "SELECT * FROM agent_runs WHERE task_id=? "
            "ORDER BY COALESCE(started_at,'') DESC, run_id DESC",
            (task_id,)).fetchall()]
        if not task and not runs:
            return 404, {"error": "unknown task"}
        run = runs[0] if runs else None
        lines: list[dict] = []
        if run:
            ev_rows = [dict(r) for r in c.execute(
                "SELECT * FROM agent_events WHERE run_id=? ORDER BY id ASC",
                (run["run_id"],)).fetchall()][-limit:]
            last_text = ""
            for ev in ev_rows:
                kind = ev.get("kind") or "line"
                phase = ev.get("phase") or ""
                raw = ev.get("line") or ""
                if kind == "line":
                    texts = format_log_line(raw)
                elif kind == "phase":
                    texts = [raw or (f"phase -> {phase}" if phase else "")]
                elif kind == "start":
                    texts = [raw or "run started"]
                elif kind == "finish":
                    texts = [f"finish: {raw}" if raw else "finish"]
                elif kind in ("kill", "reroute", "monitor_kick"):
                    texts = [raw or kind.replace("_", " ")]
                else:
                    texts = format_log_line(raw)
                for text in texts:
                    text = (text or "").strip()
                    if not text or text == last_text:
                        continue
                    last_text = text
                    lines.append({
                        "ts": ev.get("ts") or "",
                        "kind": kind,
                        "phase": phase,
                        "stream": ev.get("stream") or "",
                        "text": text,
                    })
        status = str((task or {}).get("status") or "")
        if not status and run:
            status = str(run.get("outcome") or (
                "running" if not run.get("finished_at") else "done"))
        last_line = ""
        if run:
            raw_last = str(run.get("last_line") or "").strip()
            if raw_last:
                if raw_last[0] in "{[":
                    fmtd = format_log_line(raw_last)
                    last_line = fmtd[0] if fmtd else ""
                else:
                    last_line = _clip_log(raw_last, 240)
                if last_line.lower() in ("step_start", "step_finish"):
                    last_line = last_line.replace("_", " ")
        running = status in ("running", "pending", "queued")
        return 200, {
            "ok": True,
            "task_id": task_id,
            "status": status,
            "running": running,
            "terminal": not running,
            "run_id": (run or {}).get("run_id"),
            "runner": ((run or {}).get("runner_id")
                       or (task or {}).get("runner") or ""),
            "model": (run or {}).get("model") or "",
            "duration_s": round(float((run or {}).get("duration_s") or 0.0), 3),
            "last_line": last_line,
            "lines": lines,
        }

    def _access_write(self, method: str, path: str, body: dict, *,
                      headers: dict | None = None):
        from urllib.parse import unquote
        principal = self._principal
        actor = principal.user_id if principal else None
        am = principal.auth_method if principal else None
        clean = path.split("?", 1)[0]

        m = re.match(r"^/api/me/tokens/([^/]+)$", clean)
        if m and method == "DELETE":
            return self.access.me_revoke_token(principal, unquote(m.group(1)))

        m = re.match(
            r"^/api/admin/access/users/([^/]+)/projects/([^/]+)/roles$", clean)
        if m and method == "PUT":
            roles = body.get("roles")
            if not isinstance(roles, list):
                return 400, {"ok": False, "error": "roles must be a list"}
            try:
                res = self.access.set_project_roles(
                    unquote(m.group(1)), unquote(m.group(2)), roles,
                    actor=actor, auth_method=am)
            except ValueError as e:
                return 400, {"ok": False, "error": str(e)}
            return 200, res

        m = re.match(r"^/api/admin/access/users/([^/]+)/roles$", clean)
        if m and method == "PUT":
            roles = body.get("roles")
            if not isinstance(roles, list):
                return 400, {"ok": False, "error": "roles must be a list"}
            try:
                res = self.access.set_user_roles(
                    unquote(m.group(1)), roles, actor=actor, auth_method=am)
            except ValueError as e:
                return 400, {"ok": False, "error": str(e)}
            return 200, res

        m = re.match(r"^/api/admin/access/users/([^/]+)/capabilities$", clean)
        if m and method == "PUT":
            try:
                res = self.access.set_user_capability(
                    unquote(m.group(1)), body.get("capability") or "",
                    body.get("effect") or "",
                    project_id=body.get("project_id") or "",
                    actor=actor, auth_method=am)
            except ValueError as e:
                return 400, {"ok": False, "error": str(e)}
            return 200, res

        m = re.match(r"^/api/admin/access/users/([^/]+)$", clean)
        if m and method == "PUT":
            try:
                res = self.access.update_user(
                    unquote(m.group(1)),
                    display_name=body.get("display_name"),
                    email=body.get("email"), status=body.get("status"),
                    actor=actor, auth_method=am)
            except ValueError as e:
                return 400, {"ok": False, "error": str(e)}
            return 200, res

        m = re.match(r"^/api/admin/access/roles/([^/]+)$", clean)
        if m:
            rid = unquote(m.group(1))
            if method == "PUT":
                try:
                    res = self.access.update_role(
                        rid, name=body.get("name"),
                        description=body.get("description"),
                        capabilities=body.get("capabilities"),
                        actor=actor, auth_method=am)
                except KeyError:
                    return 404, {"ok": False, "error": "unknown role"}
                except ValueError as e:
                    return 400, {"ok": False, "error": str(e)}
                return 200, res
            if method == "DELETE":
                try:
                    res = self.access.delete_role(
                        rid, actor=actor, auth_method=am)
                except KeyError:
                    return 404, {"ok": False, "error": "unknown role"}
                except PermissionError as e:
                    msg = str(e)
                    code = ("role_builtin" if "builtin" in msg
                            else "role_assigned")
                    return 409, {"ok": False, "code": code, "error": msg}
                return 200, res

        m = re.match(r"^/api/admin/access/tokens/([^/]+)$", clean)
        if m and method == "DELETE":
            return self.access.admin_revoke_token(
                principal, unquote(m.group(1)))

        # ---- MCP hub writes ---------------------------------------------
        m = re.match(r"^/api/mcp/servers/([^/]+)$", clean)
        if m and method == "PUT":
            sid = unquote(m.group(1))
            with self.conn() as c:
                try:
                    view = mcp_hub.update_server(
                        c, sid, body, actor=actor)
                except mcp_hub.MCPError as exc:
                    status = 404 if exc.code == "not_found" else 400
                    return status, {"ok": False, "code": exc.code,
                                    "error": str(exc)}
            return 200, {"ok": True, "server": view,
                         "id": view.get("id"), **{
                             k: v for k, v in view.items() if k != "tools"}}
        if m and method == "DELETE":
            sid = unquote(m.group(1))
            with self.conn() as c:
                try:
                    res = mcp_hub.delete_server(c, sid)
                except mcp_hub.MCPError as exc:
                    return 404, {"ok": False, "code": exc.code,
                                 "error": str(exc)}
            return 200, res
        if method == "PUT" and clean == "/api/mcp/tools/policy":
            with self.conn() as c:
                try:
                    res = mcp_hub.set_tool_policy(
                        c, scope=body.get("scope") or "inbound",
                        server_id=body.get("server_id") or "",
                        tool_name=body.get("tool_name") or body.get("tool") or "",
                        project_id=body.get("project_id") or "",
                        role_id=body.get("role_id") or "",
                        mode=body.get("mode") or "allow", actor=actor)
                except mcp_hub.MCPError as exc:
                    return 400, {"ok": False, "code": exc.code,
                                 "error": str(exc)}
            try:
                self.access.audit(
                    "mcp.tool.toggle", actor_user_id=actor, auth_method=am,
                    target=f"{body.get('scope') or 'inbound'}:"
                           f"{body.get('tool_name') or body.get('tool')}",
                    project_id=body.get("project_id") or "",
                    detail=f"role={body.get('role_id') or '*'} "
                           f"mode={body.get('mode') or 'allow'}")
            except Exception:
                pass
            return 200, res

        # ---- governance rule overrides ----------------------------------
        m = re.match(r"^/api/governance/rules/([^/]+)/override$", clean)
        if m and method == "DELETE":
            rid = unquote(m.group(1))
            pid = ""
            if "?" in path:
                from urllib.parse import parse_qs
                qs = parse_qs(path.split("?", 1)[1])
                pid = (qs.get("project_id") or [""])[0].strip()
            with self.conn() as c:
                try:
                    res = self.governance.delete_override(
                        c, rid, project_id=pid, actor=actor)
                except governance.GovernanceError as exc:
                    return exc.status, {"ok": False, "code": exc.code,
                                        "error": exc.message}
            try:
                self.access.audit("rule.override", actor_user_id=actor,
                                  auth_method=am, target=rid,
                                  project_id=pid, detail="reverted to baseline")
            except Exception:
                pass
            return 200, res
        m = re.match(r"^/api/governance/rules/([^/]+)$", clean)
        if m and method == "PUT":
            rid = unquote(m.group(1))
            pid = str(body.get("project_id") or "")
            with self.conn() as c:
                try:
                    res = self.governance.set_override(
                        c, rid, project_id=pid, mode=body.get("mode"),
                        params=body.get("params"), actor=actor)
                except governance.GovernanceError as exc:
                    return exc.status, {"ok": False, "code": exc.code,
                                        "error": exc.message}
            try:
                self.access.audit(
                    "rule.override", actor_user_id=actor, auth_method=am,
                    target=rid, project_id=pid,
                    detail=f"mode={body.get('mode')}")
            except Exception:
                pass
            return 200, res

        # ---- way-of-working trackers ------------------------------------
        if method == "PUT" and clean == "/api/governance/way-of-working/metrics":
            with self.conn() as c:
                try:
                    res = governance.set_outcome_metric(
                        c, project_id=str(body.get("project_id") or ""),
                        name=body.get("name") or body.get("metric") or "",
                        current=body.get("current"), target=body.get("target"),
                        unit=body.get("unit") or "", week=body.get("week"),
                        actor=actor)
                except ValueError as exc:
                    return 400, {"ok": False, "error": str(exc)}
            return 200, res
        if method == "PUT" and clean == "/api/governance/way-of-working/author-hour":
            with self.conn() as c:
                res = governance.set_author_hour(
                    c, project_id=str(body.get("project_id") or ""),
                    day=body.get("day"), start=body.get("start"),
                    duration_minutes=body.get("duration_minutes"),
                    completed=body.get("completed"), actor=actor)
            return 200, res
        m = re.match(r"^/api/governance/paused/tracks/([^/]+)/(pause|resume)$",
                     clean)
        if m and method == "POST":
            tid = unquote(m.group(1))
            action = m.group(2)
            with self.conn() as c:
                if action == "pause":
                    res = governance.pause_track(
                        c, project_id=str(body.get("project_id") or ""),
                        track_id=tid, name=body.get("name") or tid,
                        reason=body.get("reason") or "", actor=actor)
                else:
                    res = governance.resume_track(
                        c, project_id=str(body.get("project_id") or ""),
                        track_id=tid, actor=actor)
            return 200, res

        return 404, {"ok": False, "error": "not found"}

    def _post(self, path, body, *, headers: dict | None = None):
        principal = self._principal
        if path == "/api/me/tokens":
            return self.access.me_create_token(principal, body)
        if path == "/api/admin/access/users":
            uid = (body.get("user_id") or body.get("id") or "").strip()
            if not uid:
                return 400, {"ok": False, "error": "user_id is required"}
            try:
                res = self.access.upsert_user(
                    uid, display_name=body.get("display_name"),
                    email=body.get("email"), status=body.get("status"),
                    actor=principal.user_id if principal else None,
                    auth_method=principal.auth_method if principal else None)
            except ValueError as e:
                return 400, {"ok": False, "error": str(e)}
            return 200, res
        if path == "/api/admin/access/roles":
            try:
                res = self.access.create_role(
                    body.get("id"), body.get("name") or "",
                    description=body.get("description") or "",
                    capabilities=body.get("capabilities") or [],
                    actor=principal.user_id if principal else None,
                    auth_method=principal.auth_method if principal else None)
            except KeyError as e:
                return 409, {"ok": False, "error": str(e)}
            except ValueError as e:
                return 400, {"ok": False, "error": str(e)}
            return 200, res
        if path == "/api/admin/access/tokens":
            return self.access.admin_create_token(principal, body)
        # ---- MCP hub ------------------------------------------------
        if path == "/api/mcp/tools/call":
            with self.conn() as c:
                return mcp_hub.call_tool(self, c, principal, body)
        if path == "/api/mcp/servers":
            with self.conn() as c:
                try:
                    view = mcp_hub.register_server(
                        c, body, actor=(principal.user_id if principal else None))
                except mcp_hub.MCPError as exc:
                    status = 409 if exc.code == "server_exists" else 400
                    return status, {"ok": False, "code": exc.code,
                                    "error": str(exc)}
            return 200, {"ok": True, "server": view, "id": view.get("id"),
                         "name": view.get("name"),
                         "health_status": view.get("health_status"),
                         "last_latency_ms": view.get("last_latency_ms"),
                         "tools": view.get("tools") or [],
                         "tool_count": view.get("tool_count", 0)}
        m = re.match(r"^/api/mcp/servers/([^/]+)/(health|refresh-tools)$", path)
        if m:
            sid, action = m.group(1), m.group(2)
            with self.conn() as c:
                if action == "health":
                    try:
                        res = mcp_hub.health_check_server(
                            c, sid, policy=self.policy)
                    except mcp_hub.MCPError as exc:
                        return 404, {"ok": False, "code": exc.code,
                                     "error": str(exc)}
                    server = mcp_hub.get_server(c, sid)
                    return 200, {**res, "server": mcp_hub._server_row_to_dict(
                        server, mcp_hub.server_tool_count(c, sid))}
                try:
                    res = mcp_hub.refresh_server_tools(c, sid, policy=self.policy)
                except mcp_hub.MCPError as exc:
                    return 502, {"ok": False, "code": exc.code,
                                 "error": str(exc)}
                server = mcp_hub.get_server(c, sid)
                return 200, {**res, "server": mcp_hub._server_row_to_dict(
                    server, mcp_hub.server_tool_count(c, sid))}
        # ---- governance POST endpoints -------------------------------
        if path == "/api/governance/validate":
            subject_type = (body.get("subject_type") or body.get("subject")
                            or "dispatch")
            ctx = body.get("context")
            if not isinstance(ctx, dict):
                ctx = body.get("ctx") if isinstance(body.get("ctx"), dict) else {}
            qp_pid = str(body.get("project_id") or "")
            with self.conn() as c:
                res = self.governance.evaluate(
                    subject_type, ctx, project_id=qp_pid, conn=c, dry_run=True)
            return 200, res
        m = re.match(r"^/api/governance/approvals/([^/]+)/decide$", path)
        if m:
            from urllib.parse import unquote
            return self._decide_approval_request(
                unquote(m.group(1)), body, headers=headers)
        m = re.match(r"^/api/governance/escalations/([^/]+)/answer$", path)
        if m:
            from urllib.parse import unquote
            eid = unquote(m.group(1))
            with self.conn() as c:
                rows = db.list_escalations(c, status="open")
                if not any(r.get("id") == eid for r in rows):
                    all_rows = db.list_escalations(c)
                    if not any(r.get("id") == eid for r in all_rows):
                        return 404, {"ok": False, "error": "unknown escalation"}
                db.answer_escalation(
                    c, eid, answer=body.get("answer") or "approved",
                    answered_by=(principal.user_id if principal else ""))
            return 200, {"ok": True, "escalation_id": eid}
        m = re.match(r"^/api/governance/paused/tracks/([^/]+)/(pause|resume)$",
                     path)
        if m:
            from urllib.parse import unquote
            tid = unquote(m.group(1))
            with self.conn() as c:
                if m.group(2) == "pause":
                    res = governance.pause_track(
                        c, project_id=str(body.get("project_id") or ""),
                        track_id=tid, name=body.get("name") or tid,
                        reason=body.get("reason") or "",
                        actor=(principal.user_id if principal else None))
                else:
                    res = governance.resume_track(
                        c, project_id=str(body.get("project_id") or ""),
                        track_id=tid,
                        actor=(principal.user_id if principal else None))
            return 200, res
        m = re.match(
            r"^/api/governance/way-of-working/tasks/([^/]+)/complete$", path)
        if m:
            from urllib.parse import unquote
            task_id = unquote(m.group(1))
            with self.conn() as c:
                task = db.get_task(c, task_id)
                if not task:
                    return 404, {"ok": False, "error": "unknown task"}
                pid = task.get("project_id") or str(body.get("project_id") or "")
                checklist = body.get("checklist")
                gov = self.governance.evaluate(
                    "task_done", {"checklist": checklist}, project_id=pid,
                    conn=c, log=True, subject_id=task_id,
                    actor=(principal.user_id if principal else None))
                if gov.get("final") in ("block", "gate"):
                    primary = gov.get("primary") or {}
                    return 403, {
                        "ok": False, "code": "governance_blocked",
                        "rule_id": primary.get("rule_id"),
                        "reason": primary.get("reason") or "Definition of Done incomplete",
                        "decisions": gov.get("decisions") or [],
                    }
                db.update_task(c, task_id, status="done")
                return 200, {"ok": True, "task_id": task_id, "status": "done",
                             "warnings": gov.get("warnings") or []}
        if path == "/api/workspaces/assign":
            from urllib.parse import unquote
            pid = str(body.get("project_id") or "").strip()
            tid = str(body.get("template_id") or body.get("template") or "").strip()
            if not tid:
                return 400, {"ok": False, "error": "template_id is required"}
            templates = workspaces.load_templates(config_dir())
            if tid not in templates:
                return 404, {"ok": False, "code": "unknown_template",
                             "error": f"unknown workspace template: {tid}"}
            with self.conn() as c:
                governance.set_project_template_override(
                    c, pid, tid,
                    actor=(principal.user_id if principal else None))
                info = self._template_info(c, pid)
            return 200, {"ok": True, "project_id": pid, **info}
        if path == "/api/monitor/tick":
            if not self.monitor.enabled and not bool(body.get("force")):
                return 200, {
                    "ok": True, "skipped": True, "kicks": 0,
                    "reason": "monitor disabled (pass force=true to tick)",
                    "enabled": False, "last_tick": self.monitor.last_tick,
                    "total_kicks": self.monitor.total_kicks,
                    "actions": [], "automation_runs": [],
                    "idle_alerts": [], "stall_alerts": [],
                }
            return 200, self.monitor.tick()
        if path == "/api/monitor/toggle":
            if "enabled" not in body:
                return 400, {"error": "enabled is required"}
            val = body.get("enabled")
            if isinstance(val, str):
                val = val.strip().lower() in ("1", "true", "yes", "on")
            return 200, self.monitor.toggle(bool(val))
        m = re.match(r"^/api/agents/([^/]+)/(kill|reroute)$", path)
        if m:
            rid, action = m.group(1), m.group(2)
            row = self._kill_run(rid)
            if row is None:
                return 404, {"error": "unknown agent run"}
            if action == "kill":
                return 200, {"ok": True, "run_id": rid,
                             "outcome": row.get("outcome") or "killed"}
            next_runner = self._next_tier_runner(row.get("runner_id"))
            runner_override = (body.get("runner") or "").strip()
            if runner_override and runner_override in self.registry.ids():
                next_runner = runner_override
            intent = body.get("intent")
            track_id = body.get("track_id") or row.get("track_id")
            sub_track_id = body.get("sub_track_id", row.get("sub_track_id"))
            if not intent:
                with self.conn() as c:
                    t = db.get_task(c, row.get("task_id")) if row.get("task_id") else None
                intent = ((t or {}).get("intent") or (t or {}).get("title")
                          or f"Continue run {rid}")
            course_correction = (body.get("course_correction") or "").strip()
            if course_correction:
                intent = f"[COURSE-CORRECTION] {course_correction}\n\nOriginal: {intent}"
            try:
                result = self.dispatch(
                    intent=intent, track_id=track_id, sub_track_id=sub_track_id,
                    runner=next_runner, branch=body.get("branch", "develop"),
                    dry_run=body.get("dry_run", True),
                    thread_id=body.get("thread_id"),
                    project_id=body.get("project_id") or row.get("project_id")
                    or self.project_id or None)
            except (ValueError, KeyError) as e:
                return 400, {"ok": False, "error": str(e), "killed_run_id": rid}
            with self.conn() as c:
                db.add_event(c, run_id=rid, kind="reroute",
                             line=f"rerouted -> {next_runner}")
            return 200, {"ok": True, "run_id": rid, "killed_run_id": rid,
                         "rerouted_to": next_runner, "runner": next_runner,
                         **result, "dispatch": result}
        if path == "/api/context/sync":
            with self.conn() as c:
                res = context_rag.sync(c, root=self.context_root)
            return 200, res
        if path == "/api/context/query":
            q = (body.get("query") or body.get("q") or "").strip()
            if not q:
                return 400, {"error": "query is required"}
            with self.conn() as c:
                res = context_rag.retrieve(
                    c, q,
                    track_id=body.get("track_id") or None,
                    kind=body.get("kind") or None,
                    top_k=int(body.get("top_k") or 4),
                    token_budget=(int(body["token_budget"])
                                  if body.get("token_budget") is not None else None))
            return 200, {"ok": True, **res}
        if path == "/api/dispatch":
            req_mode = body.get("mode", "") or ""
            async_bg = body.get("async_bg")
            if async_bg is None:
                # Explicit live/shadow mode defaults to non-blocking; legacy
                # {"dry_run": false} without a mode stays synchronous.
                async_bg = req_mode in ("live", "shadow")
            return 200, self.dispatch(
                intent=body.get("intent", ""),
                track_id=body.get("track_id"),
                sub_track_id=body.get("sub_track_id"),
                runner=body.get("runner", ""),
                branch=body.get("branch", ""),
                dry_run=body.get("dry_run", True),
                thread_id=body.get("thread_id"),
                namespace=body.get("namespace", ""),
                model_alias=body.get("model_alias"),
                approval_reason=body.get("approval_reason", ""),
                async_bg=async_bg, mode=req_mode,
                actor=(body.get("actor") or body.get("person_id")
                       or body.get("member") or None),
                env_roll=bool(body.get("env_roll", False)),
                files=(body.get("files") if body.get("files") is not None
                       else body.get("scope")),
                worktree=body.get("worktree", ""),
                goal_id=body.get("goal_id"),
                segment_index=body.get("segment_index"),
                approved=bool(body.get("approved", False)),
                project_id=(body.get("project_id") or self.project_id or None),
                resources=(body.get("resources") if isinstance(
                    body.get("resources"), dict) else None),
                spec_brief=(body.get("spec_brief") if isinstance(
                    body.get("spec_brief"), dict) else None),
                build_kind=body.get("build_kind") or body.get("kind") or None,
                stage=body.get("stage") or "")
        if path == "/api/chat/stream":
            # SSE streaming chat — returns a generator-compatible payload.
            # In the HTTP layer the server sends text/event-stream; here we
            # return the same JSON the caller would receive from /api/chat so
            # the route is testable without a real HTTP connection.
            content = (body.get("content") or "").strip()
            if not content:
                return 400, {"error": "content is required"}
            from . import chat
            default_mode = ("dry_run" if os.environ.get("CAPTAIN_DISABLE_LIVE")
                            else "live")
            chat_mode = body.get("mode") or default_mode
            if chat_mode not in VALID_MODES:
                chat_mode = default_mode
            chat_actor = self._chat_actor(body, headers)
            chat_project = self._project_for(body)
            with self.conn() as c:
                tid = body.get("thread_id")
                if not tid or not db.get_thread(c, tid):
                    tid = db.get_or_create_project_thread(
                        c, chat_actor, chat_project, title=content[:48])
                prior = db.get_messages(c, tid)
                db.add_message(c, thread_id=tid, role="user", content=content)
                chat_scope = self.scope or ((None, chat_project) if chat_project else None)
                board = db.board(c, scope=chat_scope)
                recent = [{"role": m["role"], "content": m["content"]}
                          for m in prior if m.get("content")][-5:]
                reply, inferred, action = chat.reply(self, board, content, recent,
                                                     actor=chat_actor)
                card = ({"kind": "track_infer", **inferred}
                        if inferred and not action else None)
                asst = db.add_message(c, thread_id=tid, role="assistant",
                                      content=reply, card=card)
            dispatched = (self._run_chat_action(action, tid, mode=chat_mode,
                                                actor=chat_actor,
                                                user_content=content,
                                                project_id=chat_project)
                          if action else None)
            return 200, {"ok": True, "thread_id": tid, "assistant": asst,
                         "inferred": inferred, "dispatched": dispatched,
                         "mode": chat_mode, "streaming": True}
        if path == "/api/mcp":
            if "jsonrpc" not in body and "method" not in body:
                return mcp_hub.handle_legacy(self, principal, body, headers)
            return mcp_hub.handle_jsonrpc(self, principal, body)
        if path == "/api/chat":
            content = (body.get("content") or "").strip()
            if not content:
                return 400, {"error": "content is required"}
            from . import chat
            default_mode = ("dry_run" if os.environ.get("CAPTAIN_DISABLE_LIVE")
                            else "live")
            chat_mode = body.get("mode") or default_mode
            if chat_mode not in VALID_MODES:
                chat_mode = default_mode
            chat_actor = self._chat_actor(body, headers)
            chat_project = self._project_for(body)
            with self.conn() as c:
                tid = body.get("thread_id")
                if not tid or not db.get_thread(c, tid):
                    tid = db.get_or_create_project_thread(
                        c, chat_actor, chat_project, title=content[:48])
                prior = db.get_messages(c, tid)
                user = db.add_message(c, thread_id=tid, role="user", content=content)
                chat_scope = self.scope or ((None, chat_project) if chat_project else None)
                board = db.board(c, scope=chat_scope)
                recent = [{"role": m["role"], "content": m["content"]}
                          for m in prior if m.get("content")][-5:]
                reply, inferred, action = chat.reply(self, board, content, recent, actor=chat_actor)
                # Mirroring clients (and the UI) may ask for auto-dispatch:
                # when the brain didn't emit an action but the track inference is
                # confident, synthesize one so actionable prompts still launch a
                # real background worker with telemetry.
                if (body.get("auto_dispatch") and action is None and inferred
                        and inferred.get("confident")
                        and not chat.is_smalltalk(content)):
                    runner = (inferred.get("runner")
                              or chat.route_runner(self.config, content))
                    if inferred.get("track_id") and runner:
                        action = {
                            "type": "dispatch",
                            "track_id": inferred["track_id"],
                            "sub_track_id": inferred.get("sub_track_id"),
                            "runner": runner,
                            "intent": content,
                            "branch": "develop",
                        }
                # The brain names a dispatch only when a track isn't auto-inferred.
                card = ({"kind": "track_infer", **inferred}
                        if inferred and not action else None)
                asst = db.add_message(c, thread_id=tid, role="assistant",
                                      content=reply, card=card)
            dispatched = (self._run_chat_action(action, tid, mode=chat_mode,
                                                actor=chat_actor,
                                                user_content=content,
                                                project_id=chat_project)
                          if action else None)
            return 200, {"ok": True, "thread_id": tid, "user": user,
                         "assistant": asst, "inferred": inferred,
                         "dispatched": dispatched, "mode": chat_mode}
        with self.conn() as c:
            if path == "/api/train/enqueue":
                namespace = (body.get("namespace") or "").strip()
                if not namespace:
                    return 400, {"ok": False, "error": "namespace is required"}
                try:
                    res = train.enqueue(
                        c, self.config, namespace=namespace,
                        pr_ref=body.get("pr_ref") or body.get("ref") or "",
                        task_id=body.get("task_id"),
                        track_id=body.get("track_id"),
                        requested_by=(body.get("requested_by")
                                      or body.get("actor")
                                      or body.get("person_id") or ""),
                        files=body.get("files") if body.get("files") is not None
                        else body.get("scope"),
                        scope_json=body.get("scope_json"),
                        units=int(body.get("units") or 1),
                        project_id=(body.get("project_id") or self.project_id
                                    or ""))
                except ValueError as e:
                    return 400, {"ok": False, "error": str(e)}
                return 200, res
            if path == "/api/train/advance":
                project_id = (body.get("project_id") or self.project_id or "")
                res = train.advance(
                    c, self.config,
                    namespace=(body.get("namespace") or "").strip() or None,
                    train_id=body.get("train_id"),
                    project_id=project_id,
                    actor=(body.get("actor") or body.get("person_id")
                           or "release-train"),
                    now_ts=body.get("now_ts"))
                return 200, res
            if path == "/api/train/tick":
                project_id = (body.get("project_id") or self.project_id or "")
                return 200, train.tick(c, self.config,
                                       now_ts=body.get("now_ts"),
                                       project_id=project_id)
            if path == "/api/train/cancel":
                tid = body.get("train_id")
                tr = db.get_release_train(c, tid) if tid else None
                if not tr:
                    return 404, {"ok": False, "error": "unknown train"}
                db.update_release_train(c, tid, status="cancelled",
                                        reason=body.get("reason") or "cancelled",
                                        finished_at=db.now())
                for it in db.list_train_items(c, train_id=tid, status="queued"):
                    db.update_train_item(c, it["id"], status="cancelled")
                return 200, {"ok": True, "train_id": tid, "status": "cancelled"}
            if path == "/api/goals":
                direction = (body.get("direction") or body.get("intent")
                             or body.get("title") or "").strip()
                title = (body.get("title") or direction[:120]).strip()
                if not (title or direction):
                    return 400, {"ok": False, "error": "title/direction is required"}
                mon = self.config.get("monitor") or {}
                max_cont = int(body.get("max_continuations")
                               or mon.get("max_continuations") or 3)
                goal_stage = str(body.get("stage") or body.get("current_stage")
                                 or "").strip()
                goal_pid = (body.get("project_id") or self.project_id or "")
                if goal_stage:
                    tpl = self._resolve_template(c, goal_pid)
                    valid = workspaces.stage_ids(tpl)
                    if valid and goal_stage not in valid:
                        return 400, {
                            "ok": False, "code": "invalid_stage",
                            "error": f"unknown stage '{goal_stage}' for template "
                                     f"{tpl.get('id')}; valid: {valid}"}
                gid = db.create_goal(
                    c, title=title, direction=direction, track_id=body.get("track_id"),
                    sub_track_id=body.get("sub_track_id"),
                    project_id=(body.get("project_id") or self.project_id or ""),
                    created_by=(body.get("created_by") or body.get("actor")
                                or self.person_id or ""),
                    acceptance_criteria=body.get("acceptance_criteria"),
                    max_waves=int(body.get("max_waves") or (max_cont + 1)),
                    max_continuations=max_cont,
                    runner=body.get("runner") or "",
                    branch=body.get("branch") or "",
                    namespace=body.get("namespace") or "",
                    files=self._normalize_files(body.get("files")),
                    stage=goal_stage)
                result = {"ok": True, "goal_id": gid, "goal": db.get_goal(c, gid)}
                if body.get("auto_dispatch") or body.get("dispatch"):
                    goal = db.get_goal(c, gid)
                    try:
                        disp = self.dispatch(
                            intent=direction or title,
                            track_id=body.get("track_id"),
                            sub_track_id=body.get("sub_track_id"),
                            runner=(body.get("runner")
                                    or self._default_worker_runner()),
                            branch=body.get("branch") or "",
                            namespace=body.get("namespace") or "",
                            files=body.get("files"),
                            dry_run=bool(body.get("dry_run", True)),
                            mode=body.get("mode") or "",
                            goal_id=gid, actor=body.get("actor") or self.person_id)
                        result["dispatch"] = disp
                        result["task_id"] = disp.get("task_id")
                    except Exception as exc:
                        result["dispatch_error"] = str(exc)
                return 200, result
            m_goal = re.match(r"^/api/goals/([^/]+)/(pause|resume|cancel)$",
                              path)
            if m_goal:
                gid, action = m_goal.group(1), m_goal.group(2)
                goal = db.get_goal(c, gid)
                if not goal:
                    return 404, {"ok": False, "error": "unknown goal"}
                new_status = {"pause": "paused_by_human", "resume": "active",
                              "cancel": "cancelled"}[action]
                fields = {"status": new_status}
                if action == "cancel":
                    fields["closed_at"] = db.now()
                db.update_goal(c, gid, **fields)
                return 200, {"ok": True, "goal_id": gid,
                             "status": new_status,
                             "goal": db.get_goal(c, gid)}
            if path == "/api/decisions":
                actor = (body.get("actor") or body.get("person_id")
                         or self.person_id or "")
                topic = (body.get("topic") or "").strip()
                decision = (body.get("decision") or "").strip()
                if not topic or not decision:
                    return 400, {"error": "topic and decision are required"}
                did = db.record_decision(
                    c, actor=actor, track_id=body.get("track_id"),
                    topic=topic, decision=decision,
                    status=body.get("status", "open"),
                    project_id=self._project_for(body),
                    person_id=body.get("person_id"))
                return 200, {"ok": True, "id": did,
                             "decision": db.list_decisions(c, limit=1)[0]}
            if path == "/api/decisions/resolve":
                did = (body.get("id") or body.get("decision_id") or "").strip()
                if not did:
                    return 400, {"error": "id is required"}
                db.resolve_decision(c, did,
                                    status=body.get("status", "resolved"))
                return 200, {"ok": True, "id": did}
            if path == "/api/threads":
                tid = db.get_or_create_project_thread(
                    c, self._chat_actor(body, headers),
                    self._project_for(body),
                    title=body.get("title") or "New thread")
                return 200, {"ok": True, "thread_id": tid,
                             "thread": db.get_thread(c, tid)}
            if path == "/api/tracks":
                name = (body.get("name") or "").strip()
                if not name:
                    return 400, {"error": "track name is required"}
                subs = body.get("sub_tracks") or []
                if isinstance(subs, str):
                    subs = [s for s in re.split(r"[,\n]", subs)]
                tid = db.create_track(
                    c, name=name, description=(body.get("description") or "").strip(),
                    sub_tracks=subs, person_id=self.person_id,
                    project_id=self._project_for(body))
                return 200, {"ok": True, "track_id": tid}
            if path == "/api/tracks/edit":
                if not body.get("track_id"):
                    return 400, {"error": "track_id is required"}
                db.update_track(c, body["track_id"], name=body.get("name"),
                                description=body.get("description"))
                return 200, {"ok": True}
            if path == "/api/tracks/delete":
                if not body.get("track_id"):
                    return 400, {"error": "track_id is required"}
                db.delete_track(c, body["track_id"])
                return 200, {"ok": True}
            if path == "/api/subtracks":
                name = (body.get("name") or "").strip()
                if not (body.get("track_id") and name):
                    return 400, {"error": "track_id and name are required"}
                sid = db.add_sub_track(c, track_id=body["track_id"], name=name)
                return 200, {"ok": True, "sub_track_id": sid}
            if path == "/api/subtracks/delete":
                if not body.get("sub_track_id"):
                    return 400, {"error": "sub_track_id is required"}
                db.delete_sub_track(c, body["sub_track_id"])
                return 200, {"ok": True}
            if path == "/api/ack":
                action = body.get("action", "")
                if action not in ("ACK", "KEEP", "REMOVE"):
                    return 400, {"error": "action must be ACK|KEEP|REMOVE"}
                db.set_ack_action(c, body["ack_id"], action)
                return 200, {"ok": True}
            if path == "/api/handoff/ack":
                db.ack_handoff(c, body["handoff_id"])
                return 200, {"ok": True}
            if path == "/api/team/members":
                pid = (body.get("person_id") or body.get("id") or "").strip()
                if not pid:
                    return 400, {"error": "person_id is required"}
                aff = body.get("affinities")
                if aff is None:
                    aff = body.get("affinity")
                try:
                    m = db.upsert_member(
                        c, person_id=pid,
                        display_name=body.get("display_name"),
                        role=body.get("role"),
                        status=body.get("status"),
                        affinities=aff if aff is not None else None,
                        branch_prefix=body.get("branch_prefix"))
                except ValueError as e:
                    return 400, {"error": str(e)}
                return 200, {"ok": True, "member": self._member_view(m)}
            if path == "/api/team/presence":
                pid = (body.get("person_id") or body.get("member")
                       or body.get("actor") or "").strip()
                if not pid:
                    return 400, {"error": "person_id is required"}
                status = body.get("status") or body.get("presence") or "online"
                if status not in ("online", "busy", "away", "offline", "working"):
                    return 400, {"error": "invalid presence status"}
                m = db.set_presence(c, pid, status)
                return 200, {"ok": True, "member": self._member_view(m)}
            if path == "/api/team/locks/release":
                key = body.get("resource_key") or body.get("key")
                if not key:
                    return 400, {"error": "resource_key is required"}
                kind, normalized = parse_resource(key)
                actor = (body.get("actor") or body.get("person_id")
                         or body.get("member") or self.person_id)
                lm = self._lock_manager(c)
                project_key = body.get("project_id", self.project_id)
                held = lm.held_by(normalized, project_key)
                force = False
                if actor:
                    if held and held["owner_person_id"] != actor:
                        if not self._actor_can(
                                c, self._principal, "work.override_locks",
                                actor, project_key):
                            return 403, {
                                "ok": False, "code": "rbac_forbidden",
                                "capability": "work.override_locks",
                                "error": "forbidden: lock owned by another member",
                                "lock": held,
                            }
                        force = True
                else:
                    force = True  # unscoped admin/legacy release
                res = lm.release(actor, normalized, force=force,
                                 project_id=project_key)
                if not res.get("ok"):
                    status = 404 if res.get("code") == "not_found" else 403
                    return status, {"ok": False, "error": res.get("reason"),
                                    **res}
                return 200, {"ok": True, "resource_key": normalized,
                             "released": res.get("released", 1),
                             "lock": res.get("lock")}
            if path == "/api/team/assignments/claim":
                aid = body.get("assignment_id") or body.get("id")
                actor = (body.get("actor") or body.get("member")
                         or body.get("person_id") or "").strip()
                assignee = (body.get("assignee") or actor).strip()
                actor = actor or assignee
                if not (actor and assignee):
                    return 400, {"error": "actor/person_id is required"}
                actor_m = db.get_member(c, actor)
                assignee_m = db.get_member(c, assignee)
                if actor != assignee:
                    if not self._actor_can(
                            c, self._principal, "work.manage", actor,
                            self.project_id):
                        return 403, {
                            "ok": False, "code": "rbac_forbidden",
                            "capability": "work.manage",
                            "error": "forbidden: requires work.manage",
                        }
                elif actor_m is None:
                    return 403, {"ok": False, "code": "rbac_forbidden",
                                 "error": "unknown member"}
                if assignee_m is None:
                    return 404, {"ok": False, "error": "unknown assignee"}
                if not aid:
                    track_id = (body.get("track_id") or "").strip()
                    if not track_id:
                        return 400, {
                            "error": "assignment_id or track_id is required"}
                    rows = db.list_assignments(c)
                    wanted_title = (body.get("title") or "").strip()
                    match = next(
                        (r for r in rows
                         if r.get("status") == "suggested"
                         and r.get("track_id") == track_id
                         and r.get("suggested_person_id") == assignee
                         and (not wanted_title or r.get("title") == wanted_title)),
                        None)
                    if match:
                        aid = match["id"]
                    else:
                        title = wanted_title or f"Next move on {track_id}"
                        aid = db.create_assignment(
                            c, track_id=track_id, title=title,
                            suggested_person_id=assignee, status="suggested")
                row = db.get_assignment(c, aid)
                if row is None:
                    return 404, {"ok": False, "error": "unknown assignment"}
                if (row.get("claimed_by")
                        and row.get("claimed_by") != assignee
                        and not self._actor_can(
                            c, self._principal, "work.manage", actor,
                            self.project_id)):
                    return 409, {
                        "ok": False, "code": "already_claimed",
                        "error": "assignment already claimed",
                        "assignment": row,
                    }
                if (row.get("status") == "suggested"
                        and row.get("suggested_person_id")
                        and row.get("suggested_person_id") != assignee
                        and not self._actor_can(
                            c, self._principal, "work.manage", actor,
                            self.project_id)):
                    return 403, {
                        "ok": False, "code": "rbac_forbidden",
                        "capability": "work.manage",
                        "error": ("forbidden: requires work.manage to claim "
                                  "work suggested for another member"),
                        "assignment": row,
                    }
                track_id = row.get("track_id") or body.get("track_id")
                if not track_id:
                    return 400, {"error": "assignment has no track_id"}
                lm = self._lock_manager(c)
                prefix = assignee_m.get("branch_prefix") or ""
                resource_key = (body.get("resource_key")
                                or f"branch:{prefix}{track_id}")
                claim_files = self._normalize_files(
                    body.get("files") or body.get("scope"))
                claim_resources = [resource_key] + [f"file:{f}" for f in claim_files]
                lock_res = lm.acquire_many(assignee, claim_resources,
                                           project_id=self.project_id)
                if not lock_res.get("ok"):
                    return 409, {
                        "ok": False, "code": "lock_held",
                        "error": lock_res.get("reason"),
                        "held_by": lock_res.get("held_by"),
                        "lock": lock_res.get("lock"),
                    }
                first_lock = (lock_res.get("locks") or [{}])[0]
                already_same = (row.get("status") == "claimed"
                                and row.get("claimed_by") == assignee)
                db.update_assignment(c, aid, claimed_by=assignee,
                                     status="claimed")
                tid = None
                if body.get("create_task", True) and not already_same:
                    title = (body.get("title") or row.get("title")
                             or "Next move")
                    runner = body.get("runner") or self._default_worker_runner()
                    tid = db.create_task(
                        c, track_id=track_id,
                        sub_track_id=row.get("sub_track_id"), title=title,
                        intent=title, runner=runner, status="pending",
                        person_id=assignee, project_id=self.project_id,
                        scope_json=json.dumps(claim_files))
                    db.bind_lock_task(
                        c, [lk["resource_key"]
                            for lk in lock_res.get("locks") or []], tid,
                        project_id=self.project_id)
                return 200, {
                    "ok": True, "assignment": db.get_assignment(c, aid),
                    "task_id": tid, "claimed_by": assignee,
                    "lock": db.get_active_lock(
                        c, first_lock.get("resource_key", resource_key),
                        self.project_id) or first_lock,
                }
            if path == "/api/team/pool/contribute":
                pid = (body.get("person_id") or body.get("actor")
                       or body.get("member") or "").strip()
                if not pid:
                    return 400, {"error": "person_id is required"}
                try:
                    amount = float(body.get("amount_usd",
                                           body.get("amount", 0)) or 0)
                except (TypeError, ValueError):
                    return 400, {"error": "amount_usd must be a number"}
                if amount <= 0:
                    return 400, {"error": "amount_usd must be > 0"}
                try:
                    entry = db.contribute_pool(
                        c, person_id=pid, amount_usd=amount,
                        note=body.get("note", ""),
                        project_id=self.project_id or "")
                except ValueError as e:
                    return 400, {"error": str(e)}
                return 200, {"ok": True, "entry": entry,
                             **db.pool_summary(c)}
            if path == "/api/gate/approve":
                task_id = body["task_id"]
                row = c.execute("SELECT * FROM tasks WHERE id=?",
                                (task_id,)).fetchone()
                if not row:
                    return 404, {"ok": False, "error": "unknown task",
                                 "task_id": task_id}
                pending_approval = self.governance.pending_for_task(c, task_id)
                if pending_approval:
                    status_c, out_c = self._decide_approval_request(
                        pending_approval["id"],
                        {**body, "decision": "approve"}, headers=headers)
                    if status_c != 200:
                        return status_c, out_c
                    gate_kind_c = (out_c.get("gate_kind")
                                   or (pending_approval.get("payload") or {}).get("gate_kind")
                                   or "")
                    legacy_out = {
                        "ok": True, "task_id": task_id, "status": "running",
                        "approved_by": out_c.get("approved_by"),
                        "gate_kind": gate_kind_c,
                        "resumed": out_c.get("resumed"),
                        "resumed_task_id": out_c.get("resumed_task_id"),
                        "run_id": out_c.get("run_id"),
                        "approval_id": pending_approval["id"],
                        "approval": out_c.get("approval"),
                    }
                    if out_c.get("resume_error"):
                        legacy_out["resume_error"] = out_c["resume_error"]
                    return 200, legacy_out
                h = None
                if row["handoff_id"]:
                    h = c.execute("SELECT * FROM handoffs WHERE id=?",
                                  (row["handoff_id"],)).fetchone()
                gate_kind = (h["gate_kind"] if h and h["gate_kind"] else "")
                summary = (h["summary"] or "") if h else ""
                protected = (gate_kind == "main_gate"
                             or "protected branch" in summary
                             or "protected namespace" in summary)
                actor = (body.get("actor") or body.get("person_id")
                         or body.get("member") or self.person_id
                         or (self._principal.user_id if self._principal else None))
                if protected and actor:
                    if not self._actor_can(
                            c, self._principal, "gate.approve.protected",
                            actor, self.project_id):
                        return 403, {
                            "ok": False, "code": "rbac_forbidden",
                            "capability": "gate.approve.protected",
                            "error": "forbidden: requires gate.approve.protected",
                            "task_id": task_id,
                            "gate_kind": gate_kind or "main_gate",
                        }
                db.update_task(c, task_id, status="running")
                if row["handoff_id"]:
                    c.execute("UPDATE handoffs SET status='approved' WHERE id=?",
                              (row["handoff_id"],))
                    c.commit()
                # Resolve any open escalation for this gated task.
                for esc in db.list_escalations(c, status="open"):
                    if esc.get("task_id") == task_id:
                        db.answer_escalation(
                            c, esc["id"],
                            answer=(body.get("answer")
                                    or body.get("approval_note")
                                    or "approved"),
                            answered_by=actor or "")
                task = db.get_task(c, task_id) or dict(row)
                orig_intent = (task.get("intent") or task.get("title") or "").strip()
                approval_note = (body.get("approval_note")
                                 or body.get("answer") or "").strip()
                resume_intent = (
                    f"[GATE-APPROVED] approved by {actor or 'system'}"
                    + (f": {approval_note}" if approval_note else "")
                    + f"\n\n{orig_intent}")
                orig_mode = (task.get("mode") or "").strip()
                if orig_mode not in VALID_MODES:
                    orig_mode = ("dry_run" if os.environ.get("CAPTAIN_DISABLE_LIVE")
                                 else "live")
                req_mode = (body.get("mode") or "").strip()
                if req_mode in VALID_MODES:
                    orig_mode = req_mode
                resume_files = self._normalize_files(
                    body.get("files"), task.get("scope_json"))
                resumed = None
                resume_error = None
                try:
                    resumed = self.dispatch(
                        intent=resume_intent,
                        track_id=task.get("track_id"),
                        sub_track_id=task.get("sub_track_id"),
                        runner=(body.get("runner") or task.get("runner")
                                or self._default_worker_runner()),
                        branch=(body.get("branch") or task.get("branch") or ""),
                        namespace=(body.get("namespace")
                                   or task.get("namespace") or ""),
                        files=resume_files if resume_files else None,
                        dry_run=(orig_mode == "dry_run"),
                        mode=orig_mode,
                        thread_id=body.get("thread_id"),
                        actor=actor, approved=True,
                        goal_id=task.get("goal_id"),
                        segment_index=int(task.get("segment_index") or 0),
                        async_bg=False)
                except Exception as exc:
                    resume_error = str(exc)
                out = {"ok": True, "task_id": task_id, "status": "running",
                       "approved_by": actor, "gate_kind": gate_kind,
                       "resumed": resumed,
                       "resumed_task_id": (resumed or {}).get("task_id"),
                       "run_id": (resumed or {}).get("run_id")}
                if resume_error:
                    out["resume_error"] = resume_error
                return 200, out
        # ---- daemon hub endpoints ----------------------------------------
        if path == "/api/daemon/register":
            import hashlib as _hl
            person_id = self._me_person_id(headers)
            name = (body.get("name") or "").strip()
            workspace = (body.get("workspace") or "").strip()
            if not name or not workspace:
                return 400, {"error": "name and workspace are required"}
            token = (body.get("token") or "").strip()
            if not token:
                return 400, {"error": "token is required"}
            token_hash = _hl.sha256(token.encode()).hexdigest()
            with self.conn() as c:
                node = db.register_daemon_node(
                    c, person_id=person_id, name=name, workspace=workspace,
                    token_hash=token_hash)
                dpol = self.governance.daemon_policy(
                    c, self.project_id or "")
            return 200, {"ok": True, "node_id": node["id"],
                         "person_id": person_id, "status": "online",
                         "policy": dpol.get("policy") or {}}

        if path == "/api/daemon/heartbeat":
            node_id = (body.get("node_id") or "").strip()
            if not node_id:
                return 400, {"error": "node_id is required"}
            person_id = self._me_person_id(headers)
            with self.conn() as c:
                node = db.get_daemon_node(c, node_id)
                if not node or node.get("person_id") != person_id:
                    return 404, {"error": "unknown node"}
                if node.get("status") == "killed":
                    return 410, {"error": "node has been killed"}
                db.touch_daemon_node(c, node_id)
            return 200, {"ok": True, "node_id": node_id}

        if path == "/api/daemon/poll":
            node_id = (body.get("node_id") or "").strip()
            if not node_id:
                return 400, {"error": "node_id is required"}
            person_id = self._me_person_id(headers)
            with self.conn() as c:
                node = db.get_daemon_node(c, node_id)
                if not node or node.get("person_id") != person_id:
                    return 404, {"error": "unknown node"}
                if node.get("status") == "killed":
                    return 410, {"error": "node has been killed"}
                db.touch_daemon_node(c, node_id)
                job = db.claim_daemon_job(c, node_id=node_id, person_id=person_id)
            return 200, {"ok": True, "job": job}

        if path == "/api/daemon/result":
            node_id = (body.get("node_id") or "").strip()
            job_id = (body.get("job_id") or "").strip()
            if not node_id or not job_id:
                return 400, {"error": "node_id and job_id are required"}
            person_id = self._me_person_id(headers)
            try:
                exit_code = int(body.get("exit_code", -1))
            except (TypeError, ValueError):
                exit_code = -1
            raw_stdout = body.get("stdout") or ""
            raw_stderr = body.get("stderr") or ""
            with self.conn() as c:
                node = db.get_daemon_node(c, node_id)
                if not node or node.get("person_id") != person_id:
                    return 404, {"error": "unknown node"}
                dpol = self.governance.daemon_policy(c, self.project_id or "")
                max_out = int(dpol.get("max_stdout_bytes") or 65536)
                max_err = int(dpol.get("max_stderr_bytes") or 16384)
                try:
                    had_secret = bool(self.policy.contains_secret(raw_stdout)
                                      or self.policy.contains_secret(raw_stderr))
                except Exception:
                    had_secret = False
                stdout = self.policy.redact(raw_stdout)[:max_out]
                stderr = self.policy.redact(raw_stderr)[:max_err]
                try:
                    self.governance.evaluate(
                        "daemon_result",
                        {"stdout": raw_stdout, "stderr": raw_stderr,
                         "text": raw_stdout + "\n" + raw_stderr},
                        project_id=self.project_id or "", conn=c,
                        actor=person_id, subject_id=job_id, log=True)
                except Exception:
                    pass
                result = db.finish_daemon_job(
                    c, job_id=job_id, node_id=node_id, person_id=person_id,
                    exit_code=exit_code, stdout=stdout, stderr=stderr)
                if result is None:
                    return 404, {"error": "unknown or unclaimed job"}
            return 200, {"ok": True, "job_id": job_id,
                         "exit_code": exit_code, "status": "done",
                         "redacted": had_secret}

        if path == "/api/daemon/dispatch":
            person_id = self._me_person_id(headers)
            node_id = (body.get("node_id") or "").strip()
            command = (body.get("command") or "").strip()
            if not node_id or not command:
                return 400, {"error": "node_id and command are required"}
            try:
                timeout_s = int(body.get("timeout_s") or 60)
            except (TypeError, ValueError):
                timeout_s = 60
            with self.conn() as c:
                node = db.get_daemon_node(c, node_id)
                if not node or node.get("person_id") != person_id:
                    return 404, {"error": "unknown node"}
                if node.get("status") == "killed":
                    return 410, {"error": "node has been killed"}
                gov = self.governance.evaluate(
                    "daemon_command", {"command": command},
                    project_id=self.project_id or "", conn=c, actor=person_id,
                    subject_id=node_id, log=True)
                if gov.get("final") == "block":
                    primary = gov.get("primary") or {}
                    return 403, {
                        "ok": False, "code": "governance_blocked",
                        "rule_id": primary.get("rule_id"),
                        "reason": primary.get("reason") or "command blocked by policy",
                        "error": primary.get("reason") or "command blocked by policy",
                    }
                job = db.create_daemon_job(
                    c, node_id=node_id, person_id=person_id, command=command,
                    workspace=body.get("workspace") or node.get("workspace") or "",
                    timeout_s=timeout_s)
            return 200, {"ok": True, "job_id": job["id"],
                         "node_id": node_id, "status": "queued"}

        m = re.match(r"^/api/daemon/nodes/([^/]+)/kill$", path)
        if m:
            node_id = m.group(1)
            person_id = self._me_person_id(headers)
            with self.conn() as c:
                node = db.get_daemon_node(c, node_id)
                if not node or node.get("person_id") != person_id:
                    if not self._is_admin_request(headers):
                        return 404, {"error": "unknown node"}
                db.kill_daemon_node(c, node_id)
            return 200, {"ok": True, "node_id": node_id, "status": "killed"}

        m = re.match(r"^/api/agents/([^/]+)/steer$", path)
        if m:
            rid = m.group(1)
            message = (body.get("message") or body.get("content") or "").strip()
            if not message:
                return 400, {"error": "message is required"}
            with self.conn() as c:
                row = db.get_run(c, rid)
                if row is None:
                    return 404, {"error": "unknown agent run"}
                db.add_event(c, run_id=rid, kind="steer",
                             line=f"[steer] {message[:400]}", stream="director")
                thread_id = body.get("thread_id")
                actor = (body.get("actor") or self.person_id or "")
                if thread_id:
                    db.add_message(c, thread_id=thread_id, role="user",
                                   content=f"[Steer] {message}")
            return 200, {"ok": True, "run_id": rid, "message": message}
        m = re.match(r"^/api/tasks/([^/]+)/wave$", path)
        if m:
            task_id = m.group(1)
            intent = (body.get("intent") or "").strip()
            if not intent:
                return 400, {"error": "intent is required"}
            with self.conn() as c:
                task = db.get_task(c, task_id)
            if not task:
                return 404, {"error": "unknown task"}
            runner = (body.get("runner") or task.get("runner")
                      or self._default_worker_runner())
            track_id = body.get("track_id") or task.get("track_id")
            sub_track_id = body.get("sub_track_id") or task.get("sub_track_id")
            actor = (body.get("actor") or task.get("person_id") or self.person_id)
            dry_run = bool(body.get("dry_run", os.environ.get("CAPTAIN_DISABLE_LIVE")))
            mode = body.get("mode") or ("dry_run" if dry_run else "live")
            wave_project = (body.get("project_id") or task.get("project_id")
                            or self.project_id or None)
            result = self.dispatch(
                intent=intent, track_id=track_id, sub_track_id=sub_track_id,
                runner=runner, branch=body.get("branch", ""),
                dry_run=dry_run, thread_id=body.get("thread_id"),
                mode=mode, actor=actor, async_bg=(mode in ("live","shadow")),
                project_id=wave_project)
            return 200, {"ok": True, "parent_task_id": task_id, **result}
        return 404, {"error": "not found"}
