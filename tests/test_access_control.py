"""Wave 1 tests: Access & Capabilities Control Plane."""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from director import db
from director.access import (
    CAPABILITIES, ROLE_PRESETS, AccessControl, LocalAuthAdapter,
    OidcJwtAdapter, Principal, TrustedProxyAdapter, is_known_capability,
)
from director.app import Harness
from director.server import Handler, asset_path


ROOT = Path(__file__).resolve().parent.parent


def _b64(obj) -> str:
    if isinstance(obj, (dict, list)):
        raw = json.dumps(obj, separators=(",", ":")).encode()
    else:
        raw = obj
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _make_jwt(claims: dict, secret: str, *, alg: str = "HS256",
              header_extra: dict | None = None) -> str:
    header = {"alg": alg, "typ": "JWT"}
    if header_extra:
        header.update(header_extra)
    signing = f"{_b64(header)}.{_b64(claims)}"
    sig = hmac.new(secret.encode(), signing.encode(), hashlib.sha256).digest()
    return f"{signing}.{_b64(sig)}"


def _proxy_env(monkeypatch):
    monkeypatch.setenv("VOYAGE_AUTH_MODE", "proxy")
    monkeypatch.delenv("VOYAGE_BOOTSTRAP_ADMIN", raising=False)
    monkeypatch.delenv("VOYAGE_PROXY_SHARED_SECRET", raising=False)
    monkeypatch.delenv("DIRECTOR_ADMIN_EMAILS", raising=False)
    monkeypatch.delenv("DIRECTOR_MCP_ADMIN_TOKEN", raising=False)


def _proxy_headers(user: str) -> dict:
    return {"X-Voyage-User": user}


def _admin_bootstrap(harness, monkeypatch, admin="admin@example.com"):
    _proxy_env(monkeypatch)
    monkeypatch.setenv("VOYAGE_BOOTSTRAP_ADMIN", admin)
    s, body = harness.route("GET", "/api/me/capabilities", None,
                            headers=_proxy_headers(admin))
    assert s == 200 and body["user"]["is_admin"] is True
    return _proxy_headers(admin)


# ---------------------------------------------------------------------------
# 1. Auth adapters
# ---------------------------------------------------------------------------

class TestLocalAuth:
    def test_local_mode_loopback_identity_is_bootstrap_admin(self, harness, monkeypatch):
        monkeypatch.delenv("VOYAGE_AUTH_MODE", raising=False)
        monkeypatch.delenv("VOYAGE_BOOTSTRAP_ADMIN", raising=False)
        monkeypatch.delenv("DIRECTOR_DEFAULT_USER", raising=False)
        monkeypatch.delenv("VOYAGE_DEFAULT_USER", raising=False)
        principal = harness.access.authenticate({}, None)
        assert principal is not None
        assert principal.user_id == "local"
        assert principal.bootstrap_admin is True
        assert harness.access.has(principal, "access.manage") is True
        s, body = harness.route("GET", "/api/me/capabilities", None)
        assert s == 200
        assert body["user"]["is_admin"] is True
        assert "*" in body["capabilities_global"]
        assert body["auth_mode"] == "local"

    def test_local_mode_non_loopback_rejected_401(self, harness, monkeypatch):
        monkeypatch.delenv("VOYAGE_AUTH_MODE", raising=False)
        monkeypatch.delenv("VOYAGE_ALLOW_LOCAL_REMOTE", raising=False)
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                remote_addr="10.1.2.3")
        assert s == 401
        assert body["code"] == "auth_local_mode_loopback_only"

    def test_local_mode_allows_remote_when_env_set(self, harness, monkeypatch):
        monkeypatch.delenv("VOYAGE_AUTH_MODE", raising=False)
        monkeypatch.setenv("VOYAGE_ALLOW_LOCAL_REMOTE", "1")
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                remote_addr="10.1.2.3")
        assert s == 200 and body["ok"] is True


