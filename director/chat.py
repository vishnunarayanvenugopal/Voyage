"""Natural conversational chat + a REAL live LLM brain + auto work-track inference.

All layers are 100% generic (no program/product knowledge in code):
  - `infer_track`: keyword/intent classifier that maps a free-form message onto
    a configured Work Track + Sub-Track so the user never hand-picks one.
  - `reply`: a live frontier-LLM turn — the local Claude CLI (primary), else an
    OpenAI-compatible /v1 runner (creds from the spec's *_env fields; never
    logged) — fed the Goldilocks context from `context_loader`. The brain may
    append a structured `action` block to dispatch a worker. A warm deterministic
    fallback kicks in only when no live backend is reachable (or it's disabled
    for tests via CAPTAIN_DISABLE_LIVE).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.request

_STOP = {
    "the", "a", "an", "and", "or", "to", "of", "for", "on", "in", "is", "it",
    "this", "that", "my", "our", "we", "i", "please", "can", "you", "help",
    "with", "get", "do", "did", "does", "need", "want", "status", "about",
    "whats", "what", "how", "are", "any", "all", "me", "us", "let", "lets",
    "now", "track", "work", "going", "update", "give", "show",
}

_GREETINGS = {"hi", "hello", "hey", "yo", "hiya", "howdy", "sup", "heya",
              "gm", "morning", "evening", "afternoon", "greetings", "thanks",
              "thank", "ok", "okay", "cool", "nice", "great"}


def _tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower())
            if len(w) > 2 and w not in _STOP}


def is_smalltalk(content: str) -> bool:
    t = (content or "").lower().strip(" !.?,")
    words = t.split()
    if not words:
        return True
    if words[0] in _GREETINGS and len(words) <= 4:
        return True
    return t in ("good morning", "good evening", "good afternoon", "how are you",
                 "hows it going", "whats up")


def infer_track(board, content) -> dict | None:
    """Best-matching track+sub-track for a free-form message, or None if unclear.

    Score: track-name word hit = 2, description word hit = 1, sub-track word = 2.
    `confident` means a strong (name-level) match the UI can auto-select.

    Explicit Track N (1-8) mentions take priority over keyword matching.
    """
    msg_lower = (content or "").lower()
    explicit_track = None
    for i in range(1, 9):
        if re.search(rf'\btrack\s+{i}\b', msg_lower):
            explicit_track = i
            break
    if explicit_track:
        for idx, t in enumerate(board):
            if idx == explicit_track - 1:
                return {
                    "track_id": t["id"], "track_name": t["name"],
                    "sub_track_id": None, "sub_track_name": None,
                    "score": 100, "confident": True,
                }
        return None

    msg = _tokens(content)
    if not msg:
        return None
    best = None
    for t in board:
        score = 2 * len(msg & _tokens(t["name"])) + len(msg & _tokens(t.get("description", "")))
        sub, sub_score = None, 0
        for s in t.get("sub_tracks", []):
            ss = len(msg & _tokens(s["name"]))
            if ss > sub_score:
                sub_score, sub = ss, s
        score += 2 * sub_score
        cand = {
            "track_id": t["id"], "track_name": t["name"],
            "sub_track_id": sub["id"] if (sub and sub_score) else None,
            "sub_track_name": sub["name"] if (sub and sub_score) else None,
            "score": score,
        }
        if best is None or cand["score"] > best["score"]:
            best = cand
    if not best or best["score"] <= 0:
        return None
    best["confident"] = best["score"] >= 2
    return best


# ---- generic runner/CLI auto-routing ---------------------------------------

# Routine/ops signals → cheap compute watcher; everything else → an LLM worker.
# Pure intent words (no program/product knowledge), matched as whole words.
_LIGHT = {
    "ci", "cron", "watch", "poll", "monitor", "tail", "log", "logs", "lint",
    "pipeline", "deploy", "restart", "schedule", "backup", "cleanup", "sync",
    "ping", "healthcheck", "status", "metrics",
}

# Heavy/planning signals → the configured plan tier runner.
_HEAVY = {
    "plan", "planning", "architect", "architecture", "design", "refactor",
    "migrate", "migration", "roadmap", "strategy", "spec", "decompose",
}

# Action/coding signals: these must NEVER downgrade to the light runner just
# because routine words (ci, pipeline, deploy, …) also appear in the sentence.
_CODING = {
    "implement", "migrate", "fix", "build", "add", "create", "update",
    "refactor", "write", "patch", "develop",
}


def route_runner(config, content) -> str | None:
    """Auto-pick a runner id for a message, fully data-driven over config.

    Reads `program.tiering`: heavy/plan intents → plan_runner, routine/ops →
    light_runner, everything else → worker_runner. Falls back to the first
    matching category runner so a route is always available.
    """
    runners = [r for r in config.get("runners", []) if r.get("enabled", True)]
    if not runners:
        return None
    enabled_ids = {r["id"] for r in runners}
    words = set(re.findall(r"[a-z0-9]+", (content or "").lower()))
    light = bool(words & _LIGHT)
    heavy = bool(words & _HEAVY)
    coding = bool(words & _CODING)
    light = light and not coding  # coding/action intent beats ops keywords

    tiering = (config.get("program") or {}).get("tiering") or {}
    if tiering:
        key = "plan_runner" if (heavy and not light) else (
            "light_runner" if light else "worker_runner")
        pick = tiering.get(key)
        if pick in enabled_ids:
            return pick

    def first(categories, types):
        for r in runners:
            if r.get("cost_category") in categories or r.get("type") in types:
                return r["id"]
        return None

    if light:
        return first({"compute"}, {"bash"}) or runners[0]["id"]
    return first({"llm"}, {"claude_cli", "openai_compatible", "opencode_cli"}) or runners[0]["id"]


def _runner_label(config, runner_id) -> str:
    for r in config.get("runners", []):
        if r.get("id") == runner_id:
            return r.get("label", runner_id)
    return runner_id or ""


# ---- live LLM brain: Claude CLI (primary) + OpenAI-compatible /v1 ----------

def _live_disabled() -> bool:
    """Tests/offline runs can force the warm deterministic fallback."""
    return bool(os.environ.get("CAPTAIN_DISABLE_LIVE"))


def _spec_chat_model(spec: dict) -> str:
    """Resolve the fast chat model for a CLI runner spec (config-driven)."""
    spec = spec or {}
    if spec.get("chat_model"):
        return str(spec["chat_model"])
    models = spec.get("models") or {}
    alias = spec.get("chat_model_alias")
    if alias and alias in models:
        return str(models[alias])
    if "chat" in models:
        return str(models["chat"])
    return str(spec.get("model") or "")


def _cli_runner(config) -> dict | None:
    """First enabled claude_cli runner, if its binary is on PATH.

    Always picks that runner's fast chat model (never the slow default worker
    model) and carries its env so the CLI authenticates headlessly.
    """
    for r in config.get("runners", []):
        if r.get("type") == "claude_cli" and r.get("enabled", True):
            bin_ = r.get("bin") or "claude"
            if shutil.which(bin_):
                model = _spec_chat_model(r) or "claude-haiku-4-5-20251001"
                return {"model": model, "id": r["id"], "bin": bin_,
                        "env": r.get("env") or {}}
    return None


def cli_reply(system: str, content: str, model: str, timeout: int = 60,
              bin_: str = "claude", env: dict | None = None) -> str | None:
    """One fast non-interactive turn via the local Claude CLI.

    Runs `claude -p --model <fast model>` from a neutral cwd so no project
    hooks/CLAUDE.md leak in, with a hard timeout (default 60s) and the runner's
    env. Never retries without a model (that fallback could hang for minutes).
    Returns the completion text, or None on any failure.
    """
    prompt = (f"{system}\n\n"
              f"=== User just said ===\n{content}\n=== end ===\n\n"
              "Reply now as VOYAGE.")
    cmd = [bin_, "-p"]
    if model:
        cmd += ["--model", model]
    cmd.append(prompt)
    run_env = dict(os.environ)
    for k, v in (env or {}).items():
        run_env[str(k)] = str(v)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, cwd="/tmp", env=run_env)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    return out or None


def _json_text(obj):
    """Recursively pull human text out of a CLI JSON payload (generic)."""
    if isinstance(obj, dict):
        for k in ("text", "content", "result", "response", "output", "message"):
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, (dict, list)):
                t = _json_text(v)
                if t:
                    return t
        for v in obj.values():
            if isinstance(v, (dict, list)):
                t = _json_text(v)
                if t:
                    return t
    elif isinstance(obj, list):
        parts = []
        for it in obj:
            t = _json_text(it)
            if t:
                parts.append(t)
        if parts:
            return "\n".join(parts)
    return None


def _extract_cli_json_text(out: str) -> str | None:
    out = (out or "").strip()
    if not out:
        return None
    try:
        obj = json.loads(out)
        return _json_text(obj) or out
    except Exception:
        pass
    # NDJSON: one JSON object per line
    objs = []
    for ln in out.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            objs.append(json.loads(ln))
        except Exception:
            continue
    if objs:
        return _json_text(objs) or out
    return out


def cli_reply_opencode(spec: dict, system: str, content: str,
                       timeout: int = 60) -> str | None:
    """One fast CLI turn for a spec-typed CLI runner (bin/model from config only).

    Prefers the runner's chat model (e.g. its `chat_model_alias`) over the
    default heavy worker/agent model so top-level chat replies stay quick.
    """
    bin_ = spec.get("bin")
    if not bin_ or not shutil.which(bin_):
        return None
    models = spec.get("models") or {}
    model = _spec_chat_model(spec)
    if not model:
        alias = spec.get("default_model")
        model = models.get(alias) if alias in models else (
            next(iter(models.values()), ""))
    if not model:
        return None
    prompt = (f"{system}\n\n"
              f"=== User just said ===\n{content}\n=== end ===\n\n"
              "Reply now as VOYAGE.")
    cmd = [bin_, "run", "-m", model, "--format", "json", prompt]
    env = dict(os.environ)
    for k, v in (spec.get("env") or {}).items():
        env[str(k)] = str(v)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, cwd="/tmp", env=env)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return _extract_cli_json_text(proc.stdout or "")


_ACTION_RE = re.compile(r"```action\s*(\{.*?\})\s*```", re.DOTALL)


def parse_action(text: str) -> tuple[str, dict | None]:
    """Split a brain reply into (clean_prose, action_dict|None).

    An action is a fenced ```action {json}``` block the brain appends to request
    a real dispatch. Malformed or type:'none' blocks are stripped and ignored.
    """
    m = _ACTION_RE.search(text or "")
    if not m:
        return (text or "").strip(), None
    clean = (text[:m.start()] + text[m.end():]).strip()
    try:
        action = json.loads(m.group(1))
    except Exception:
        return clean, None
    if not isinstance(action, dict) or action.get("type") not in ("dispatch",):
        return clean, None
    return clean, action


def _runner_rc(r: dict) -> dict | None:
    base = os.environ.get(r.get("base_url_env", ""))
    key = os.environ.get(r.get("api_key_env", ""))
    if base and key:
        return {"base_url": base.rstrip("/"), "api_key": key,
                "model": r.get("model", "default"), "id": r["id"]}
    return None


def _live_runner(config, runner: dict | None = None) -> dict | None:
    """First enabled openai_compatible runner whose *_env creds are both set.

    When `runner` is given, only that runner spec is considered.
    """
    if runner is not None:
        if runner.get("type") != "openai_compatible" or not runner.get("enabled", True):
            return None
        return _runner_rc(runner)
    for r in config.get("runners", []):
        if r.get("type") != "openai_compatible" or not r.get("enabled", True):
            continue
        rc = _runner_rc(r)
        if rc:
            return rc
    return None


def live_reply(config, system: str, content: str, runner: dict | None = None) -> str | None:
    """One chat-completion against the configured backend; None if unavailable."""
    rc = _live_runner(config, runner)
    if rc is None:
        return None
    timeout = int((config.get("program") or {}).get("orchestrator_timeout_s", 30)
                  or 30)
    try:
        payload = {
            "model": rc["model"],
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": content}],
            "temperature": 0.3,
        }
        req = urllib.request.Request(
            f"{rc['base_url']}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {rc['api_key']}"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
        text = (data["choices"][0]["message"].get("content") or "").strip()
        return text or None
    except Exception:
        return None  # fail soft to the offline fallback; never surface the error


def chat_system(board, open_decisions=None) -> str:
    """System prompt grounded in live track names (generic, from the board)."""
    names = ", ".join(t["name"] for t in board) or "(no tracks yet)"
    base = (
        "You are VOYAGE — a warm, concise work orchestrator. "
        "Chat naturally and helpfully. When the user describes work, map it to "
        "one of these Work Tracks and say which one you'd dispatch to: "
        f"{names}. If the request fits no track, ask which track it belongs to. "
        "Never ask the user to manually name a track for a simple greeting. "
        "Keep status replies crisp and human: a short lead-in plus compact "
        "bullets/table. Never dump raw logs or system noise, and never show "
        "local filesystem paths — use just the file name."
    )
    if open_decisions:
        lines = "; ".join(
            f"[{d.get('actor','?')} on {d.get('topic','?')}: {d.get('decision','?')}]"
            for d in open_decisions[:5])
        base += (f" Recent open crew decisions (DO NOT re-ask): {lines}.")
    return base


def is_status_query(content: str) -> bool:
    """True when the user is asking for an overall 'what's going on' pulse."""
    t = re.sub(r"\s+", " ", (content or "").lower()).strip()
    if not t:
        return False
    if re.search(
            r"\b(?:what\s+all|what's|whats|what\s+is|anything|everything)\b"
            r".*\b(?:work|going\s+on|happening|running|in\s+progress|status|"
            r"update|on\s+the\s+go)\b", t):
        return True
    return bool(re.search(
        r"\b(?:work\s+status|status\s+update|status\s+pulse|work\s+pulse|"
        r"board\s+status|work\s+update|what\s+all\s+is\s+going\s+on)\b", t))


