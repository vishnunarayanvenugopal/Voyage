from director.policy import PolicyGate


def gate(cfg):
    return PolicyGate(cfg["policy"])


def test_caps(cfg):
    g = gate(cfg)
    assert g.check_turns(8).allowed
    assert not g.check_turns(99).allowed
    assert not g.check_retries(50).allowed
    assert not g.check_budget(1e6).allowed
    assert g.check_budget(0.01).allowed


def test_context_ceiling(cfg):
    g = gate(cfg)
    assert cfg["policy"]["context_ceiling_tokens"] == 25000
    assert g.check_context(24999).allowed
    assert not g.check_context(25001).allowed


def test_protected_branch_requires_gate(cfg):
    g = gate(cfg)
    d = g.check_branch("main")
    assert d.allowed and d.requires_gate
    assert g.check_branch("develop").allowed
    assert not g.check_branch("develop").requires_gate


def test_zero_secret_echo(cfg):
    g = gate(cfg)
    assert g.contains_secret("export API_KEY=sk-abc123XYZ")
    assert not g.contains_secret("echo hello world")
    red = g.redact("token=supersecretvalue123")
    assert "supersecretvalue123" not in red and "[REDACTED]" in red


def test_command_gate_blocks_env_leak(cfg):
    g = gate(cfg)
    assert not g.check_command("printenv").allowed
    assert not g.check_command("cat ~/.aws/credentials").allowed
    assert not g.check_command("echo password=hunter2").allowed
    assert g.check_command("git status").allowed


def test_shim_resolution(cfg):
    g = gate(cfg)
    # git shim exists in the configured command-shims dir
    shim = g.shim_for("git status")
    assert shim is None or shim.endswith("/git")


def test_vet_dispatch_composite(cfg):
    g = gate(cfg)
    assert g.vet_dispatch(branch="develop", est_tokens=100, est_cost=0.0).allowed
    assert not g.vet_dispatch(branch="develop", est_tokens=999999, est_cost=0.0).allowed
    assert g.vet_dispatch(branch="main", est_tokens=10, est_cost=0.0).requires_gate