class TestProxyAuth:
    def test_proxy_mode_reads_x_voyage_user_header(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        adapter = TrustedProxyAdapter()
        p = adapter.resolve(
            {"X-Voyage-User": "  Alice@Example.com ",
             "X-Voyage-User-Email": "Alice@Example.com"}, "10.0.0.1")
        assert p is not None
        assert p.user_id == "alice@example.com"
        assert p.email == "alice@example.com"
        assert p.auth_method == "proxy"
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                headers=_proxy_headers("Bob@Example.com"))
        assert s == 200
        assert body["user"]["id"] == "bob@example.com"
        assert body["auth_mode"] == "proxy"

    def test_proxy_mode_missing_header_401(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        s, body = harness.route("GET", "/api/me/capabilities", None, headers={})
        assert s == 401
        assert body["code"] == "auth_proxy_header_missing"

    def test_proxy_mode_shared_secret_mismatch_401(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        monkeypatch.setenv("VOYAGE_PROXY_SHARED_SECRET", "s3cret")
        headers = {"X-Voyage-User": "alice", "X-Voyage-Proxy-Secret": "wrong"}
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                headers=headers)
        assert s == 401
        assert body["code"] == "auth_proxy_secret_mismatch"
        headers["X-Voyage-Proxy-Secret"] = "s3cret"
        s2, body2 = harness.route("GET", "/api/me/capabilities", None,
                                  headers=headers)
        assert s2 == 200 and body2["user"]["id"] == "alice"

    def test_proxy_mode_does_not_fallback_to_local(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        s, body = harness.route("GET", "/api/me", None, headers={})
        assert s == 401
        assert body["code"] == "auth_proxy_header_missing"
        # No implicit admin in proxy mode even with a valid header.
        s2, caps = harness.route("GET", "/api/me/capabilities", None,
                                 headers=_proxy_headers("nobody"))
        assert s2 == 200
        assert caps["user"]["is_admin"] is False
        assert caps["capabilities_global"] == []


class TestOidcAuth:
    def _env(self, monkeypatch):
        monkeypatch.setenv("VOYAGE_AUTH_MODE", "oidc")
        monkeypatch.setenv("VOYAGE_OIDC_HS256_SECRET", "topsecret")
        monkeypatch.setenv("VOYAGE_OIDC_ISSUER", "https://issuer.example")
        monkeypatch.setenv("VOYAGE_OIDC_AUDIENCE", "voyage")
        monkeypatch.delenv("VOYAGE_BOOTSTRAP_ADMIN", raising=False)

    def test_oidc_hs256_valid_token_resolves_principal(self, harness, monkeypatch):
        self._env(monkeypatch)
        claims = {"sub": "user-42", "email": "u42@example.com",
                  "iss": "https://issuer.example", "aud": "voyage",
                  "exp": time.time() + 300, "name": "User 42"}
        token = _make_jwt(claims, "topsecret")
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                headers={"Authorization": f"Bearer {token}"})
        assert s == 200
        assert body["user"]["id"] == "user-42"
        assert body["user"]["auth_method"] == "oidc"
        assert body["auth_mode"] == "oidc"

    def test_oidc_expired_token_401(self, harness, monkeypatch):
        self._env(monkeypatch)
        claims = {"sub": "user-42", "iss": "https://issuer.example",
                  "aud": "voyage", "exp": time.time() - 300}
        token = _make_jwt(claims, "topsecret")
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                headers={"Authorization": f"Bearer {token}"})
        assert s == 401 and body["code"] == "auth_oidc_invalid"

    def test_oidc_wrong_audience_401(self, harness, monkeypatch):
        self._env(monkeypatch)
        claims = {"sub": "user-42", "iss": "https://issuer.example",
                  "aud": "other-service", "exp": time.time() + 300}
        token = _make_jwt(claims, "topsecret")
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                headers={"Authorization": f"Bearer {token}"})
        assert s == 401 and body["code"] == "auth_oidc_invalid"

    def test_oidc_unknown_alg_401(self, harness, monkeypatch):
        self._env(monkeypatch)
        claims = {"sub": "user-42", "iss": "https://issuer.example",
                  "aud": "voyage", "exp": time.time() + 300}
        token = _make_jwt(claims, "topsecret", alg="none")
        adapter = OidcJwtAdapter()
        p = adapter.resolve({"Authorization": f"Bearer {token}"}, None)
        assert p is None
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                headers={"Authorization": f"Bearer {token}"})
        assert s == 401 and body["code"] == "auth_oidc_invalid"

    def test_oidc_bad_signature_401(self, harness, monkeypatch):
        self._env(monkeypatch)
        claims = {"sub": "user-42", "iss": "https://issuer.example",
                  "aud": "voyage", "exp": time.time() + 300}
        token = _make_jwt(claims, "wrong-secret")
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                headers={"Authorization": f"Bearer {token}"})
        assert s == 401 and body["code"] == "auth_oidc_invalid"


# ---------------------------------------------------------------------------
# 2. Capability resolution, presets, overrides
# ---------------------------------------------------------------------------

