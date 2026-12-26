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

from . import assign, context_rag, db, monitor, notify, telemetry
from .config import load_config, load_scoped_config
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
        self.db_path = str(db_path or db.db_path())
        self.policy = PolicyGate(self.config["policy"],
                                 person_id=person_id, project_id=project_id)
        self.registry = RunnerRegistry(self.config["runners"], policy_gate=self.policy)
        self.live_runs: dict[str, RunHandle] = {}
        self.bg_threads: dict[str, threading.Thread] = {}
        self.monitor = monitor.AgentMonitor(self, self.config.get("monitor") or {})
        if seed:
            with self.conn() as c:
                db.init_db(c)
                db.seed_tracks(c, self.config["tracks"],
                               person_id=person_id, project_id=project_id)
                db.seed_members(c, self.config.get("members", []))
                try:
                    context_rag.sync(c, root=self.context_root)
                except Exception:
                    pass  # context pack is optional; never block boot

    def conn(self):
        return db.connect(self.db_path)

    # ---- team collaboration helpers -----------------------------------
    def _lock_manager(self, conn) -> LockManager:
        team = self.config.get("team") or {}
        return LockManager(
            conn,
            default_ttl_s=team.get("lock_ttl_s", 900),
            env_roll_ttl_s=team.get("env_roll_ttl_s", 600))

    def _dispatch_resource_keys(self, branch, namespace,
                                env_roll=False) -> list[str]:
        keys = []
        b = (branch or "").strip()
        if b:
            keys.append(f"branch:{b}")
        policy = self.config.get("policy") or {}
        team = self.config.get("team") or {}
        env_names = (set(policy.get("dev_namespaces") or [])
                     | set(team.get("env_roll_namespaces") or []))
        ns = (namespace or "").strip()
        if ns and (env_roll or ns in env_names or ns.endswith("-dev")):
            keys.append(f"env_roll:{ns}")
        return keys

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

    def _acquire_dispatch_locks(self, lm, actor, resources) -> dict:
        if not actor or not resources:
            return {"ok": True, "locks": []}
        return lm.acquire_many(actor, resources, project_id=self.project_id)

    @staticmethod
    def _blocked_dispatch(vet) -> dict:
        out = {"ok": False, "blocked": True,
               "code": vet.code or "policy_blocked",
               "lock_held": vet.code == "lock_held",
               "reason": vet.reason}
        if vet.conflict:
            out["conflict"] = vet.conflict
            out["conflicts"] = [vet.conflict]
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
                 mode="", actor=None, env_roll=False) -> dict:
        effective_mode = mode if mode in VALID_MODES else (
            "dry_run" if dry_run else "live")
        if effective_mode in ("live", "shadow"):
            if not async_bg:
                return _run_sync(self.dispatch_live(
                    intent=intent, track_id=track_id, sub_track_id=sub_track_id,
                    runner=runner, branch=branch, thread_id=thread_id,
                    namespace=namespace, model_alias=model_alias,
                    approval_reason=approval_reason, mode=effective_mode,
                    actor=actor, env_roll=env_roll))
            return self._dispatch_bg(
                intent=intent, track_id=track_id, sub_track_id=sub_track_id,
                runner=runner, branch=branch, thread_id=thread_id,
                namespace=namespace, model_alias=model_alias,
                approval_reason=approval_reason, mode=effective_mode,
                actor=actor, env_roll=env_roll)
        intent = (intent or "").strip()
        if not intent:
            raise ValueError("intent is required")
        if runner not in self.registry.ids():
            raise ValueError(f"unknown runner: {runner}")

        actor = actor or self.person_id
        est = estimate_tokens(intent)
        cred_ref = self.registry.get(runner).spec.get("cred_ref")
        with self.conn() as c:
            lm = self._lock_manager(c)
            resources = self._dispatch_resource_keys(branch, namespace, env_roll)
            vet = self.policy.vet_dispatch(
                branch=branch, namespace=namespace, est_tokens=est, est_cost=0.0,
                person_id=self.person_id, project_id=self.project_id,
                cred_ref=cred_ref, actor=actor, lock_manager=lm,
                lock_resources=resources, lock_project_id=self.project_id)
            if not vet.allowed:
                return self._blocked_dispatch(vet)
            gate_kind = (self._gate_kind(branch, namespace)
                         if vet.requires_gate else "")
            gate_reason = (self._format_gate_reason(gate_kind, vet.reason)
                           if vet.requires_gate else "")
            lock_res = self._acquire_dispatch_locks(lm, actor, resources)
            if not lock_res.get("ok"):
                return self._blocked_dispatch_lock(lock_res)

            status = "blocked" if vet.requires_gate else "running"
            title = intent if len(intent) <= 80 else intent[:77] + "..."
            task_id = db.create_task(
                c, track_id=track_id, sub_track_id=sub_track_id, title=title,
                intent=intent, runner=runner, status=status,
                person_id=actor or self.person_id,
                project_id=self.project_id,
                requires_gate=bool(vet.requires_gate))
            lock_keys = [lk["resource_key"]
                         for lk in lock_res.get("locks") or []]
            if lock_keys:
                db.bind_lock_task(c, lock_keys, task_id,
                                  project_id=self.project_id)

            r = self.registry.get(runner)
            ho = r.run(intent=intent, track=track_id,
                       sub_track=sub_track_id or "", dry_run=dry_run)
            if vet.requires_gate:
                ho.requires_gate = True
                ho.status = "blocked"

            summary = self.policy.redact(ho.summary)
            hid = db.record_handoff(c, task_id=task_id, runner=runner,
                                    summary=summary, status=ho.status,
                                    person_id=actor or self.person_id,
                                    project_id=self.project_id,
                                    gate_kind=gate_kind)
            db.record_cost(c, task_id=task_id, runner=runner,
                           category=ho.category, model=ho.model,
                           tokens_in=est, tokens_out=0, cost_usd=ho.cost_usd,
                           person_id=actor or self.person_id,
                           project_id=self.project_id, track_id=track_id)
            task_status = "blocked" if vet.requires_gate else ho.status
            db.update_task(c, task_id, status=task_status,
                           whats_done=ho.whats_done, whats_next=ho.whats_next,
                           requires_gate=1 if ho.requires_gate else 0)
            result = {
                "ok": True,
                "task_id": task_id,
                "handoff_id": hid,
                "status": task_status,
                "requires_gate": ho.requires_gate,
                "gate_reason": gate_reason,
                "gate_kind": gate_kind,
                "summary": summary,
                "mode": "dry_run",
                "async_bg": False,
            }
            if thread_id:
                card = {"kind": "dispatch", "runner": runner, "track_id": track_id,
                        "status": task_status, "requires_gate": ho.requires_gate,
                        "gate_reason": result["gate_reason"], "task_id": task_id,
                        "handoff_id": hid, "summary": summary}
                db.add_message(c, thread_id=thread_id, role="assistant",
                               content=self._dispatch_blurb(result), card=card)
            return result

    def _shadow_preamble(self, run_id) -> str:
        """Shadow-mode worker preamble from config, with a generic fallback."""
        pol = (self.config or {}).get("policy", {}) or {}
        tmpl = (pol.get("shadow_preamble") or DEFAULT_SHADOW_PREAMBLE).strip()
        return tmpl.replace("{run_id}", str(run_id or "local"))

    def _dispatch_bg(self, *, intent, track_id, sub_track_id=None, runner,
                     branch="", thread_id=None, namespace="", model_alias=None,
                     approval_reason="", mode="live", actor=None,
                     env_roll=False) -> dict:
        """Non-blocking live/shadow dispatch: register the run, return at once,
        finish the worker on a daemon thread."""
        intent = (intent or "").strip()
        if not intent:
            raise ValueError("intent is required")
        if runner not in self.registry.ids():
            raise ValueError(f"unknown runner: {runner}")

        actor = actor or self.person_id
        est = estimate_tokens(intent)
        r = self.registry.get(runner)
        cred_ref = r.spec.get("cred_ref")
        lock_keys = []
        with self.conn() as c:
            lm = self._lock_manager(c)
            resources = self._dispatch_resource_keys(branch, namespace, env_roll)
            vet = self.policy.vet_dispatch(
                branch=branch, namespace=namespace, est_tokens=est, est_cost=0.0,
                person_id=self.person_id, project_id=self.project_id,
                cred_ref=cred_ref, actor=actor, lock_manager=lm,
                lock_resources=resources, lock_project_id=self.project_id)
            if not vet.allowed:
                return self._blocked_dispatch(vet)
            if not vet.requires_gate:
                lock_res = self._acquire_dispatch_locks(lm, actor, resources)
                if not lock_res.get("ok"):
                    return self._blocked_dispatch_lock(lock_res)
                lock_keys = [lk["resource_key"]
                             for lk in lock_res.get("locks") or []]
        if vet.requires_gate:
            # Gate decisions are handled immediately (identical to sync path).
            return _run_sync(self.dispatch_live(
                intent=intent, track_id=track_id, sub_track_id=sub_track_id,
                runner=runner, branch=branch, thread_id=thread_id,
                namespace=namespace, model_alias=model_alias,
                approval_reason=approval_reason, mode=mode, actor=actor,
                env_roll=env_roll))

        policy = self.config.get("policy", {})
        if (not approval_reason and policy.get("standing_dev_approval")
                and branch in policy.get("dev_branches", [])
                and namespace in policy.get("dev_namespaces", [])):
            approval_reason = (f"standing dev approval: branch={branch} "
                               f"namespace={namespace}")

        title = intent if len(intent) <= 80 else intent[:77] + "..."
        with self.conn() as c:
            task_id = db.create_task(
                c, track_id=track_id, sub_track_id=sub_track_id, title=title,
                intent=intent, runner=runner, status="running",
                person_id=actor or self.person_id, project_id=self.project_id)
            if lock_keys:
                db.bind_lock_task(c, lock_keys, task_id,
                                  project_id=self.project_id)

        model = resolve_runner_model(r.spec, model_alias)
        sink = telemetry.DBSink(
            self, track_id=track_id or "", sub_track_id=sub_track_id or "",
            task_id=task_id, task_title=title, runner_id=runner,
            model=model, intent=intent, person_id=actor,
            project_id=self.project_id)
        run_id = sink.on_start(
            runner_id=runner, model=model, track_id=track_id or "",
            sub_track_id=sub_track_id or "", task_title=title)

        th = threading.Thread(
            target=self._run_bg_thread,
            kwargs=dict(task_id=task_id, run_id=run_id, sink=sink, r=r,
                        runner=runner, intent=intent, track_id=track_id,
                        sub_track_id=sub_track_id, title=title, est=est,
                        branch=branch, namespace=namespace,
                        model_alias=model_alias,
                        approval_reason=approval_reason, thread_id=thread_id,
                        mode=mode, actor=actor),
            name=f"director-bg-{run_id}", daemon=True)
        self.bg_threads[run_id] = th
        th.start()
        return {"ok": True, "task_id": task_id, "run_id": run_id,
                "status": "running", "live": True, "mode": mode,
                "async_bg": True}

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

    async def _finish_live_run(self, *, task_id, run_id, sink, r, runner, intent,
                               track_id, sub_track_id, title, est, branch,
                               namespace, model_alias, approval_reason,
                               thread_id, mode, actor=None) -> dict:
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
        task_status = ho.status
        stub_diag = ho.verify_not_stub(intent)
        if stub_diag:
            task_status = "blocked"
            ho.whats_next = f"⚠ {stub_diag}. Inspect logs & retry/reroute."
        with self.conn() as c:
            hid = db.record_handoff(c, task_id=task_id, runner=runner,
                                    summary=summary, status=task_status,
                                    person_id=actor or self.person_id,
                                    project_id=self.project_id)
            db.record_cost(c, task_id=task_id, runner=runner,
                           category=ho.category, model=ho.model,
                           tokens_in=est, tokens_out=0, cost_usd=ho.cost_usd,
                           person_id=actor or self.person_id,
                           project_id=self.project_id, track_id=track_id)
            db.update_task(c, task_id, status=task_status,
                           whats_done=ho.whats_done, whats_next=ho.whats_next,
                           requires_gate=1 if ho.requires_gate else 0)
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
                            mode="live", actor=None, env_roll=False) -> dict:
        intent = (intent or "").strip()
        if not intent:
            raise ValueError("intent is required")
        if runner not in self.registry.ids():
            raise ValueError(f"unknown runner: {runner}")

        actor = actor or self.person_id
        est = estimate_tokens(intent)
        r = self.registry.get(runner)
        cred_ref = r.spec.get("cred_ref")
        with self.conn() as c:
            lm = self._lock_manager(c)
            resources = self._dispatch_resource_keys(branch, namespace, env_roll)
            vet = self.policy.vet_dispatch(
                branch=branch, namespace=namespace, est_tokens=est, est_cost=0.0,
                person_id=self.person_id, project_id=self.project_id,
                cred_ref=cred_ref, actor=actor, lock_manager=lm,
                lock_resources=resources, lock_project_id=self.project_id)
            if not vet.allowed:
                return self._blocked_dispatch(vet)
            gate_kind = (self._gate_kind(branch, namespace)
                         if vet.requires_gate else "")
            gate_reason = (self._format_gate_reason(gate_kind, vet.reason)
                           if vet.requires_gate else "")
            lock_res = self._acquire_dispatch_locks(lm, actor, resources)
            if not lock_res.get("ok"):
                return self._blocked_dispatch_lock(lock_res)
            lock_keys = [lk["resource_key"]
                         for lk in lock_res.get("locks") or []]

            title = intent if len(intent) <= 80 else intent[:77] + "..."
            task_id = db.create_task(
                c, track_id=track_id, sub_track_id=sub_track_id, title=title,
                intent=intent, runner=runner,
                status="blocked" if vet.requires_gate else "running",
                person_id=actor or self.person_id,
                project_id=self.project_id,
                requires_gate=bool(vet.requires_gate))
            if lock_keys:
                db.bind_lock_task(c, lock_keys, task_id,
                                  project_id=self.project_id)

        if vet.requires_gate:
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
                                        project_id=self.project_id,
                                        gate_kind=gate_kind)
                db.update_task(c, task_id, status="blocked",
                               whats_done=ho.whats_done, whats_next=ho.whats_next)
            return {"ok": True, "task_id": task_id, "handoff_id": hid,
                    "status": "blocked", "requires_gate": True,
                    "gate_reason": gate_reason, "gate_kind": gate_kind,
                    "summary": summary, "run_id": None, "live": True,
                    "mode": mode, "async_bg": False}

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
            project_id=self.project_id)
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
            run_intent = self._shadow_preamble(run_id) + "\n\n" + run_intent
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

        summary = self.policy.redact(ho.summary)
        task_status = ho.status
        stub_diag = ho.verify_not_stub(intent)
        if stub_diag:
            task_status = "blocked"
            ho.whats_next = f"⚠ {stub_diag}. Inspect logs & retry/reroute."
        with self.conn() as c:
            hid = db.record_handoff(c, task_id=task_id, runner=runner,
                                    summary=summary, status=task_status,
                                    person_id=actor or self.person_id,
                                    project_id=self.project_id)
            db.record_cost(c, task_id=task_id, runner=runner,
                           category=ho.category, model=ho.model,
                           tokens_in=est, tokens_out=0, cost_usd=ho.cost_usd,
                           person_id=actor or self.person_id,
                           project_id=self.project_id, track_id=track_id)
            db.update_task(c, task_id, status=task_status,
                           whats_done=ho.whats_done, whats_next=ho.whats_next,
                           requires_gate=1 if ho.requires_gate else 0)
            if task_status in ("done", "awaiting_ack", "blocked"):
                notify.notify_task_completion(c, task_id, thread_id=thread_id,
                                             status=task_status)
            result = {
                "ok": True, "task_id": task_id, "handoff_id": hid,
                "status": task_status, "requires_gate": ho.requires_gate,
                "gate_reason": "", "gate_kind": "",
                "summary": summary, "run_id": sink.run_id, "live": True,
                "mode": mode, "async_bg": False,
            }
            if thread_id:
                card = {"kind": "dispatch", "runner": runner,
                        "track_id": track_id, "status": task_status,
                        "requires_gate": ho.requires_gate,
                        "gate_reason": result["gate_reason"],
                        "task_id": task_id, "handoff_id": hid,
                        "summary": summary, "run_id": sink.run_id}
                db.add_message(c, thread_id=thread_id, role="assistant",
                               content=self._dispatch_blurb(result), card=card)
        return result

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
                         actor=None, user_content: str = "") -> dict | None:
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
        with self.conn() as c:
            valid_tracks = {t["id"] for t in db.board(c, scope=self.scope)}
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
                    actor=actor)
            return self.dispatch(
                intent=full_intent,
                track_id=track_id, sub_track_id=action.get("sub_track_id") or None,
                runner=runner, branch=action.get("branch", "develop") or "develop",
                dry_run=True, thread_id=thread_id, mode="dry_run", actor=actor)
        except (ValueError, KeyError):
            return None

    # ---- team assignment + pool view helpers -------------------------
    def _sync_assignments(self, c) -> tuple[list[dict], list[dict]]:
        board = db.board(c, scope=self.scope)
        members = db.list_members(c)
        runs = db.active_runs(c)
        locks = db.active_locks(c)
        tasks = db.list_tasks(c, scope=self.scope)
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

    def _get_topology(self) -> dict:
        """Live agent topology: nodes + directed edges grounded in director.db."""
        with self.conn() as c:
            members = db.list_members(c)
            active_runs = db.active_runs(c)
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

    # ---- request router (shared by HTTP server + tests) ---------------
    def route(self, method: str, path: str, body: dict | None,
              headers: dict | None = None) -> tuple[int, dict]:
        body = body or {}
        try:
            if method == "GET":
                return self._get(path, headers=headers)
            if method == "POST":
                return self._post(path, body, headers=headers)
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
                cf_email = ""
                if headers:
                    h = {k.lower(): v for k, v in headers.items()}
                    cf_email = h.get("cf-access-authenticated-user-email", "").strip()
                person_id = (cf_email
                             or os.environ.get("DIRECTOR_DEFAULT_USER", "local")
                             or "local")
                return 200, {"ok": True, "person_id": person_id,
                             "email": cf_email or None}
            if path == "/api/projects":
                projects = self.config.get("projects") or []
                return 200, {"ok": True, "projects": projects}
            if path == "/api/config":
                return 200, self.config_view()
            if path == "/api/monitor/status":
                return 200, self.monitor.status()
            if path == "/api/tracks":
                return 200, {"tracks": db.board(c, scope=self._get_scope(query_params))}
            if path == "/api/tasks":
                return 200, {"tasks": db.list_tasks(c, scope=self._get_scope(query_params))}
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
            if path.startswith("/api/threads/") and path.endswith("/messages"):
                tid = path.split("/")[3]
                actor = query_params.get("actor") or None
                return 200, {"messages": db.get_messages(c, tid, actor=actor)}
            if path == "/api/decisions":
                status_f = query_params.get("status") or None
                track_f = query_params.get("track_id") or None
                return 200, {"decisions": db.list_decisions(
                    c, status=status_f, track_id=track_f)}
            if path == "/api/agents":
                policy = self.config.get("policy") or {}
                silent_s = policy.get("silent_hang_s",
                                      telemetry.DEFAULT_SILENT_HANG_S)
                names = {m["person_id"]: (m.get("display_name")
                                          or m["person_id"])
                         for m in db.list_members(c)}
                active = telemetry.watchdog_view(
                    db.active_runs(c), silent_hang_s=silent_s)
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
                roll = db.cost_rollup(c)
                roll["budget_usd"] = self.config["program"].get("budget_usd", 0)
                roll["remaining_usd"] = roll["budget_usd"] - roll["total_usd"]
                return 200, roll
            if path == "/api/team/members":
                members = [self._member_view(m) for m in db.list_members(c)]
                return 200, {"members": members}
            if path == "/api/team/locks":
                return 200, {"locks": db.active_locks(c)}
            if path == "/api/team/assignments":
                rows, suggestions = self._sync_assignments(c)
                return 200, {"assignments": rows, "suggestions": suggestions}
            if path == "/api/team/pool":
                return 200, db.pool_summary(c)
            if path == "/api/team/graph":
                return 200, self._team_snapshot(c)
            if path == "/api/topology":
                return 200, self._get_topology()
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
            if path == "/api/mcp":
                if not self._is_admin_request(headers):
                    return 403, {"ok": False, "error": "forbidden: admin credentials required"}
                return 200, {
                    "ok": True,
                    "mcp": {
                        "tools": ["voyage_chat", "board", "decisions",
                                  "context_search", "dispatch"],
                        "status": "active",
                    },
                }
        return 404, {"error": "not found"}

    def _post(self, path, body, *, headers: dict | None = None):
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
            intent = body.get("intent")
            track_id = body.get("track_id") or row.get("track_id")
            sub_track_id = body.get("sub_track_id", row.get("sub_track_id"))
            if not intent:
                with self.conn() as c:
                    t = db.get_task(c, row.get("task_id")) if row.get("task_id") else None
                intent = ((t or {}).get("intent") or (t or {}).get("title")
                          or f"Continue run {rid}")
            try:
                result = self.dispatch(
                    intent=intent, track_id=track_id, sub_track_id=sub_track_id,
                    runner=next_runner, branch=body.get("branch", "develop"),
                    dry_run=body.get("dry_run", True),
                    thread_id=body.get("thread_id"))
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
                env_roll=bool(body.get("env_roll", False)))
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
            chat_actor = (body.get("actor") or body.get("person_id")
                          or body.get("member") or self.person_id)
            with self.conn() as c:
                tid = body.get("thread_id")
                if not tid:
                    tid = db.create_thread(c, title=content[:48],
                                           person_id=self.person_id,
                                           project_id=self.project_id)
                prior = db.get_messages(c, tid)
                db.add_message(c, thread_id=tid, role="user", content=content)
                board = db.board(c, scope=self.scope)
                recent = [{"role": m["role"], "content": m["content"]}
                          for m in prior if m.get("content")][-5:]
                reply, inferred, action = chat.reply(self, board, content, recent)
                card = ({"kind": "track_infer", **inferred}
                        if inferred and not action else None)
                asst = db.add_message(c, thread_id=tid, role="assistant",
                                      content=reply, card=card)
            dispatched = (self._run_chat_action(action, tid, mode=chat_mode,
                                                actor=chat_actor,
                                                user_content=content)
                          if action else None)
            return 200, {"ok": True, "thread_id": tid, "assistant": asst,
                         "inferred": inferred, "dispatched": dispatched,
                         "mode": chat_mode, "streaming": True}
        if path == "/api/mcp":
            if not self._is_admin_request(headers):
                return 403, {"ok": False, "error": "forbidden: admin credentials required"}
            tool = (body.get("tool") or "").strip()
            if not tool:
                return 400, {"ok": False, "error": "tool is required"}
            if tool not in ("voyage_chat", "board", "decisions",
                            "context_search", "dispatch"):
                return 400, {"ok": False, "error": f"unknown tool: {tool}"}
            with self.conn() as c:
                if tool == "board":
                    board_data = db.board(c, scope=self.scope)
                    return 200, {"ok": True, "tool": tool, "result": board_data}
                if tool == "decisions":
                    rows = db.list_decisions(c,
                                             status=body.get("status") or None,
                                             track_id=body.get("track_id") or None)
                    return 200, {"ok": True, "tool": tool, "result": rows}
                if tool == "context_search":
                    q = (body.get("query") or body.get("q") or "").strip()
                    if not q:
                        return 400, {"ok": False, "error": "query is required for context_search"}
                    res = context_rag.retrieve(
                        c, q,
                        track_id=body.get("track_id") or None,
                        top_k=int(body.get("top_k") or 4))
                    return 200, {"ok": True, "tool": tool, "result": res}
                if tool == "voyage_chat":
                    content = (body.get("content") or body.get("prompt") or "").strip()
                    if not content:
                        return 400, {"ok": False, "error": "content is required for voyage_chat"}
                    from . import chat
                    actor = (body.get("actor") or self.person_id)
                    tid = body.get("thread_id")
                    if not tid:
                        tid = db.create_thread(c, title=content[:48],
                                               person_id=self.person_id,
                                               project_id=self.project_id)
                    board_data = db.board(c, scope=self.scope)
                    prior = db.get_messages(c, tid)
                    user = db.add_message(c, thread_id=tid, role="user", content=content)
                    recent = [{"role": m["role"], "content": m["content"]}
                              for m in prior if m.get("content")][-5:]
                    reply, inferred, action = chat.reply(self, board_data, content, recent)
                    asst = db.add_message(c, thread_id=tid, role="assistant", content=reply)
                    return 200, {"ok": True, "tool": tool, "thread_id": tid,
                                 "user": user, "assistant": asst}
                if tool == "dispatch":
                    intent = (body.get("intent") or "").strip()
                    track_id = (body.get("track_id") or "").strip()
                    runner = (body.get("runner") or "").strip()
                    if not intent or not track_id or not runner:
                        return 400, {"ok": False,
                                     "error": "intent, track_id, runner are required for dispatch"}
                    result = self.dispatch(
                        intent=intent, track_id=track_id,
                        sub_track_id=body.get("sub_track_id"),
                        runner=runner,
                        branch=body.get("branch", "develop"),
                        dry_run=body.get("dry_run", True),
                        thread_id=body.get("thread_id"))
                    return 200, {"ok": True, "tool": tool, "result": result}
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
            chat_actor = (body.get("actor") or body.get("person_id")
                          or body.get("member") or self.person_id)
            with self.conn() as c:
                tid = body.get("thread_id")
                if not tid:
                    tid = db.create_thread(c, title=content[:48],
                                           person_id=self.person_id,
                                           project_id=self.project_id)
                prior = db.get_messages(c, tid)
                user = db.add_message(c, thread_id=tid, role="user", content=content)
                board = db.board(c, scope=self.scope)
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
                                                user_content=content)
                          if action else None)
            return 200, {"ok": True, "thread_id": tid, "user": user,
                         "assistant": asst, "inferred": inferred,
                         "dispatched": dispatched, "mode": chat_mode}
        with self.conn() as c:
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
                    status=body.get("status", "open"))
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
                tid = db.create_thread(c, title=body.get("title") or "New thread",
                                       person_id=self.person_id,
                                       project_id=self.project_id)
                return 200, {"ok": True, "thread_id": tid}
            if path == "/api/tracks":
                name = (body.get("name") or "").strip()
                if not name:
                    return 400, {"error": "track name is required"}
                subs = body.get("sub_tracks") or []
                if isinstance(subs, str):
                    subs = [s for s in re.split(r"[,\n]", subs)]
                tid = db.create_track(
                    c, name=name, description=(body.get("description") or "").strip(),
                    sub_tracks=subs, person_id=self.person_id, project_id=self.project_id)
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
                    m = db.get_member(c, actor)
                    if held and held["owner_person_id"] != actor:
                        if not m or m.get("role") != "lead":
                            return 403, {
                                "ok": False, "code": "rbac_forbidden",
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
                    if not actor_m or actor_m.get("role") != "lead":
                        return 403, {
                            "ok": False, "code": "rbac_forbidden",
                            "error": "forbidden: only lead can assign another member",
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
                        and (not actor_m or actor_m.get("role") != "lead")):
                    return 409, {
                        "ok": False, "code": "already_claimed",
                        "error": "assignment already claimed",
                        "assignment": row,
                    }
                if (row.get("status") == "suggested"
                        and row.get("suggested_person_id")
                        and row.get("suggested_person_id") != assignee
                        and (not actor_m or actor_m.get("role") != "lead")):
                    return 403, {
                        "ok": False, "code": "rbac_forbidden",
                        "error": ("forbidden: only lead can claim work "
                                  "suggested for another member"),
                        "assignment": row,
                    }
                track_id = row.get("track_id") or body.get("track_id")
                if not track_id:
                    return 400, {"error": "assignment has no track_id"}
                lm = self._lock_manager(c)
                prefix = assignee_m.get("branch_prefix") or ""
                resource_key = (body.get("resource_key")
                                or f"branch:{prefix}{track_id}")
                lock_res = lm.acquire(assignee, resource_key, kind="branch",
                                      project_id=self.project_id)
                if not lock_res.get("ok"):
                    return 409, {
                        "ok": False, "code": "lock_held",
                        "error": lock_res.get("reason"),
                        "held_by": lock_res.get("held_by"),
                        "lock": lock_res.get("lock"),
                    }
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
                        person_id=assignee, project_id=self.project_id)
                    db.bind_lock_task(
                        c, [lock_res["lock"]["resource_key"]], tid,
                        project_id=self.project_id)
                return 200, {
                    "ok": True, "assignment": db.get_assignment(c, aid),
                    "task_id": tid, "claimed_by": assignee,
                    "lock": db.get_active_lock(
                        c, lock_res["lock"]["resource_key"],
                        self.project_id) or lock_res.get("lock"),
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
                row = c.execute("SELECT handoff_id FROM tasks WHERE id=?",
                                (task_id,)).fetchone()
                h = None
                if row and row["handoff_id"]:
                    h = c.execute("SELECT * FROM handoffs WHERE id=?",
                                  (row["handoff_id"],)).fetchone()
                gate_kind = (h["gate_kind"] if h and h["gate_kind"] else "")
                summary = (h["summary"] or "") if h else ""
                protected = (gate_kind == "main_gate"
                             or "protected branch" in summary
                             or "protected namespace" in summary)
                actor = (body.get("actor") or body.get("person_id")
                         or body.get("member") or self.person_id)
                if protected and actor:
                    m = db.get_member(c, actor)
                    if not m or m.get("role") != "lead":
                        return 403, {
                            "ok": False, "code": "rbac_forbidden",
                            "error": "forbidden: only lead can approve protected gate",
                            "task_id": task_id,
                            "gate_kind": gate_kind or "main_gate",
                        }
                db.update_task(c, task_id, status="running")
                if row and row["handoff_id"]:
                    c.execute("UPDATE handoffs SET status='approved' WHERE id=?",
                              (row["handoff_id"],))
                    c.commit()
                return 200, {"ok": True, "task_id": task_id,
                             "status": "running", "approved_by": actor,
                             "gate_kind": gate_kind}
        return 404, {"error": "not found"}
