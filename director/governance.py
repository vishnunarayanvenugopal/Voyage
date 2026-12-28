"""Declarative governance engine: rules, overrides, events, approvals.

Baseline rules live in config/defaults/governance.yaml; overlays come from
$VOYAGE_CONFIG_DIR/governance.yaml. Runtime overrides are persisted in the
governance_rule_overrides table with tighten-only semantics for locked rules.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
BASELINE_GOVERNANCE = ROOT / "config" / "defaults" / "governance.yaml"
DEFAULT_OVERLAY_GOVERNANCE = ROOT / "config" / "governance.yaml"

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}
VALID_MODES = ("enforce", "advisory", "off")

DEFAULT_SECRET_PATTERNS = [
    r"(?i)(api[_-]?key|secret|token|password|passwd|bearer)\s*[=:]\s*\S+",
    r"(?i)AKIA[0-9A-Z]{16}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
]

DEFAULT_DAEMON_PATTERNS = [
    r"169\.254\.169\.254",
    r"metadata\.google\.internal",
    r"169\.254\.170\.2",
    r"\bprintenv\s+(AWS|SECRET|TOKEN|PASS|KEY)",
    r"cat\s+.*\.aws[/\\]credentials",
    r"cat\s+.*\.kube[/\\]config",
    r"/proc/\d+/environ",
]


class GovernanceError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse_iso(value: Any) -> float | None:
    if not value:
        return None
    s = str(value).strip()
    try:
        return float(s)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _config_dir() -> Path:
    raw = (os.environ.get("VOYAGE_CONFIG_DIR")
           or os.environ.get("DIRECTOR_CONFIG_DIR"))
    return Path(raw) if raw else ROOT / "config"


def _load_yaml(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _union_list(a: list, b: list) -> list:
    out = list(a or [])
    for x in (b or []):
        if x not in out:
            out.append(x)
    return out


def merge_params(base: dict | None, over: dict | None) -> dict:
    """Deep merge params; list-typed safety params are unioned, never replaced."""
    out = dict(base or {})
    for k, v in (over or {}).items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = merge_params(out[k], v)
        elif k in out and isinstance(out[k], list) and isinstance(v, list):
            out[k] = _union_list(out[k], v)
        elif isinstance(v, list):
            out[k] = _union_list(out.get(k) if isinstance(out.get(k), list) else [], v)
        else:
            out[k] = v
    return out


def normalize_rule(raw: dict) -> dict:
    rule = dict(raw or {})
    rule.setdefault("category", "guardrail")
    rule.setdefault("title", rule.get("id") or "rule")
    rule.setdefault("description", "")
    rule.setdefault("severity", "medium")
    rule.setdefault("mode", "enforce")
    if rule["mode"] not in VALID_MODES:
        rule["mode"] = "enforce"
    rule.setdefault("locked", False)
    rule.setdefault("match", {"subject": "any"})
    rule.setdefault("action", "block")
    rule.setdefault("params", {})
    return rule


def load_governance_files(config_dir: Path | str | None = None) -> dict:
    """Load baseline defaults ⊕ overlay governance YAML (same id replaces)."""
    baseline = _load_yaml(BASELINE_GOVERNANCE)
    rules: dict[str, dict] = {}
    order: list[str] = []
    for r in (baseline.get("rules") or []):
        if not isinstance(r, dict) or not r.get("id"):
            continue
        nr = normalize_rule(r)
        if nr["id"] not in rules:
            order.append(nr["id"])
        rules[nr["id"]] = nr
    overlay_dir = Path(config_dir) if config_dir else _config_dir()
    overlay_path = overlay_dir / "governance.yaml"
    if overlay_path.exists() and overlay_path.resolve() != BASELINE_GOVERNANCE.resolve():
        overlay = _load_yaml(overlay_path)
        for r in (overlay.get("rules") or []):
            if not isinstance(r, dict) or not r.get("id"):
                continue
            nr = normalize_rule(r)
            if nr["id"] in rules:
                merged = dict(rules[nr["id"]])
                merged.update(nr)
                merged["params"] = merge_params(rules[nr["id"]].get("params") or {},
                                                nr.get("params") or {})
                rules[nr["id"]] = merged
            else:
                order.append(nr["id"])
                rules[nr["id"]] = nr
    return {"version": int(baseline.get("version") or 1),
            "defaults": baseline.get("defaults") or {"mode": "enforce"},
            "rules": [rules[rid] for rid in order],
            "by_id": rules}


@dataclass
class RuleDecision:
    rule_id: str
    category: str
    mode: str
    outcome: str
    reason: str = ""
    required_capability: str | None = None
    params: dict | None = None
    severity: str = "medium"

    def as_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "mode": self.mode,
            "outcome": self.outcome,
            "reason": self.reason,
            "required_capability": self.required_capability,
            "params": self.params or {},
            "severity": self.severity,
        }


def _decision_from_dict(d: Any) -> RuleDecision:
    if isinstance(d, RuleDecision):
        return d
    return RuleDecision(
        rule_id=str(d.get("rule_id") or d.get("id") or ""),
        category=str(d.get("category") or ""),
        mode=str(d.get("mode") or "enforce"),
        outcome=str(d.get("outcome") or "allowed"),
        reason=str(d.get("reason") or ""),
        required_capability=d.get("required_capability"),
        params=d.get("params") or {},
        severity=str(d.get("severity") or "medium"),
    )


def _subject_matches(rule: dict, subject_type: str) -> bool:
    raw = (rule.get("match") or {}).get("subject", "any")
    if isinstance(raw, list):
        subjects = [str(x).strip() for x in raw]
    else:
        subjects = [s.strip() for s in re.split(r"[|,]", str(raw))]
    if not subjects:
        return True
    if "any" in subjects:
        return True
    subj = (subject_type or "").strip()
    aliases = {
        "daemon_command": {"daemon_command", "command", "daemon_job"},
        "dispatch": {"dispatch"},
        "mcp_call": {"mcp_call"},
        "daemon_result": {"daemon_result"},
        "agent_run": {"agent_run", "agent_turn"},
        "approval": {"approval"},
        "notification": {"notification"},
        "task_done": {"task_done"},
        "outcome_metric": {"outcome_metric"},
        "author_hour": {"author_hour"},
        "cost": {"cost", "dispatch"},
    }
    return bool(set(subjects) & aliases.get(subj, {subj}))


def _values(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, (list, tuple, set)):
        return [str(x) for x in v if str(x).strip()]
    return [str(v)] if str(v).strip() else []


def _in_time_window(hhmm: str, start: str, end: str) -> bool:
    try:
        def minutes(s: str) -> int:
            h, m = str(s).split(":", 1)
            return int(h) * 60 + int(m)
        now_m = minutes(hhmm)
        s_m = minutes(start)
        e_m = minutes(end)
    except Exception:
        return False
    if s_m == e_m:
        return False
    if s_m < e_m:
        return s_m <= now_m < e_m
    return now_m >= s_m or now_m < e_m


class GovernanceEngine:
    """Rule evaluation, override merge, decision logging and approvals."""

    def __init__(self, conn_source=None, *, config_dir: Path | str | None = None):
        self._source = conn_source
        self.config_dir = Path(config_dir) if config_dir else _config_dir()
        self._files = load_governance_files(self.config_dir)

    # ---- connection helper ------------------------------------------------
    def _conn(self, conn=None):
        if conn is not None:
            return conn, False
        if callable(self._source):
            return self._source(), True
        return self._source, False

    def reload(self) -> None:
        self._files = load_governance_files(self.config_dir)

    @property
    def baseline_rules(self) -> list[dict]:
        return self._files.get("rules") or []

    def baseline_rule(self, rule_id: str) -> dict | None:
        for r in self.baseline_rules:
            if r.get("id") == rule_id:
                return r
        return None

    def _overrides(self, c, project_id: str) -> dict[str, dict]:
        rows = c.execute(
            "SELECT * FROM governance_rule_overrides "
            "WHERE project_id IN ('', ?)", (project_id or "",)).fetchall()
        out: dict[str, dict] = {}
        # global first, then project override wins key-by-key
        for row in sorted(rows, key=lambda r: 0 if (r["project_id"] or "") == "" else 1):
            rid = row["rule_id"]
            try:
                params = json.loads(row["params_json"] or "{}")
            except Exception:
                params = {}
            prev = out.get(rid)
            if prev is None:
                out[rid] = {"mode": row["mode"], "params": params,
                            "project_ids": [row["project_id"] or ""]}
            else:
                prev["mode"] = row["mode"]
                prev["params"] = merge_params(prev.get("params") or {}, params)
                prev["project_ids"].append(row["project_id"] or "")
        return out

    def effective_rules(self, conn=None, project_id: str = "") -> list[dict]:
        c, close = self._conn(conn)
        try:
            overrides = self._overrides(c, project_id)
        except Exception:
            overrides = {}
        out: list[dict] = []
        for base in self.baseline_rules:
            rule = dict(base)
            rule["params"] = dict(base.get("params") or {})
            rule["mode_source"] = "file"
            ov = overrides.get(rule["id"])
            if ov:
                rule["mode"] = ov["mode"]
                rule["mode_source"] = "override"
                rule["params"] = merge_params(base.get("params") or {},
                                              ov.get("params") or {})
                rule["override_project_ids"] = ov.get("project_ids", [])
            out.append(rule)
        if close:
            try:
                c.close()
            except Exception:
                pass
        return out

    def list_rules(self, conn=None, project_id: str = "") -> dict:
        rules = []
        for rule in self.effective_rules(conn=conn, project_id=project_id):
            rules.append({
                "id": rule["id"],
                "category": rule.get("category", "guardrail"),
                "title": rule.get("title", ""),
                "description": rule.get("description", ""),
                "severity": rule.get("severity", "medium"),
                "mode": rule.get("mode", "enforce"),
                "mode_source": rule.get("mode_source", "file"),
                "locked": bool(rule.get("locked")),
                "action": rule.get("action", ""),
                "match": rule.get("match") or {},
                "params": rule.get("params") or {},
                "sla": rule.get("sla") or {},
                "override_project_ids": rule.get("override_project_ids", []),
            })
        return {"ok": True, "version": self._files.get("version", 1),
                "project_id": project_id or "", "rules": rules}

    def get_effective_rule(self, rule_id: str, conn=None,
                           project_id: str = "") -> dict | None:
        for r in self.effective_rules(conn=conn, project_id=project_id):
            if r["id"] == rule_id:
                return r
        return None

    # ---- overrides --------------------------------------------------------
    def _validate_override(self, baseline: dict, mode: str | None,
                           params: dict | None) -> None:
        if mode is not None and mode not in VALID_MODES:
            raise GovernanceError(400, "invalid_mode",
                                  f"mode must be one of {VALID_MODES}")
        if baseline.get("locked"):
            base_mode = baseline.get("mode", "enforce")
            if mode == "off":
                raise GovernanceError(409, "rule_locked",
                                      "rule is locked by baseline policy")
            if mode == "advisory" and base_mode not in ("advisory", "off"):
                raise GovernanceError(409, "rule_locked",
                                      "locked rule cannot be loosened to advisory")
        if params is not None and not isinstance(params, dict):
            raise GovernanceError(400, "invalid_params",
                                  "params must be an object")

    def set_override(self, conn, rule_id: str, project_id: str = "",
                     mode: str | None = None, params: dict | None = None,
                     actor: str | None = None) -> dict:
        baseline = self.baseline_rule(rule_id)
        if baseline is None:
            raise GovernanceError(404, "unknown_rule",
                                  f"unknown governance rule: {rule_id}")
        self._validate_override(baseline, mode, params)
        existing = conn.execute(
            "SELECT * FROM governance_rule_overrides WHERE rule_id=? AND project_id=?",
            (rule_id, project_id or "")).fetchone()
        eff_mode = mode if mode is not None else (
            existing["mode"] if existing else baseline.get("mode", "enforce"))
        try:
            prev_params = json.loads(existing["params_json"] or "{}") if existing else {}
        except Exception:
            prev_params = {}
        new_params = merge_params(prev_params, params or {}) if params is not None else prev_params
        ts = _now_iso()
        conn.execute(
            "INSERT INTO governance_rule_overrides "
            "(rule_id, project_id, mode, params_json, updated_by, updated_at) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(rule_id, project_id) DO UPDATE SET "
            "mode=excluded.mode, params_json=excluded.params_json, "
            "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
            (rule_id, project_id or "", eff_mode,
             json.dumps(new_params, sort_keys=True), actor, ts))
        conn.commit()
        eff = self.get_effective_rule(rule_id, conn=conn, project_id=project_id)
        return {"ok": True, "rule": self._rule_view(eff),
                "project_id": project_id or ""}

    def delete_override(self, conn, rule_id: str, project_id: str = "",
                        actor: str | None = None) -> dict:
        baseline = self.baseline_rule(rule_id)
        if baseline is None:
            raise GovernanceError(404, "unknown_rule",
                                  f"unknown governance rule: {rule_id}")
        conn.execute(
            "DELETE FROM governance_rule_overrides WHERE rule_id=? AND project_id=?",
            (rule_id, project_id or ""))
        conn.commit()
        eff = self.get_effective_rule(rule_id, conn=conn, project_id=project_id)
        return {"ok": True, "rule": self._rule_view(eff),
                "project_id": project_id or "", "reverted": True}

    @staticmethod
    def _rule_view(rule: dict | None) -> dict | None:
        if not rule:
            return None
        return {
            "id": rule["id"],
            "category": rule.get("category", "guardrail"),
            "title": rule.get("title", ""),
            "description": rule.get("description", ""),
            "severity": rule.get("severity", "medium"),
            "mode": rule.get("mode", "enforce"),
            "mode_source": rule.get("mode_source", "file"),
            "locked": bool(rule.get("locked")),
            "action": rule.get("action", ""),
            "match": rule.get("match") or {},
            "params": rule.get("params") or {},
            "sla": rule.get("sla") or {},
        }

    # ---- evaluation -------------------------------------------------------
    def evaluate(self, subject_type: str, ctx: dict | None = None,
                 project_id: str = "", *, conn=None, actor: str | None = None,
                 subject_id: str | None = None, log: bool = False,
                 dry_run: bool = False) -> dict:
        ctx = dict(ctx or {})
        c, close = self._conn(conn)
        try:
            rules = self.effective_rules(conn=c, project_id=project_id or "")
            decisions: list[RuleDecision] = []
            for rule in rules:
                mode = rule.get("mode", "enforce")
                if mode == "off":
                    continue
                if not _subject_matches(rule, subject_type):
                    continue
                outcome, reason, req_cap = self._eval_rule(
                    rule, subject_type, ctx=ctx,
                    project_id=project_id, conn=c)
                raw_outcome = outcome
                if mode == "advisory" and outcome in ("blocked", "gated", "escalated"):
                    outcome = "warned"
                    if not reason:
                        reason = f"advisory: {rule.get('title', rule['id'])}"
                decisions.append(RuleDecision(
                    rule_id=rule["id"],
                    category=rule.get("category", "guardrail"),
                    mode=mode,
                    outcome=outcome,
                    reason=reason,
                    required_capability=req_cap,
                    params=rule.get("params") or {},
                    severity=rule.get("severity", "medium"),
                ))
            if log and not dry_run:
                self.log_decisions(c, decisions, subject_type=subject_type,
                                   subject_id=subject_id, project_id=project_id,
                                   actor=actor, ctx=ctx)
            return {
                "ok": True,
                "project_id": project_id or "",
                "subject_type": subject_type,
                "decisions": [d.as_dict() for d in decisions],
                **self.aggregate(decisions),
            }
        finally:
            if close:
                try:
                    c.close()
                except Exception:
                    pass

    def aggregate(self, decisions: list) -> dict:
        ds = [_decision_from_dict(d) for d in (decisions or [])]
        blocking: list[RuleDecision] = []
        gating: list[RuleDecision] = []
        warnings: list[dict] = []
        escalated: list[RuleDecision] = []
        for d in ds:
            if d.outcome == "allowed":
                continue
            if d.mode == "advisory" or d.outcome == "warned":
                warnings.append({"rule_id": d.rule_id, "reason": d.reason})
                continue
            if d.outcome == "blocked":
                blocking.append(d)
            elif d.outcome == "gated":
                gating.append(d)
            elif d.outcome == "escalated":
                escalated.append(d)
                warnings.append({"rule_id": d.rule_id, "reason": d.reason})
        blocking.sort(key=lambda d: SEVERITY_ORDER.get(d.severity, 9))
        gating.sort(key=lambda d: SEVERITY_ORDER.get(d.severity, 9))
        if blocking:
            top = blocking[0]
            return {"final": "block", "blocking": [d.as_dict() for d in blocking],
                    "gating": [d.as_dict() for d in gating],
                    "warnings": warnings,
                    "primary": top.as_dict()}
        if gating:
            top = gating[0]
            return {"final": "gate", "blocking": [],
                    "gating": [d.as_dict() for d in gating],
                    "warnings": warnings,
                    "primary": top.as_dict()}
        if warnings:
            return {"final": "warn", "blocking": [], "gating": [],
                    "warnings": warnings,
                    "primary": (escalated[0].as_dict() if escalated else None)}
        return {"final": "allow", "blocking": [], "gating": [],
                "warnings": [], "primary": None}

    def log_decisions(self, conn, decisions: list, *, subject_type: str,
                      subject_id: str | None = None, project_id: str = "",
                      actor: str | None = None, ctx: dict | None = None) -> int:
        count = 0
        for d in decisions:
            dd = _decision_from_dict(d)
            if dd.outcome == "allowed":
                continue
            detail = dd.reason
            if ctx and ctx.get("detail"):
                detail = f"{detail} · {ctx.get('detail')}" if detail else str(ctx.get("detail"))
            try:
                conn.execute(
                    "INSERT INTO governance_events "
                    "(ts, rule_id, category, mode, outcome, subject_type, "
                    "subject_id, project_id, actor, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (_now_iso(), dd.rule_id, dd.category,
                     "advisory" if dd.outcome == "warned" else dd.mode,
                     dd.outcome, subject_type,
                     str(subject_id) if subject_id is not None else None,
                     project_id or "", actor, detail))
                count += 1
            except Exception:
                pass
        if count:
            try:
                conn.commit()
            except Exception:
                pass
        return count

    def _eval_rule(self, rule: dict, subject_id_subject: str, ctx: dict,
                   project_id: str, conn):
        rid = rule.get("id", "")
        params = rule.get("params") or {}
        if rid == "gate.protected_resource":
            if ctx.get("approved"):
                return ("allowed", "", None)
            hits: list[str] = []
            resources = ctx.get("resources") if isinstance(ctx.get("resources"), dict) else {}
            template = ctx.get("template") if isinstance(ctx.get("template"), dict) else None
            specs: dict[str, dict] = {}
            if params.get("use_template_resource_lists") and template:
                try:
                    from .workspaces import resource_specs
                    for spec in resource_specs(template):
                        specs[spec["kind"]] = spec
                except Exception:
                    specs = {}
            combined = dict(resources)
            if ctx.get("branch") and "branch" not in combined:
                combined["branch"] = ctx.get("branch")
            if ctx.get("namespace") and "environment" not in combined:
                combined["environment"] = ctx.get("namespace")
            if ctx.get("namespace") and combined.get("namespace") is None:
                combined["namespace"] = ctx.get("namespace")
            fallback = set(_values(params.get("fallback_protected") or
                                   ["main", "master", "production", "prod"]))
            for kind, values in combined.items():
                vals = _values(values)
                spec = specs.get(kind)
                prot = set(spec.get("protected") or []) if spec else set()
                if kind == "branch" and not prot:
                    prot = fallback
                if kind == "namespace":
                    ns_key = "protected_" + "namespaces"
                    prot = prot or set(_values(ctx.get(ns_key) or []))
                for v in vals:
                    if v in prot:
                        hits.append(f"{kind}:{v}")
            if hits:
                cap = params.get("required_capability") or "gate.approve.protected"
                return ("gated",
                        "protected resource requires approval: " + ", ".join(sorted(set(hits))),
                        cap)
            return ("allowed", "", None)
        if rid == "gate.high_cost_dispatch":
            try:
                cost = float(ctx.get("est_cost") or ctx.get("cost_usd") or 0.0)
                thr = float(params.get("est_cost_usd_threshold", 5.0))
            except (TypeError, ValueError):
                return ("allowed", "", None)
            if cost >= thr:
                return ("gated",
                        f"estimated cost ${cost:.2f} meets/exceeds threshold ${thr:.2f}",
                        params.get("required_capability") or "gate.approve")
            return ("allowed", "", None)
        if rid == "guardrail.daemon_blocklist":
            command = str(ctx.get("command") or ctx.get("text") or "")
            patterns = _values(params.get("command_patterns") or DEFAULT_DAEMON_PATTERNS)
            for pat in patterns:
                try:
                    if re.search(pat, command, re.IGNORECASE):
                        return ("blocked",
                                f"command blocked by daemon policy pattern: {pat}", None)
                except re.error:
                    continue
            for p in _values(params.get("deny_paths")):
                if p and p in command:
                    return ("blocked", f"command touches denied path: {p}", None)
            return ("allowed", "", None)
        if rid == "guardrail.secret_echo":
            text = ctx.get("text")
            if text is None:
                text = ctx.get("output") or ctx.get("stdout") or ctx.get("stderr")
            if text is None:
                return ("allowed", "", None)
            patterns = _values(ctx.get("secret_patterns") or params.get("secret_patterns")
                               or DEFAULT_SECRET_PATTERNS)
            for pat in patterns:
                try:
                    if re.search(pat, str(text)):
                        return ("blocked",
                                "secret value detected in output (must be redacted)", None)
                except re.error:
                    continue
            return ("allowed", "", None)
        if rid == "guardrail.daemon_max_output":
            try:
                max_out = int(params.get("max_stdout_bytes", 65536))
                max_err = int(params.get("max_stderr_bytes", 16384))
            except (TypeError, ValueError):
                return ("allowed", "", None)
            out_b = ctx.get("stdout_bytes")
            err_b = ctx.get("stderr_bytes")
            if out_b is None and isinstance(ctx.get("stdout"), str):
                out_b = len(ctx["stdout"].encode("utf-8", errors="ignore"))
            if err_b is None and isinstance(ctx.get("stderr"), str):
                err_b = len(ctx["stderr"].encode("utf-8", errors="ignore"))
            if (isinstance(out_b, (int, float)) and out_b > max_out) or \
                    (isinstance(err_b, (int, float)) and err_b > max_err):
                return ("warned", "daemon output exceeds cap and will be truncated", None)
            return ("allowed", "", None)
        if rid == "guardrail.wip_limit":
            def _int(v, default=0):
                try:
                    return int(v or default)
                except (TypeError, ValueError):
                    return default
            max_total = _int(params.get("max_total_active_runs"))
            max_member = _int(params.get("max_active_runs_per_member"))
            if max_total <= 0:
                max_total = _int(ctx.get("config_max_total"))
            if max_member <= 0:
                max_member = _int(ctx.get("config_max_member"))
            active_total = _int(ctx.get("active_total"))
            active_member = _int(ctx.get("active_member"))
            source = "rule" if (_int(params.get("max_total_active_runs")) > 0
                                or _int(params.get("max_active_runs_per_member")) > 0) else "config"
            if max_total > 0 and active_total >= max_total:
                return ("blocked",
                        f"global WIP cap reached: {active_total}/{max_total} active runs",
                        None)
            if max_member > 0 and active_member >= max_member:
                return ("blocked",
                        f"member WIP cap reached: {active_member}/{max_member} active runs",
                        None)
            return ("allowed", "", None)
        if rid == "guardrail.budget_cap":
            def _f(v, default=0.0):
                try:
                    return float(v or default)
                except (TypeError, ValueError):
                    return default
            on_exceed = str(params.get("on_exceed") or "block")
            outcome = "gated" if on_exceed in ("require_gate", "gate") else "blocked"
            per_task = _f(params.get("max_budget_usd_per_task"), 0.0)
            est = _f(ctx.get("est_cost"))
            if per_task > 0 and est > per_task:
                return (outcome,
                        f"per-task budget cap exceeded (${est:.2f} > ${per_task:.2f})",
                        "gate.approve" if outcome == "gated" else None)
            proj_cap = _f(params.get("max_budget_usd_per_project"), 0.0)
            proj_spend = _f(ctx.get("project_spend"))
            if proj_cap > 0 and proj_spend > proj_cap:
                return (outcome,
                        f"project budget cap exceeded (${proj_spend:.2f} > ${proj_cap:.2f})",
                        "gate.approve" if outcome == "gated" else None)
            ws_cap = _f(params.get("max_budget_usd_workspace"), 0.0)
            ws_spend = _f(ctx.get("workspace_spend"))
            if ws_cap > 0 and ws_spend > ws_cap:
                return (outcome,
                        f"workspace budget cap exceeded (${ws_spend:.2f} > ${ws_cap:.2f})",
                        "gate.approve" if outcome == "gated" else None)
            return ("allowed", "", None)
        if rid == "guardrail.context_ceiling":
            try:
                cap = int(params.get("max_tokens", 25000))
                tokens = int(ctx.get("tokens", ctx.get("est_tokens", 0)) or 0)
            except (TypeError, ValueError):
                return ("allowed", "", None)
            if cap > 0 and tokens > cap:
                return ("blocked",
                        f"context ceiling exceeded ({tokens} > {cap})", None)
            return ("allowed", "", None)
        if rid == "guardrail.mcp_write_calls":
            read_only = bool(ctx.get("read_only"))
            if read_only:
                return ("allowed", "", None)
            if ctx.get("playground"):
                return ("blocked",
                        "write MCP tools are blocked in the read-only playground",
                        params.get("required_capability"))
            explicit = ctx.get("explicit_permission")
            if explicit is None:
                explicit = bool(ctx.get("approved"))
            if not explicit:
                return ("gated",
                        "MCP write tool requires explicit permission",
                        params.get("required_capability") or "mcp.playground.write")
            return ("allowed", "", None)
        if rid == "escalation.gate_sla":
            if subject_id_subject != "approval":
                return ("allowed", "", None)
            try:
                sla_minutes = int(params.get("sla_minutes", 240))
                elapsed = float(ctx.get("pending_minutes", 0) or 0)
            except (TypeError, ValueError):
                return ("allowed", "", None)
            if ctx.get("sla_breached") or (sla_minutes > 0 and elapsed >= sla_minutes):
                return ("escalated",
                        f"approval SLA breached ({elapsed:.0f}m >= {sla_minutes}m)",
                        params.get("escalate_to_capability"))
            return ("allowed", "", None)
        if rid == "escalation.agent_stall":
            try:
                silent_s = float(ctx.get("silent_s", 0) or 0)
                thr = float(params.get("silent_s", 180))
            except (TypeError, ValueError):
                return ("allowed", "", None)
            if silent_s >= thr:
                return ("escalated",
                        f"worker run silent for {silent_s:.0f}s (threshold {thr:.0f}s)",
                        params.get("notify_capability"))
            return ("allowed", "", None)
        if rid == "wayofworking.wip_cap":
            try:
                cap = int(params.get("max_active_tracks", 3))
                active = int(ctx.get("active_tracks", 0) or 0)
            except (TypeError, ValueError):
                return ("allowed", "", None)
            if cap > 0 and active >= cap and not ctx.get("approved"):
                return ("blocked",
                        f"WIP cap reached: {active}/{cap} active tracks", None)
            return ("allowed", "", None)
        if rid == "wayofworking.definition_of_done":
            required = [str(x) for x in (params.get("checklist") or [])]
            checklist = ctx.get("checklist")
            if not required:
                return ("allowed", "", None)
            missing: list[str] = []
            if isinstance(checklist, dict):
                for item in required:
                    if not checklist.get(item):
                        missing.append(item)
            elif isinstance(checklist, list):
                flags: list[bool] = []
                for entry in checklist:
                    if isinstance(entry, dict):
                        flags.append(bool(entry.get("done") or entry.get("checked")))
                    else:
                        flags.append(bool(entry))
                if len(flags) < len(required) or not all(flags[:len(required)]):
                    missing = [required[i] for i, ok in enumerate(flags + [False] * len(required))
                               if i < len(required) and not ok]
                elif not required:
                    pass
            else:
                missing = required
            if missing:
                return ("gated",
                        "Definition of Done incomplete: " + "; ".join(missing),
                        params.get("required_capability") or "gate.approve")
            return ("allowed", "", None)
        if rid == "wayofworking.spec_first":
            applies_to = _values(params.get("applies_to") or [])
            build_kind = str(ctx.get("build_kind") or ctx.get("kind") or "").lower()
            if applies_to and build_kind not in [a.lower() for a in applies_to]:
                return ("allowed", "", None)
            required = _values(params.get("required_fields") or [])
            brief = ctx.get("spec_brief")
            missing = []
            if isinstance(brief, dict):
                missing = [f for f in required if not str(brief.get(f) or "").strip()]
            else:
                missing = list(required)
            if missing:
                return ("blocked",
                        "Spec-First brief missing fields: " + ", ".join(missing), None)
            return ("allowed", "", None)
        if rid == "wayofworking.event_driven_digest":
            event_type = str(ctx.get("event_type") or "").lower()
            if params.get("suppress_poll_alerts", True) and event_type in (
                    "status_poll", "poll", "status", "heartbeat"):
                return ("warned",
                        "status-poll alert suppressed by event-driven digest mode", None)
            return ("allowed", "", None)
        if rid == "wayofworking.quiet_hours":
            hhmm = ctx.get("local_time")
            if not hhmm:
                try:
                    tz_name = str(params.get("timezone") or "local")
                    if tz_name in ("", "local"):
                        now = datetime.now()
                    else:
                        from zoneinfo import ZoneInfo
                        now = datetime.now(ZoneInfo(tz_name))
                    hhmm = now.strftime("%H:%M")
                except Exception:
                    hhmm = datetime.now().strftime("%H:%M")
            start = str(params.get("start") or "22:00")
            end = str(params.get("end") or "07:00")
            if _in_time_window(str(hhmm), start, end):
                return ("blocked",
                        f"quiet hours active ({start}–{end}, now {hhmm})", None)
            return ("allowed", "", None)
        if rid == "wayofworking.weekly_outcome_metric":
            count = int(ctx.get("metric_count", 1) or 0)
            if params.get("one_per_project", True) and count > 1:
                return ("blocked",
                        "only one headline outcome metric is allowed per project/team",
                        None)
            if ctx.get("require_metric") and not ctx.get("name"):
                return ("warned", "no headline outcome metric set for this project", None)
            return ("allowed", "", None)
        if rid == "wayofworking.author_hour":
            if ctx.get("reminder_due") and not ctx.get("completed"):
                return ("warned",
                        "author hour slot due this week and not yet completed", None)
            return ("allowed", "", None)
        return ("allowed", "", None)

    # ---- approval lifecycle ----------------------------------------------
    def create_approval(self, conn, *, kind: str, rule_id: str | None = None,
                        task_id: str | None = None, goal_id: str | None = None,
                        project_id: str = "", requested_by: str = "",
                        required_capability: str = "gate.approve",
                        summary: str = "", payload: dict | None = None,
                        sla_minutes: int | None = None) -> dict:
        aid = f"apr-{int(time.time() * 1e6) % 10**12:012d}" + \
            format(abs(hash((task_id, requested_by, kind))) % 0xFFFF, "04x")
        # collision-safe id
        for _ in range(4):
            if not conn.execute("SELECT 1 FROM approval_requests WHERE id=?",
                                (aid,)).fetchone():
                break
            aid = f"apr-{os.urandom(6).hex()}"
        ts = _now_iso()
        sla_due = None
        if sla_minutes is not None:
            try:
                sla_due = (datetime.now(timezone.utc)
                           + timedelta(minutes=int(sla_minutes))).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                sla_due = None
        conn.execute(
            "INSERT INTO approval_requests "
            "(id, kind, rule_id, task_id, goal_id, project_id, requested_by, "
            "required_capability, summary, payload_json, status, created_at, "
            "sla_due_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, kind, rule_id, task_id, goal_id, project_id or "",
             requested_by, required_capability, summary or "",
             json.dumps(payload or {}, sort_keys=True), "pending", ts, sla_due))
        conn.commit()
        return self.get_approval(conn, aid)

    @staticmethod
    def _approval_dict(row) -> dict:
        d = dict(row)
        try:
            d["payload"] = json.loads(d.get("payload_json") or "{}")
        except Exception:
            d["payload"] = {}
        d["sla_breached"] = bool(
            d.get("status") == "pending" and d.get("sla_due_at")
            and (_parse_iso(d.get("sla_due_at")) or 1e18) <= time.time())
        return d

    def get_approval(self, conn, approval_id: str) -> dict | None:
        row = conn.execute("SELECT * FROM approval_requests WHERE id=?",
                           (approval_id,)).fetchone()
        return self._approval_dict(row) if row else None

    def pending_for_task(self, conn, task_id: str) -> dict | None:
        row = conn.execute(
            "SELECT * FROM approval_requests WHERE task_id=? AND status='pending' "
            "ORDER BY created_at DESC LIMIT 1", (task_id,)).fetchone()
        return self._approval_dict(row) if row else None

    def list_approvals(self, conn, *, status: str | None = "pending",
                       project_id: str | None = None,
                       access=None, principal=None) -> dict:
        clauses, params = [], []
        if status:
            clauses.append("status=?")
            params.append(status)
        if project_id:
            clauses.append("project_id=?")
            params.append(project_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM approval_requests{where} "
            "ORDER BY created_at DESC LIMIT 200", params).fetchall()
        out = []
        for row in rows:
            d = self._approval_dict(row)
            can_decide = True
            if access is not None and principal is not None:
                can_decide = access.has(principal, d.get("required_capability")
                                        or "gate.approve", d.get("project_id") or None)
            d["can_decide"] = can_decide
            if d.get("task_id"):
                t = conn.execute(
                    "SELECT id, title, status, track_id, runner, person_id "
                    "FROM tasks WHERE id=?", (d["task_id"],)).fetchone()
                d["task"] = dict(t) if t else None
            out.append(d)
        return {"ok": True, "approvals": out,
                "count": len(out), "project_id": project_id or ""}

    def decide_approval(self, conn, approval_id: str, decision: str,
                        actor: str = "", note: str = "", *,
                        access=None, principal=None, required_capability: str | None = None):
        decision = str(decision or "").strip().lower()
        if decision in ("approve", "approved"):
            decision = "approve"
        elif decision in ("deny", "denied", "reject"):
            decision = "deny"
        else:
            return 400, {"ok": False, "code": "invalid_decision",
                         "error": "decision must be approve or deny"}
        row = conn.execute("SELECT * FROM approval_requests WHERE id=?",
                           (approval_id,)).fetchone()
        if not row:
            return 404, {"ok": False, "code": "not_found",
                         "error": "unknown approval request"}
        appr = self._approval_dict(row)
        if appr.get("status") != "pending":
            return 409, {"ok": False, "code": "not_pending",
                         "error": f"approval is already {appr.get('status')}"}
        req_cap = (required_capability or appr.get("required_capability")
                   or "gate.approve")
        if access is not None and principal is not None:
            if not access.has(principal, req_cap, appr.get("project_id") or None):
                access._audit_deny_safe(
                    principal.user_id, principal.auth_method, req_cap,
                    f"approval {approval_id} requires {req_cap}",
                    project_id=appr.get("project_id") or None, allowed=0)
                return 403, {
                    "ok": False, "code": "rbac_forbidden",
                    "capability": req_cap,
                    "project_id": appr.get("project_id") or "",
                    "error": f"forbidden: requires {req_cap}",
                    "approval_id": approval_id,
                }
        ts = _now_iso()
        new_status = "approved" if decision == "approve" else "denied"
        conn.execute(
            "UPDATE approval_requests SET status=?, decided_by=?, "
            "decision_note=?, decided_at=? WHERE id=?",
            (new_status, actor or "", note or "", ts, approval_id))
        task_id = appr.get("task_id")
        if task_id:
            if decision == "approve":
                conn.execute("UPDATE tasks SET status='running', updated_at=? WHERE id=?",
                             (ts, task_id))
            else:
                conn.execute("UPDATE tasks SET status='blocked', updated_at=? WHERE id=?",
                             (ts, task_id))
            if appr.get("kind") == "protected_resource" or appr.get("rule_id"):
                handoff_row = conn.execute(
                    "SELECT id FROM handoffs WHERE task_id=? ORDER BY created_at DESC "
                    "LIMIT 1", (task_id,)).fetchone()
                if handoff_row:
                    conn.execute("UPDATE handoffs SET status=? WHERE id=?",
                                 ("approved" if decision == "approve" else "denied",
                                  handoff_row["id"]))
            esc_rows = conn.execute(
                "SELECT id FROM escalations WHERE task_id=? AND status='open'",
                (task_id,)).fetchall()
            for esc in esc_rows:
                answer = (note or "approved") if decision == "approve" \
                    else f"denied: {note or ''}".strip()
                conn.execute(
                    "UPDATE escalations SET status='answered', answer=?, "
                    "answered_by=?, answered_at=? WHERE id=?",
                    (answer, actor or "", ts, esc["id"]))
        try:
            conn.execute(
                "INSERT INTO governance_events "
                "(ts, rule_id, category, mode, outcome, subject_type, subject_id, "
                "project_id, actor, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (ts, appr.get("rule_id") or "approval.decision", "gate",
                 "enforce", "allowed", "approval", approval_id,
                 appr.get("project_id") or "", actor,
                 f"{new_status}: {note or ''}".strip()))
        except Exception:
            pass
        conn.commit()
        updated = self.get_approval(conn, approval_id)
        return 200, {"ok": True, "approval": updated,
                     "decision": decision, "status": new_status}

    def expire_and_escalate(self, conn, now_ts: float | None = None) -> list[str]:
        now_ts = time.time() if now_ts is None else float(now_ts)
        rule = self.get_effective_rule("escalation.gate_sla", conn=conn)
        mode = (rule or {}).get("mode", "enforce")
        if mode == "off":
            return []
        rows = conn.execute(
            "SELECT * FROM approval_requests WHERE status='pending' "
            "AND sla_due_at IS NOT NULL").fetchall()
        escalated: list[str] = []
        for row in rows:
            due = _parse_iso(row["sla_due_at"])
            if due is None or due > now_ts:
                continue
            aid = row["id"]
            exists = conn.execute(
                "SELECT 1 FROM governance_events WHERE rule_id='escalation.gate_sla' "
                "AND subject_id=? AND outcome IN ('escalated','warned') LIMIT 1",
                (aid,)).fetchone()
            if exists:
                continue
            outcome = "warned" if mode == "advisory" else "escalated"
            conn.execute(
                "INSERT INTO governance_events "
                "(ts, rule_id, category, mode, outcome, subject_type, subject_id, "
                "project_id, actor, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (_now_iso(), "escalation.gate_sla", "escalation",
                 "advisory" if outcome == "warned" else "enforce", outcome,
                 "approval", aid, row["project_id"] or "", "system",
                 f"approval SLA breached (due {row['sla_due_at']})"))
            escalated.append(aid)
        if escalated:
            conn.commit()
        return escalated

    def summary(self, conn, project_id: str = "") -> dict:
        rules = self.effective_rules(conn=conn, project_id=project_id)
        by_mode = {"enforce": 0, "advisory": 0, "off": 0}
        for r in rules:
            by_mode[r.get("mode", "enforce")] = by_mode.get(r.get("mode", "enforce"), 0) + 1
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        pid_clause = " AND project_id=?" if project_id else ""
        params: list = [since] + ([project_id] if project_id else [])
        counts = {}
        for outcome in ("blocked", "gated", "warned", "escalated", "allowed"):
            row = conn.execute(
                "SELECT COUNT(*) n FROM governance_events WHERE ts>=? "
                f"AND outcome=?{pid_clause}", [since, outcome] + (
                    [project_id] if project_id else [])).fetchone()
            counts[outcome] = int(row["n"] or 0)
        pending = conn.execute(
            "SELECT COUNT(*) n FROM approval_requests WHERE status='pending'"
            + (" AND project_id=?" if project_id else ""),
            ([project_id] if project_id else [])).fetchone()["n"]
        overdue = conn.execute(
            "SELECT COUNT(*) n FROM approval_requests WHERE status='pending' "
            "AND sla_due_at IS NOT NULL AND sla_due_at<=?"
            + (" AND project_id=?" if project_id else ""),
            [_now_iso()] + ([project_id] if project_id else [])).fetchone()["n"]
        return {
            "ok": True,
            "project_id": project_id or "",
            "rules": {"total": len(rules), **by_mode},
            "blocked_24h": counts["blocked"],
            "gated_24h": counts["gated"],
            "warnings_24h": counts["warned"],
            "escalated_24h": counts["escalated"],
            "pending_approvals": int(pending or 0),
            "sla_breached": int(overdue or 0),
        }

    def list_events(self, conn, *, limit: int = 100, category: str | None = None,
                    outcome: str | None = None, rule_id: str | None = None,
                    project_id: str | None = None,
                    since_id: int | None = None) -> dict:
        try:
            limit = max(1, min(int(limit or 100), 500))
        except (TypeError, ValueError):
            limit = 100
        clauses, params = [], []
        if category:
            clauses.append("category=?")
            params.append(category)
        if outcome:
            clauses.append("outcome=?")
            params.append(outcome)
        if rule_id:
            clauses.append("rule_id=?")
            params.append(rule_id)
        if project_id:
            clauses.append("project_id=?")
            params.append(project_id)
        if since_id is not None:
            clauses.append("id>?")
            params.append(int(since_id))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = conn.execute(
            f"SELECT * FROM governance_events{where} ORDER BY id DESC LIMIT ?",
            params).fetchall()
        return {"ok": True, "events": [dict(r) for r in rows],
                "count": len(rows)}

    # ---- daemon policy ----------------------------------------------------
    def daemon_policy(self, conn, project_id: str = "") -> dict:
        block = self.get_effective_rule("guardrail.daemon_blocklist",
                                        conn=conn, project_id=project_id) or {}
        out_rule = self.get_effective_rule("guardrail.daemon_max_output",
                                           conn=conn, project_id=project_id) or {}
        bp = block.get("params") or {}
        op = out_rule.get("params") or {}
        patterns = _values(bp.get("command_patterns") or DEFAULT_DAEMON_PATTERNS)
        max_stdout = int(op.get("max_stdout_bytes", 65536) or 65536)
        max_stderr = int(op.get("max_stderr_bytes", 16384) or 16384)
        policy = {
            "command_patterns": patterns,
            "workspace_boundary": bool(bp.get("workspace_boundary", True)),
            "deny_paths": _values(bp.get("deny_paths")),
            "max_stdout_bytes": max_stdout,
            "max_stderr_bytes": max_stderr,
            "mode": block.get("mode", "enforce"),
        }
        return {"ok": True, "policy": policy, **policy}


# ---------------------------------------------------------------------------
# DB helpers used by the app + UI (approvals, way-of-working trackers)
# ---------------------------------------------------------------------------

def record_gate_approval(conn, *, kind: str = "protected_resource",
                         rule_id: str | None = "gate.protected_resource",
                         task_id: str | None = None, goal_id: str | None = None,
                         project_id: str = "", requested_by: str = "",
                         required_capability: str = "gate.approve",
                         summary: str = "", payload: dict | None = None,
                         sla_minutes: int = 240) -> dict:
    eng = GovernanceEngine()
    return eng.create_approval(
        conn, kind=kind, rule_id=rule_id, task_id=task_id, goal_id=goal_id,
        project_id=project_id, requested_by=requested_by,
        required_capability=required_capability, summary=summary,
        payload=payload, sla_minutes=sla_minutes)


def _state_row(conn, kind: str, project_id: str = ""):
    row = conn.execute(
        "SELECT * FROM way_of_working_state WHERE project_id=? AND kind=?",
        (project_id or "", kind)).fetchone()
    if not row:
        return None
    try:
        return json.loads(row["data_json"] or "{}")
    except Exception:
        return {}


def _save_state(conn, kind: str, project_id: str, data: dict,
                actor: str | None = None) -> None:
    conn.execute(
        "INSERT INTO way_of_working_state "
        "(project_id, kind, data_json, updated_by, updated_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(project_id, kind) DO UPDATE SET data_json=excluded.data_json, "
        "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
        (project_id or "", kind, json.dumps(data, sort_keys=True), actor,
         _now_iso()))
    conn.commit()


def pause_track(conn, *, project_id: str = "", track_id: str = "",
                name: str = "", reason: str = "", actor: str | None = None) -> dict:
    data = _state_row(conn, "paused_tracks", project_id) or {"items": []}
    items = list(data.get("items") or [])
    items = [it for it in items if it.get("track_id") != track_id]
    item = {"track_id": track_id, "name": name or track_id, "reason": reason,
            "paused_at": _now_iso(), "paused_by": actor}
    items.append(item)
    _save_state(conn, "paused_tracks", project_id, {"items": items}, actor)
    return {"ok": True, "paused": item, "items": items}


def resume_track(conn, *, project_id: str = "", track_id: str = "",
                 actor: str | None = None) -> dict:
    data = _state_row(conn, "paused_tracks", project_id) or {"items": []}
    items = [it for it in (data.get("items") or [])
             if it.get("track_id") != track_id]
    _save_state(conn, "paused_tracks", project_id, {"items": items}, actor)
    return {"ok": True, "items": items}


def list_paused_tracks(conn, project_id: str = "") -> dict:
    if project_id:
        data = _state_row(conn, "paused_tracks", project_id) or {"items": []}
        items = data.get("items") or []
    else:
        rows = conn.execute(
            "SELECT * FROM way_of_working_state WHERE kind='paused_tracks'").fetchall()
        items = []
        for row in rows:
            try:
                data = json.loads(row["data_json"] or "{}")
            except Exception:
                data = {}
            for it in (data.get("items") or []):
                it = dict(it)
                it.setdefault("project_id", row["project_id"])
                items.append(it)
    return {"ok": True, "items": items}


def get_outcome_metric(conn, project_id: str = "") -> dict:
    data = _state_row(conn, "outcome_metric", project_id) or {}
    return {"ok": True, "project_id": project_id or "", "metric": data or None}


def set_outcome_metric(conn, *, project_id: str = "", name: str = "",
                       current: Any = None, target: Any = None,
                       unit: str = "", week: str | None = None,
                       actor: str | None = None) -> dict:
    week = week or time.strftime("%G-W%V", time.gmtime())
    metric = {
        "name": str(name or "").strip(),
        "current": current,
        "target": target,
        "unit": unit or "",
        "week": week,
        "updated_at": _now_iso(),
        "updated_by": actor,
    }
    if not metric["name"]:
        raise ValueError("metric name is required")
    _save_state(conn, "outcome_metric", project_id, metric, actor)
    return {"ok": True, "project_id": project_id or "", "metric": metric}


def get_author_hour(conn, project_id: str = "") -> dict:
    settings = _state_row(conn, "author_hour", project_id) or {}
    week = time.strftime("%G-W%V", time.gmtime())
    completions = settings.get("completions") or {}
    out = {
        "day": settings.get("day", "Friday"),
        "start": settings.get("start", "09:00"),
        "duration_minutes": int(settings.get("duration_minutes", 90) or 90),
        "week": week,
        "completed_this_week": bool(completions.get(week)),
        "completions": completions,
    }
    return {"ok": True, "project_id": project_id or "", "author_hour": out}


def set_author_hour(conn, *, project_id: str = "", day: str | None = None,
                    start: str | None = None, duration_minutes: int | None = None,
                    completed: bool | None = None, actor: str | None = None) -> dict:
    cur = get_author_hour(conn, project_id)["author_hour"]
    settings = {
        "day": day or cur.get("day", "Friday"),
        "start": start or cur.get("start", "09:00"),
        "duration_minutes": int(duration_minutes or cur.get("duration_minutes", 90)),
        "completions": dict(cur.get("completions") or {}),
    }
    week = cur.get("week") or time.strftime("%G-W%V", time.gmtime())
    if completed is True:
        settings["completions"][week] = _now_iso()
    elif completed is False:
        settings["completions"].pop(week, None)
    _save_state(conn, "author_hour", project_id, settings, actor)
    return get_author_hour(conn, project_id)


def get_project_template_override(conn, project_id: str) -> str | None:
    row = conn.execute(
        "SELECT template_id FROM project_templates WHERE project_id=?",
        (project_id or "",)).fetchone()
    return row["template_id"] if row else None


def set_project_template_override(conn, project_id: str, template_id: str,
                                  actor: str | None = None) -> None:
    conn.execute(
        "INSERT INTO project_templates (project_id, template_id, updated_by, updated_at) "
        "VALUES (?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
        "template_id=excluded.template_id, updated_by=excluded.updated_by, "
        "updated_at=excluded.updated_at",
        (project_id or "", template_id, actor, _now_iso()))
    conn.commit()