def status_summary_reply(board) -> str:
    """Compact, human status pulse built purely from the live board rows."""
    if not board:
        return ("Nothing is on the board yet — add a work track and I'll "
                "start tracking it for you.")
    active = [t for t in board if t.get("status") == "active"]
    blocked = [t for t in board if t.get("status") == "blocked"]
    done = [t for t in board if t.get("status") == "done"]
    idle = [t for t in board
            if t.get("status") not in ("active", "blocked", "done")]
    working_now = [
        w for t in board for w in (t.get("working_on") or [])
        if (w.get("status") or "") in ("running", "pending")]
    bits = []
    if active:
        bits.append(f"{len(active)} active")
    if blocked:
        bits.append(f"{len(blocked)} blocked")
    if idle:
        bits.append(f"{len(idle)} waiting on you")
    if done:
        bits.append(f"{len(done)} done")
    state = ", ".join(bits) or "all quiet"
    if working_now:
        lead = (f"Here's the live picture — {len(working_now)} worker(s) "
                f"running across {len(board)} track(s): {state}.")
    else:
        lead = (f"Here's the live picture — nothing running right now across "
                f"{len(board)} track(s): {state}.")
    lines = [lead, ""]
    if active:
        lines.append("**▶ Running now**")
        for t in active:
            titles: list[str] = []
            for w in (t.get("working_on") or [])[:2]:
                title = _clean_cell_text(w.get("title"), default="")
                if title and title not in titles:
                    titles.append(title)
            detail = f" — {titles[0]}" if titles else ""
            lines.append(f"- **{t['name']}**{detail}")
        lines.append("")
    if blocked:
        lines.append("**🔴 Blocked**")
        for t in blocked:
            n_blocked = len([
                w for w in (t.get("working_on") or [])
                if (w.get("status") or "") == "blocked"])
            detail = (f" — {n_blocked} blocked task"
                      f"{'s' if n_blocked != 1 else ''}" if n_blocked else "")
            lines.append(f"- **{t['name']}**{detail}")
        lines.append("")
    if idle:
        lines.append("**🟡 Waiting on you**")
        lines.append("- " + " · ".join(f"**{t['name']}**" for t in idle))
        lines.append("")
    if done:
        lines.append("**🟢 Done**")
        lines.append("- " + " · ".join(f"**{t['name']}**" for t in done))
        lines.append("")
    return "\n".join(lines).strip()