class TestCapabilities:
    def test_builtin_role_presets_seeded(self, harness):
        roles = {r["id"]: r for r in harness.access.list_roles()["roles"]}
        for rid in ROLE_PRESETS:
            assert rid in roles
            assert roles[rid]["builtin"] is True
        assert roles["org_admin"]["capabilities"] == ["*"]
        assert roles["org_admin"]["locked"] is True
        assert "work.read" in roles["viewer"]["capabilities"]
        assert "access.manage" in roles["project_admin"]["capabilities"]
        assert "gate.approve.protected" in roles["protected_approver"]["capabilities"]

    def test_wildcard_capability_match(self, harness):
        harness.access.upsert_user("wild")
        harness.access.create_role("custom-mcp", "MCP Wild",
                                   capabilities=["mcp.tool.*"])
        harness.access.set_user_roles("wild", ["custom-mcp"])
        p = harness.access.principal_for_user("wild")
        assert harness.access.has(p, "mcp.tool.board") is True
        assert harness.access.has(p, "mcp.tool.dispatch") is True
        assert harness.access.has(p, "mcp.use") is False

    def test_unknown_capability_never_matches(self, harness):
        harness.access.upsert_user("root")
        harness.access.set_user_roles("root", ["org_admin"])
        p = harness.access.principal_for_user("root")
        assert harness.access.has(p, "work.read") is True
        assert harness.access.has(p, "totally.unknown.cap") is False
        assert harness.access.has(p, "role.org_admin") is False
        assert is_known_capability("work.read") is True
        assert is_known_capability("nonsense") is False
        assert is_known_capability("mcp.tool.board") is True

    def test_deny_override_beats_role_grant(self, harness):
        harness.access.upsert_user("dana")
        harness.access.set_user_roles("dana", ["contributor"])
        p = harness.access.principal_for_user("dana")
        assert harness.access.has(p, "work.write") is True
        harness.access.set_user_capability("dana", "work.write", "deny")
        assert harness.access.has(p, "work.write") is False
        # allow override can grant an explicit extra capability
        harness.access.set_user_capability("dana", "daemon.kill", "allow")
        assert harness.access.has(p, "daemon.kill") is True
        # clear removes the override
        harness.access.set_user_capability("dana", "work.write", "clear")
        assert harness.access.has(p, "work.write") is True

    def test_project_override_deny_wins_over_global_allow(self, harness):
        harness.access.upsert_user("pat")
        harness.access.set_user_roles("pat", ["contributor"])
        harness.access.set_user_capability("pat", "work.write", "allow")
        harness.access.set_user_capability("pat", "work.write", "deny",
                                           project_id="proj-a")
        p = harness.access.principal_for_user("pat")
        assert harness.access.has(p, "work.write", "proj-a") is False
        assert harness.access.has(p, "work.write", "proj-b") is True
        assert harness.access.has(p, "work.write", None) is True

    def test_project_membership_scoping_isolated(self, harness):
        harness.access.upsert_user("pm")
        harness.access.set_project_roles("pm", "proj-a", ["project_admin"])
        p = harness.access.principal_for_user("pm")
        assert harness.access.has(p, "access.manage", "proj-a") is True
        assert harness.access.has(p, "access.manage", "proj-b") is False
        assert harness.access.has(p, "work.dispatch", "proj-a") is True
        assert harness.access.has(p, "work.dispatch", "proj-b") is False
        # No global roles -> global capability set is empty
        assert harness.access.capabilities_for(p, None) == set()

    def test_org_admin_locked(self, harness):
        harness.access.upsert_user("root")
        harness.access.set_user_roles("root", ["org_admin"])
        p = harness.access.principal_for_user("root")
        assert harness.access.has(p, "access.manage") is True
        assert harness.access.is_admin(p) is True
        with pytest.raises(ValueError):
            harness.access.update_role("org_admin", capabilities=["work.read"])
        with pytest.raises(PermissionError):
            harness.access.delete_role("org_admin")

    def test_disabled_user_has_no_capabilities(self, harness):
        harness.access.upsert_user("sleepy")
        harness.access.set_user_roles("sleepy", ["viewer"])
        p = harness.access.principal_for_user("sleepy")
        assert harness.access.has(p, "work.read") is True
        harness.access.update_user("sleepy", status="disabled")
        assert harness.access.capabilities_for(p) == set()
        assert harness.access.has(p, "work.read") is False
        harness.access.update_user("sleepy", status="active")
        assert harness.access.has(p, "work.read") is True

    def test_bootstrap_admin_only_while_no_admin_exists(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        monkeypatch.setenv("VOYAGE_BOOTSTRAP_ADMIN", "first@example.com")
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                headers=_proxy_headers("first@example.com"))
        assert s == 200 and body["user"]["is_admin"] is True
        # env var is now inert for another identity
        s2, body2 = harness.route("GET", "/api/me/capabilities", None,
                                  headers=_proxy_headers("second@example.com"))
        assert s2 == 200 and body2["user"]["is_admin"] is False
        # bootstrap grant audited
        audit = harness.access.list_audit(limit=50)["audit"]
        assert any(r["action"] == "bootstrap.grant"
                   and r["actor_user_id"] == "first@example.com"
                   for r in audit)


# ---------------------------------------------------------------------------
# 3. Scoped API tokens
# ---------------------------------------------------------------------------

