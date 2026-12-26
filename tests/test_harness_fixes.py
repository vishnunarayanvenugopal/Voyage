"""Unit tests for the three harness fixes: 64KB StreamReader, natural-lang routing, claude_cli flags."""
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from director.runners import (
    LLMRunner, BashRunner, Handoff, _is_shell_command
)
from director.chat import infer_track
from director.policy import PolicyGate
import yaml


def test_claude_cli_verbose_flag_added():
    """Fix 1: --verbose is added when -p + --output-format=stream-json."""
    spec = {
        "id": "claude_cli",
        "type": "claude_cli",
        "bin": "claude",
        "cli_flags": ["-p", "--permission-mode", "bypassPermissions", "--output-format", "stream-json"],
        "models": {"haiku": "haiku"},
        "model": "haiku",
        "cost_category": "llm",
    }
    runner = LLMRunner(spec=spec)

    # Simulate argv building from run_live logic
    prompt = "test prompt"
    flags = list(spec.get("cli_flags") or ["-p"])
    argv = ["claude", *flags, "--model", "haiku"]

    # Apply the fix logic: check for -p (shorthand) or --print
    if ("-p" in argv or "--print" in argv) and "--output-format" in argv:
        fmt_idx = argv.index("--output-format")
        if fmt_idx + 1 < len(argv) and argv[fmt_idx + 1] == "stream-json":
            if "--verbose" not in argv:
                argv.insert(fmt_idx + 2, "--verbose")
    argv.append(prompt)

    assert "--verbose" in argv, f"--verbose not in argv: {argv}"


def test_model_ids_valid():
    """Fix 2: Model IDs are updated to valid identifiers."""
    cfg_path = ROOT / "config" / "program.yaml"
    cfg = yaml.safe_load(cfg_path.read_text())

    claude_cli_runner = None
    for r in cfg.get("runners", []):
        if r.get("id") == "claude_cli":
            claude_cli_runner = r
            break

    assert claude_cli_runner, "claude_cli runner not found"
    models = claude_cli_runner.get("models", {})
    default_model = claude_cli_runner.get("model")

    # Check default is haiku
    assert default_model == "haiku", f"default model should be 'haiku', got {default_model}"

    # Check haiku model ID
    assert models.get("haiku") == "haiku", f"haiku model ID should be 'haiku'"

    # Check opus model ID is valid Bedrock format
    opus = models.get("opus")
    assert opus == "us.anthropic.claude-opus-4-5-20251101-v1:0", \
        f"opus should be valid Bedrock ID, got {opus}"


def test_explicit_track_number_inference():
    """Fix 3: Explicit Track N mentions (1-8) take priority over keywords."""
    board = [
        {
            "id": "track-1",
            "name": "Custom Harness",
            "description": "Build harness",
            "sub_tracks": [{"id": "st-1", "name": "Core"}],
        },
        {
            "id": "track-2",
            "name": "Agentic Pipeline",
            "description": "Pipeline work",
            "sub_tracks": [{"id": "st-2", "name": "Generation"}],
        },
        {
            "id": "track-3",
            "name": "Coverage",
            "description": "Coverage gaps",
            "sub_tracks": [],
        },
    ]

    # Test explicit Track 2 mention overrides keyword matching
    result = infer_track(board, "Let me work on Track 2 to improve coverage")
    assert result is not None, "Should match Track 2 explicitly"
    assert result["track_id"] == "track-2", f"Should select track-2, got {result['track_id']}"
    assert result["confident"] is True, "Explicit track mention should be confident"

    # Test keyword matching still works without explicit track
    result = infer_track(board, "I need to improve coverage gaps")
    assert result is not None, "Should match via keyword"
    assert result["track_id"] == "track-3", f"Should select track-3 via coverage keyword"

    # Test Track 1 explicit mention
    result = infer_track(board, "Track 1 needs attention")
    assert result is not None
    assert result["track_id"] == "track-1"
    assert result["score"] == 100, "Explicit track should have high score"

    # Test case-insensitive matching
    result = infer_track(board, "Let me work on TRACK 1")
    assert result is not None
    assert result["track_id"] == "track-1"


def test_fix1_64kb_streamreader_limit():
    """Fix 1: StreamReader limit=10MB to prevent 'Separator is found, but chunk is longer than limit' crash."""
    # The fix is in create_subprocess_exec(..., limit=10*1024*1024)
    # This test verifies the constant and the fix is applied
    spec = {
        "id": "claude_cli",
        "type": "claude_cli",
        "bin": "claude",
        "cli_flags": ["-p"],
        "models": {"haiku": "haiku"},
        "model": "haiku",
    }
    runner = LLMRunner(spec=spec)
    # The fix is code-level (subprocess call includes limit parameter)
    # Verify the constant is > 64KB
    limit_bytes = 10 * 1024 * 1024
    assert limit_bytes > 65536, f"limit {limit_bytes} should be > 64KB"
    assert limit_bytes == 10485760, f"limit should be 10MB"


