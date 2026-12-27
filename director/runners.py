"""Pluggable worker runners. Model-agnostic: backends are drop-in by `type`.

Each runner returns a schema-validated Handoff (<=30 lines) + cost estimate.
Dry-run execution is fully offline (no network, no secret reads). Live
execution (`run_live`) spawns a real subprocess, streams stdout/stderr line by
line into a TelemetrySink, detects phases and returns a clamped Handoff.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import signal
import time
from dataclasses import dataclass
from typing import Protocol

_REAL_CREATE_SUBPROCESS_EXEC = asyncio.create_subprocess_exec


def _hermetic_live_blocked() -> bool:
    """Block real OS LLM/CLI worker spawns under pytest / CAPTAIN_DISABLE_LIVE unless mocked.

    Prevents unit tests (and nested worker pytest runs) from ever spawning real
    coding-agent CLI processes or fork-bombing `/tmp/wt-shadow-run-*`.
    """
    if asyncio.create_subprocess_exec is not _REAL_CREATE_SUBPROCESS_EXEC:
        return False
    return bool(
        os.environ.get("CAPTAIN_DISABLE_LIVE")
        or os.environ.get("PYTEST_CURRENT_TEST")
    )


async def _spawn_isolated(*argv, **kwargs):
    """Spawn subprocess in its own session/process-group when using real OS exec."""
    if asyncio.create_subprocess_exec is _REAL_CREATE_SUBPROCESS_EXEC:
        kwargs.setdefault("start_new_session", True)
    return await asyncio.create_subprocess_exec(*argv, **kwargs)


def _reap_process_tree(proc) -> None:
    """Ensure any detached child daemons in the worker PGID die on exit."""
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 1:
        return
    try:
        pgid = os.getpgid(pid)
        if pgid == pid:
            os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass

MAX_HANDOFF_LINES = 30

# Keys that must NEVER appear in a handoff summary surfaced to the UI.
_STREAM_JSON_SKIP_KEYS = frozenset({
    "sessionID", "session_id", "id", "requestID", "request_id",
    "step_start", "step_finish", "tool_use", "tool_result",
    "type", "kind", "event", "part",
})
_STREAM_JSON_NOISE_TYPES = frozenset({
    "step_start", "step_finish", "tool_use", "tool_result",
    "system", "sessionID",
})


def _extract_human_summary(raw_log: str) -> str:
    """Convert stream-JSON stdout to human-readable summary with tool-call stats.

    Handles both NDJSON (one JSON object per line) and plain-text logs.
    Returns compact text: assistant text, tool count stat, never raw JSON.
    """
    if not raw_log:
        return ""
    text_parts: list[str] = []
    tool_count = 0
    plain_lines: list[str] = []
    duration_s: float | None = None

    for line in raw_log.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                plain_lines.append(line)
                continue
            msg_type = str(obj.get("type") or obj.get("kind") or "")
            if msg_type in _STREAM_JSON_NOISE_TYPES:
                # count tool calls, skip noise
                if msg_type in ("tool_use",):
                    tool_count += 1
                continue
            # Count tool_use from nested parts
            if isinstance(obj.get("content"), list):
                for part in obj["content"]:
                    if isinstance(part, dict) and part.get("type") == "tool_use":
                        tool_count += 1
            # Extract assistant/result text
            for key in ("text", "message", "result", "output", "summary", "content"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    text_parts.append(val.strip())
                    break
            # Capture duration if present
            dur = obj.get("duration_ms") or obj.get("duration")
            if dur is not None:
                try:
                    duration_s = float(dur) / 1000.0 if float(dur) > 1000 else float(dur)
                except (TypeError, ValueError):
                    pass
        else:
            plain_lines.append(line)

    if text_parts:
        body = "\n".join(text_parts[-10:])  # last 10 assistant turns
    elif plain_lines:
        body = "\n".join(plain_lines[-20:])
    else:
        body = ""

    stat_parts: list[str] = []
    if duration_s is not None and duration_s > 0:
        stat_parts.append(f"{round(duration_s)}s")
    if tool_count > 0:
        stat_parts.append(f"{tool_count} tool call{'s' if tool_count != 1 else ''}")
    if stat_parts:
        stat = "Completed in " + " · ".join(stat_parts)
        return (body + "\n" + stat).strip() if body else stat
    return body


@dataclass
class Handoff:
    runner: str
    status: str            # done | blocked | awaiting_ack
    summary: str           # <=30 lines
    whats_done: str
    whats_next: str
    cost_usd: float = 0.0
    model: str = ""
    category: str = "compute"
    requires_gate: bool = False

    def clamp(self) -> "Handoff":
        lines = (self.summary or "").splitlines()
        if len(lines) > MAX_HANDOFF_LINES:
            lines = lines[:MAX_HANDOFF_LINES - 1] + ["… [handoff truncated to 30 lines]"]
            self.summary = "\n".join(lines)
        return self

    def verify_not_stub(self, intent: str = "") -> str | None:
        """Detect fake/stub successes. Return diagnostic if suspect, None if valid."""
        if self.status == "blocked":
            return None
        summary_low = (self.summary or "").lower()
        done_low = (self.whats_done or "").lower()
        blob = f"{summary_low}\n{done_low}"
        if "dry_run" in blob or "dry run" in blob:
            return "FAKE_SUCCESS_OR_STUB: contains dry_run marker"
        if "planned work for:" in blob:
            return "FAKE_SUCCESS_OR_STUB: contains 'Planned work for:' stub marker"
        if "nothing executed" in blob or "no live" in blob:
            return "FAKE_SUCCESS_OR_STUB: nothing executed in live mode"
        if "unconfigured" in blob or "not configured" in blob:
            return "FAKE_SUCCESS_OR_STUB: runner not configured for live execution"
        if "awaiting_ack" in blob:
            return "FAKE_SUCCESS_OR_STUB: status is awaiting_ack not done"
        if intent:
            for m in re.finditer(r'(/[^\s\'"]+HANDOFF[^\s\'",]*\.md)', intent, re.IGNORECASE):
                path = m.group(1)
                if not os.path.exists(path) or os.path.getsize(path) == 0:
                    return f"MISSING_DELIVERABLE: expected output {path} not found or empty"
        return None


@dataclass
class RunHandle:
    run_id: str
    proc: object = None
    task: object = None


class TelemetrySink(Protocol):
    def on_start(self, **kwargs) -> str: ...
    def on_line(self, run_id: str, stream: str, line: str) -> None: ...
    def on_phase(self, run_id: str, phase: str) -> None: ...
    def on_finish(self, run_id: str, exit_code: int, pr_url: str = "",
                  outcome: str | None = None) -> None: ...


class _NullSink:
    def on_start(self, **kwargs) -> str:
        return "run-null"

    def on_line(self, run_id, stream, line) -> None:
        pass

    def on_phase(self, run_id, phase) -> None:
        pass

    def on_finish(self, run_id, exit_code, pr_url="", outcome=None) -> None:
        pass


_PHASE_HINTS = (
    ("planning", "plan"), ("plan", "plan"), ("analy", "plan"),
    ("implement", "implement"), ("building", "implement"), ("editing", "implement"),
    ("pytest", "test"), ("test", "test"), ("checking", "test"),
    ("review", "review"),
    ("verify", "verify"),
    ("complete", "done"), ("finished", "done"), ("done", "done"),
)

_PR_RE = re.compile(r"https?://\S+/(?:pull|merge_requests|pr)/\d+")


def _detect_phase(line: str) -> str | None:
    low = (line or "").lower()
    for needle, phase in _PHASE_HINTS:
        if needle in low:
            return phase
    return None


def _scrape_pr(log_text: str) -> str:
    m = _PR_RE.search(log_text or "")
    return m.group(0) if m else ""


def _is_shell_command(intent: str) -> bool:
    """Detect if intent is a shell command or natural-language prompt."""
    intent = (intent or "").strip()
    if not intent:
        return False
    shell_starts = ("bash", "sh", "zsh", "sudo", "cat", "ls", "cd", "find", "grep",
                    "git", "npm", "python", "pip", "make", "echo", "curl", "wget",
                    "docker", "helm", "kubectl", "aws", "gcloud", "az")
    if any(intent.lower().startswith(x) for x in shell_starts):
        return True
    if any(c in intent for c in ("|", "&", ">", "<", ";", "&&", "||")):
        return True
    if re.match(r'^[/~.]', intent):
        return True
    return False


def _resolve_model(spec: dict, alias=None) -> tuple[str, str]:
    models = spec.get("models") or {}
    if alias and isinstance(alias, str) and alias in models:
        return alias, models[alias]
    if alias and isinstance(alias, str) and models:
        return alias, alias
    default_alias = spec.get("default_model")
    if default_alias and default_alias in models:
        return default_alias, models[default_alias]
    if spec.get("model"):
        for k, v in models.items():
            if v == spec["model"]:
                return k, v
        return default_alias or "default", spec["model"]
    if models:
        k = next(iter(models))
        return k, models[k]
    return alias or "default", alias or "default"


def _worker_prompt(intent, track, sub_track, branch, namespace) -> str:
    return (f"Intent: {intent}\nTrack: {track}\nSub-track: {sub_track or '-'}\n"
            f"Branch: {branch or '-'}\nNamespace: {namespace or '-'}\n"
            "Respond concisely and finish with a short handoff summary.")


_SONNET_KEYWORDS = frozenset({
    "fable", "sonnet", "audit", "architecture", "deep scan", "deep_scan",
    "plan", "planning", "architect",
})


def _pick_model_alias(intent: str, spec: dict, model_alias: str | None) -> str | None:
    """Auto-select sonnet tier for heavy tasks; haiku for routine; else use given alias."""
    if model_alias:
        return model_alias
    low = (intent or "").lower()
    models = spec.get("models") or {}
    if any(kw in low for kw in _SONNET_KEYWORDS):
        if "sonnet" in models:
            return "sonnet"
    return None


async def _stream_process(proc, sink, run_id, initial_phase="starting"):
    """Read stdout + stderr concurrently line-by-line; feed sink + phases."""
    log_lines: list[str] = []
    current_phase = initial_phase

    async def pump(stream, name):
        nonlocal current_phase
        while True:
            raw = await stream.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            log_lines.append(line)
            sink.on_line(run_id, name, line)
            phase = _detect_phase(line)
            if phase and phase != current_phase:
                current_phase = phase
                sink.on_phase(run_id, phase)

    tasks = [asyncio.create_task(pump(proc.stdout, "stdout")),
             asyncio.create_task(pump(proc.stderr, "stderr"))]
    try:
        await asyncio.gather(*tasks)
        await proc.wait()
    except asyncio.CancelledError:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
        _reap_process_tree(proc)
        raise
    finally:
        _reap_process_tree(proc)
    return proc.returncode, "\n".join(log_lines[-200:])


@dataclass
class Runner:
    spec: dict
    policy_gate: object = None

    @property
    def id(self) -> str:
        return self.spec["id"]

    @property
    def label(self) -> str:
        return self.spec["label"]

    def run(self, *, intent: str, track: str, sub_track: str,
            dry_run: bool = True) -> Handoff:
        raise NotImplementedError

    async def run_live(self, *, intent, track, sub_track, model_alias=None,
                       sink=None, approval_reason="", branch="",
                       namespace="") -> Handoff:
        raise NotImplementedError

    def _build_env(self, approval_reason: str = "") -> dict:
        env = dict(os.environ)
        for k, v in (self.spec.get("env") or {}).items():
            env[str(k)] = str(v)
        if approval_reason and self.policy_gate is not None:
            names = ((getattr(self.policy_gate, "p", None) or {})
                     .get("approval_env") or {})
            for name in names.values():
                env[str(name)] = str(approval_reason)
        return env

    def _live_handoff(self, *, model: str, exit_code: int, log_tail: str,
                      whats_done: str) -> Handoff:
        status = "done" if exit_code == 0 else "blocked"
        human = _extract_human_summary(log_tail or "")
        prefix = f"[{self.label}] exit={exit_code} model={model}"
        summary = (f"{prefix}\n{human}".strip() if human else prefix)
        return Handoff(
            runner=self.id, status=status, summary=summary,
            whats_done=whats_done,
            whats_next=("Review handoff and ACK." if status == "done"
                        else "Inspect the run log and retry/reroute."),
            cost_usd=0.0, model=model,
            category=self.spec.get("cost_category", "llm"),
        ).clamp()


class LLMRunner(Runner):
    """CLI or OpenAI-compatible /v1 backends (labels come from config). Dry-run default."""

    def run(self, *, intent, track, sub_track, dry_run=True):
        model = self.spec.get("model", "default")
        if dry_run or not self._configured():
            reason = "dry-run" if dry_run else "backend not configured"
            summary = (
                f"[{self.label}] dispatched ({reason}).\n"
                f"Track: {track} / {sub_track}\n"
                f"Intent: {intent}\n"
                f"Planned: decompose intent -> run via {model} -> capture result.\n"
                f"No live backend call made; zero secrets read."
            )
            return Handoff(
                runner=self.id, status="awaiting_ack", summary=summary,
                whats_done=f"Planned work for: {intent[:80]}",
                whats_next="Approve to execute live, or ACK the plan.",
                cost_usd=0.0, model=model,
                category=self.spec.get("cost_category", "llm"),
            ).clamp()
        # Live path intentionally unimplemented in MVP (keeps harness safe/offline).
        raise NotImplementedError("live LLM execution not enabled in MVP")

    def _configured(self) -> bool:
        if self.spec.get("type") == "claude_cli":
            return True
        for env_key in ("base_url_env", "api_key_env"):
            name = self.spec.get(env_key)
            if name and not os.environ.get(name):
                return False
        return True

    async def run_live(self, *, intent, track, sub_track, model_alias=None,
                       sink=None, approval_reason="", branch="",
                       namespace="") -> Handoff:
        sink = sink or _NullSink()
        if not self._configured():
            model = self.spec.get("model", "default")
            summary = (f"[{self.label}] live backend not configured; nothing executed.\n"
                       f"Intent: {intent}")
            return Handoff(
                runner=self.id, status="awaiting_ack", summary=summary,
                whats_done="No live backend call made (unconfigured).",
                whats_next="Configure backend credentials or use dry-run.",
                model=model, category=self.spec.get("cost_category", "llm"),
            ).clamp()

        effective_alias = _pick_model_alias(intent, self.spec, model_alias)
        _alias, model = _resolve_model(self.spec, effective_alias)
        run_id = sink.on_start(runner_id=self.id, model=model, track_id=track,
                               sub_track_id=sub_track or "",
                               task_title=intent[:80])
        if _hermetic_live_blocked():
            msg = f"[{self.label}] hermetic test mode (no real subprocess spawned)"
            sink.on_line(run_id, "stdout", msg)
            sink.on_finish(run_id, 0, pr_url="", outcome="done")
            return self._live_handoff(
                model=model, exit_code=0, log_tail=msg,
                whats_done=f"Simulated {self.label} for: {intent[:80]}")
        prompt = _worker_prompt(intent, track, sub_track, branch, namespace)
        bin_ = self.spec.get("bin") or "claude"
        flags = list(self.spec.get("cli_flags") or ["-p"])
        argv = [bin_, *flags, "--model", model]
        if bin_ == "claude" and "--dangerously-skip-permissions" not in argv:
            argv.append("--dangerously-skip-permissions")
        if ("-p" in argv or "--print" in argv) and "--output-format" in argv:
            fmt_idx = argv.index("--output-format")
            if fmt_idx + 1 < len(argv) and argv[fmt_idx + 1] == "stream-json":
                if "--verbose" not in argv:
                    argv.insert(fmt_idx + 2, "--verbose")
        argv.append(prompt)
        env = self._build_env(approval_reason)
        cwd = self.spec.get("cwd", "/tmp")
        t0 = time.monotonic()
        try:
            proc = await _spawn_isolated(
                *argv, env=env, cwd=cwd,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=10 * 1024 * 1024)
            if hasattr(sink, "attach_handle"):
                sink.attach_handle(run_id, RunHandle(
                    run_id=run_id, proc=proc, task=asyncio.current_task()))
            exit_code, tail = await _stream_process(proc, sink, run_id)
        except asyncio.CancelledError:
            try:
                sink.on_finish(run_id, -1, pr_url="", outcome="killed")
            except Exception:
                pass
            raise
        except Exception as e:  # spawn failure -> record finish, return blocked handoff
            sink.on_line(run_id, "stderr", f"spawn error: {e}")
            sink.on_finish(run_id, -1, pr_url="", outcome="failed")
            return self._live_handoff(
                model=model, exit_code=-1, log_tail=f"spawn error: {e}",
                whats_done=f"Live run failed to start for: {intent[:80]}")
        pr_url = _scrape_pr(tail)
        outcome = "done" if exit_code == 0 else "failed"
        sink.on_finish(run_id, exit_code, pr_url=pr_url, outcome=outcome)
        return self._live_handoff(
            model=model, exit_code=exit_code, log_tail=tail,
            whats_done=f"Ran {self.label} live for: {intent[:80]} "
                       f"({round(time.monotonic() - t0, 2)}s)")


class CLIRunner(Runner):
    """Generic CLI runner (type from config). argv built entirely from spec data."""

    def run(self, *, intent, track, sub_track, dry_run=True):
        alias, model = _resolve_model(self.spec, None)
        if dry_run or not self.spec.get("bin"):
            reason = "dry-run" if dry_run else "binary not configured"
            summary = (
                f"[{self.label}] dispatched ({reason}).\n"
                f"Track: {track} / {sub_track}\n"
                f"Intent: {intent}\n"
                f"Planned: run CLI via model {model} -> capture result.\n"
                f"No live backend call made; zero secrets read."
            )
            return Handoff(
                runner=self.id, status="awaiting_ack", summary=summary,
                whats_done=f"Planned work for: {intent[:80]}",
                whats_next="Approve to execute live, or ACK the plan.",
                cost_usd=0.0, model=model,
                category=self.spec.get("cost_category", "llm"),
            ).clamp()
        # live path is executed via run_live (see Harness.dispatch_live)
        raise NotImplementedError("use dispatch_live for live execution")

    def build_argv(self, intent, track, sub_track, model_alias=None) -> list[str]:
        _alias, model = _resolve_model(self.spec, model_alias)
        flags = [a.format(model=model) for a in self.spec.get("run_flags", [])]
        prompt = _worker_prompt(intent, track, sub_track, "", "")
        return [self.spec["bin"], *flags, prompt]

    async def run_live(self, *, intent, track, sub_track, model_alias=None,
                       sink=None, approval_reason="", branch="",
                       namespace="") -> Handoff:
        sink = sink or _NullSink()
        if not self.spec.get("bin"):
            return Handoff(
                runner=self.id, status="awaiting_ack",
                summary=f"[{self.label}] binary not configured; nothing executed.",
                whats_done="No live CLI call made (unconfigured).",
                whats_next="Set the runner bin in config.",
                model=_resolve_model(self.spec, model_alias)[1],
                category=self.spec.get("cost_category", "llm"),
            ).clamp()
        effective_alias = _pick_model_alias(intent, self.spec, model_alias)
        _alias, model = _resolve_model(self.spec, effective_alias)
        run_id = sink.on_start(runner_id=self.id, model=model, track_id=track,
                               sub_track_id=sub_track or "",
                               task_title=intent[:80])
        if _hermetic_live_blocked():
            msg = f"[{self.label}] hermetic test mode (no real subprocess spawned)"
            sink.on_line(run_id, "stdout", msg)
            sink.on_finish(run_id, 0, pr_url="", outcome="done")
            return self._live_handoff(
                model=model, exit_code=0, log_tail=msg,
                whats_done=f"Simulated {self.label} for: {intent[:80]}")
        prompt = _worker_prompt(intent, track, sub_track, branch, namespace)
        flags = [a.format(model=model) for a in self.spec.get("run_flags", [])]
        argv = [self.spec["bin"], *flags, prompt]
        env = self._build_env(approval_reason)
        cwd = self.spec.get("cwd", "/tmp")
        t0 = time.monotonic()
        try:
            proc = await _spawn_isolated(
                *argv, env=env, cwd=cwd,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=10 * 1024 * 1024)
            if hasattr(sink, "attach_handle"):
                sink.attach_handle(run_id, RunHandle(
                    run_id=run_id, proc=proc, task=asyncio.current_task()))
            exit_code, tail = await _stream_process(proc, sink, run_id)
        except asyncio.CancelledError:
            try:
                sink.on_finish(run_id, -1, pr_url="", outcome="killed")
            except Exception:
                pass
            raise
        except Exception as e:
            sink.on_line(run_id, "stderr", f"spawn error: {e}")
            sink.on_finish(run_id, -1, pr_url="", outcome="failed")
            return self._live_handoff(
                model=model, exit_code=-1, log_tail=f"spawn error: {e}",
                whats_done=f"Live run failed to start for: {intent[:80]}")
        pr_url = _scrape_pr(tail)
        outcome = "done" if exit_code == 0 else "failed"
        sink.on_finish(run_id, exit_code, pr_url=pr_url, outcome=outcome)
        return self._live_handoff(
            model=model, exit_code=exit_code, log_tail=tail,
            whats_done=f"Ran {self.label} live for: {intent[:80]} "
                       f"({round(time.monotonic() - t0, 2)}s)")


class BashRunner(Runner):
    """Bash watcher. Shell always routed through the Policy Gate + command-shims."""

    def run(self, *, intent, track, sub_track, dry_run=True):
        gated = ""
        shim = None
        if self.policy_gate is not None:
            d = self.policy_gate.check_command(intent)
            if not d.allowed:
                return Handoff(
                    runner=self.id, status="blocked",
                    summary=f"[{self.label}] BLOCKED by Policy Gate: {d.reason}",
                    whats_done="Nothing executed (policy block).",
                    whats_next="Revise command to not leak secrets/env.",
                    category=self.spec.get("cost_category", "compute"),
                ).clamp()
            shim = self.policy_gate.shim_for(intent)
            gated = f"\nShim: {shim}" if shim else "\nShim: (none — runs raw if approved)"
        summary = (
            f"[{self.label}] watcher planned (dry-run).\n"
            f"Track: {track} / {sub_track}\n"
            f"Command intent: {intent}{gated}\n"
            f"Polls/watches never cost a Director turn."
        )
        return Handoff(
            runner=self.id, status="awaiting_ack", summary=summary,
            whats_done=f"Prepared watcher for: {intent[:80]}",
            whats_next="Approve to run the watcher in background.",
            category=self.spec.get("cost_category", "compute"),
        ).clamp()

    async def run_live(self, *, intent, track, sub_track, model_alias=None,
                       sink=None, approval_reason="", branch="",
                       namespace="") -> Handoff:
        sink = sink or _NullSink()
        if not _is_shell_command(intent):
            line = "intent is natural-language, not a shell command; use an LLM runner"
            sink.on_line("", "stderr", line)
            sink.on_finish("", -1, pr_url="", outcome="blocked")
            return Handoff(
                runner=self.id, status="blocked",
                summary=f"[{self.label}] BLOCKED: {line}",
                whats_done="Nothing executed (not a shell command).",
                whats_next="Rewrite as a shell command or use an LLM runner.",
                model="bash", category=self.spec.get("cost_category", "compute"),
            ).clamp()
        pol = (getattr(self.policy_gate, "p", None) or {}) if self.policy_gate else {}
        run_id = sink.on_start(runner_id=self.id, model="bash",
                               track_id=track, sub_track_id=sub_track or "",
                               task_title=intent[:80])

        def _block(reason: str, *, requires_gate=False):
            line = f"blocked by policy: {reason}"
            sink.on_line(run_id, "stderr", line)
            sink.on_finish(run_id, -1, pr_url="", outcome="blocked")
            return Handoff(
                runner=self.id, status="blocked",
                summary=f"[{self.label}] BLOCKED: {reason}",
                whats_done="Nothing executed (policy block).",
                whats_next="Revise command or request gate approval.",
                model="bash", category=self.spec.get("cost_category", "compute"),
                requires_gate=requires_gate,
            ).clamp()

        if self.policy_gate is not None:
            d = self.policy_gate.check_command(intent)
            if not d.allowed:
                return _block(d.reason)

        protected_ns = pol.get("protected_namespaces", [])
        gate_required_for = pol.get("gate_required_for", [])
        needs_gate = ((namespace and namespace in protected_ns)
                      or (branch and branch in gate_required_for))
        if needs_gate and not approval_reason:
            return _block(
                f"gate required for {namespace or branch}",
                requires_gate=True)

        dev_namespaces = pol.get("dev_namespaces", [])
        preflight = pol.get("preflight_script")
        env = self._build_env(approval_reason)
        if namespace and namespace in dev_namespaces and preflight:
            try:
                pre = await asyncio.create_subprocess_exec(
                    "/bin/bash", str(preflight), env=env,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    limit=10 * 1024 * 1024)
                pre_exit, pre_tail = await _stream_process(
                    pre, sink, run_id, initial_phase="starting")
            except asyncio.CancelledError:
                try:
                    sink.on_finish(run_id, -1, pr_url="", outcome="killed")
                except Exception:
                    pass
                raise
            except Exception as e:
                return _block(f"preflight failed to launch: {e}")
            if pre_exit != 0:
                return _block(f"preflight failed (exit {pre_exit}): "
                              f"{(pre_tail or '').splitlines()[-1:]}")

        shim = self.policy_gate.shim_for(intent) if self.policy_gate else None
        try:
            parts = shlex.split(intent)
        except ValueError as e:
            return _block(f"unparseable command: {e}")
        if not parts:
            return _block("empty command")
        argv = ([shim, *parts[1:]] if shim else parts)
        t0 = time.monotonic()
        try:
            proc = await _spawn_isolated(
                *argv, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=10 * 1024 * 1024)
            if hasattr(sink, "attach_handle"):
                sink.attach_handle(run_id, RunHandle(
                    run_id=run_id, proc=proc, task=asyncio.current_task()))
            exit_code, tail = await _stream_process(proc, sink, run_id)
        except asyncio.CancelledError:
            try:
                sink.on_finish(run_id, -1, pr_url="", outcome="killed")
            except Exception:
                pass
            raise
        except Exception as e:
            sink.on_line(run_id, "stderr", f"spawn error: {e}")
            sink.on_finish(run_id, -1, pr_url="", outcome="failed")
            return self._live_handoff(
                model="bash", exit_code=-1, log_tail=f"spawn error: {e}",
                whats_done=f"Watcher failed to start for: {intent[:80]}")
        pr_url = _scrape_pr(tail)
        outcome = "done" if exit_code == 0 else "failed"
        sink.on_finish(run_id, exit_code, pr_url=pr_url, outcome=outcome)
        return self._live_handoff(
            model="bash", exit_code=exit_code, log_tail=tail,
            whats_done=f"Ran watcher live for: {intent[:80]} "
                       f"({round(time.monotonic() - t0, 2)}s)")


_TYPE_MAP = {
    "claude_cli": LLMRunner,
    "openai_compatible": LLMRunner,
    "opencode_cli": CLIRunner,
    "bash": BashRunner,
}


class RunnerRegistry:
    def __init__(self, runner_specs: list[dict], policy_gate=None):
        self._runners: dict[str, Runner] = {}
        for spec in runner_specs:
            if not spec.get("enabled", True):
                continue
            cls = _TYPE_MAP.get(spec["type"])
            if cls is None:
                raise ValueError(f"unknown runner type: {spec['type']}")
            self._runners[spec["id"]] = cls(spec=spec, policy_gate=policy_gate)

    def ids(self) -> list[str]:
        return list(self._runners)

    def get(self, runner_id: str) -> Runner:
        if runner_id not in self._runners:
            raise KeyError(f"unknown runner: {runner_id}")
        return self._runners[runner_id]

    def catalog(self) -> list[dict]:
        return [{"id": r.id, "label": r.label, "type": r.spec["type"]}
                for r in self._runners.values()]
