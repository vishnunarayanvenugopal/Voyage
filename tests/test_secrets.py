"""Keychain-reference-only resolver: fail-closed + scope-bound + never echoed."""
import pytest

from director.secrets import (
    resolve_cred, parse_cred_ref, SecretStr, CredError, _env_name)
from director.policy import PolicyGate


REF = "keychain://director/alice/proj-alpha/openai"


def test_parse_cred_ref():
    assert parse_cred_ref(REF) == ("alice", "proj-alpha", "openai")
    assert parse_cred_ref("not-a-ref") is None
    assert parse_cred_ref("keychain://director/alice/openai") is None


def test_env_fallback_resolves():
    env = {_env_name("alice", "proj-alpha", "openai"): "s3cr3t-value"}
    sec = resolve_cred(REF, person_id="alice", project_id="proj-alpha", env=env)
    assert isinstance(sec, SecretStr)
    assert sec.reveal() == "s3cr3t-value"


def test_secret_never_echoed():
    sec = SecretStr("s3cr3t-value")
    assert "s3cr3t-value" not in repr(sec)
    assert "s3cr3t-value" not in str(sec)
    assert "[REDACTED]" in repr(sec)


def test_malformed_ref_fails_closed():
    with pytest.raises(CredError, match="malformed"):
        resolve_cred("http://evil", person_id="alice", project_id="proj-alpha", env={})


def test_out_of_scope_ref_fails_closed():
    env = {_env_name("alice", "proj-alpha", "openai"): "x"}
    with pytest.raises(CredError, match="scope"):
        resolve_cred(REF, person_id="bob", project_id="proj-beta", env=env)


def test_unresolved_ref_fails_closed():
    with pytest.raises(CredError, match="fail-closed"):
        resolve_cred(REF, person_id="alice", project_id="proj-alpha", env={})


def test_policy_check_cred_scope():
    g = PolicyGate({}, person_id="alice", project_id="proj-alpha")
    assert g.check_cred_scope(REF).allowed
    assert not g.check_cred_scope(
        "keychain://director/bob/proj-beta/openai").allowed
    assert not g.check_cred_scope("garbage").allowed


def test_cred_ref_matches_secret_pattern():
    # L0 secret_patterns catch the ref so it is redacted from LLM-facing text.
    from director.config import load_scoped_config
    cfg = load_scoped_config("alice", "proj-alpha")
    g = PolicyGate(cfg["policy"], person_id="alice", project_id="proj-alpha")
    assert g.contains_secret(f"use {REF} for auth")
    assert "[REDACTED]" in g.redact(f"use {REF} for auth")
