"""Load the generic program config. No program/product knowledge lives in code."""
from __future__ import annotations

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
DEFAULTS_DIR = CONFIG_DIR / "defaults"
DEFAULT_CONFIG = CONFIG_DIR / "program.yaml"
ORG_CONFIG = CONFIG_DIR / "org.yaml"              # L0 read-only baseline
PROJECTS_DIR = CONFIG_DIR / "projects"            # L1 per-project rules


def config_dir() -> Path:
    """Overlay config directory (VOYAGE_CONFIG_DIR preferred, legacy alias)."""
    raw = (os.environ.get("VOYAGE_CONFIG_DIR")
           or os.environ.get("DIRECTOR_CONFIG_DIR"))
    return Path(raw) if raw else CONFIG_DIR


def load_governance() -> dict:
    from .governance import load_governance_files
    return load_governance_files(config_dir())


def load_templates() -> dict:
    from .workspaces import load_templates as _load
    return _load(config_dir())

# Numeric policy caps a narrower layer may only TIGHTEN (<=), never loosen.
CAP_KEYS = ("max_turns", "max_retries", "max_budget_usd_per_task",
            "context_ceiling_tokens")


def config_path() -> Path:
    return Path(os.environ.get("DIRECTOR_CONFIG", str(DEFAULT_CONFIG)))


def director_home() -> Path:
    # L2 person workspaces live here; kept inside the harness tree by default so
    # nothing is written outside the scratch sandbox.
    return Path(os.environ.get("DIRECTOR_HOME", str(ROOT / ".director")))


def person_dir(person_id: str, home: str | Path | None = None) -> Path:
    return Path(home or director_home()) / person_id


def load_config(path: str | Path | None = None) -> dict:
    p = Path(path) if path else config_path()
    data = _load_yaml(p)
    # Unscoped load = L0 org baseline ⊕ program config so hard caps (e.g.
    # context_ceiling_tokens <= 25k) and L0 safety patterns always apply.
    if ORG_CONFIG.exists() and p.resolve() != ORG_CONFIG.resolve():
        try:
            l0 = _load_yaml(ORG_CONFIG)
        except Exception:
            l0 = {}
        if l0:
            base_policy = l0.get("policy", {}) or {}
            if data.get("policy"):
                # Program config may only tighten L0 numeric caps.
                for k in CAP_KEYS:
                    if k in data["policy"] and k in base_policy and \
                            data["policy"][k] > base_policy[k]:
                        # Clamp to the hard L0 baseline rather than crash boot.
                        data["policy"][k] = base_policy[k]
            merged = _deep_merge(l0, data)
            pol = merged.setdefault("policy", {})
            for k in ("secret_patterns", "blocked_command_patterns"):
                pol[k] = _union(base_policy.get(k, []), pol.get(k, []))
            data = merged
    _validate(data)
    return data


# ---- scoped 4-layer loader (L0 org -> L1 project -> L2 prefs) --------------