class TestTokens:
    def test_token_auth_valid_hash_returns_scoped_principal(self, harness):
        harness.access.upsert_user("tina")
        harness.access.set_user_roles("tina", ["contributor"])
        row, raw = harness.access.mint_token(
            "tina", "mcp-token", kind="mcp",
            scopes=["mcp.use", "mcp.tool.board"])
        assert raw.startswith("voyage_")
        p = harness.access.authenticate(
            {"Authorization": f"Bearer {raw}"}, None)
        assert p is not None
        assert p.auth_method == "token"
        assert p.user_id == "tina"
        assert p.token_id == row["id"]
        caps = harness.access.capabilities_for(p, None)
        assert caps == {"mcp.use", "mcp.tool.board"}

    def test_token_revoked_401(self, harness):
        harness.access.upsert_user("tina")
        harness.access.set_user_roles("tina", ["viewer"])
        row, raw = harness.access.mint_token("tina", "t", scopes=["work.read"])
        s, _ = harness.route("GET", "/api/me/capabilities", None,
                             headers={"Authorization": f"Bearer {raw}"})
        assert s == 200
        harness.access.revoke_token(row["id"])
        s2, body2 = harness.route("GET", "/api/me/capabilities", None,
                                  headers={"Authorization": f"Bearer {raw}"})
        assert s2 == 401 and body2["code"] == "token_invalid"

    def test_token_expired_401(self, harness):
        harness.access.upsert_user("tina")
        harness.access.set_user_roles("tina", ["viewer"])
        row, raw = harness.access.mint_token(
            "tina", "old", scopes=["work.read"],
            expires_at="2000-01-01T00:00:00Z")
        p = harness.access.authenticate(
            {"Authorization": f"Bearer {raw}"}, None)
        assert p is None
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                headers={"Authorization": f"Bearer {raw}"})
        assert s == 401 and body["code"] == "token_invalid"

    def test_token_scopes_narrow_owner_caps_never_widen(self, harness):
        harness.access.upsert_user("tina")
        harness.access.set_user_roles("tina", ["contributor"])
        # Owner lacks access.manage -> token asking for it has no capability.
        p = Principal(user_id="tina", auth_method="token",
                      token_scopes=("access.manage",))
        assert harness.access.capabilities_for(p) == set()
        assert harness.access.has(p, "access.manage") is False
        # Wildcard token scope still intersects down to owner caps.
        p_all = Principal(user_id="tina", auth_method="token",
                          token_scopes=("*",))
        caps = harness.access.capabilities_for(p_all)
        assert "work.read" in caps
        assert "access.manage" not in caps
        assert "*" not in caps
        # Org admin wildcard base narrowed by explicit token scope.
        harness.access.upsert_user("root")
        harness.access.set_user_roles("root", ["org_admin"])
        p_root = Principal(user_id="root", auth_method="token",
                           token_scopes=("mcp.tool.board",))
        assert harness.access.capabilities_for(p_root) == {"mcp.tool.board"}

    def test_token_project_binding_limits_access(self, harness):
        harness.access.upsert_user("tina")
        harness.access.set_project_roles("tina", "proj-a", ["contributor"])
        row, raw = harness.access.mint_token(
            "tina", "proj-token", scopes=["work.read"], project_ids=["proj-a"])
        p = harness.access.authenticate(
            {"Authorization": f"Bearer {raw}"}, None)
        assert p is not None
        assert harness.access.has(p, "work.read", "proj-a") is True
        assert harness.access.has(p, "work.read", "proj-b") is False

    def test_mint_token_returns_secret_once_and_stores_hash_only(self, harness):
        harness.access.upsert_user("tina")
        harness.access.set_user_roles("tina", ["viewer"])
        row, raw = harness.access.mint_token("tina", "once", scopes=["work.read"])
        assert raw.startswith("voyage_")
        assert raw not in json.dumps(row)
        assert "token_hash" not in row
        with harness.conn() as c:
            db_row = c.execute("SELECT * FROM api_tokens WHERE id=?",
                               (row["id"],)).fetchone()
        assert db_row["token_hash"] == hashlib.sha256(raw.encode()).hexdigest()
        assert raw not in json.dumps(dict(db_row))
        assert db_row["token_prefix"] in raw
        listed = harness.access.list_tokens()["tokens"]
        assert raw not in json.dumps(listed)
        assert all("token_hash" not in t for t in listed)

    def test_me_tokens_endpoints_and_revoke(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        # admin provisions a contributor
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "carl", "display_name": "Carl"},
                      headers=headers)
        harness.route("PUT", "/api/admin/access/users/carl/roles",
                      {"roles": ["contributor"]}, headers=headers)
        carl = _proxy_headers("carl")
        # scope exceeding owner rejected
        s_bad, bad = harness.route(
            "POST", "/api/me/tokens",
            {"name": "bad", "kind": "api", "scopes": ["access.manage"]},
            headers=carl)
        assert s_bad == 400 and bad["code"] == "scope_exceeds_owner"
        s, created = harness.route(
            "POST", "/api/me/tokens",
            {"name": "mine", "kind": "mcp",
             "scopes": ["mcp.use", "mcp.tool.board"]}, headers=carl)
        assert s == 200 and created["token"].startswith("voyage_")
        tid = created["token_row"]["id"]
        s_list, listed = harness.route("GET", "/api/me/tokens", None,
                                       headers=carl)
        assert s_list == 200
        assert any(t["id"] == tid for t in listed["tokens"])
        assert created["token"] not in json.dumps(listed)
        # token works for its scope
        s_cap, cap_body = harness.route(
            "GET", "/api/me/capabilities", None,
            headers={"Authorization": f"Bearer {created['token']}"})
        assert s_cap == 200
        assert set(cap_body["capabilities_global"]) == {"mcp.use", "mcp.tool.board"}
        # revoke own token
        s_rev, rev = harness.route("DELETE", f"/api/me/tokens/{tid}", {},
                                   headers=carl)
        assert s_rev == 200 and rev["ok"] is True
        s_after, after = harness.route(
            "GET", "/api/me/capabilities", None,
            headers={"Authorization": f"Bearer {created['token']}"})
        assert s_after == 401 and after["code"] == "token_invalid"

    def test_admin_tokens_endpoints(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "bob"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/bob/roles",
                      {"roles": ["contributor"]}, headers=headers)
        s_bad, bad = harness.route(
            "POST", "/api/admin/access/tokens",
            {"owner_user_id": "bob", "name": "bad",
             "scopes": ["access.manage"]}, headers=headers)
        assert s_bad == 400
        s, created = harness.route(
            "POST", "/api/admin/access/tokens",
            {"owner_user_id": "bob", "name": "bob-mcp", "kind": "mcp",
             "scopes": ["mcp.use"]}, headers=headers)
        assert s == 200 and created["token"].startswith("voyage_")
        tid = created["token_row"]["id"]
        s_list, listed = harness.route("GET", "/api/admin/access/tokens", None,
                                       headers=headers)
        assert s_list == 200 and any(t["id"] == tid for t in listed["tokens"])
        s_rev, rev = harness.route(
            "DELETE", f"/api/admin/access/tokens/{tid}", {}, headers=headers)
        assert s_rev == 200
        s_auth, body_auth = harness.route(
            "GET", "/api/me/capabilities", None,
            headers={"Authorization": f"Bearer {created['token']}"})
        assert s_auth == 401