def fallback_reply(board, content, inferred) -> str:
    """Warm, grounded offline reply — natural, never a robotic 'name a track'."""
    active = sum(t["num_agents"] for t in board)
    blocked = [t["name"] for t in board if t["status"] == "blocked"]
    tail = (f"\n\n⚠ Gate-blocked tracks that need your approval: {', '.join(blocked)}."
            if blocked else "")

    if is_status_query(content):
        return status_summary_reply(board)

    if is_smalltalk(content):
        lead = "Hey — good to see you."
        state = (f" {active} worker(s) are active across {len(board)} track(s)."
                 if active else " All quiet right now — nothing running.")
        return (lead + state +
                "\n\nTell me what you're working on in plain words and I'll line up "
                "the right track and a worker for you." + tail)

    if inferred and inferred.get("confident"):
        sub = (f" → _{inferred['sub_track_name']}_" if inferred.get("sub_track_name") else "")
        rl = inferred.get("runner_label")
        via = f" via **{rl}**" if rl else ""
        return (f"Got it — that sounds like **{inferred['track_name']}**{sub}. "
                f"I've auto-routed it{via}; hit **Dispatch** on the card and "
                f"I'll put a worker on it.{tail}")

    if inferred:  # weak hit — offer it but let them confirm
        return (f"This might fit **{inferred['track_name']}** — does that sound right? "
                f"If not, tell me which track and I'll switch.{tail}")

    # genuinely unclear → ask which track, warmly, listing the options
    opts = ", ".join(f"**{t['name']}**" for t in board) or "(none configured yet)"
    return ("Happy to help! I couldn't tell which work track this belongs to. "
            f"Which one fits — {opts}? "
            "You can also add a new track from the Work Tracks panel." + tail)


