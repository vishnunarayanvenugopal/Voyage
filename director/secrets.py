"""Keychain-reference-only secret resolver. Fail-closed.

Config and the DB store ONLY references of the form
    keychain://director/<person_id>/<project_id>/<name>
never secret values. Values are resolved at execution time via:
    1. OS keychain (`security` on darwin / `secret-tool` on linux)
    2. process env fallback: DIRECTOR_CRED_<PERSON>_<PROJECT>_<NAME> (uppercased)
A resolved value is wrapped in SecretStr so it can never be accidentally logged
or echoed to the LLM. Anything unresolved or out-of-scope raises — fail closed.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

CRED_REF_RE = re.compile(
    r"^keychain://(?:voyage|director)/([^/\s]+)/([^/\s]+)/([^/\s]+)$")


class CredError(Exception):
    """Raised on any malformed / out-of-scope / unresolved credential."""


class SecretStr:
    """Opaque secret holder. repr/str redact; .reveal() for exec-time use only."""
    __slots__ = ("_v",)

    def __init__(self, value: str):
        self._v = value

    def reveal(self) -> str:
        return self._v

    def __repr__(self) -> str:
        return "SecretStr('[REDACTED]')"

    __str__ = __repr__


def parse_cred_ref(ref: str) -> tuple[str, str, str] | None:
    m = CRED_REF_RE.match(ref or "")
    return (m.group(1), m.group(2), m.group(3)) if m else None


def _env_name(person: str, project: str, name: str) -> str:
    norm = lambda s: re.sub(r"[^A-Za-z0-9]", "_", s).upper()
    return f"VOYAGE_CRED_{norm(person)}_{norm(project)}_{norm(name)}"


def _env_name_legacy(person: str, project: str, name: str) -> str:
    norm = lambda s: re.sub(r"[^A-Za-z0-9]", "_", s).upper()
    return f"DIRECTOR_CRED_{norm(person)}_{norm(project)}_{norm(name)}"


def _from_keychain(person: str, project: str, name: str) -> str | None:
    account = f"director/{person}/{project}/{name}"
    try:
        if sys.platform == "darwin":
            out = subprocess.run(
                ["security", "find-generic-password", "-s", "director",
                 "-a", account, "-w"],
                capture_output=True, text=True, timeout=5)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        else:
            out = subprocess.run(
                ["secret-tool", "lookup", "service", "director", "account", account],
                capture_output=True, text=True, timeout=5)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
    except (FileNotFoundError, subprocess.SubprocessError):
        pass
    return None


def resolve_cred(ref: str, *, person_id: str, project_id: str,
                 env: dict | None = None) -> SecretStr:
    """Resolve a cred_ref to a SecretStr, fail-closed and scope-checked.

    Raises CredError if the ref is malformed, belongs to a different
    (person, project) scope, or cannot be resolved from keychain/env.
    """
    parsed = parse_cred_ref(ref)
    if parsed is None:
        raise CredError(f"malformed cred_ref: {ref!r}")
    person, project, name = parsed
    if person != person_id or project != project_id:
        raise CredError(
            f"cred_ref scope {person}/{project} != active scope "
            f"{person_id}/{project_id}")

    val = _from_keychain(person, project, name)
    if val is None:
        env = os.environ if env is None else env
        val = (env.get(_env_name(person, project, name))
               or env.get(_env_name_legacy(person, project, name)))
    if not val:
        raise CredError(f"unresolved cred_ref (fail-closed): {ref}")
    return SecretStr(val)


def resolve_any_ref(ref: str, env: dict | None = None) -> SecretStr:
    """Resolve a keychain:// reference without scope binding (MCP servers).

    Accepts both keychain://voyage/... and legacy keychain://director/...
    references, resolving via OS keychain or VOYAGE_CRED_ / DIRECTOR_CRED_
    environment fallbacks. Fail-closed for unresolved references.
    """
    parsed = parse_cred_ref(ref)
    if parsed is None:
        raise CredError(f"malformed cred_ref: {ref!r}")
    person, project, name = parsed
    val = _from_keychain(person, project, name)
    if val is None:
        env = os.environ if env is None else env
        norm = lambda s: re.sub(r"[^A-Za-z0-9]", "_", s).upper()
        for key in (
            f"VOYAGE_CRED_{norm(person)}_{norm(project)}_{norm(name)}",
            f"DIRECTOR_CRED_{norm(person)}_{norm(project)}_{norm(name)}",
            f"VOYAGE_CRED_{norm(name)}",
            norm(name),
        ):
            if env.get(key):
                val = env.get(key)
                break
    if not val:
        raise CredError(f"unresolved cred_ref (fail-closed): {ref}")
    return SecretStr(val)