# ---------------------------------------------------------------------------
# 4. Route authorization + legacy compatibility
# ---------------------------------------------------------------------------

class TestAuthorization:
    def test_admin_route_unmapped_forbidden(self, harness, monkeypatch):
        monkeypatch.delenv("VOYAGE_AUTH_MODE", raising=False)
        s, body = harness.route("GET", "/api/admin/access/not-a-route", None)
        assert s == 403
        assert body["code"] == "forbidden_route_unmapped"

    def test_non_admin_cannot_call_access_endpoints_403(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "vera"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/vera/roles",
                      {"roles": ["viewer"]}, headers=headers)
        vera = _proxy_headers("vera")
        for path in ("/api/admin/access/users", "/api/admin/access/roles",
                     "/api/admin/access/tokens", "/api/admin/access/audit",
                     "/api/admin/access/overview"):
            s, body = harness.route("GET", path, None, headers=vera)
            assert s == 403, path
            assert body["code"] == "forbidden"
        # Viewer can still read its own capabilities
        s_me, me = harness.route("GET", "/api/me/capabilities", None,
                                 headers=vera)
        assert s_me == 200 and me["user"]["id"] == "vera"

    def test_post_team_members_requires_access_manage(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "carl"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/carl/roles",
                      {"roles": ["contributor"]}, headers=headers)
        s, body = harness.route(
            "POST", "/api/team/members",
            {"person_id": "mallory", "role": "lead"},
            headers=_proxy_headers("carl"))
        assert s == 403 and body["code"] == "forbidden"
        assert body["capability"] == "access.manage"
        s2, body2 = harness.route(
            "POST", "/api/team/members",
            {"person_id": "mallory", "role": "member"}, headers=headers)
        assert s2 == 200 and body2["ok"] is True

    def test_projects_filtered_by_membership_in_proxy_mode(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "pat"}, headers=headers)
        harness.route(
            "PUT", "/api/admin/access/users/pat/projects/default/roles",
            {"roles": ["viewer"]}, headers=headers)
        s_admin, admin_projects = harness.route("GET", "/api/projects", None,
                                                headers=headers)
        assert s_admin == 200
        assert any(p["id"] == "default" for p in admin_projects["projects"])
        s_pat, pat_projects = harness.route("GET", "/api/projects", None,
                                            headers=_proxy_headers("pat"))
        assert s_pat == 200
        assert all(p["id"] == "default" for p in pat_projects["projects"])

    def test_gate_approve_uses_capability_not_member_role(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        # roster member with legacy 'lead' role but no access capabilities
        with harness.conn() as c:
            db.upsert_member(c, person_id="leadonly", display_name="Lead Only",
                             role="lead")
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "leadonly"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/leadonly/roles",
                      {"roles": ["approver"]}, headers=headers)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "approver"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/approver/roles",
                      {"roles": ["protected_approver"]}, headers=headers)
        # admin (org_admin) dispatches a protected branch -> gate
        s_disp, gate = harness.route(
            "POST", "/api/dispatch",
            {"intent": "promote release", "track_id": "track-coverage",
             "runner": "claude_cli", "branch": "main", "actor": "admin@example.com"},
            headers=headers)
        assert s_disp == 200 and gate["requires_gate"] is True
        task_id = gate["task_id"]
        # legacy lead role alone is not enough: approver lacks protected cap
        s1, b1 = harness.route(
            "POST", "/api/gate/approve",
            {"task_id": task_id, "actor": "leadonly"},
            headers=_proxy_headers("leadonly"))
        assert s1 == 403 and b1["code"] == "rbac_forbidden"
        assert b1.get("capability") == "gate.approve.protected"
        # protected_approver succeeds
        s2, b2 = harness.route(
            "POST", "/api/gate/approve",
            {"task_id": task_id, "actor": "approver"},
            headers=_proxy_headers("approver"))
        assert s2 == 200 and b2["ok"] is True

    def test_legacy_admin_token_still_authorizes_mcp(self, harness, monkeypatch):
        monkeypatch.delenv("VOYAGE_AUTH_MODE", raising=False)
        monkeypatch.setenv("DIRECTOR_MCP_ADMIN_TOKEN", "legacy-tok")
        headers = {"Authorization": "Bearer legacy-tok"}
        s, body = harness.route("GET", "/api/mcp", None, headers=headers)
        assert s == 200 and "board" in body["mcp"]["tools"]
        s2, body2 = harness.route("POST", "/api/mcp", {"tool": "board"},
                                  headers=headers)
        assert s2 == 200 and body2["ok"] is True

    def test_legacy_admin_email_header_still_authorizes(self, harness, monkeypatch):
        monkeypatch.delenv("VOYAGE_AUTH_MODE", raising=False)
        monkeypatch.setenv("DIRECTOR_ADMIN_EMAILS", "admin@example.com")
        headers = {"Cf-Access-Authenticated-User-Email": "admin@example.com"}
        s, body = harness.route("GET", "/api/mcp", None, headers=headers)
        assert s == 200 and body["ok"] is True
        s_bad, _ = harness.route(
            "GET", "/api/mcp", None,
            headers={"Cf-Access-Authenticated-User-Email": "other@example.com"})
        assert s_bad == 403

    def test_me_capabilities_shape_includes_project_map(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "pat"}, headers=headers)
        harness.route(
            "PUT", "/api/admin/access/users/pat/projects/default/roles",
            {"roles": ["viewer"]}, headers=headers)
        harness.route(
            "PUT", "/api/admin/access/users/pat/capabilities",
            {"capability": "cost.manage", "project_id": "", "effect": "allow"},
            headers=headers)
        s, body = harness.route("GET", "/api/me/capabilities", None,
                                headers=_proxy_headers("pat"))
        assert s == 200
        for key in ("user", "auth_mode", "roles_global", "memberships",
                    "capabilities_global", "capabilities_by_project", "tokens"):
            assert key in body
        assert "cost.manage" in body["capabilities_global"]
        assert "work.read" in body["capabilities_by_project"]["default"]
        assert body["memberships"] == [{"project_id": "default",
                                        "roles": ["viewer"]}]