# ---- deterministic live Reply-Format Builder -------------------------------
#
# Every assistant reply carries the same deterministic, DB-grounded footer:
#   1. the 6-column Work Tracks table (one row per configured track)
#   2. the "Awaiting Your Ack / Closure" count
#   3. three collapsible <details> blocks (Active Automations,
#      Agent Handoff Status, To-Do & Follow-Up Table).
# Nothing here is hardcoded per program: all rows come from live the harness DB.

_TASK_STATUS_CELL = {
    "running": "RUNNING",
    "pending": "WAITING FOR APPROVAL",
    "blocked": "BLOCKED",
    "awaiting_ack": "WAITING FOR APPROVAL",
    "done": "DONE",
    "completed": "DONE",
}

# Matches raw absolute filesystem paths (and file:// URLs / ~ paths) that must
# never appear in chat text. Windows-style hosts are not in scope here.
_PATH_RE = re.compile(
    r"(?<![\w:])"
    r"(?:file://)?"
    r"(?:/(?:Users|home|private|tmp|var|opt|root|mnt|srv|media|workspace|usr|etc)"
    r"(?:/[^\s|,;\"'<>`*)\]]*)?"
    r"|~/[^\s|,;\"'<>`*)\]]*)",
    re.IGNORECASE,
)

_HEX_ID_RE = re.compile(r"^[0-9a-fA-F-]{16,}$")
_TRUNC_SEGMENTS = {"...", "…"}


