"""Access & capabilities control plane for Voyage.

Pluggable authentication adapters (local / trusted proxy / OIDC JWT / scoped
API tokens), fail-closed RBAC + ABAC capability resolution, role presets,
project memberships, explicit capability overrides (deny wins), scoped API
tokens, and an append-only access audit trail.

Runtime dependencies: Python 3.11+ stdlib only. RS256/ES256 OIDC verification
uses the optional ``cryptography`` package when installed (HS256 always works).
"""
from __future__ import annotations

import base64
import contextlib
import fnmatch
import hashlib
import hmac
import json
import os
import re
import secrets as _secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol
from urllib.parse import parse_qs, unquote, urlparse

from . import db

# ---------------------------------------------------------------------------
# Capability taxonomy
# ---------------------------------------------------------------------------

CAPABILITY_CATALOG: list[dict[str, Any]] = [
    {"key": "workspace", "domain": "Workspace",
     "capabilities": ["workspace.read", "workspace.manage"]},
    {"key": "work", "domain": "Work",
     "capabilities": ["work.read", "work.write", "work.dispatch",
                      "work.manage", "work.override_locks"]},
    {"key": "gates", "domain": "Gates",
     "capabilities": ["gate.view", "gate.approve", "gate.approve.protected"]},
    {"key": "mcp_inbound", "domain": "Inbound MCP",
     "capabilities": ["mcp.use", "mcp.playground", "mcp.playground.write",
                      "mcp.tool.voyage_chat", "mcp.tool.board",
                      "mcp.tool.decisions", "mcp.tool.context_search",
                      "mcp.tool.dispatch", "mcp.tool.gate_list",
                      "mcp.tool.task_logs", "mcp.tool.*"]},
    {"key": "mcp_outbound", "domain": "Outbound MCP",
     "capabilities": ["mcp.server.manage", "mcp.call.*"]},
    {"key": "daemon", "domain": "Daemon",
     "capabilities": ["daemon.view", "daemon.dispatch", "daemon.kill",
                      "daemon.manage"]},
    {"key": "governance", "domain": "Governance",
     "capabilities": ["governance.read", "governance.manage"]},
    {"key": "access", "domain": "Access",
     "capabilities": ["access.read", "access.manage", "tokens.manage.self",
                      "tokens.manage"]},
    {"key": "cost", "domain": "Cost",
     "capabilities": ["cost.read", "cost.manage"]},
    {"key": "audit", "domain": "Audit",
     "capabilities": ["audit.read"]},
]

CAPABILITIES: list[str] = [
    cap for group in CAPABILITY_CATALOG for cap in group["capabilities"]
]
ALL_CAPABILITIES: set[str] = set(CAPABILITIES) | {"*"}

_CAP_PATTERN_RX = re.compile(r"^[A-Za-z0-9_.*:-]+$")
_DYNAMIC_CAP_PREFIXES = ("mcp.tool.", "mcp.call.", "runner.use.")


def is_known_capability(cap: str | None) -> bool:
    """Return True only for catalog capabilities or valid dynamic patterns."""
    if not isinstance(cap, str) or not cap.strip():
        return False
    cap = cap.strip()
    if cap in ALL_CAPABILITIES:
        return True
    for prefix in _DYNAMIC_CAP_PREFIXES:
        if cap.startswith(prefix) and len(cap) > len(prefix):
            rest = cap[len(prefix):]
            if not _CAP_PATTERN_RX.match(rest):
                return False
            # Reject dangling separators like "mcp.tool..x" or trailing dots
            if ".." in rest or rest.endswith("."):
                return False
            return True
    return False


def _cumulative(*groups: Iterable[str]) -> list[str]:
    out: list[str] = []
    for g in groups:
        for c in g:
            if c not in out:
                out.append(c)
    return out


_VIEWER = ["workspace.read", "work.read", "gate.view", "governance.read",
           "cost.read"]
_CONTRIBUTOR = _cumulative(
    _VIEWER,
    ["work.write", "work.dispatch", "mcp.use", "mcp.playground",
     "mcp.tool.board", "mcp.tool.decisions", "mcp.tool.context_search",
     "tokens.manage.self"])
_OPERATOR = _cumulative(
    _CONTRIBUTOR,
    ["work.manage", "daemon.view", "daemon.dispatch", "mcp.tool.voyage_chat",
     "mcp.tool.dispatch", "cost.manage"])
_APPROVER = _cumulative(_VIEWER, ["gate.approve"])
_PROTECTED_APPROVER = _cumulative(_APPROVER, ["gate.approve.protected"])
_PROJECT_ADMIN = _cumulative(
    _OPERATOR,
    ["gate.approve", "governance.manage", "mcp.server.manage", "access.manage",
     "daemon.kill", "audit.read"])

ROLE_PRESETS: dict[str, dict[str, Any]] = {
    "viewer": {
        "name": "Viewer",
        "description": "Read-only visibility into workspaces, boards, gates and cost.",
        "capabilities": _VIEWER,
    },
    "contributor": {
        "name": "Contributor",
        "description": "Can write, dispatch work, chat and use read-only MCP tools.",
        "capabilities": _CONTRIBUTOR,
    },
    "operator": {
        "name": "Operator",
        "description": "Can manage work, dispatch to daemon workers and manage cost.",
        "capabilities": _OPERATOR,
    },
    "approver": {
        "name": "Approver",
        "description": "Can approve standard policy gates.",
        "capabilities": _APPROVER,
    },
    "protected_approver": {
        "name": "Protected Approver",
        "description": "Can approve protected-resource gates.",
        "capabilities": _PROTECTED_APPROVER,
    },
    "project_admin": {
        "name": "Project Admin",
        "description": "Project-scoped administrator for governance, MCP servers and access.",
        "capabilities": _PROJECT_ADMIN,
    },
    "org_admin": {
        "name": "Organization Admin",
        "description": "Full administrative authority. Locked by baseline policy.",
        "capabilities": ["*"],
    },
}

LOCKED_ROLES = {"org_admin"}


# ---------------------------------------------------------------------------
# Auth configuration helpers
# ---------------------------------------------------------------------------