# ---------------------------------------------------------------------------
# 5. Admin endpoints: users, roles, capabilities, matrix, audit
# ---------------------------------------------------------------------------

class TestAdminEndpoints:
    def test_user_role_capability_and_matrix_flow(self, harness, monkeypatch):
        monkeypatch.delenv("VOYAGE_AUTH_MODE", raising=False)
        monkeypatch.delenv("VOYAGE_BOOTSTRAP_ADMIN", raising=False)
        s, created = harness.route(
            "POST", "/api/admin/access/users",
            {"user_id": "dana", "display_name": "Dana",
             "email": "dana@example.com"})
        assert s == 200 and created["user"]["id"] == "dana"
        s_roles, roles = harness.route(
            "PUT", "/api/admin/access/users/dana/roles",
            {"roles": ["viewer"]})
        assert s_roles == 200 and roles["roles"] == ["viewer"]
        s_cap, cap = harness.route(
            "PUT", "/api/admin/access/users/dana/capabilities",
            {"capability": "work.write", "project_id": "", "effect": "allow"})
        assert s_cap == 200 and cap["effect"] == "allow"
        s_mat, mat = harness.route("GET", "/api/admin/access/matrix", None)
        assert s_mat == 200
        assert mat["matrix"]["dana"]["work.read"] is True
        assert mat["matrix"]["dana"]["work.write"] is True
        assert mat["matrix"]["dana"]["access.manage"] is False
        # project-scoped allow shows up only for that project
        harness.route(
            "PUT", "/api/admin/access/users/dana/capabilities",
            {"capability": "daemon.kill", "project_id": "proj-x",
             "effect": "allow"})
        s_px, mat_px = harness.route(
            "GET", "/api/admin/access/matrix?project_id=proj-x", None)
        assert s_px == 200
        assert mat_px["matrix"]["dana"]["daemon.kill"] is True
        s_gl, mat_gl = harness.route("GET", "/api/admin/access/matrix", None)
        assert mat_gl["matrix"]["dana"]["daemon.kill"] is False
        # per-project roles endpoint
        s_pr, pr = harness.route(
            "PUT", "/api/admin/access/users/dana/projects/proj-x/roles",
            {"roles": ["contributor"]})
        assert s_pr == 200 and pr["roles"] == ["contributor"]
        # unknown capability rejected
        s_bad, bad = harness.route(
            "PUT", "/api/admin/access/users/dana/capabilities",
            {"capability": "not.real", "effect": "allow"})
        assert s_bad == 400
        # unknown role rejected
        s_badr, badr = harness.route(
            "PUT", "/api/admin/access/users/dana/roles",
            {"roles": ["ghost-role"]})
        assert s_badr == 400

    def test_role_crud_and_locked_org_admin(self, harness, monkeypatch):
        monkeypatch.delenv("VOYAGE_AUTH_MODE", raising=False)
        monkeypatch.delenv("VOYAGE_BOOTSTRAP_ADMIN", raising=False)
        s, created = harness.route(
            "POST", "/api/admin/access/roles",
            {"id": "custom-auditor", "name": "Auditor",
             "description": "Reads audit", "capabilities": ["audit.read", "work.read"]})
        assert s == 200 and created["role"]["id"] == "custom-auditor"
        s_dup, _ = harness.route(
            "POST", "/api/admin/access/roles",
            {"id": "custom-auditor", "name": "Auditor"})
        assert s_dup == 409
        s_bad, _ = harness.route(
            "POST", "/api/admin/access/roles",
            {"name": "Bad", "capabilities": ["not.real"]})
        assert s_bad == 400
        s_put, put = harness.route(
            "PUT", "/api/admin/access/roles/custom-auditor",
            {"capabilities": ["audit.read"]})
        assert s_put == 200 and put["role"]["capabilities"] == ["audit.read"]
        # assign to user then deletion is blocked
        harness.route("PUT", "/api/admin/access/users/u1/roles",
                      {"roles": ["custom-auditor"]})
        s_del, del_body = harness.route(
            "DELETE", "/api/admin/access/roles/custom-auditor", {})
        assert s_del == 409 and del_body["code"] == "role_assigned"
        harness.route("PUT", "/api/admin/access/users/u1/roles",
                      {"roles": []})
        s_del2, _ = harness.route(
            "DELETE", "/api/admin/access/roles/custom-auditor", {})
        assert s_del2 == 200
        # org_admin is locked
        s_lock, lock_body = harness.route(
            "PUT", "/api/admin/access/roles/org_admin",
            {"capabilities": ["work.read"]})
        assert s_lock == 400
        s_del3, del3 = harness.route(
            "DELETE", "/api/admin/access/roles/org_admin", {})
        assert s_del3 == 409 and del3["code"] == "role_builtin"

    def test_overview_users_roles_endpoints(self, harness, monkeypatch):
        monkeypatch.delenv("VOYAGE_AUTH_MODE", raising=False)
        monkeypatch.delenv("VOYAGE_BOOTSTRAP_ADMIN", raising=False)
        s, ov = harness.route("GET", "/api/admin/access/overview", None)
        assert s == 200
        assert ov["auth_mode"] == "local"
        assert "users_count" in ov and "roles" in ov and "projects" in ov
        s2, users = harness.route("GET", "/api/admin/access/users", None)
        assert s2 == 200 and isinstance(users["users"], list)
        s3, roles = harness.route("GET", "/api/admin/access/roles", None)
        assert s3 == 200 and len(roles["roles"]) >= len(ROLE_PRESETS)

    def test_access_audit_rows_written_on_grant_revoke_deny(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "bob"}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/bob/roles",
                      {"roles": ["viewer"]}, headers=headers)
        harness.route("PUT", "/api/admin/access/users/bob/roles",
                      {"roles": ["contributor"]}, headers=headers)
        harness.route(
            "PUT", "/api/admin/access/users/bob/capabilities",
            {"capability": "work.write", "project_id": "", "effect": "deny"},
            headers=headers)
        # denied route attempt
        s_deny, _ = harness.route("GET", "/api/admin/access/users", None,
                                  headers=_proxy_headers("bob"))
        assert s_deny == 403
        s, audit = harness.route("GET", "/api/admin/access/audit?limit=100",
                                 None, headers=headers)
        assert s == 200
        actions = {r["action"] for r in audit["audit"]}
        for expected in ("bootstrap.grant", "user.create", "role.grant",
                         "role.revoke", "cap.set", "auth.deny"):
            assert expected in actions, expected
        denied = [r for r in audit["audit"] if r["action"] == "auth.deny"]
        assert any(int(r["allowed"]) == 0 for r in denied)
        # filters work
        s_f, filtered = harness.route(
            "GET", "/api/admin/access/audit?action=role.grant&allowed=1",
            None, headers=headers)
        assert s_f == 200
        assert all(r["action"] == "role.grant" and int(r["allowed"]) == 1
                   for r in filtered["audit"])

    def test_project_admin_endpoint_scoped_by_project_id(self, harness, monkeypatch):
        _proxy_env(monkeypatch)
        headers = _admin_bootstrap(harness, monkeypatch)
        harness.route("POST", "/api/admin/access/users",
                      {"user_id": "pm"}, headers=headers)
        harness.route(
            "PUT", "/api/admin/access/users/pm/projects/proj-a/roles",
            {"roles": ["project_admin"]}, headers=headers)
        pm = _proxy_headers("pm")
        s_a, body_a = harness.route(
            "GET", "/api/admin/access/users?project_id=proj-a", None,
            headers=pm)
        assert s_a == 200 and body_a["ok"] is True
        s_b, body_b = harness.route(
            "GET", "/api/admin/access/users?project_id=proj-b", None,
            headers=pm)
        assert s_b == 403 and body_b["code"] == "forbidden"