def _short_path_label(raw: str) -> str:
    """Turn a raw host path into a short, human-safe label (never a username)."""
    s = re.sub(r"^file://", "", (raw or "").strip(), flags=re.IGNORECASE)
    s = s.rstrip("/").rstrip(".,;:!?)]}>\"'`*")
    segs = [p for p in s.split("/") if p and p not in (".", "..")]
    if not segs:
        return "local file"
    root = segs[0].lower()
    if root in ("users", "home"):
        # Drop root + username: /Users/<name> alone is just "~".
        if len(segs) <= 2:
            return "~"
        segs = segs[2:]
    else:
        segs = segs[1:]
    segs = [p for p in segs if p not in _TRUNC_SEGMENTS and p.strip(".")]
    if not segs:
        return "local file"
    base = segs[-1].strip(".,;:!?)]}>\"'`*")
    if not base or base in ("~", ".", ".."):
        return "local file"
    # Long opaque hashes add no meaning in chat — surface a human folder name.
    if len(base) > 36 or _HEX_ID_RE.fullmatch(base):
        for seg in reversed(segs[:-1]):
            if (len(seg) <= 32 and seg not in _TRUNC_SEGMENTS
                    and not _HEX_ID_RE.fullmatch(seg)
                    and seg.lower() not in ("brain", ".gemini", "antigravity",
                                            "work", "scratch")):
                return seg
        return "local file"
    return base


def _scrub_paths(text: str) -> str:
    """Replace raw filesystem paths with a clean short basename/label."""
    return _PATH_RE.sub(lambda m: _short_path_label(m.group(0)), text or "")


def _clean_cell_text(value, default: str = "—", max_len: int | None = 180) -> str:
    """Humanize one table/status cell: scrub paths, strip raw system noise."""
    s = "" if value is None else str(value)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = _scrub_paths(s)
    if not s.strip():
        return default
    # Rule/prompt dumps are never useful as a task title inside chat.
    if re.search(r"(?i)CRITICAL HARD SECURITY RULE|NEVER VIOLATE", s):
        return "Security rules context"
    had_kick = bool(re.search(r"(?i)monitor[\s-]?kick", s))
    # Strip a monitor-kick prefix but keep any meaningful title text after it.
    s = re.sub(r"(?i)^\s*\[?MONITOR-KICK\s*#?\d*\]?\s*", "", s)
    s = re.sub(r"(?i)^\s*Monitor kick\s*\[[^\]]*\]:?\s*", "", s)
    # Drop remaining monitor-kick echo segments; they are raw system chatter.
    chunks = re.split(r"\s*;\s*", s)
    kept: list[str] = []
    seen_low: set[str] = set()
    for chunk in chunks:
        low = chunk.lower()
        if "monitor kick" in low or "monitor-kick" in low:
            continue
        chunk = chunk.strip()
        if chunk and low not in seen_low:
            kept.append(chunk)
            seen_low.add(low)
    s = "; ".join(kept)
    if not s:
        if had_kick and default == "—":
            return "Monitor health check"
        return default
    s = re.sub(r"(?i)^Ran\s+[^:\n]{1,60}?\s+live for:\s*", "Ran worker: ", s)
    s = re.sub(r"(?i)\bhandoff status=blocked;?\s*", "", s)
    s = re.sub(r"(?i)\bblocked non-gate task:\s*", "Blocked: ", s)
    s = re.sub(r"(?i)\bstall=([A-Z0-9_]+);?\s*", r"stall \1; ", s)
    # Strip generic runner label prefixes like "[<label> CLI]" / "[Bash watcher]".
    s = re.sub(r"(?i)\[[^\]\n]{1,40}\s+CLI\]\s*", "", s)
    s = re.sub(r"(?i)\[Bash watcher\]\s*", "", s)
    s = re.sub(r"(?i)No live backend call made \(unconfigured\)\.?",
               "Not executed (no live backend configured)", s)
    s = re.sub(r"(?i)⚠?\s*FAKE_SUCCESS_OR_STUB\s*:?\s*",
               "Stub backend — ", s)
    s = re.sub(r"(?i)^Run was killed\.?$", "Run killed", s.strip())
    # Never paste raw worker logs / build output into a summary cell.
    dump_rx = re.compile(
        r"(?i)(?:exit=\d+\s+model=|model=[a-z0-9_.-]+\s+#\s*Handoff|"
        r"#\s*Handoff\s*[—:-]|\[api\]\s+(?:running|queued)\s+done=|"
        r"=== STEP \d|\bstdout:|\bstderr:)")
    if dump_rx.search(s):
        head = dump_rx.split(s, maxsplit=1)[0].strip(" -—;:,")
        s = (head if 12 <= len(head) <= 140
             else "Worker log captured — open task logs for details")
    s = s.replace("|", "/")
    s = re.sub(r"\s+", " ", s).strip(" ;,")
    if max_len and len(s) > max_len:
        s = s[: max_len - 1].rstrip()
        cut = s.rfind(" ")
        if cut > max_len * 0.6:
            s = s[:cut]
        s = s.rstrip(" ,;:") + "…"
    return s or default


