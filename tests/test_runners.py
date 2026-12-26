import asyncio

import pytest

from director.policy import PolicyGate
from director.runners import RunnerRegistry, Handoff, MAX_HANDOFF_LINES


def reg(cfg):
    return RunnerRegistry(cfg["runners"], policy_gate=PolicyGate(cfg["policy"]))


def test_registry_loads_enabled_runners(cfg):
    r = reg(cfg)
    assert set(r.ids()) == {"claude_cli", "helix_v1", "aihub", "bash", "opencode"}
    assert all("label" in x and "type" in x for x in r.catalog())


def test_unknown_runner_raises(cfg):
    with pytest.raises(KeyError):
        reg(cfg).get("nope")


def test_unknown_type_rejected(cfg):
    bad = {"runners": [{"id": "x", "label": "X", "type": "warpdrive"}]}
    with pytest.raises(ValueError):
        RunnerRegistry(bad["runners"])


def test_llm_runner_dry_run_handoff(cfg):
    h = reg(cfg).get("claude_cli").run(intent="do a thing", track="t", sub_track="s")
    assert isinstance(h, Handoff)
    assert h.status == "awaiting_ack"
    assert h.cost_usd == 0.0
    assert len(h.summary.splitlines()) <= MAX_HANDOFF_LINES


def test_handoff_clamped_to_30_lines():
    big = "\n".join(f"line {i}" for i in range(100))
    h = Handoff(runner="x", status="done", summary=big, whats_done="", whats_next="").clamp()
    assert len(h.summary.splitlines()) <= MAX_HANDOFF_LINES


def test_bash_runner_blocks_secret_command(cfg):
    h = reg(cfg).get("bash").run(intent="printenv", track="t", sub_track="s")
    assert h.status == "blocked"
    assert "BLOCKED" in h.summary


def test_bash_runner_allows_safe_command(cfg):
    h = reg(cfg).get("bash").run(intent="git status", track="t", sub_track="s")
    assert h.status == "awaiting_ack"


def test_openai_runner_marks_unconfigured(cfg):
    # helix_v1 requires env vars not set in test env -> dry-run style plan
    h = reg(cfg).get("helix_v1").run(intent="x", track="t", sub_track="s", dry_run=False)
    assert h.status == "awaiting_ack"
    assert "not configured" in h.summary


def test_opencode_cli_dry_run_handoff(cfg):
    r = reg(cfg).get("opencode")
    assert r.spec["type"] == "opencode_cli"
    h = r.run(intent="do a thing", track="t", sub_track="s")
    assert isinstance(h, Handoff)
    assert h.status == "awaiting_ack"
    assert "dry-run" in h.summary
    assert h.model == "vendor/vendor/coder"
    assert len(h.summary.splitlines()) <= MAX_HANDOFF_LINES


def test_cli_runner_builds_argv_from_spec(cfg, monkeypatch):
    import director.runners as runners_mod
    captured = []

    class _FakeProc:
        def __init__(self):
            self.returncode = 0
            self.stdout = asyncio.StreamReader()
            self.stdout.feed_data(b'{"type":"text","text":"done"}\n')
            self.stdout.feed_eof()
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()

        async def wait(self):
            return self.returncode

    async def fake_exec(*argv, **kw):
        captured.append(argv)
        return _FakeProc()

    monkeypatch.setattr(runners_mod.asyncio, "create_subprocess_exec", fake_exec)
    spec = {
        "id": "custom_cli", "label": "Custom CLI", "type": "opencode_cli",
        "bin": "fake-bin-xyz", "cost_category": "llm", "enabled": True,
        "run_flags": ["run", "-m", "{model}", "--format", "json"],
        "models": {"primary": "vendor/model-7"}, "default_model": "primary",
    }
    runner = runners_mod.CLIRunner(spec=spec)
    h = asyncio.run(runner.run_live(intent="hello", track="t", sub_track="s",
                                    model_alias=None, sink=None))
    assert captured, "expected subprocess spawn"
    argv = captured[0]
    assert argv[0] == "fake-bin-xyz"
    assert "vendor/model-7" in argv
    assert argv[1:4] == ("run", "-m", "vendor/model-7")
    assert h.status == "done"