# ---------------------------------------------------------------------------
# 6. DB migration idempotency + static UI contract
# ---------------------------------------------------------------------------

class TestMigrationAndUI:
    def test_access_migration_idempotent(self, tmp_path):
        path = tmp_path / "mig.db"
        conn = db.connect(path)
        db.init_db(conn)
        db.init_db(conn)
        tables = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for expected in ("users", "roles", "role_capabilities", "user_roles",
                         "project_memberships", "user_capabilities",
                         "api_tokens", "access_audit"):
            assert expected in tables
        conn.close()

    def test_control_center_assets_served_and_route_traversal_rejected(self):
        assert asset_path("control_center.js") is not None
        assert asset_path("control_center.css") is not None
        assert asset_path("../index.html") is None
        assert asset_path("index.html") is None
        assert asset_path("foo/bar.js") is None
        assert asset_path("bad name.js") is None
        assert asset_path("") is None

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/assets/control_center.js")
            resp = conn.getresponse()
            data = resp.read().decode()
            assert resp.status == 200
            assert "loadAccessCenter" in data
            conn.request("GET", "/assets/../index.html")
            resp2 = conn.getresponse()
            resp2.read()
            assert resp2.status == 404
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_ui_contains_access_control_mounts(self):
        html = (ROOT / "director" / "static" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "director" / "static" / "control_center.js").read_text(encoding="utf-8")
        for dom_id in ("cc-btn", "cc-view", "cc-access-users", "cc-access-roles",
                       "cc-access-projects", "cc-access-tokens",
                       "cc-access-daemon", "cc-access-audit",
                       "cc-access-user-drawer"):
            assert f'id="{dom_id}"' in html, dom_id
        assert "Access &amp; Capabilities" in html
        assert "/assets/control_center.js" in html
        assert "/assets/control_center.css" in html
        assert "ME_CAPS" in html and "function can(" in html
        for needle in ("loadAccessCenter", "ccOpenUserDrawer",
                       "Effective permissions preview", "ccSetCapability"):
            assert needle in js, needle

    def test_local_mode_existing_routes_unchanged(self, harness, monkeypatch):
        monkeypatch.delenv("VOYAGE_AUTH_MODE", raising=False)
        monkeypatch.delenv("VOYAGE_BOOTSTRAP_ADMIN", raising=False)
        s, body = harness.route("GET", "/api/tracks", None)
        assert s == 200 and body["tracks"]
        s2, disp = harness.route("POST", "/api/dispatch", {
            "intent": "check access", "track_id": "track-coverage",
            "runner": "claude_cli", "branch": "develop"})
        assert s2 == 200 and disp["ok"] is True