def sanitize_chat_text(text: str) -> str:
    """Final readability pass applied to every assistant chat bubble.

    Replaces raw filesystem paths with short labels, normalises markdown table
    cells (trimming stray padding/newlines), trims each line, collapses 3+
    consecutive blank lines to a single blank line, and trims the outer text.
    """
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not s.strip():
        return ""
    s = _scrub_paths(s)
    lines = [ln.rstrip() for ln in s.split("\n")]
    out: list[str] = []
    in_fence = False
    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            out.append(stripped)
            continue
        if not in_fence and stripped.startswith("|") and stripped.count("|") >= 2:
            cells = stripped.split("|")
            if cells and cells[0].strip() == "":
                cells = cells[1:]
            if cells and cells[-1].strip() == "":
                cells = cells[:-1]
            norm = []
            for c in cells:
                c = re.sub(r"[ \t]{2,}", " ", c.strip())
                if "<br" in c.lower():
                    parts = re.split(r"(?i)<br\s*/?>", c)
                    c = "<br>".join(p.strip() for p in parts)
                norm.append(c.strip())
            ln = "| " + " | ".join(norm) + " |"
        out.append(ln)
    s = "\n".join(out)
    s = re.sub(r"\n{3,}", "\n\n", s)
    s = re.sub(r"<summary>\s*(.*?)\s*</summary>",
               lambda m: f"<summary>{m.group(1).strip()}</summary>", s,
               flags=re.DOTALL)
    return s.strip()

_TASK_STATUS_ORDER = (
    "CASE status WHEN 'running' THEN 0 WHEN 'pending' THEN 1 "
    "WHEN 'blocked' THEN 2 WHEN 'awaiting_ack' THEN 3 WHEN 'done' THEN 4 "
    "ELSE 5 END"
)


def _cell(value, default: str = "—") -> str:
    """Make any value safe for a markdown table cell (paths scrubbed)."""
    return _clean_cell_text(value, default=default, max_len=180)


def _link_md(label: str, link) -> str:
    """Render a clickable markdown link for http(s); other links stay plain."""
    s = "" if link is None else str(link).strip()
    if not s:
        return "—"
    if s.startswith(("http://", "https://")):
        return f"[{label}]({s.replace(' ', '%20')})"
    if s.startswith("file://"):
        # Never leak a local file:// path into the bubble — show the basename.
        return _cell(_scrub_paths(s))
    return _cell(s)


