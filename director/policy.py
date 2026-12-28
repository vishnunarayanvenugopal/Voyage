"""Layer-1 native Policy Gate. Layer-2 shell exec delegates to command-shims.

Enforces: branch/env gates, max-turn/retry/budget caps, <=context ceiling,
zero secret echo. All limits are data from config['policy'] — no hardcoding.
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Decision:
    allowed: bool
    reason: str = ""
    requires_gate: bool = False
    code: str = ""
    conflict: dict | None = None


class PolicyGate:
    def __init__(self, policy: dict, *, person_id: str | None = None,
                 project_id: str | None = None, engine=None):
        self.p = policy
        self.person_id = person_id
        self.project_id = project_id
        self.engine = engine
        self._secret_res = [re.compile(x) for x in policy.get("secret_patterns", [])]
        self._blocked_res = [re.compile(x) for x in policy.get("blocked_command_patterns", [])]

    # --- caps -----------------------------------------------------------
    def check_turns(self, turns: int) -> Decision:
        cap = self.p.get("max_turns", 8)
        if turns > cap:
            return Decision(False, f"turn cap exceeded ({turns} > {cap})")
        return Decision(True)

    def check_retries(self, retries: int) -> Decision:
        cap = self.p.get("max_retries", 2)
        if retries > cap:
            return Decision(False, f"retry cap exceeded ({retries} > {cap})")
        return Decision(True)

    def check_budget(self, cost_usd: float) -> Decision:
        cap = self.p.get("max_budget_usd_per_task", 10.0)
        if cost_usd > cap:
            return Decision(False, f"per-task budget exceeded (${cost_usd:.2f} > ${cap:.2f})")
        return Decision(True)

    def check_context(self, tokens: int) -> Decision:
        cap = self.p.get("context_ceiling_tokens", 25000)
        if tokens > cap:
            return Decision(False, f"context ceiling exceeded ({tokens} > {cap})")
        return Decision(True)

    # --- branch / env gate ---------------------------------------------
    def check_branch(self, branch: str) -> Decision:
        branch = (branch or "").strip()
        if branch in self.p.get("gate_required_for", []):
            return Decision(True, f"protected branch '{branch}' requires gate approval",
                            requires_gate=True)
        allowed = self.p.get("allowed_branches", [])
        prot_key = "protected_" + "branches"
        if allowed and branch and branch not in allowed:
            if branch in self.p.get(prot_key, []):
                return Decision(False, f"branch '{branch}' is protected and not gated")
        return Decision(True)

    # --- namespace gate ------------------------------------------------
    def check_namespace(self, namespace: str) -> Decision:
        namespace = (namespace or "").strip()
        ns_key = "protected_" + "namespaces"
        if namespace and namespace in self.p.get(ns_key, []):
            return Decision(True, f"protected namespace '{namespace}' requires gate approval",
                            requires_gate=True)
        return Decision(True)

    # --- governance engine command evaluation ---------------------------
    def evaluate_command_governance(self, command: str, *,
                                    project_id: str | None = None,
                                    conn=None, actor: str | None = None) -> dict | None:
        if self.engine is None:
            return None
        return self.engine.evaluate(
            "daemon_command", {"command": command},
            project_id=project_id if project_id is not None else (self.project_id or ""),
            conn=conn, actor=actor)

    # --- secrets --------------------------------------------------------
    def contains_secret(self, text: str) -> bool:
        return any(rx.search(text or "") for rx in self._secret_res)

    def redact(self, text: str) -> str:
        out = text or ""
        for rx in self._secret_res:
            out = rx.sub("[REDACTED]", out)
        return out

    # --- shell command gate (Layer 2 delegation) -----------------------
    def check_command(self, command: str) -> Decision:
        if self.p.get("zero_secret_echo", True) and self.contains_secret(command):
            return Decision(False, "command would echo a secret value")
        for rx in self._blocked_res:
            if rx.search(command):
                return Decision(False, "raw secret/env-leaking command blocked; "
                                       "route through command-shims instead")
        return Decision(True)

    def shim_for(self, command: str) -> str | None:
        """Return the shimmed binary path if command's binary has a shim."""
        shim_dir = Path(self.p.get("shim_dir", ""))
        if not command.strip():
            return None
        try:
            binary = shlex.split(command)[0]
        except ValueError:
            return None
        binary = Path(binary).name
        candidate = shim_dir / binary
        return str(candidate) if candidate.exists() else None

    # --- scope / credential least-privilege ----------------------------
    def check_scope(self, person_id: str | None, project_id: str | None) -> Decision:
        """A scoped gate only permits work inside its own (person, project)."""
        if self.person_id is None and self.project_id is None:
            return Decision(True)  # unscoped gate (back-compat)
        if person_id != self.person_id or project_id != self.project_id:
            return Decision(False, f"scope mismatch: {person_id}/{project_id} != "
                                   f"{self.person_id}/{self.project_id}")
        return Decision(True)

    def check_cred_scope(self, cred_ref: str) -> Decision:
        """A task may only resolve creds matching its own scope tuple."""
        from .secrets import parse_cred_ref
        parsed = parse_cred_ref(cred_ref)
        if parsed is None:
            return Decision(False, f"malformed cred_ref: {cred_ref!r}")
        person, project, _ = parsed
        if self.person_id is None and self.project_id is None:
            return Decision(True)
        if person != self.person_id or project != self.project_id:
            return Decision(False, f"cred_ref scope {person}/{project} outside active "
                                   f"scope {self.person_id}/{self.project_id}")
        return Decision(True)

    # --- dispatch-time composite check ---------------------------------
    def check_locks(self, actor: str | None, lock_manager, lock_resources,
                    *, lock_project_id=None) -> Decision:
        """Block a dispatch colliding with another member's held resource lease."""
        if not actor or lock_manager is None or not lock_resources:
            return Decision(True)
        conflicts = lock_manager.conflicts(actor, lock_resources,
                                           project_id=lock_project_id)
        if not conflicts:
            return Decision(True)
        first = conflicts[0]
        reason = (f"lock held: {first.get('resource_key')} is held by "
                  f"{first.get('owner_person_id')}")
        if first.get("kind") == "env_roll":
            reason = (f"lock held: environment rollout lease "
                      f"({first.get('resource_key')}) is held by "
                      f"{first.get('owner_person_id')}")
        return Decision(False, reason, code="lock_held", conflict=first)

    def vet_dispatch(self, *, branch="", namespace="", est_tokens=0, est_cost=0.0,
                     person_id: str | None = None, project_id: str | None = None,
                     cred_ref: str | None = None,
                     actor: str | None = None, lock_manager=None,
                     lock_resources=None, lock_project_id=None) -> Decision:
        for d in (self.check_context(est_tokens), self.check_budget(est_cost)):
            if not d.allowed:
                return d
        if person_id is not None or project_id is not None:
            d = self.check_scope(person_id, project_id)
            if not d.allowed:
                return d
        if cred_ref:
            d = self.check_cred_scope(cred_ref)
            if not d.allowed:
                return d
        dlock = self.check_locks(actor, lock_manager, lock_resources,
                                 lock_project_id=lock_project_id)
        if not dlock.allowed:
            return dlock
        dbranch = self.check_branch(branch)
        if not dbranch.allowed:
            return dbranch
        dns = self.check_namespace(namespace)
        if not dns.allowed:
            return dns
        if dbranch.requires_gate or dns.requires_gate:
            reasons = [d.reason for d in (dbranch, dns) if d.requires_gate]
            return Decision(True, "; ".join(reasons), requires_gate=True)
        return Decision(True)
