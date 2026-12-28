"""Pluggable workspace templates: terminology, stages, artifacts, resources.

A template is pure data describing the vocabulary and artifact model for one
kind of work. The engine and schema never branch on a template id.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
BUILTIN_TEMPLATES_DIR = ROOT / "config" / "workspaces"
DEFAULT_TEMPLATE_ID = "general-project"

REQUIRED_TERMINOLOGY_KEYS = (
    "workspace", "container", "item", "stage", "artifact", "dispatch",
    "approver", "member",
)

DEFAULT_TERMINOLOGY: dict[str, str] = {
    "workspace": "Workspace",
    "container": "Workstream",
    "item": "Item",
    "stage": "Stage",
    "artifact": "Deliverable",
    "dispatch": "Dispatch",
    "approver": "Approver",
    "member": "Member",
}

DEFAULT_TEMPLATE: dict[str, Any] = {
    "id": DEFAULT_TEMPLATE_ID,
    "name": "General Team Project",
    "description": "Any kind of team project.",
    "terminology": dict(DEFAULT_TERMINOLOGY),
    "stages": [
        {"id": "intake", "name": "Intake", "gate_after": False,
         "required_artifacts": []},
        {"id": "in_progress", "name": "In Progress", "gate_after": False,
         "required_artifacts": []},
        {"id": "review", "name": "Review", "gate_after": True,
         "required_artifacts": []},
        {"id": "done", "name": "Done", "gate_after": False,
         "required_artifacts": []},
    ],
    "resources": [],
    "artifacts": [],
    "default_policy": {},
    "labels": {},
    "enabled_panels": ["agents", "handoffs", "assign", "cost", "memory"],
}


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


def _template_from_doc(doc: dict) -> dict | None:
    if not isinstance(doc, dict):
        return None
    t = doc.get("template") if isinstance(doc.get("template"), dict) else doc
    if not isinstance(t, dict) or not t.get("id"):
        return None
    out = dict(t)
    out.setdefault("name", str(out["id"]))
    out.setdefault("description", "")
    out.setdefault("terminology", {})
    out.setdefault("stages", [])
    out.setdefault("resources", [])
    out.setdefault("artifacts", [])
    out.setdefault("default_policy", {})
    out.setdefault("labels", {})
    out.setdefault("enabled_panels", ["agents", "handoffs", "assign", "cost",
                                      "memory", "topology"])
    return out


def load_templates(config_dir: Path | str | None = None) -> dict[str, dict]:
    """Load built-in templates plus overlays from <config_dir>/workspaces."""
    templates: dict[str, dict] = {}
    dirs = [BUILTIN_TEMPLATES_DIR]
    overlay = Path(config_dir) if config_dir else _config_dir()
    if (overlay / "workspaces").is_dir() and \
            (overlay / "workspaces").resolve() != BUILTIN_TEMPLATES_DIR.resolve():
        dirs.append(overlay / "workspaces")
    for d in dirs:
        if not d or not Path(d).is_dir():
            continue
        for p in sorted(list(Path(d).glob("*.yaml")) + list(Path(d).glob("*.yml"))):
            t = _template_from_doc(_load_yaml(p))
            if t:
                templates[t["id"]] = t
    if DEFAULT_TEMPLATE_ID not in templates:
        templates[DEFAULT_TEMPLATE_ID] = dict(DEFAULT_TEMPLATE)
    return templates


def get_template(template_id: str | None,
                 templates: dict[str, dict] | None = None) -> dict:
    """Return template by id; unknown or missing falls back to the default."""
    if templates is None:
        templates = load_templates()
    if template_id and template_id in templates:
        return templates[template_id]
    if DEFAULT_TEMPLATE_ID in templates:
        return templates[DEFAULT_TEMPLATE_ID]
    return dict(DEFAULT_TEMPLATE)


def resolve_project_template(project_cfg: dict | None,
                             program_cfg: dict | None = None,
                             templates: dict[str, dict] | None = None) -> dict:
    """Resolve template precedence: project > program projects[] > workspace > default."""
    if templates is None:
        templates = load_templates()
    project_cfg = project_cfg or {}
    program_cfg = program_cfg or {}
    tid = project_cfg.get("template")
    if not tid:
        pid = project_cfg.get("id")
        for entry in (program_cfg.get("projects") or []):
            if not isinstance(entry, dict):
                continue
            if pid and entry.get("id") == pid and entry.get("template"):
                tid = entry.get("template")
                break
    if not tid:
        ws = program_cfg.get("workspace") if isinstance(program_cfg.get("workspace"), dict) else {}
        tid = ws.get("template")
    return get_template(tid, templates)


def terminology(template: dict | None) -> dict:
    out = dict(DEFAULT_TERMINOLOGY)
    term = (template or {}).get("terminology")
    if isinstance(term, dict):
        for k, v in term.items():
            if v:
                out[str(k)] = str(v)
    return out


def resource_specs(template: dict | None) -> list[dict]:
    out: list[dict] = []
    for spec in ((template or {}).get("resources") or []):
        if not isinstance(spec, dict) or not spec.get("kind"):
            continue
        out.append({
            "kind": str(spec.get("kind")),
            "label": str(spec.get("label") or spec.get("kind")),
            "protected": [str(x) for x in (spec.get("protected") or [])],
            "allowed": [str(x) for x in (spec.get("allowed") or [])],
        })
    return out


def stage_ids(template: dict | None) -> list[str]:
    return [str(s.get("id")) for s in ((template or {}).get("stages") or [])
            if isinstance(s, dict) and s.get("id")]


def validate_template(t: dict | None) -> list[str]:
    errors: list[str] = []
    if not isinstance(t, dict):
        return ["template is not a mapping"]
    for key in ("id", "name", "terminology", "stages", "resources", "artifacts"):
        if key not in t or t.get(key) in (None, ""):
            errors.append(f"missing required key: {key}")
    term = t.get("terminology")
    if isinstance(term, dict):
        for k in REQUIRED_TERMINOLOGY_KEYS:
            if not term.get(k):
                errors.append(f"terminology missing key: {k}")
    elif "terminology" in t:
        errors.append("terminology must be a mapping")
    stages = t.get("stages") or []
    seen: set[str] = set()
    if not isinstance(stages, list):
        errors.append("stages must be a list")
        stages = []
    for s in stages:
        if not isinstance(s, dict) or not s.get("id"):
            errors.append("stage missing id")
            continue
        sid = str(s["id"])
        if sid in seen:
            errors.append(f"duplicate stage id: {sid}")
        seen.add(sid)
    artifact_ids = {str(a.get("id")) for a in (t.get("artifacts") or [])
                    if isinstance(a, dict) and a.get("id")}
    for s in stages:
        if not isinstance(s, dict):
            continue
        for req in (s.get("required_artifacts") or []):
            if str(req) not in artifact_ids:
                errors.append(
                    f"stage {s.get('id')} references unknown artifact: {req}")
    resources = t.get("resources")
    if resources is not None and not isinstance(resources, list):
        errors.append("resources must be a list")
    return errors


def seed_default_tracks(template: dict, project_id: str = "") -> list[dict]:
    """Derive a single workstream track whose sub_tracks are template stages."""
    template = template or get_template(DEFAULT_TEMPLATE_ID)
    term = terminology(template)
    pid = (project_id or "default").strip() or "default"
    track_id = f"track-{pid}-workstream"
    sub_tracks = [
        {"id": f"{track_id}-{s.get('id')}", "name": str(s.get("name") or s.get("id"))}
        for s in (template.get("stages") or []) if isinstance(s, dict) and s.get("id")
    ]
    return [{
        "id": track_id,
        "name": f"{term.get('container', 'Workstream')}",
        "description": template.get("description") or "",
        "sub_tracks": sub_tracks,
    }]