def _has_table(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    out = ["| " + " | ".join(header) + " |",
           "| " + " | ".join("---" for _ in header) + " |"]
    if not rows:
        rows = [["—"] * len(header)]
    out.extend("| " + " | ".join(r) + " |" for r in rows)
    return out


def build_reply_format(conn, board=None) -> str:
    """Deterministic live reply footer built 100% from live `director.db`.

    Returns markdown: 6-column Work Tracks table, Awaiting Ack count, and the
    3 collapsible <details> blocks. Same DB state always yields the same text.
    """
    lines: list[str] = []

    # 1. Work Tracks table — exact 6 columns, one row per configured track.
    tracks = [dict(r) for r in conn.execute(
        "SELECT * FROM tracks ORDER BY order_index, id").fetchall()]
    if not tracks and board:
        tracks = [{"id": t.get("id"), "name": t.get("name", ""),
                   "sub_tracks": t.get("sub_tracks", [])} for t in board]
    HAS_SUB = _has_table(conn, "sub_tracks")
    HAS_TASK = _has_table(conn, "tasks")
    lines.append(f"### 🧭 Work Tracks ({len(tracks)}-Track Operating Board)")
    lines.append("")
    track_rows: list[list[str]] = []
    for idx, t in enumerate(tracks, start=1):
        if HAS_SUB:
            subs = [r["name"] for r in conn.execute(
                "SELECT name FROM sub_tracks WHERE track_id=? "
                "ORDER BY order_index, id", (t["id"],)).fetchall()]
        else:
            subs = [s.get("name", "") for s in (t.get("sub_tracks") or [])]
        sub_cell = "<br>".join(f"- {_cell(s)}" for s in subs if s) or "—"

        tasks = []
        if HAS_TASK:
            tasks = [dict(r) for r in conn.execute(
                f"SELECT * FROM tasks WHERE track_id=? ORDER BY "
                f"{_TASK_STATUS_ORDER}, COALESCE(updated_at,'') DESC, id",
                (t["id"],)).fetchall()]
        statuses = [(x.get("status") or "").lower() for x in tasks]
        if "blocked" in statuses:
            status_cell = "🔴 BLOCKED"
        elif any(s in ("running", "pending") for s in statuses):
            status_cell = "🔵 AGENTS IN PROGRESS"
        elif "awaiting_ack" in statuses:
            status_cell = "🟡 WAITING ON YOU"
        elif tasks:
            status_cell = "🟢 DONE"
        else:
            status_cell = "🟡 WAITING ON YOU"

        working = [x for x in tasks
                   if (x.get("status") or "").lower() in ("running", "pending")]
        worked = [x for x in tasks
                  if (x.get("status") or "").lower() in ("done", "awaiting_ack")]
        agents_cell = (f"{len(working)} (" + ", ".join(
            f"`{x['id']}`" for x in working) + ")") if working else "0"
        active_titles = [x.get("title") for x in working] or \
                        [x.get("title") for x in worked[:3]]
        work_parts: list[str] = []
        for x in active_titles:
            if not x:
                continue
            clean = _cell(x)
            if clean not in work_parts and clean != "—":
                work_parts.append(clean)
        work_cell = "<br>".join(work_parts[:4]) or "—"
        next_vals: list[str] = []
        for x in tasks:
            n = (x.get("whats_next") or "").strip()
            if not n:
                continue
            clean = _cell(n)
            if clean != "—" and clean not in next_vals:
                next_vals.append(clean)
        next_cell = "<br>".join(next_vals[:3]) or "—"

        track_rows.append([
            f"**{idx}. {_cell(t.get('name'))}**", sub_cell, status_cell,
            _cell(agents_cell), work_cell, next_cell,
        ])
    lines.extend(_table(
        ["Work Track", "Sub-Tracks", "Status", "# Agents",
         "What Agents Are Working On / Worked On", "What's Next"],
        track_rows))
    lines.append("")

    # 2. Awaiting Your Ack / Closure count.
    n_unacked = 0
    if _has_table(conn, "acks"):
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM acks WHERE COALESCE(acked,0)=0"
        ).fetchone()
        n_unacked = int(row["n"] if row else 0)
    lines.append("### 🔔 Awaiting Your Ack / Closure")
    lines.append(
        f"- **`{n_unacked}` unacked deliverables** in the harness DB — "
        "reply `ack` / `close` / `remove` to clear.")
    lines.append("")

    # 3a. <details> Active Automations.
    autos = []
    if _has_table(conn, "automations"):
        autos = [dict(r) for r in conn.execute(
            "SELECT * FROM automations WHERE LOWER(COALESCE(status,'')) "
            "NOT IN ('disabled','inactive','stopped','done') "
            "ORDER BY name, id").fetchall()]
    lines.append("<details>")
    lines.append(f"<summary>📡 Active Automations ({len(autos)})</summary>")
    lines.append("")
    lines.extend(_table(
        ["Automation", "Schedule / Mode", "Status", "Purpose"],
        [[f"**{_cell(a.get('name'))}**", _cell(a.get("schedule")),
          _cell(a.get("status") or "active"), _cell(a.get("purpose"))]
         for a in autos]))
    lines.append("")
    lines.append("</details>")
    lines.append("")

    # 3b. <details> Agent Handoff Status.
    handoff_tasks = []
    if HAS_TASK:
        handoff_tasks = [dict(r) for r in conn.execute(
            f"SELECT * FROM tasks ORDER BY {_TASK_STATUS_ORDER}, "
            "COALESCE(updated_at,'') DESC, id LIMIT 30").fetchall()]
    lines.append("<details>")
    lines.append(
        f"<summary>🤖 Agent Handoff Status ({len(handoff_tasks)})</summary>")
    lines.append("")
    hrows = []
    for x in handoff_tasks:
        label = f"**`{_cell(x.get('id'))}`** · {_cell(x.get('title'))}"
        if x.get("handoff_id"):
            label += " · " + _link_md("Handoff", x.get("handoff_id"))
        st = (x.get("status") or "").lower()
        hrows.append([
            label,
            _TASK_STATUS_CELL.get(st, (st or "running").upper()),
            _cell(x.get("whats_done")),
            _cell(x.get("whats_next")),
        ])
    lines.extend(_table(
        ["Task / Agent", "Status", "What's Done",
         "What's Next (Expected Path / Action)"], hrows))
    lines.append("")
    lines.append("</details>")
    lines.append("")

    # 3c. <details> To-Do & Follow-Up Table.
    todos = []
    if _has_table(conn, "todos"):
        todos = [dict(r) for r in conn.execute(
            "SELECT * FROM todos WHERE COALESCE(acked,0)=0 ORDER BY "
            "CASE priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 "
            "WHEN 'P2' THEN 2 ELSE 9 END, id LIMIT 50").fetchall()]
    lines.append("<details>")
    lines.append(
        f"<summary>✅ To-Do & Follow-Up Table ({len(todos)})</summary>")
    lines.append("")
    lines.extend(_table(
        ["ID", "Priority", "Item", "Link", "Status"],
        [[f"`{_cell(t.get('id'))}`", _cell(t.get("priority")),
          _cell(t.get("title")), _link_md("Open", t.get("link")),
          _cell(t.get("status"))] for t in todos]))
    lines.append("")
    lines.append("</details>")
    result = "\n".join(lines).strip()
    # Final human-readability pass: paths scrubbed, cell padding trimmed,
    # 3+ blank lines collapsed to a single blank line.
    return sanitize_chat_text(result)