def _load_yaml(p: str | Path) -> dict:
    with open(p, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _union(a: list, b: list) -> list:
    seen, out = set(), []
    for x in (a or []) + (b or []):
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _validate_tightening(base_policy: dict, over_policy: dict, layer: str) -> None:
    """A narrower layer (L1/L2) may only tighten L0 caps, never loosen them."""
    for k in CAP_KEYS:
        if k in over_policy and k in base_policy and over_policy[k] > base_policy[k]:
            raise ValueError(
                f"{layer} may not loosen cap '{k}' "
                f"({over_policy[k]} > L0 baseline {base_policy[k]})")
    if "allowed_branches" in over_policy:
        extra = set(over_policy["allowed_branches"]) - set(
            base_policy.get("allowed_branches", []))
        if extra:
            raise ValueError(
                f"{layer} may not widen allowed_branches beyond L0: {sorted(extra)}")


def discover_projects(projects_dir: str | Path | None = None) -> list[dict]:
    """Discover L1 project definitions from config/projects/*.yaml (generic)."""
    d = Path(projects_dir) if projects_dir else PROJECTS_DIR
    out: list[dict] = []
    if not d.exists():
        return out
    paths = sorted(set(d.glob("*.yaml")) | set(d.glob("*.yml")))
    for p in paths:
        try:
            data = _load_yaml(p)
        except Exception:
            continue
        proj = data.get("project") or {}
        pid = str(proj.get("id") or p.stem).strip()
        if not pid:
            continue
        resources = {}
        if proj.get("repo"):
            resources["repo"] = proj.get("repo")
        if proj.get("env"):
            resources["environment"] = proj.get("env")
        if isinstance(proj.get("resources"), dict):
            resources.update(proj.get("resources"))
        out.append({
            "id": pid,
            "name": str(proj.get("name") or pid),
            "description": str(proj.get("description") or ""),
            "owner": proj.get("owner"),
            "repo": proj.get("repo"),
            "env": proj.get("env"),
            "template": proj.get("template"),
            "resources": resources,
            "source": f"config/projects/{p.name}",
        })
    return out


def _load_person_prefs(person_id: str, home: str | Path | None) -> dict:
    pref = person_dir(person_id, home) / "prefs.yaml"
    return _load_yaml(pref) if pref.exists() else {}


def load_scoped_config(person_id: str, project_id: str, *,
                       home: str | Path | None = None,
                       org_path: str | Path | None = None,
                       project_path: str | Path | None = None) -> dict:
    """Merge L0 org baseline + L1 project + L2 person prefs under strict scope.

    L1/L2 may only tighten L0 caps. L0 safety lists (secret/blocked patterns)
    are always preserved by union. Result is normalised to the harness shape
    (program/runners/policy/tracks) and carries its scope tuple.
    """
    l0 = _load_yaml(org_path or ORG_CONFIG)
    l1 = _load_yaml(project_path or (PROJECTS_DIR / f"{project_id}.yaml"))
    l2 = _load_person_prefs(person_id, home)

    base_policy = l0.get("policy", {})
    for layer, d in (("L1 project", l1), ("L2 prefs", l2)):
        if d.get("policy"):
            _validate_tightening(base_policy, d["policy"], layer)

    merged = _deep_merge(l0, l1)
    if l2.get("policy"):
        merged = _deep_merge(merged, {"policy": l2["policy"]})

    pol = merged.setdefault("policy", {})
    pol["secret_patterns"] = _union(base_policy.get("secret_patterns", []),
                                    pol.get("secret_patterns", []))
    pol["blocked_command_patterns"] = _union(
        base_policy.get("blocked_command_patterns", []),
        pol.get("blocked_command_patterns", []))

    merged.setdefault("program", {
        "name": merged.get("project", {}).get("name", "VOYAGE"),
        "captain": person_id, "budget_usd": 0.0})
    merged["scope"] = {"person_id": person_id, "project_id": project_id}
    _validate(merged)
    return merged


def _validate(data: dict) -> None:
    # A template-bound config may derive tracks from its workspace template.
    if "tracks" not in data:
        if data.get("template") or (data.get("project") or {}).get("template") \
                or (data.get("workspace") or {}).get("template"):
            data["tracks"] = []
        else:
            raise ValueError("config missing required section: tracks")
    for key in ("program", "runners", "policy", "tracks"):
        if key not in data:
            raise ValueError(f"config missing required section: {key}")
    seen_runner = set()
    for r in data["runners"]:
        for f in ("id", "label", "type"):
            if f not in r:
                raise ValueError(f"runner missing field {f}: {r}")
        if r["id"] in seen_runner:
            raise ValueError(f"duplicate runner id: {r['id']}")
        seen_runner.add(r["id"])
    seen_track = set()
    for t in data["tracks"]:
        if "id" not in t or "name" not in t:
            raise ValueError(f"track missing id/name: {t}")
        if t["id"] in seen_track:
            raise ValueError(f"duplicate track id: {t['id']}")
        seen_track.add(t["id"])