def _truthy_env(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in ("1", "true", "yes", "on")


def auth_mode() -> str:
    raw = str(os.environ.get("VOYAGE_AUTH_MODE", "local") or "local").strip().lower()
    if raw in ("local", "proxy", "oidc"):
        return raw
    # Fail closed: unknown mode behaves like trusted-proxy (no implicit admin).
    return "proxy"


def bootstrap_admin_ids() -> list[str]:
    raw = os.environ.get("VOYAGE_BOOTSTRAP_ADMIN", "")
    return [x.strip().lower() for x in raw.split(",") if x.strip()]


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse_ts(value: Any) -> float | None:
    """Parse ISO-8601 (Z or offset) or numeric epoch into epoch seconds."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        # Heuristic: milliseconds vs seconds
        return v / 1000.0 if v > 1e12 else v
    s = str(value).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    try:
        iso = s.replace("Z", "+00:00")
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _is_expired(expires_at: Any) -> bool:
    if expires_at is None or str(expires_at).strip() == "":
        return False
    ts = _parse_ts(expires_at)
    if ts is None:
        # Malformed expiry: fail closed.
        return True
    return ts <= time.time()


def _lower_headers(headers: dict | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in (headers or {}).items():
        try:
            out[str(k).lower()] = str(v) if v is not None else ""
        except Exception:
            continue
    return out


def _is_loopback(remote_addr: str | None) -> bool:
    if remote_addr is None:
        return True
    addr = str(remote_addr).strip().lower()
    if not addr:
        return True
    if addr in ("localhost", "127.0.0.1", "::1", "0:0:0:0:0:0:0:1"):
        return True
    if addr.startswith("127.") or addr.startswith("::ffff:127."):
        return True
    return False


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


# ---------------------------------------------------------------------------
# Principal + Auth adapters
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Principal:
    user_id: str
    display_name: str = ""
    email: str | None = None
    auth_method: str = "local"      # local | proxy | oidc | token | legacy_admin
    token_id: str | None = None
    token_scopes: tuple[str, ...] | None = None
    token_project_ids: tuple[str, ...] | None = None
    bootstrap_admin: bool = False


class AuthAdapter(Protocol):
    def resolve(self, headers: dict, remote_addr: str | None) -> Principal | None: ...


class LocalAuthAdapter:
    """Single-user local install adapter (loopback-only by default)."""

    def __init__(self, default_user: str | None = None):
        self.default_user = default_user
        self.last_error_code: str | None = None
        self.last_error_message: str | None = None

    def _identity(self, h: dict[str, str]) -> str:
        # Legacy compatibility: a Cf-Access style email header is honored as
        # the local identity when present (used by existing single-user flows).
        cf_email = (h.get("cf-access-authenticated-user-email") or "").strip()
        if cf_email:
            return cf_email
        for candidate in (
            self.default_user,
            os.environ.get("VOYAGE_DEFAULT_USER"),
            os.environ.get("DIRECTOR_DEFAULT_USER"),
        ):
            if candidate and str(candidate).strip():
                return str(candidate).strip()
        return "local"

    def resolve(self, headers: dict, remote_addr: str | None) -> Principal | None:
        self.last_error_code = None
        self.last_error_message = None
        if not _is_loopback(remote_addr) and not _truthy_env("VOYAGE_ALLOW_LOCAL_REMOTE"):
            self.last_error_code = "auth_local_mode_loopback_only"
            self.last_error_message = "local auth mode only accepts loopback requests"
            return None
        h = _lower_headers(headers)
        uid = self._identity(h)
        email = (h.get("cf-access-authenticated-user-email") or "").strip() or None
        return Principal(user_id=uid, display_name=uid, email=email,
                         auth_method="local")


class TrustedProxyAdapter:
    """Trusted reverse-proxy adapter reading explicit identity headers."""

    def __init__(self):
        self.last_error_code: str | None = None
        self.last_error_message: str | None = None

    def resolve(self, headers: dict, remote_addr: str | None) -> Principal | None:
        self.last_error_code = None
        self.last_error_message = None
        h = _lower_headers(headers)
        shared = os.environ.get("VOYAGE_PROXY_SHARED_SECRET", "").strip()
        if shared:
            supplied = (h.get("x-voyage-proxy-secret") or "").strip()
            if not supplied or not hmac.compare_digest(supplied, shared):
                self.last_error_code = "auth_proxy_secret_mismatch"
                self.last_error_message = "proxy shared secret missing or invalid"
                return None
        user_header = (os.environ.get("VOYAGE_PROXY_USER_HEADER")
                       or "X-Voyage-User").strip().lower()
        email_header = (os.environ.get("VOYAGE_PROXY_EMAIL_HEADER")
                        or "X-Voyage-User-Email").strip().lower()
        raw_user = (h.get(user_header) or "").strip()
        if not raw_user:
            self.last_error_code = "auth_proxy_header_missing"
            self.last_error_message = f"missing proxy identity header {user_header}"
            return None
        uid = raw_user.lower()
        raw_email = (h.get(email_header) or "").strip()
        email = raw_email.lower() if raw_email else None
        return Principal(user_id=uid, display_name=raw_user, email=email,
                         auth_method="proxy")


# Module-level JWKS cache: url -> (fetched_at_epoch, jwks_dict)
_JWKS_CACHE: dict[str, tuple[float, dict]] = {}
_JWKS_TTL_S = 3600


class OidcJwtAdapter:
    """OIDC bearer JWT adapter. HS256 via stdlib; RS256/ES256 optional."""

    ALLOWED_ALGS = ("HS256", "RS256", "ES256")

    def __init__(self):
        self.last_error_code: str | None = None
        self.last_error_message: str | None = None

    def _fail(self, code: str = "auth_oidc_invalid", msg: str = "invalid oidc token"):
        self.last_error_code = code
        self.last_error_message = msg
        return None

    def _verify_signature(self, alg: str, signing_input: bytes, signature: bytes,
                          header: dict) -> bool:
        if alg == "HS256":
            secret = os.environ.get("VOYAGE_OIDC_HS256_SECRET", "")
            if not secret:
                return False
            expected = hmac.new(secret.encode("utf-8"), signing_input,
                                hashlib.sha256).digest()
            return hmac.compare_digest(expected, signature)
        if alg in ("RS256", "ES256"):
            jwks_url = os.environ.get("VOYAGE_OIDC_JWKS_URL", "").strip()
            if not jwks_url:
                return False
            jwks = self._fetch_jwks(jwks_url)
            if not jwks:
                return False
            key = self._select_jwk(jwks, header, alg)
            if not key:
                return False
            try:
                from cryptography.hazmat.primitives import hashes  # type: ignore
                from cryptography.hazmat.primitives.asymmetric import (  # type: ignore
                    ec, padding, rsa)
                if alg == "RS256":
                    n = int.from_bytes(_b64url_decode(key["n"]), "big")
                    e = int.from_bytes(_b64url_decode(key["e"]), "big")
                    pub = rsa.RSAPublicNumbers(e, n).public_key()
                    pub.verify(signature, signing_input, padding.PKCS1v15(),
                               hashes.SHA256())
                else:
                    x = int.from_bytes(_b64url_decode(key["x"]), "big")
                    y = int.from_bytes(_b64url_decode(key["y"]), "big")
                    curve_name = key.get("crv") or "P-256"
                    curve = {"P-256": ec.SECP256R1(),
                             "P-384": ec.SECP384R1(),
                             "P-521": ec.SECP521R1()}.get(curve_name)
                    if curve is None:
                        return False
                    pub = ec.EllipticCurvePublicNumbers(x, y, curve).public_key()
                    pub.verify(signature, signing_input, ec.ECDSA(hashes.SHA256()))
                return True
            except ImportError:
                return False
            except Exception:
                return False
        return False

    def _fetch_jwks(self, url: str) -> dict | None:
        cached = _JWKS_CACHE.get(url)
        now = time.time()
        if cached and now - cached[0] < _JWKS_TTL_S:
            return cached[1]
        try:
            from urllib.request import Request, urlopen
            req = Request(url, headers={"Accept": "application/json"})
            with urlopen(req, timeout=5) as resp:  # noqa: S310 - admin-configured URL
                data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict):
                return None
            _JWKS_CACHE[url] = (now, data)
            return data
        except Exception:
            return None

    @staticmethod
    def _select_jwk(jwks: dict, header: dict, alg: str) -> dict | None:
        keys = jwks.get("keys") if isinstance(jwks, dict) else None
        if not isinstance(keys, list):
            return None
        kid = header.get("kid")
        expected_kty = "RSA" if alg == "RS256" else "EC"
        for key in keys:
            if not isinstance(key, dict):
                continue
            if key.get("kty") != expected_kty:
                continue
            if kid and key.get("kid") != kid:
                continue
            return key
        return None

    def resolve(self, headers: dict, remote_addr: str | None) -> Principal | None:
        self.last_error_code = None
        self.last_error_message = None
        h = _lower_headers(headers)
        auth = h.get("authorization") or ""
        if not auth.lower().startswith("bearer "):
            return self._fail("auth_oidc_invalid", "missing bearer token")
        token = auth.split(None, 1)[1].strip()
        parts = token.split(".")
        if len(parts) != 3 or not all(parts):
            return self._fail()
        try:
            header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
            claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        except Exception:
            return self._fail()
        if not isinstance(header, dict) or not isinstance(claims, dict):
            return self._fail()
        alg = str(header.get("alg") or "")
        if alg not in self.ALLOWED_ALGS:
            return self._fail("auth_oidc_invalid", f"unsupported alg: {alg or 'none'}")
        try:
            signature = _b64url_decode(parts[2])
        except Exception:
            return self._fail()
        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
        if not self._verify_signature(alg, signing_input, signature, header):
            return self._fail("auth_oidc_invalid", "signature verification failed")
        now = time.time()
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or now > float(exp) + 60:
            return self._fail("auth_oidc_invalid", "token expired or missing exp")
        nbf = claims.get("nbf")
        if nbf is not None:
            if not isinstance(nbf, (int, float)) or now + 60 < float(nbf):
                return self._fail("auth_oidc_invalid", "token not yet valid")
        issuer = os.environ.get("VOYAGE_OIDC_ISSUER", "").strip()
        if issuer and str(claims.get("iss") or "") != issuer:
            return self._fail("auth_oidc_invalid", "issuer mismatch")
        audience = os.environ.get("VOYAGE_OIDC_AUDIENCE", "").strip()
        if audience:
            aud = claims.get("aud")
            aud_list = aud if isinstance(aud, list) else ([aud] if aud else [])
            if audience not in [str(a) for a in aud_list]:
                return self._fail("auth_oidc_invalid", "audience mismatch")
        claim_name = (os.environ.get("VOYAGE_OIDC_ID_CLAIM") or "sub").strip()
        uid = claims.get(claim_name)
        if not uid and claim_name == "sub":
            uid = claims.get("email")
        if not uid or not str(uid).strip():
            return self._fail("auth_oidc_invalid", "identity claim missing")
        uid = str(uid).strip()
        email = claims.get("email")
        display = str(claims.get("name") or email or uid)
        return Principal(user_id=uid, display_name=display,
                         email=str(email) if email else None,
                         auth_method="oidc")


# ---------------------------------------------------------------------------
# Route -> capability permission table (ordered, fail-closed)
# ---------------------------------------------------------------------------

def _rx(pattern: str) -> re.Pattern:
    return re.compile(pattern)


_PERMISSIONS: list[tuple[str, re.Pattern, Any]] = [
    # ---- own tokens ----
    ("GET", _rx(r"^/api/me/tokens$"), "tokens.manage.self"),
    ("POST", _rx(r"^/api/me/tokens$"), "tokens.manage.self"),
    ("DELETE", _rx(r"^/api/me/tokens/[^/]+$"), "tokens.manage.self"),
    # ---- admin access ----
    ("GET", _rx(r"^/api/admin/access/overview$"),
     ("access.read", "access.manage")),
    ("GET", _rx(r"^/api/admin/access/users$"),
     ("access.read", "access.manage")),
    ("POST", _rx(r"^/api/admin/access/users$"), "access.manage"),
    ("PUT", _rx(r"^/api/admin/access/users/[^/]+$"), "access.manage"),
    ("PUT", _rx(r"^/api/admin/access/users/[^/]+/roles$"), "access.manage"),
    ("PUT", _rx(r"^/api/admin/access/users/[^/]+/projects/[^/]+/roles$"),
     "access.manage"),
    ("PUT", _rx(r"^/api/admin/access/users/[^/]+/capabilities$"),
     "access.manage"),
    ("GET", _rx(r"^/api/admin/access/roles$"),
     ("access.read", "access.manage")),
    ("POST", _rx(r"^/api/admin/access/roles$"), "access.manage"),
    ("PUT", _rx(r"^/api/admin/access/roles/[^/]+$"), "access.manage"),
    ("DELETE", _rx(r"^/api/admin/access/roles/[^/]+$"), "access.manage"),
    ("GET", _rx(r"^/api/admin/access/tokens$"),
     ("access.read", "tokens.manage")),
    ("POST", _rx(r"^/api/admin/access/tokens$"), "tokens.manage"),
    ("DELETE", _rx(r"^/api/admin/access/tokens/[^/]+$"), "tokens.manage"),
    ("GET", _rx(r"^/api/admin/access/audit$"), "audit.read"),
    ("GET", _rx(r"^/api/admin/access/matrix$"),
     ("access.read", "access.manage")),
    # ---- existing read routes ----
    ("GET", _rx(r"^/api/cost$"), "cost.read"),
    ("GET", _rx(r"^/api/mcp$"), "mcp.use"),
    ("POST", _rx(r"^/api/mcp$"), "mcp.use"),
    ("GET", _rx(r"^/api/mcp/hub$"), ("mcp.use", "mcp.server.manage")),
    ("GET", _rx(r"^/api/mcp/tools$"), "mcp.use"),
    ("PUT", _rx(r"^/api/mcp/tools/policy$"),
     ("mcp.server.manage", "governance.manage")),
    ("POST", _rx(r"^/api/mcp/tools/call$"), "mcp.use"),
    ("GET", _rx(r"^/api/mcp/audit$"), "mcp.use"),
    ("GET", _rx(r"^/api/mcp/servers$"), ("mcp.use", "mcp.server.manage")),
    ("GET", _rx(r"^/api/mcp/servers/[^/]+/tools$"), "mcp.use"),
    ("POST", _rx(r"^/api/mcp/servers$"), "mcp.server.manage"),
    ("POST", _rx(r"^/api/mcp/servers/[^/]+/health$"), "mcp.server.manage"),
    ("POST", _rx(r"^/api/mcp/servers/[^/]+/refresh-tools$"), "mcp.server.manage"),
    ("PUT", _rx(r"^/api/mcp/servers/[^/]+$"), "mcp.server.manage"),
    ("DELETE", _rx(r"^/api/mcp/servers/[^/]+$"), "mcp.server.manage"),
    # ---- governance + workspaces ----
    ("GET", _rx(r"^/api/governance/rules$"),
     ("governance.read", "governance.manage")),
    ("PUT", _rx(r"^/api/governance/rules/[^/]+$"), "governance.manage"),
    ("DELETE", _rx(r"^/api/governance/rules/[^/]+/override$"), "governance.manage"),
    ("POST", _rx(r"^/api/governance/validate$"),
     ("governance.read", "governance.manage")),
    ("GET", _rx(r"^/api/governance/events$"),
     ("audit.read", "governance.read", "governance.manage")),
    ("GET", _rx(r"^/api/governance/approvals$"), "gate.view"),
    ("POST", _rx(r"^/api/governance/approvals/[^/]+/decide$"), "gate.approve"),
    ("GET", _rx(r"^/api/governance/escalations$"), "gate.view"),
    ("POST", _rx(r"^/api/governance/escalations/[^/]+/answer$"), "gate.approve"),
    ("GET", _rx(r"^/api/governance/summary$"),
     ("governance.read", "governance.manage")),
    ("GET", _rx(r"^/api/governance/paused$"), "governance.read"),
    ("POST", _rx(r"^/api/governance/paused/tracks/[^/]+/pause$"),
     "governance.manage"),
    ("POST", _rx(r"^/api/governance/paused/tracks/[^/]+/resume$"),
     "governance.manage"),
    ("GET", _rx(r"^/api/governance/way-of-working/metrics$"), "governance.read"),
    ("PUT", _rx(r"^/api/governance/way-of-working/metrics$"), "governance.manage"),
    ("GET", _rx(r"^/api/governance/way-of-working/author-hour$"), "governance.read"),
    ("PUT", _rx(r"^/api/governance/way-of-working/author-hour$"), "governance.manage"),
    ("POST", _rx(r"^/api/governance/way-of-working/tasks/[^/]+/complete$"),
     ("governance.manage", "work.manage")),
    ("GET", _rx(r"^/api/workspaces/templates$"), "workspace.read"),
    ("POST", _rx(r"^/api/workspaces/assign$"), "workspace.manage"),
    ("GET", _rx(r"^/api/daemon/policy$"), ("daemon.view", "daemon.manage")),
    ("GET", _rx(r"^/api/daemon/nodes$"), "daemon.view"),
    ("GET", _rx(r"^/api/projects$"), "work.read"),
    ("GET", _rx(r"^/api/config$"), "work.read"),
    ("GET", _rx(r"^/api/context/search$"), "work.read"),
    ("GET", _rx(r"^/api/monitor/status$"), "work.read"),
    ("GET", _rx(r"^/api/train/status$"), "work.read"),
    ("GET", _rx(r"^/api/train/slots$"), "work.read"),
    ("GET", _rx(r"^/api/goals$"), "work.read"),
    ("GET", _rx(r"^/api/goals/[^/]+$"), "work.read"),
    ("GET", _rx(r"^/api/memory$"), "work.read"),
    ("GET", _rx(r"^/api/tracks$"), "work.read"),
    ("GET", _rx(r"^/api/tasks$"), "work.read"),
    ("GET", _rx(r"^/api/tasks/[^/]+/logs$"), "work.read"),
    ("GET", _rx(r"^/api/handoffs$"), "work.read"),
    ("GET", _rx(r"^/api/acks$"), "work.read"),
    ("GET", _rx(r"^/api/todos$"), "work.read"),
    ("GET", _rx(r"^/api/threads$"), "work.read"),
    ("GET", _rx(r"^/api/threads/canonical$"), "work.read"),
    ("GET", _rx(r"^/api/threads/[^/]+/messages$"), "work.read"),
    ("GET", _rx(r"^/api/decisions$"), "work.read"),
    ("GET", _rx(r"^/api/agents$"), "work.read"),
    ("GET", _rx(r"^/api/agents/kpis$"), "work.read"),
    ("GET", _rx(r"^/api/agents/[^/]+/log$"), "work.read"),
    ("GET", _rx(r"^/api/team/members$"), "work.read"),
    ("GET", _rx(r"^/api/team/locks$"), "work.read"),
    ("GET", _rx(r"^/api/team/assignments$"), "work.read"),
    ("GET", _rx(r"^/api/team/pool$"), "work.read"),
    ("GET", _rx(r"^/api/team/graph$"), "work.read"),
    ("GET", _rx(r"^/api/topology$"), "work.read"),
    ("GET", _rx(r"^/api/telemetry$"), "work.read"),
    ("GET", _rx(r"^/api/voyage/overview$"), "work.read"),
    # ---- existing write routes ----
    ("POST", _rx(r"^/api/monitor/tick$"), "work.manage"),
    ("POST", _rx(r"^/api/monitor/toggle$"), "work.manage"),
    ("POST", _rx(r"^/api/agents/[^/]+/kill$"), "work.manage"),
    ("POST", _rx(r"^/api/agents/[^/]+/reroute$"), "work.manage"),
    ("POST", _rx(r"^/api/agents/[^/]+/steer$"), "work.write"),
    ("POST", _rx(r"^/api/context/sync$"), "work.write"),
    ("POST", _rx(r"^/api/context/query$"), "work.read"),
    ("POST", _rx(r"^/api/dispatch$"), "work.dispatch"),
    ("POST", _rx(r"^/api/chat$"), "work.write"),
    ("POST", _rx(r"^/api/chat/stream$"), "work.write"),
    ("POST", _rx(r"^/api/train/enqueue$"), "work.manage"),
    ("POST", _rx(r"^/api/train/advance$"), "work.manage"),
    ("POST", _rx(r"^/api/train/tick$"), "work.manage"),
    ("POST", _rx(r"^/api/train/cancel$"), "work.manage"),
    ("POST", _rx(r"^/api/goals$"), "work.write"),
    ("POST", _rx(r"^/api/goals/[^/]+/(pause|resume|cancel)$"), "work.manage"),
    ("POST", _rx(r"^/api/decisions$"), "work.write"),
    ("POST", _rx(r"^/api/decisions/resolve$"), "work.write"),
    ("POST", _rx(r"^/api/threads$"), "work.write"),
    ("POST", _rx(r"^/api/tracks$"), "work.write"),
    ("POST", _rx(r"^/api/tracks/edit$"), "work.write"),
    ("POST", _rx(r"^/api/tracks/delete$"), "work.manage"),
    ("POST", _rx(r"^/api/subtracks$"), "work.write"),
    ("POST", _rx(r"^/api/subtracks/delete$"), "work.manage"),
    ("POST", _rx(r"^/api/ack$"), "work.write"),
    ("POST", _rx(r"^/api/handoff/ack$"), "work.write"),
    ("POST", _rx(r"^/api/team/members$"), "access.manage"),
    ("POST", _rx(r"^/api/team/presence$"), "work.write"),
    ("POST", _rx(r"^/api/team/locks/release$"), "work.write"),
    ("POST", _rx(r"^/api/team/assignments/claim$"), "work.write"),
    ("POST", _rx(r"^/api/team/pool/contribute$"), "work.write"),
    ("POST", _rx(r"^/api/gate/approve$"), "gate.approve"),
    ("POST", _rx(r"^/api/daemon/register$"), "daemon.manage"),
    ("POST", _rx(r"^/api/daemon/heartbeat$"), "daemon.view"),
    ("POST", _rx(r"^/api/daemon/poll$"), "daemon.view"),
    ("POST", _rx(r"^/api/daemon/result$"), "daemon.view"),
    ("POST", _rx(r"^/api/daemon/dispatch$"), "daemon.dispatch"),
    ("POST", _rx(r"^/api/daemon/nodes/[^/]+/kill$"), "daemon.kill"),
    ("POST", _rx(r"^/api/tasks/[^/]+/wave$"), "work.dispatch"),
]

_PUBLIC_AUTHENTICATED = {
    ("GET", "/api/me"),
    ("GET", "/api/me/capabilities"),
    ("GET", "/api/projects"),
}


# ---------------------------------------------------------------------------
# AccessControl service
# ---------------------------------------------------------------------------

class AccessControl:
    def __init__(self, conn_source: Any, *, mode: str | None = None,
                 default_user: str | None = None,
                 bootstrap_admins: Iterable[str] | None = None,
                 legacy_admin_check: Callable[[dict | None], bool] | None = None):
        self._source = conn_source
        self._mode_override = mode.lower() if isinstance(mode, str) and mode else None
        self.default_user = default_user
        self._bootstrap_override = (
            [str(x).strip().lower() for x in bootstrap_admins if str(x).strip()]
            if bootstrap_admins is not None else None
        )
        self.legacy_admin_check = legacy_admin_check
        self.last_error_code: str | None = None
        self.last_error_message: str | None = None
        self._seeded = False
        self._lock = threading.Lock()
        self.local_adapter = LocalAuthAdapter(default_user=default_user)
        self.proxy_adapter = TrustedProxyAdapter()
        self.oidc_adapter = OidcJwtAdapter()

    # ---- configuration properties (env-dynamic) ------------------------
    @property
    def mode(self) -> str:
        return self._mode_override or auth_mode()

    @property
    def bootstrap_admins(self) -> list[str]:
        if self._bootstrap_override is not None:
            return list(self._bootstrap_override)
        return bootstrap_admin_ids()

    # ---- connection helper --------------------------------------------
    @contextlib.contextmanager
    def _db(self):
        src = self._source
        opened: sqlite3.Connection | None = None
        if callable(src):
            conn = src()
            opened = conn
        elif isinstance(src, (str, os.PathLike)):
            conn = db.connect(str(src))
            opened = conn
        else:
            conn = src
        try:
            yield conn
            try:
                conn.commit()
            except Exception:
                pass
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            if opened is not None:
                try:
                    opened.close()
                except Exception:
                    pass

    # ---- role seeding --------------------------------------------------
    def seed_builtin_roles(self, conn: sqlite3.Connection | None = None) -> None:
        if conn is not None:
            self._seed_roles(conn)
            self._seeded = True
            return
        with self._lock:
            with self._db() as c:
                self._seed_roles(c)
                self._seeded = True

    def _ensure_seeded(self, conn: sqlite3.Connection) -> None:
        if self._seeded:
            return
        with self._lock:
            if not self._seeded:
                self._seed_roles(conn)
                self._seeded = True

    @staticmethod
    def _seed_roles(conn: sqlite3.Connection) -> None:
        now = _now_iso()
        for role_id, spec in ROLE_PRESETS.items():
            row = conn.execute("SELECT id FROM roles WHERE id=?",
                               (role_id,)).fetchone()
            if row is not None:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO roles (id, name, description, builtin, "
                "created_at) VALUES (?,?,?,?,?)",
                (role_id, spec["name"], spec["description"], 1, now))
            for cap in spec["capabilities"]:
                conn.execute(
                    "INSERT OR IGNORE INTO role_capabilities (role_id, capability) "
                    "VALUES (?,?)", (role_id, cap))

    # ---- authentication -------------------------------------------------
    def authenticate(self, headers: dict | None = None,
                     remote_addr: str | None = None) -> Principal | None:
        self.last_error_code = None
        self.last_error_message = None
        h = _lower_headers(headers)

        # 1. Scoped API bearer token (voyage_<prefix>_<secret>)
        auth = h.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            raw = auth.split(None, 1)[1].strip()
            if raw.startswith("voyage_"):
                principal = self._verify_token_principal(raw)
                if principal is None:
                    self._set_auth_error("token_invalid",
                                         "invalid, expired, or revoked token")
                    self._audit_deny_safe(None, "token", "token", "token_invalid")
                    return None
                return principal

        # 2. Legacy admin shim (back-compat env vars)
        legacy = self._legacy_admin_principal(h)
        if legacy is not None:
            return legacy

        # 3. Configured auth adapter
        adapter: AuthAdapter
        if self.mode == "proxy":
            adapter = self.proxy_adapter
        elif self.mode == "oidc":
            adapter = self.oidc_adapter
        else:
            adapter = self.local_adapter
        principal = adapter.resolve(h, remote_addr)
        if principal is None:
            code = getattr(adapter, "last_error_code", None) or "unauthenticated"
            msg = (getattr(adapter, "last_error_message", None)
                   or "authentication required")
            self._set_auth_error(code, msg)
            self._audit_deny_safe(None, self.mode, str(remote_addr or ""), code)
            return None

        return self._apply_bootstrap(principal)

    def _set_auth_error(self, code: str, message: str) -> None:
        self.last_error_code = code
        self.last_error_message = message

    def _legacy_admin_principal(self, h: dict[str, str]) -> Principal | None:
        admin_emails = {
            e.strip().lower()
            for e in os.environ.get("DIRECTOR_ADMIN_EMAILS", "").split(",")
            if e.strip()
        }
        cf_email = (h.get("cf-access-authenticated-user-email") or "").strip().lower()
        if cf_email and admin_emails and cf_email in admin_emails:
            return Principal(user_id=cf_email, display_name=cf_email,
                             email=cf_email, auth_method="legacy_admin",
                             bootstrap_admin=True)
        token = os.environ.get("DIRECTOR_MCP_ADMIN_TOKEN", "").strip()
        auth = h.get("authorization") or ""
        if token and auth.startswith("Bearer "):
            supplied = auth[7:].strip()
            if supplied and hmac.compare_digest(supplied, token):
                return Principal(user_id="legacy-admin",
                                 display_name="Legacy Admin",
                                 auth_method="legacy_admin",
                                 bootstrap_admin=True)
        return None

    def _apply_bootstrap(self, principal: Principal) -> Principal:
        if principal.auth_method in ("token", "legacy_admin"):
            return principal
        with self._db() as c:
            self._ensure_seeded(c)
            has_admin = self._has_org_admin(c)
            bset = self.bootstrap_admins
            if bset:
                if principal.user_id.lower() in bset and not has_admin:
                    self._ensure_user(c, principal.user_id,
                                      display_name=principal.display_name,
                                      email=principal.email)
                    c.execute(
                        "INSERT OR IGNORE INTO user_roles (user_id, role_id, "
                        "granted_by, created_at) VALUES (?,?,?,?)",
                        (principal.user_id, "org_admin", "bootstrap", _now_iso()))
                    self._audit_with_conn(
                        c, actor_user_id=principal.user_id,
                        auth_method=principal.auth_method,
                        action="bootstrap.grant", target=principal.user_id,
                        detail="env bootstrap org_admin", allowed=1)
                return principal
            if self.mode == "local" and not has_admin:
                if not self._has_explicit_access(c, principal.user_id):
                    created = self._ensure_user(
                        c, principal.user_id,
                        display_name=principal.display_name,
                        email=principal.email)
                    if created:
                        self._audit_with_conn(
                            c, actor_user_id=principal.user_id,
                            auth_method=principal.auth_method,
                            action="bootstrap.grant",
                            target=principal.user_id,
                            detail="local single-user bootstrap", allowed=1)
                    principal = replace(principal, bootstrap_admin=True)
        return principal

    @staticmethod
    def _has_org_admin(c: sqlite3.Connection) -> bool:
        row = c.execute(
            "SELECT 1 FROM user_roles WHERE role_id='org_admin' LIMIT 1").fetchone()
        if row is not None:
            return True
        row = c.execute(
            "SELECT 1 FROM project_memberships WHERE role_id='org_admin' LIMIT 1"
        ).fetchone()
        return row is not None

    @staticmethod
    def _has_explicit_access(c: sqlite3.Connection, user_id: str) -> bool:
        for table in ("user_roles", "project_memberships", "user_capabilities"):
            row = c.execute(
                f"SELECT 1 FROM {table} WHERE user_id=? LIMIT 1",
                (user_id,)).fetchone()
            if row is not None:
                return True
        return False

    def has_user_access_data(self, user_id: str) -> bool:
        if not user_id:
            return False
        with self._db() as c:
            return self._has_explicit_access(c, user_id)

    # ---- token verification --------------------------------------------
    def _verify_token_principal(self, raw: str) -> Principal | None:
        token_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        with self._db() as c:
            row = c.execute("SELECT * FROM api_tokens WHERE token_hash=?",
                            (token_hash,)).fetchone()
            if row is None:
                return None
            if row["revoked_at"]:
                return None
            if _is_expired(row["expires_at"]):
                return None
            user = c.execute("SELECT * FROM users WHERE id=?",
                             (row["owner_user_id"],)).fetchone()
            if user is None or (user["status"] or "active") != "active":
                return None
            try:
                scopes = json.loads(row["scopes_json"] or "[]")
            except Exception:
                scopes = []
            try:
                pids = json.loads(row["project_ids_json"] or "[]")
            except Exception:
                pids = []
            c.execute("UPDATE api_tokens SET last_used_at=? WHERE id=?",
                      (_now_iso(), row["id"]))
            return Principal(
                user_id=row["owner_user_id"],
                display_name=user["display_name"] or "",
                email=user["email"],
                auth_method="token",
                token_id=row["id"],
                token_scopes=tuple(str(s) for s in scopes) if scopes else None,
                token_project_ids=tuple(str(p) for p in pids) if pids else None,
            )

    # ---- capability resolution -----------------------------------------
    def principal_for_user(self, user_id: str) -> Principal:
        display = ""
        email = None
        try:
            with self._db() as c:
                row = c.execute(
                    "SELECT display_name, email FROM users WHERE id=?",
                    (user_id,)).fetchone()
                if row is not None:
                    display = row["display_name"] or ""
                    email = row["email"]
        except Exception:
            pass
        return Principal(user_id=user_id, display_name=display, email=email,
                         auth_method="user")

    @staticmethod
    def _role_caps(c: sqlite3.Connection, role_id: str) -> list[str]:
        rows = c.execute(
            "SELECT capability FROM role_capabilities WHERE role_id=?",
            (role_id,)).fetchall()
        return [r["capability"] for r in rows]

    def capabilities_for(self, principal: Principal | None,
                         project_id: str | None = None) -> set[str]:
        if principal is None:
            return set()
        if principal.bootstrap_admin or principal.auth_method == "legacy_admin":
            base: set[str] = {"*"}
        else:
            base = set()
            uid = principal.user_id
            with self._db() as c:
                urow = c.execute("SELECT status FROM users WHERE id=?",
                                 (uid,)).fetchone()
                if urow is not None and (urow["status"] or "active") == "disabled":
                    return set()
                roles: list[str] = []
                if project_id:
                    rows = c.execute(
                        "SELECT role_id FROM project_memberships "
                        "WHERE user_id=? AND project_id=?",
                        (uid, project_id)).fetchall()
                    roles.extend(r["role_id"] for r in rows)
                rows = c.execute(
                    "SELECT role_id FROM user_roles WHERE user_id=?",
                    (uid,)).fetchall()
                roles.extend(r["role_id"] for r in rows)
                for role_id in roles:
                    base |= set(self._role_caps(c, role_id))
                    base.add(f"role.{role_id}")
                if project_id:
                    ex_rows = c.execute(
                        "SELECT capability, effect FROM user_capabilities "
                        "WHERE user_id=? AND (project_id='' OR project_id=?)",
                        (uid, project_id)).fetchall()
                else:
                    ex_rows = c.execute(
                        "SELECT capability, effect FROM user_capabilities "
                        "WHERE user_id=? AND project_id=''",
                        (uid,)).fetchall()
                allow = {r["capability"] for r in ex_rows if r["effect"] == "allow"}
                deny = {r["capability"] for r in ex_rows if r["effect"] == "deny"}
                base |= allow
                base -= deny

        if principal.token_scopes is not None:
            base = self._intersect_token_scopes(base, principal.token_scopes)
        if (principal.token_project_ids is not None and project_id
                and project_id not in principal.token_project_ids):
            return set()
        return base

    @staticmethod
    def _intersect_token_scopes(base: set[str],
                                scopes: tuple[str, ...]) -> set[str]:
        out: set[str] = set()
        for pat in scopes:
            for cap in base:
                if fnmatch.fnmatchcase(cap, pat):
                    out.add(cap)
                elif fnmatch.fnmatchcase(pat, cap):
                    # Scope pattern is narrower than a wildcard base cap.
                    out.add(pat)
        return out

    def has(self, principal: Principal | None, capability: str,
            project_id: str | None = None) -> bool:
        if principal is None:
            return False
        if not is_known_capability(capability):
            return False
        caps = self.capabilities_for(principal, project_id)
        return any(fnmatch.fnmatchcase(capability, pat) for pat in caps)

    def is_admin(self, principal: Principal | None) -> bool:
        if principal is None:
            return False
        if principal.bootstrap_admin or principal.auth_method == "legacy_admin":
            return True
        caps = self.capabilities_for(principal, None)
        return "*" in caps

    def require(self, principal: Principal | None, capability: str,
                project_id: str | None = None):
        """Return None when allowed, else a 403 (status, body) tuple."""
        if self.has(principal, capability, project_id):
            return None
        self._audit_deny_safe(
            principal.user_id if principal else None,
            principal.auth_method if principal else None,
            capability, f"requires {capability}",
            project_id=project_id)
        return 403, {
            "ok": False,
            "code": "rbac_forbidden",
            "capability": capability,
            "project_id": project_id or "",
            "error": f"forbidden: requires {capability}",
        }

    # ---- route authorization -------------------------------------------
    @staticmethod
    def _project_from_request(body: dict | None, path: str) -> str | None:
        if "?" in path:
            qs = parse_qs(path.split("?", 1)[1])
            pid = (qs.get("project_id") or [""])[0].strip()
            if pid:
                return pid
        if isinstance(body, dict):
            pid = str(body.get("project_id") or "").strip()
            if pid:
                return pid
        m = re.search(r"/projects/([^/]+)/", path.split("?", 1)[0])
        if m:
            return unquote(m.group(1))
        return None

    def authorize(self, method: str, path: str, body: dict | None,
                  principal: Principal | None,
                  project_id: str | None = None):
        method = (method or "GET").upper()
        clean = (path or "").split("?", 1)[0]
        if (method, clean) in _PUBLIC_AUTHENTICATED:
            if principal is None:
                return self._deny(principal, method, path, None,
                                  code="unauthenticated")
            return None
        if principal is None:
            return self._deny(principal, method, path, None,
                              code="unauthenticated")
        if project_id is None:
            project_id = self._project_from_request(body, path)

        matched_spec = None
        matched = False
        for p_method, rx, spec in _PERMISSIONS:
            if p_method != method:
                continue
            if rx.match(clean):
                matched = True
                matched_spec = spec
                break

        if clean.startswith("/api/admin/") and not matched:
            return self._deny(principal, method, path, None,
                              code="forbidden_route_unmapped",
                              detail="unmapped admin route")
        if matched:
            ok = self._spec_allows(matched_spec, principal, project_id)
            if ok:
                return None
            cap = matched_spec if isinstance(matched_spec, str) else str(matched_spec)
            return self._deny(principal, method, path, cap, project_id=project_id)
        # Unmapped non-admin route
        if self.mode in ("proxy", "oidc"):
            return self._deny(principal, method, path, None,
                              code="route_unmapped",
                              detail="route not mapped to a capability")
        # Local single-user mode: legacy/list routes fall back to work.read.
        if self.has(principal, "work.read", project_id):
            return None
        return self._deny(principal, method, path, "work.read",
                          project_id=project_id)

    def _spec_allows(self, spec: Any, principal: Principal,
                     project_id: str | None) -> bool:
        if callable(spec):
            try:
                return bool(spec(principal, project_id))
            except Exception:
                return False
        if isinstance(spec, (list, tuple, set)):
            return any(self.has(principal, c, project_id) for c in spec)
        return self.has(principal, str(spec), project_id)

    def _deny(self, principal: Principal | None, method: str, path: str,
              capability: str | None, *, code: str = "forbidden",
              project_id: str | None = None, detail: str | None = None):
        body: dict[str, Any] = {"ok": False, "code": code}
        if capability:
            body["capability"] = capability
        body["project_id"] = project_id or ""
        if code == "unauthenticated":
            body["error"] = "authentication required"
        elif code == "forbidden_route_unmapped":
            body["error"] = "forbidden: admin route not mapped"
        elif code == "route_unmapped":
            body["error"] = "forbidden: route not mapped to a capability"
        else:
            body["error"] = f"forbidden: requires {capability}" if capability else "forbidden"
        self._audit_deny_safe(
            principal.user_id if principal else None,
            principal.auth_method if principal else None,
            f"{method} {path.split('?', 1)[0]}",
            detail or capability or code,
            project_id=project_id, allowed=0)
        return 403, body

    # ---- audit ---------------------------------------------------------
    def _audit_with_conn(self, c: sqlite3.Connection, *, actor_user_id=None,
                         auth_method=None, action: str, target=None,
                         project_id=None, detail=None, allowed: int = 1) -> None:
        if detail is not None and not isinstance(detail, str):
            try:
                detail = json.dumps(detail, sort_keys=True)
            except Exception:
                detail = str(detail)
        try:
            c.execute(
                "INSERT INTO access_audit (ts, actor_user_id, auth_method, "
                "action, target, project_id, detail, allowed) VALUES (?,?,?,?,?,?,?,?)",
                (_now_iso(), actor_user_id, auth_method, action,
                 str(target) if target is not None else None,
                 project_id or "", detail, 1 if allowed else 0))
        except sqlite3.Error:
            pass

    def audit(self, action: str, *, actor_user_id=None, auth_method=None,
              target=None, project_id=None, detail=None, allowed: int = 1) -> None:
        try:
            with self._db() as c:
                self._audit_with_conn(
                    c, actor_user_id=actor_user_id, auth_method=auth_method,
                    action=action, target=target, project_id=project_id,
                    detail=detail, allowed=allowed)
        except Exception:
            pass

    def _audit_deny_safe(self, actor_user_id, auth_method, target, detail,
                         project_id=None, allowed: int = 0) -> None:
        self.audit("auth.deny", actor_user_id=actor_user_id,
                   auth_method=auth_method, target=target,
                   project_id=project_id, detail=detail, allowed=allowed)

    def list_audit(self, *, limit: int = 100, actor: str | None = None,
                   action: str | None = None, allowed: Any = None) -> dict:
        try:
            limit = max(1, min(int(limit or 100), 500))
        except (TypeError, ValueError):
            limit = 100
        sql = "SELECT * FROM access_audit WHERE 1=1"
        params: list[Any] = []
        if actor:
            sql += " AND actor_user_id=?"
            params.append(actor)
        if action:
            sql += " AND action=?"
            params.append(action)
        if allowed is not None and str(allowed) != "":
            val = str(allowed).strip().lower()
            if val in ("1", "true", "yes"):
                sql += " AND allowed=1"
            elif val in ("0", "false", "no"):
                sql += " AND allowed=0"
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._db() as c:
            rows = [dict(r) for r in c.execute(sql, params).fetchall()]
        return {"ok": True, "audit": rows, "rows": rows}

    # ---- users ---------------------------------------------------------
    @staticmethod
    def _ensure_user(c: sqlite3.Connection, user_id: str,
                     display_name: str | None = None,
                     email: str | None = None,
                     status: str | None = None) -> bool:
        """Insert or update a user row. Returns True when newly created."""
        uid = str(user_id).strip()
        now = _now_iso()
        row = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if row is None:
            c.execute(
                "INSERT INTO users (id, display_name, email, status, created_at, "
                "updated_at) VALUES (?,?,?,?,?,?)",
                (uid, (display_name or ""), email, status or "active", now, now))
            return True
        updates: list[str] = []
        params: list[Any] = []
        if display_name is not None and display_name != "":
            updates.append("display_name=?")
            params.append(display_name)
        if email is not None and email != "":
            updates.append("email=?")
            params.append(email)
        if status:
            updates.append("status=?")
            params.append(status)
        if updates:
            updates.append("updated_at=?")
            params.append(now)
            params.append(uid)
            c.execute(f"UPDATE users SET {', '.join(updates)} WHERE id=?",
                      params)
        return False

    @staticmethod
    def _user_dict(c: sqlite3.Connection, row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "user_id": row["id"],
            "display_name": row["display_name"] or "",
            "email": row["email"],
            "status": row["status"] or "active",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _user_detail(self, c: sqlite3.Connection, user_id: str) -> dict:
        row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            self._ensure_user(c, user_id)
            row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        out = self._user_dict(c, row)
        roles = [r["role_id"] for r in c.execute(
            "SELECT role_id FROM user_roles WHERE user_id=? ORDER BY role_id",
            (user_id,)).fetchall()]
        out["roles_global"] = roles
        mem_rows = c.execute(
            "SELECT project_id, role_id FROM project_memberships WHERE user_id=? "
            "ORDER BY project_id, role_id", (user_id,)).fetchall()
        by_project: dict[str, list[str]] = {}
        for r in mem_rows:
            by_project.setdefault(r["project_id"], []).append(r["role_id"])
        out["memberships"] = [
            {"project_id": pid, "roles": roles_list}
            for pid, roles_list in sorted(by_project.items())
        ]
        out["override_count"] = c.execute(
            "SELECT COUNT(*) AS n FROM user_capabilities WHERE user_id=?",
            (user_id,)).fetchone()["n"]
        out["overrides"] = [dict(r) for r in c.execute(
            "SELECT project_id, capability, effect FROM user_capabilities "
            "WHERE user_id=? ORDER BY project_id, capability",
            (user_id,)).fetchall()]
        return out

    def list_users(self) -> dict:
        with self._db() as c:
            self._ensure_seeded(c)
            rows = c.execute("SELECT id FROM users ORDER BY id").fetchall()
            users = [self._user_detail(c, r["id"]) for r in rows]
        return {"ok": True, "users": users}

    def upsert_user(self, user_id: str, display_name: str | None = None,
                    email: str | None = None, status: str | None = None,
                    actor: str | None = None,
                    auth_method: str | None = None) -> dict:
        uid = str(user_id or "").strip()
        if not uid:
            raise ValueError("user_id is required")
        if status and status not in ("active", "disabled"):
            raise ValueError("invalid status")
        with self._db() as c:
            self._ensure_seeded(c)
            created = self._ensure_user(c, uid, display_name=display_name,
                                        email=email, status=status)
            action = "user.create" if created else (
                "user.disable" if status == "disabled" else "user.update")
            self._audit_with_conn(
                c, actor_user_id=actor, auth_method=auth_method, action=action,
                target=uid,
                detail={"display_name": display_name, "email": email,
                        "status": status})
            user = self._user_detail(c, uid)
        return {"ok": True, "user": user}

    def update_user(self, user_id: str, *, display_name: str | None = None,
                    email: str | None = None, status: str | None = None,
                    actor: str | None = None,
                    auth_method: str | None = None) -> dict:
        return self.upsert_user(user_id, display_name=display_name,
                                email=email, status=status, actor=actor,
                                auth_method=auth_method)

    def set_user_roles(self, user_id: str, roles: Iterable[str],
                       actor: str | None = None,
                       auth_method: str | None = None) -> dict:
        uid = str(user_id or "").strip()
        if not uid:
            raise ValueError("user_id is required")
        wanted = []
        for r in (roles or []):
            rid = str(r).strip()
            if rid and rid not in wanted:
                wanted.append(rid)
        with self._db() as c:
            self._ensure_seeded(c)
            known = {r["id"] for r in c.execute("SELECT id FROM roles").fetchall()}
            unknown = [r for r in wanted if r not in known]
            if unknown:
                raise ValueError(f"unknown role(s): {', '.join(unknown)}")
            self._ensure_user(c, uid)
            current = {r["role_id"] for r in c.execute(
                "SELECT role_id FROM user_roles WHERE user_id=?",
                (uid,)).fetchall()}
            added = [r for r in wanted if r not in current]
            removed = [r for r in current if r not in wanted]
            for rid in removed:
                c.execute("DELETE FROM user_roles WHERE user_id=? AND role_id=?",
                          (uid, rid))
                self._audit_with_conn(
                    c, actor_user_id=actor, auth_method=auth_method,
                    action="role.revoke", target=uid,
                    detail={"role_id": rid})
            for rid in added:
                c.execute(
                    "INSERT OR IGNORE INTO user_roles (user_id, role_id, "
                    "granted_by, created_at) VALUES (?,?,?,?)",
                    (uid, rid, actor, _now_iso()))
                self._audit_with_conn(
                    c, actor_user_id=actor, auth_method=auth_method,
                    action="role.grant", target=uid,
                    detail={"role_id": rid})
            user = self._user_detail(c, uid)
        return {"ok": True, "user_id": uid, "user": user,
                "roles": user["roles_global"], "added": added,
                "removed": removed}

    def set_project_roles(self, user_id: str, project_id: str,
                          roles: Iterable[str], actor: str | None = None,
                          auth_method: str | None = None) -> dict:
        uid = str(user_id or "").strip()
        pid = str(project_id or "").strip()
        if not uid or not pid:
            raise ValueError("user_id and project_id are required")
        wanted = []
        for r in (roles or []):
            rid = str(r).strip()
            if rid and rid not in wanted:
                wanted.append(rid)
        with self._db() as c:
            self._ensure_seeded(c)
            known = {r["id"] for r in c.execute("SELECT id FROM roles").fetchall()}
            unknown = [r for r in wanted if r not in known]
            if unknown:
                raise ValueError(f"unknown role(s): {', '.join(unknown)}")
            self._ensure_user(c, uid)
            current = {r["role_id"] for r in c.execute(
                "SELECT role_id FROM project_memberships WHERE user_id=? "
                "AND project_id=?", (uid, pid)).fetchall()}
            added = [r for r in wanted if r not in current]
            removed = [r for r in current if r not in wanted]
            for rid in removed:
                c.execute(
                    "DELETE FROM project_memberships WHERE user_id=? AND "
                    "project_id=? AND role_id=?", (uid, pid, rid))
                self._audit_with_conn(
                    c, actor_user_id=actor, auth_method=auth_method,
                    action="role.revoke", target=uid, project_id=pid,
                    detail={"role_id": rid})
            for rid in added:
                c.execute(
                    "INSERT OR IGNORE INTO project_memberships (id, user_id, "
                    "project_id, role_id, granted_by, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (db.gen_id("pm"), uid, pid, rid, actor, _now_iso()))
                self._audit_with_conn(
                    c, actor_user_id=actor, auth_method=auth_method,
                    action="role.grant", target=uid, project_id=pid,
                    detail={"role_id": rid})
            user = self._user_detail(c, uid)
        return {"ok": True, "user_id": uid, "project_id": pid,
                "roles": [m["roles"] for m in user["memberships"]
                          if m["project_id"] == pid][0]
                if any(m["project_id"] == pid for m in user["memberships"]) else [],
                "user": user, "added": added, "removed": removed}

    def set_user_capability(self, user_id: str, capability: str, effect: str,
                            project_id: str = "", actor: str | None = None,
                            auth_method: str | None = None) -> dict:
        uid = str(user_id or "").strip()
        cap = str(capability or "").strip()
        eff = str(effect or "").strip().lower()
        pid = str(project_id or "").strip()
        if not uid:
            raise ValueError("user_id is required")
        if not is_known_capability(cap):
            raise ValueError(f"unknown capability: {cap}")
        if eff not in ("allow", "deny", "clear"):
            raise ValueError("effect must be allow, deny or clear")
        with self._db() as c:
            self._ensure_seeded(c)
            self._ensure_user(c, uid)
            if eff == "clear":
                c.execute(
                    "DELETE FROM user_capabilities WHERE user_id=? AND "
                    "project_id=? AND capability=?", (uid, pid, cap))
            else:
                existing = c.execute(
                    "SELECT id FROM user_capabilities WHERE user_id=? AND "
                    "project_id=? AND capability=?", (uid, pid, cap)).fetchone()
                if existing is None:
                    c.execute(
                        "INSERT INTO user_capabilities (user_id, project_id, "
                        "capability, effect, granted_by, created_at) "
                        "VALUES (?,?,?,?,?,?)",
                        (uid, pid, cap, eff, actor, _now_iso()))
                else:
                    c.execute(
                        "UPDATE user_capabilities SET effect=?, granted_by=?, "
                        "created_at=? WHERE id=?",
                        (eff, actor, _now_iso(), existing["id"]))
            self._audit_with_conn(
                c, actor_user_id=actor, auth_method=auth_method,
                action="cap.set", target=uid, project_id=pid,
                detail={"capability": cap, "effect": eff})
            user = self._user_detail(c, uid)
        return {"ok": True, "user_id": uid, "project_id": pid,
                "capability": cap, "effect": eff, "user": user}

    def admin_matrix(self, project_id: str | None = None) -> dict:
        caps = [c for c in CAPABILITIES if c != "*"]
        with self._db() as c:
            self._ensure_seeded(c)
            rows = c.execute("SELECT id FROM users ORDER BY id").fetchall()
            uids = [r["id"] for r in rows]
        matrix: dict[str, dict[str, bool]] = {}
        for uid in uids:
            principal = self.principal_for_user(uid)
            matrix[uid] = {
                cap: self.has(principal, cap, project_id or None)
                for cap in caps
            }
        return {"ok": True, "project_id": project_id or "",
                "users": uids, "capabilities": caps, "matrix": matrix}

    # ---- roles ---------------------------------------------------------
    def list_roles(self) -> dict:
        with self._db() as c:
            self._ensure_seeded(c)
            rows = c.execute("SELECT * FROM roles ORDER BY builtin DESC, id").fetchall()
            out = []
            for r in rows:
                caps = sorted(self._role_caps(c, r["id"]))
                out.append({
                    "id": r["id"],
                    "name": r["name"],
                    "description": r["description"] or "",
                    "builtin": bool(r["builtin"]),
                    "locked": r["id"] in LOCKED_ROLES,
                    "capabilities": caps,
                    "created_at": r["created_at"],
                })
        return {"ok": True, "roles": out}

    def create_role(self, role_id: str | None, name: str,
                    description: str = "", capabilities: Iterable[str] | None = None,
                    actor: str | None = None,
                    auth_method: str | None = None) -> dict:
        name = str(name or "").strip()
        if not name:
            raise ValueError("name is required")
        rid = str(role_id or "").strip().lower()
        if not rid:
            slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48] or "role"
            rid = f"custom-{slug}"
        if not re.match(r"^[a-z0-9][a-z0-9_-]{0,63}$", rid):
            raise ValueError("invalid role id")
        if rid in LOCKED_ROLES:
            raise ValueError("role id is reserved")
        caps = []
        for cap in (capabilities or []):
            cap_s = str(cap).strip()
            if not is_known_capability(cap_s):
                raise ValueError(f"unknown capability: {cap_s}")
            if cap_s not in caps:
                caps.append(cap_s)
        with self._db() as c:
            self._ensure_seeded(c)
            if c.execute("SELECT 1 FROM roles WHERE id=?", (rid,)).fetchone():
                raise KeyError(f"role already exists: {rid}")
            c.execute(
                "INSERT INTO roles (id, name, description, builtin, created_at) "
                "VALUES (?,?,?,?,?)",
                (rid, name, str(description or ""), 0, _now_iso()))
            for cap in caps:
                c.execute(
                    "INSERT OR IGNORE INTO role_capabilities (role_id, capability) "
                    "VALUES (?,?)", (rid, cap))
            self._audit_with_conn(
                c, actor_user_id=actor, auth_method=auth_method,
                action="role.create", target=rid,
                detail={"name": name, "capabilities": caps})
        return {"ok": True, "role": self._role_dict(rid)}

    def _role_dict(self, role_id: str) -> dict | None:
        with self._db() as c:
            r = c.execute("SELECT * FROM roles WHERE id=?", (role_id,)).fetchone()
            if r is None:
                return None
            caps = sorted(self._role_caps(c, role_id))
        return {
            "id": r["id"], "name": r["name"],
            "description": r["description"] or "",
            "builtin": bool(r["builtin"]),
            "locked": r["id"] in LOCKED_ROLES,
            "capabilities": caps, "created_at": r["created_at"],
        }

    def update_role(self, role_id: str, *, name: str | None = None,
                    description: str | None = None,
                    capabilities: Iterable[str] | None = None,
                    actor: str | None = None,
                    auth_method: str | None = None) -> dict:
        rid = str(role_id or "").strip()
        if rid in LOCKED_ROLES:
            raise ValueError("role is locked and cannot be edited")
        caps = None
        if capabilities is not None:
            caps = []
            for cap in capabilities:
                cap_s = str(cap).strip()
                if not is_known_capability(cap_s):
                    raise ValueError(f"unknown capability: {cap_s}")
                if cap_s not in caps:
                    caps.append(cap_s)
        with self._db() as c:
            self._ensure_seeded(c)
            row = c.execute("SELECT * FROM roles WHERE id=?", (rid,)).fetchone()
            if row is None:
                raise KeyError("unknown role")
            if name is not None and str(name).strip():
                c.execute("UPDATE roles SET name=? WHERE id=?",
                          (str(name).strip(), rid))
            if description is not None:
                c.execute("UPDATE roles SET description=? WHERE id=?",
                          (str(description), rid))
            if caps is not None:
                c.execute("DELETE FROM role_capabilities WHERE role_id=?", (rid,))
                for cap in caps:
                    c.execute(
                        "INSERT OR IGNORE INTO role_capabilities (role_id, "
                        "capability) VALUES (?,?)", (rid, cap))
            self._audit_with_conn(
                c, actor_user_id=actor, auth_method=auth_method,
                action="role.update", target=rid,
                detail={"capabilities": caps})
        return {"ok": True, "role": self._role_dict(rid)}

    def delete_role(self, role_id: str, actor: str | None = None,
                    auth_method: str | None = None) -> dict:
        rid = str(role_id or "").strip()
        with self._db() as c:
            self._ensure_seeded(c)
            row = c.execute("SELECT * FROM roles WHERE id=?", (rid,)).fetchone()
            if row is None:
                raise KeyError("unknown role")
            if row["builtin"]:
                raise PermissionError("builtin roles cannot be deleted")
            assigned = c.execute(
                "SELECT 1 FROM user_roles WHERE role_id=? LIMIT 1", (rid,)).fetchone()
            if assigned is None:
                assigned = c.execute(
                    "SELECT 1 FROM project_memberships WHERE role_id=? LIMIT 1",
                    (rid,)).fetchone()
            if assigned is not None:
                raise PermissionError("role is assigned to users")
            c.execute("DELETE FROM role_capabilities WHERE role_id=?", (rid,))
            c.execute("DELETE FROM roles WHERE id=?", (rid,))
            self._audit_with_conn(
                c, actor_user_id=actor, auth_method=auth_method,
                action="role.delete", target=rid)
        return {"ok": True, "deleted": rid}

    # ---- tokens --------------------------------------------------------
    @staticmethod
    def _token_dict(row: sqlite3.Row) -> dict:
        try:
            scopes = json.loads(row["scopes_json"] or "[]")
        except Exception:
            scopes = []
        try:
            pids = json.loads(row["project_ids_json"] or "[]")
        except Exception:
            pids = []
        return {
            "id": row["id"],
            "name": row["name"],
            "token_prefix": row["token_prefix"],
            "prefix": row["token_prefix"],
            "owner_user_id": row["owner_user_id"],
            "kind": row["kind"],
            "scopes": scopes,
            "project_ids": pids,
            "expires_at": row["expires_at"],
            "last_used_at": row["last_used_at"],
            "revoked_at": row["revoked_at"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
        }

    def list_tokens(self, owner_user_id: str | None = None) -> dict:
        with self._db() as c:
            if owner_user_id:
                rows = c.execute(
                    "SELECT * FROM api_tokens WHERE owner_user_id=? "
                    "ORDER BY created_at DESC, id DESC", (owner_user_id,)).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM api_tokens ORDER BY created_at DESC, id DESC"
                ).fetchall()
            tokens = [self._token_dict(r) for r in rows]
        return {"ok": True, "tokens": tokens}

    def _cap_covered(self, scope: str, owner_caps: set[str]) -> bool:
        if "*" in owner_caps:
            return True
        for c in owner_caps:
            if fnmatch.fnmatchcase(c, scope) or fnmatch.fnmatchcase(scope, c):
                return True
        return False

    def validate_token_scopes(self, scopes: Iterable[str], owner_caps: set[str],
                              *, check_known: bool = True) -> list[str]:
        out: list[str] = []
        for s in (scopes or []):
            cap = str(s).strip()
            if not cap:
                continue
            if check_known and not is_known_capability(cap):
                raise ValueError(f"unknown capability: {cap}")
            if not self._cap_covered(cap, owner_caps):
                raise ValueError(f"scope exceeds owner capabilities: {cap}")
            if cap not in out:
                out.append(cap)
        return out

    def mint_token(self, owner_user_id: str, name: str, *,
                   kind: str = "api",
                   scopes: Iterable[str] | None = None,
                   project_ids: Iterable[str] | None = None,
                   expires_at: str | None = None,
                   created_by: str | None = None,
                   auth_method: str | None = None) -> tuple[dict, str]:
        uid = str(owner_user_id or "").strip()
        if not uid:
            raise ValueError("owner_user_id is required")
        kind = str(kind or "api").strip().lower()
        if kind not in ("api", "mcp", "daemon"):
            raise ValueError("kind must be api, mcp or daemon")
        name = str(name or "").strip() or "token"
        scope_list = [str(s).strip() for s in (scopes or []) if str(s).strip()]
        for s in scope_list:
            if not is_known_capability(s):
                raise ValueError(f"unknown capability: {s}")
        pid_list = []
        for p in (project_ids or []):
            ps = str(p).strip()
            if ps and ps not in pid_list:
                pid_list.append(ps)
        if expires_at is not None and str(expires_at).strip():
            if _parse_ts(expires_at) is None:
                raise ValueError("invalid expires_at timestamp")
            expires_at = str(expires_at).strip()
        else:
            expires_at = None
        tid = f"tok-{uuid.uuid4().hex[:12]}"
        prefix = _secrets.token_hex(5)
        secret = _secrets.token_hex(24)
        raw = f"voyage_{prefix}_{secret}"
        token_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        now = _now_iso()
        with self._db() as c:
            self._ensure_seeded(c)
            self._ensure_user(c, uid)
            c.execute(
                "INSERT INTO api_tokens (id, name, token_prefix, token_hash, "
                "owner_user_id, kind, scopes_json, project_ids_json, expires_at, "
                "created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (tid, name, prefix, token_hash, uid, kind,
                 json.dumps(scope_list), json.dumps(pid_list), expires_at,
                 created_by or uid, now))
            self._audit_with_conn(
                c, actor_user_id=created_by or uid, auth_method=auth_method,
                action="token.create", target=tid,
                detail={"name": name, "kind": kind, "owner": uid,
                        "scopes": scope_list, "project_ids": pid_list})
            row = c.execute("SELECT * FROM api_tokens WHERE id=?", (tid,)).fetchone()
            row_dict = self._token_dict(row)
        return row_dict, raw

    def revoke_token(self, token_id: str, actor: str | None = None,
                     auth_method: str | None = None) -> dict | None:
        with self._db() as c:
            row = c.execute("SELECT * FROM api_tokens WHERE id=?",
                            (token_id,)).fetchone()
            if row is None:
                return None
            if not row["revoked_at"]:
                c.execute("UPDATE api_tokens SET revoked_at=? WHERE id=?",
                          (_now_iso(), token_id))
                row = c.execute("SELECT * FROM api_tokens WHERE id=?",
                                (token_id,)).fetchone()
            self._audit_with_conn(
                c, actor_user_id=actor, auth_method=auth_method,
                action="token.revoke", target=token_id,
                detail={"owner": row["owner_user_id"], "name": row["name"]})
            return self._token_dict(row)

    # ---- /api/me payloads ----------------------------------------------
    def project_memberships_for(self, user_id: str) -> list[dict]:
        with self._db() as c:
            rows = c.execute(
                "SELECT project_id, role_id FROM project_memberships WHERE user_id=? "
                "ORDER BY project_id, role_id", (user_id,)).fetchall()
        grouped: dict[str, list[str]] = {}
        for r in rows:
            grouped.setdefault(r["project_id"], []).append(r["role_id"])
        return [{"project_id": pid, "roles": roles}
                for pid, roles in sorted(grouped.items())]

    def me_capabilities(self, principal: Principal,
                        project_ids: Iterable[str] | None = None) -> dict:
        uid = principal.user_id
        caps_global = sorted(self.capabilities_for(principal, None))
        memberships = self.project_memberships_for(uid)
        pids: list[str] = []
        for p in (project_ids or []):
            if p and p not in pids:
                pids.append(p)
        for m in memberships:
            if m["project_id"] not in pids:
                pids.append(m["project_id"])
        caps_by_project = {
            pid: sorted(self.capabilities_for(principal, pid)) for pid in pids
        }
        with self._db() as c:
            roles = [r["role_id"] for r in c.execute(
                "SELECT role_id FROM user_roles WHERE user_id=? ORDER BY role_id",
                (uid,)).fetchall()]
            urow = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        display = principal.display_name or (urow["display_name"] if urow else "")
        email = principal.email or (urow["email"] if urow else None)
        tokens = self.list_tokens(owner_user_id=uid)["tokens"]
        is_admin = ("*" in caps_global) or principal.bootstrap_admin or (
            principal.auth_method == "legacy_admin")
        return {
            "ok": True,
            "user": {
                "id": uid,
                "display_name": display or "",
                "email": email,
                "auth_method": principal.auth_method,
                "is_admin": is_admin,
                "bootstrap_admin": bool(principal.bootstrap_admin),
                "token_id": principal.token_id,
            },
            "auth_mode": self.mode,
            "roles_global": roles,
            "memberships": memberships,
            "capabilities_global": caps_global,
            "capabilities_by_project": caps_by_project,
            "tokens": tokens,
        }

    def me_create_token(self, principal: Principal, body: dict) -> tuple[int, dict]:
        name = str(body.get("name") or "token").strip()
        kind = str(body.get("kind") or "api").strip().lower()
        if kind not in ("api", "mcp", "daemon"):
            return 400, {"ok": False, "error": "kind must be api, mcp or daemon"}
        scopes = body.get("scopes") or []
        if isinstance(scopes, str):
            scopes = [s.strip() for s in scopes.split(",") if s.strip()]
        pids = body.get("project_ids") or []
        if isinstance(pids, str):
            pids = [p.strip() for p in pids.split(",") if p.strip()]
        expires_at = body.get("expires_at")
        owner_caps = set(self.capabilities_for(principal, None))
        for pid in pids:
            owner_caps |= self.capabilities_for(principal, str(pid))
        try:
            scopes = self.validate_token_scopes(scopes, owner_caps)
        except ValueError as e:
            return 400, {"ok": False, "code": "scope_exceeds_owner",
                         "error": str(e)}
        try:
            row, raw = self.mint_token(
                principal.user_id, name, kind=kind, scopes=scopes,
                project_ids=pids, expires_at=expires_at,
                created_by=principal.user_id,
                auth_method=principal.auth_method)
        except ValueError as e:
            return 400, {"ok": False, "error": str(e)}
        return 200, {"ok": True, "token": raw, "token_row": row,
                     "token_info": row, "shown_once": True}

    def me_revoke_token(self, principal: Principal, token_id: str) -> tuple[int, dict]:
        with self._db() as c:
            row = c.execute("SELECT owner_user_id FROM api_tokens WHERE id=?",
                            (token_id,)).fetchone()
        if row is None or row["owner_user_id"] != principal.user_id:
            return 404, {"ok": False, "error": "unknown token"}
        revoked = self.revoke_token(token_id, actor=principal.user_id,
                                    auth_method=principal.auth_method)
        return 200, {"ok": True, "token": revoked}

    # ---- admin service helpers -----------------------------------------
    def admin_create_token(self, principal: Principal,
                           body: dict) -> tuple[int, dict]:
        owner = str(body.get("owner_user_id") or body.get("user_id")
                    or body.get("owner") or "").strip()
        if not owner:
            return 400, {"ok": False, "error": "owner_user_id is required"}
        with self._db() as c:
            urow = c.execute("SELECT id FROM users WHERE id=?", (owner,)).fetchone()
        if urow is None:
            return 400, {"ok": False, "error": "unknown user"}
        kind = str(body.get("kind") or "api").strip().lower()
        if kind not in ("api", "mcp", "daemon"):
            return 400, {"ok": False, "error": "kind must be api, mcp or daemon"}
        scopes = body.get("scopes") or []
        if isinstance(scopes, str):
            scopes = [s.strip() for s in scopes.split(",") if s.strip()]
        pids = body.get("project_ids") or []
        if isinstance(pids, str):
            pids = [p.strip() for p in pids.split(",") if p.strip()]
        expires_at = body.get("expires_at")
        owner_principal = self.principal_for_user(owner)
        owner_caps = set(self.capabilities_for(owner_principal, None))
        for pid in pids:
            owner_caps |= self.capabilities_for(owner_principal, str(pid))
        try:
            scopes = self.validate_token_scopes(scopes, owner_caps)
        except ValueError as e:
            return 400, {"ok": False, "code": "scope_exceeds_owner",
                         "error": str(e)}
        try:
            row, raw = self.mint_token(
                owner, str(body.get("name") or "token"), kind=kind,
                scopes=scopes, project_ids=pids, expires_at=expires_at,
                created_by=principal.user_id,
                auth_method=principal.auth_method)
        except ValueError as e:
            return 400, {"ok": False, "error": str(e)}
        return 200, {"ok": True, "token": raw, "token_row": row,
                     "token_info": row, "shown_once": True}

    def admin_revoke_token(self, principal: Principal,
                           token_id: str) -> tuple[int, dict]:
        revoked = self.revoke_token(token_id, actor=principal.user_id,
                                    auth_method=principal.auth_method)
        if revoked is None:
            return 404, {"ok": False, "error": "unknown token"}
        return 200, {"ok": True, "token": revoked}

    def overview(self, project_ids: Iterable[str] | None = None,
                 projects: Iterable[dict] | None = None) -> dict:
        with self._db() as c:
            self._ensure_seeded(c)
            users_count = c.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
            roles_rows = c.execute("SELECT id FROM roles ORDER BY builtin DESC, id").fetchall()
            roles = [self._role_dict(r["id"]) for r in roles_rows]
            pending = 0
            try:
                pending = c.execute(
                    "SELECT COUNT(*) AS n FROM approval_requests "
                    "WHERE status='pending'").fetchone()["n"]
            except sqlite3.Error:
                pending = 0
        proj_list = list(projects or [])
        if not proj_list and project_ids:
            proj_list = [{"id": pid, "name": pid} for pid in project_ids]
        return {
            "ok": True,
            "auth_mode": self.mode,
            "bootstrap_configured": bool(self.bootstrap_admins),
            "users_count": users_count,
            "roles": roles,
            "projects": proj_list,
            "pending_approvals": pending,
        }

    def capability_catalog(self) -> list[dict]:
        return CAPABILITY_CATALOG