def _reply_format_footer(harness, board=None) -> str:
    try:
        with harness.conn() as conn:
            return build_reply_format(conn, board)
    except Exception:
        return ""


def reply(harness, board, content, recent_turns=None,
          actor: str | None = None) -> tuple[str, dict | None, dict | None]:
    """Return (assistant_text, inferred_track, action).

    Primary path: a REAL live LLM brain (Claude CLI, else an OpenAI-compatible
    /v1 runner) fed the Goldilocks context — persona, the live 8 Work Tracks +
    sub-tracks, active work, pending ACKs and the last chat turns. The brain may
    append a structured `action` block to dispatch a worker. Only when no live
    backend is reachable (or it's disabled for tests) do we fall back to the warm
    deterministic reply. `action` is a parsed dispatch request or None.

    EVERY reply (live or fallback) ends with the deterministic Reply-Format
    Builder footer grounded in live harness DB.
    """
    config = harness.config
    inferred = infer_track(board, content)
    if inferred:
        rid = route_runner(config, content)
        inferred["runner"] = rid
        inferred["runner_label"] = _runner_label(config, rid)

    # Pull recent open decisions so the brain never re-asks a decided topic.
    open_decisions = []
    try:
        from . import db as _db
        with harness.conn() as _c:
            open_decisions = _db.recent_open_decisions(_c, limit=10)
    except Exception:
        pass

    text = None
    action = None
    if not _live_disabled():
        from .context_loader import captain_chat_context
        rag_track = ((inferred or {}).get("track_id")
                     if (inferred or {}).get("confident") else None)
        system = captain_chat_context(
            harness, board, recent_turns, user_msg=content, track_id=rag_track,
            open_decisions=open_decisions, actor=actor or getattr(harness, "person_id", None))
        orch = _enabled_runner(config, (config.get("program") or {}).get("orchestrator_runner"))
        if orch is not None:
            if orch.get("type") == "openai_compatible":
                text = live_reply(config, system, content, runner=orch)
            elif orch.get("type") == "opencode_cli":
                text = cli_reply_opencode(orch, system, content)
        if text is None and not (orch is not None
                                 and orch.get("type") == "opencode_cli"):
            cli_runner = next((r for r in config.get("runners", [])
                               if r.get("type") == "opencode_cli"
                               and r.get("enabled", True)), None)
            if cli_runner is not None:
                text = cli_reply_opencode(cli_runner, system, content)
        if text is None:
            cli = _cli_runner(config)
            text = (cli_reply(system, content, cli["model"], bin_=cli["bin"],
                              env=cli.get("env"))
                    if cli else None)
        if text is None:
            text = live_reply(config, system, content)
        if text is not None:
            text, action = parse_action(text)

    if text is None:
        text = fallback_reply(board, content, inferred)
        action = None

    # Final readability pass on prose + footer: scrub host paths, collapse
    # excess blank lines, trim text and table cells. Existing tests expect the
    # body to end with build_reply_format()'s exact (already-sanitized) footer.
    text = sanitize_chat_text(text)

    footer = _reply_format_footer(harness, board)
    if footer:
        text = sanitize_chat_text(f"{text}\n\n---\n\n{footer}")
    return text, inferred, action


def _enabled_runner(config, runner_id):
    if not runner_id:
        return None
    for r in config.get("runners", []):
        if r.get("id") == runner_id and r.get("enabled", True):
            return r
    return None