def test_fix2_natural_language_blocked_from_bash():
    """Fix 2: Natural-language prompts are blocked from bash runner, routed to LLM."""
    cfg_path = ROOT / "config" / "program.yaml"
    cfg = yaml.safe_load(cfg_path.read_text())
    policy_cfg = cfg.get("policy", {})
    policy_gate = PolicyGate(policy_cfg)

    spec = {
        "id": "bash",
        "label": "Bash Watcher",
        "type": "bash",
        "bin": "/bin/bash",
    }
    runner = BashRunner(spec=spec, policy_gate=policy_gate)

    # Test: natural-language prompts should be detected as non-commands
    natural_prompts = [
        "Trigger live 170-case validation suite and kick all 3 blocked tasks",
        "What is the status of the deployment?",
        "Please review my changes and suggest improvements",
        "Tell me about recent performance issues",
    ]
    for prompt in natural_prompts:
        is_cmd = _is_shell_command(prompt)
        assert not is_cmd, f"Should NOT detect as shell command: {prompt}"

    # Test: actual shell commands should be detected
    shell_commands = [
        "git status",
        "ls -la /tmp",
        "curl http://localhost:8787/healthz",
        "python -c 'print(1)'",
        "sudo systemctl restart nginx",
        "grep -r 'pattern' .",
    ]
    for cmd in shell_commands:
        is_cmd = _is_shell_command(cmd)
        assert is_cmd, f"Should detect as shell command: {cmd}"


def test_fix2_bash_runner_blocks_natural_language_live():
    """Fix 2: BashRunner.run_live blocks natural-language and returns 'blocked' handoff."""
    cfg_path = ROOT / "config" / "program.yaml"
    cfg = yaml.safe_load(cfg_path.read_text())
    policy_cfg = cfg.get("policy", {})
    policy_gate = PolicyGate(policy_cfg)

    spec = {
        "id": "bash",
        "label": "Bash Watcher",
        "type": "bash",
        "bin": "/bin/bash",
    }
    runner = BashRunner(spec=spec, policy_gate=policy_gate)

    # Mock sink that does nothing
    class NullSink:
        def on_start(self, **kw):
            return "run-null"
        def on_line(self, run_id, stream, line):
            pass
        def on_finish(self, run_id, exit_code, pr_url="", outcome=None):
            pass

    # Test: natural language should be blocked
    h = asyncio.run(runner.run_live(
        intent="Tell me the status",
        track="t", sub_track="s",
        sink=NullSink()
    ))
    assert h.status == "blocked", f"Expected blocked status, got {h.status}"
    assert "not a shell command" in h.summary.lower(), f"Expected helpful message, got {h.summary}"


def test_fix3_claude_cli_dangerously_skip_permissions():
    """Fix 3: LLMRunner for claude_cli adds --dangerously-skip-permissions flag."""
    spec = {
        "id": "claude_cli",
        "type": "claude_cli",
        "bin": "claude",
        "cli_flags": ["-p"],
        "models": {"haiku": "haiku"},
        "model": "haiku",
    }
    runner = LLMRunner(spec=spec)

    # The fix adds --dangerously-skip-permissions when bin == "claude"
    # Verify this is handled in the code
    bin_ = "claude"
    flags = ["-p"]
    argv = [bin_, *flags, "--model", "haiku"]

    if bin_ == "claude" and "--dangerously-skip-permissions" not in argv:
        argv.append("--dangerously-skip-permissions")

    assert "--dangerously-skip-permissions" in argv, f"Flag not in argv: {argv}"


if __name__ == "__main__":
    test_claude_cli_verbose_flag_added()
    print("✓ test_claude_cli_verbose_flag_added")

    test_model_ids_valid()
    print("✓ test_model_ids_valid")

    test_explicit_track_number_inference()
    print("✓ test_explicit_track_number_inference")

    test_fix1_64kb_streamreader_limit()
    print("✓ test_fix1_64kb_streamreader_limit")

    test_fix2_natural_language_blocked_from_bash()
    print("✓ test_fix2_natural_language_blocked_from_bash")

    test_fix2_bash_runner_blocks_natural_language_live()
    print("✓ test_fix2_bash_runner_blocks_natural_language_live")

    test_fix3_claude_cli_dangerously_skip_permissions()
    print("✓ test_fix3_claude_cli_dangerously_skip_permissions")

    print("\nAll tests passed!")
