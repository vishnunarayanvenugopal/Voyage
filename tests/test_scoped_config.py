"""4-layer scoped config: tightening-only validation (L1/L2 can't loosen L0)."""
import pytest
import yaml

from director.config import (
    load_scoped_config, _validate_tightening, _deep_merge)


def test_scoped_merge_produces_harness_shape():
    cfg = load_scoped_config("alice", "proj-alpha")
    for k in ("program", "runners", "policy", "tracks"):
        assert k in cfg
    assert cfg["scope"] == {"person_id": "alice", "project_id": "proj-alpha"}


def test_l1_tightens_caps_below_l0():
    cfg = load_scoped_config("alice", "proj-alpha")
    # L0 baseline is 25000 / 10.0; proj-alpha tightens to 15000 / 5.0
    assert cfg["policy"]["context_ceiling_tokens"] == 15000
    assert cfg["policy"]["max_budget_usd_per_task"] == 5.0


def test_l1_cannot_loosen_numeric_cap():
    base = {"context_ceiling_tokens": 25000}
    with pytest.raises(ValueError, match="loosen"):
        _validate_tightening(base, {"context_ceiling_tokens": 40000}, "L1")
    # equal / tighter is fine
    _validate_tightening(base, {"context_ceiling_tokens": 25000}, "L1")
    _validate_tightening(base, {"context_ceiling_tokens": 10000}, "L1")


def test_l1_cannot_widen_allowed_branches():
    base = {"allowed_branches": ["develop", "staging"]}
    with pytest.raises(ValueError, match="allowed_branches"):
        _validate_tightening(base, {"allowed_branches": ["develop", "main"]}, "L1")
    _validate_tightening(base, {"allowed_branches": ["develop"]}, "L1")


def test_l2_prefs_cannot_loosen(tmp_path):
    home = tmp_path
    pdir = home / "alice"
    pdir.mkdir()
    (pdir / "prefs.yaml").write_text(
        yaml.safe_dump({"policy": {"max_budget_usd_per_task": 999.0}}))
    with pytest.raises(ValueError, match="L2"):
        load_scoped_config("alice", "proj-alpha", home=home)


def test_l2_prefs_tighten_applies(tmp_path):
    home = tmp_path
    pdir = home / "alice"
    pdir.mkdir()
    (pdir / "prefs.yaml").write_text(
        yaml.safe_dump({"policy": {"context_ceiling_tokens": 9000}}))
    cfg = load_scoped_config("alice", "proj-alpha", home=home)
    assert cfg["policy"]["context_ceiling_tokens"] == 9000


def test_l0_safety_patterns_always_preserved():
    # even though proj-alpha defines no secret_patterns, L0's survive the merge
    cfg = load_scoped_config("alice", "proj-alpha")
    pats = cfg["policy"]["secret_patterns"]
    assert any("keychain://director" in p for p in pats)
    assert cfg["policy"]["blocked_command_patterns"]


def test_deep_merge_is_recursive():
    out = _deep_merge({"a": {"x": 1, "y": 2}}, {"a": {"y": 9}})
    assert out == {"a": {"x": 1, "y": 9}}
