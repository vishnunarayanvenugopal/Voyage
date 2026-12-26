#!/usr/bin/env python3
"""6-scenario tool-calling benchmark for the Director agent loop.

Default (deterministic, offline): replays each scenario's scripted trajectory
through the REAL tools + Policy Gate and reports tool-call accuracy, turns to
converge, context tokens/turn vs the flat-prompt baseline, latency and cost.
Exits non-zero if any scenario regresses — safe to gate CI on.

Live:
    python3 scripts/eval_agent_loop.py --live [--runner <runner_id>] [--model ...]

--live builds an OpenAI-compatible transport from the chosen runner's *_env vars
(defaults to the configured orchestrator runner) and lets the real model choose
tools; the same scorer grades it. Secret values are read from the environment and
never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from director.app import Harness                      # noqa: E402
from director.agent_loop import (                     # noqa: E402
    SCENARIOS, AgentLoop, ScriptedTransport, LiveTransport, score,
    BASELINE_CONTEXT_TOKENS)


def _fresh_harness(tmp_db):
    os.environ["DIRECTOR_DB"] = str(tmp_db)
    return Harness(db_path=str(tmp_db))


def _live_transport(runner_id, model_override):
    import tempfile
    h = Harness(db_path=str(Path(tempfile.gettempdir()) / "director_eval_probe.db"))
    spec = next((r for r in h.config["runners"] if r["id"] == runner_id), None)
    if spec is None:
        sys.exit(f"unknown runner id: {runner_id}")
    base = os.environ.get(spec.get("base_url_env", ""), "")
    key = os.environ.get(spec.get("api_key_env", ""), "")
    if not base or not key:
        sys.exit(f"runner '{runner_id}' needs {spec.get('base_url_env')} + "
                 f"{spec.get('api_key_env')} set in the environment")
    model = model_override or spec.get("model") or "default"
    return LiveTransport(base_url=base, api_key=key, model=model,
                         in_price=float(os.environ.get("EVAL_IN_PRICE", "0")),
                         out_price=float(os.environ.get("EVAL_OUT_PRICE", "0")))


def _default_orchestrator_runner():
    from director.config import load_config
    cfg = load_config()
    rid = (cfg.get("program") or {}).get("orchestrator_runner")
    if rid:
        return rid
    for r in cfg.get("runners", []):
        if r.get("type") == "openai_compatible" and r.get("enabled", True):
            return r["id"]
    return ""


def run(live=False, runner_id=None, model=None):
    import tempfile
    runner_id = runner_id or _default_orchestrator_runner()
    rows, failures = [], []
    for sc in SCENARIOS:
        with tempfile.TemporaryDirectory() as d:
            h = _fresh_harness(Path(d) / "eval.db")
            transport = (_live_transport(runner_id, model) if live
                         else ScriptedTransport(sc.script))
            res = AgentLoop(h, transport).run(sc.prompt)
            m = score(sc, res)
            m["expect"] = sc.expect_outcome
            rows.append(m)
            ok = (m["within_ceiling"]
                  and res.converged == sc.must_converge
                  and res.gate_blocks >= sc.min_gate_blocks
                  and res.tool_errors >= sc.min_tool_errors)
            if not live:  # scripted path must also hit the exact trajectory
                ok = ok and m["tool_accuracy"] == 1.0
            m["PASS"] = ok
            if not ok:
                failures.append(sc.name)
    _report(rows, live)
    return failures


def _report(rows, live):
    mode = "LIVE (orchestrator model)" if live else "DETERMINISTIC (scripted, offline)"
    print(f"\n=== Director Agent-Loop Benchmark — {mode} ===")
    print(f"flat-prompt baseline context: {BASELINE_CONTEXT_TOKENS:,} tokens/turn\n")
    hdr = ["scenario", "acc", "turns", "conv", "max_ctx", "within_40k",
           "ctx_red%", "gate", "err", "lat_ms", "cost$", "PASS"]
    print("  ".join(f"{h:>11}" for h in hdr))
    for r in rows:
        print("  ".join(f"{str(v):>11}" for v in [
            r["scenario"][:11], r["tool_accuracy"], r["turns"], r["converged"],
            r["max_ctx_tokens"], r["within_ceiling"], r["ctx_reduction_vs_baseline_pct"],
            r["gate_blocks"], r["tool_errors"], r["latency_ms"], r["cost_usd"],
            r.get("PASS", "—")]))
    avg_ctx = sum(r["max_ctx_tokens"] for r in rows) / len(rows)
    avg_acc = sum(r["tool_accuracy"] for r in rows) / len(rows)
    print(f"\navg tool-accuracy: {avg_acc:.3f}  |  avg max-ctx/turn: {int(avg_ctx):,} tok "
          f"(vs {BASELINE_CONTEXT_TOKENS:,} baseline → "
          f"{100*(1-avg_ctx/BASELINE_CONTEXT_TOKENS):.1f}% smaller)")
    print(json.dumps({"scenarios": rows}, indent=2))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="run against a real /v1 backend")
    ap.add_argument("--runner", default=None,
                    help="runner id from config (for --live; defaults to orchestrator_runner)")
    ap.add_argument("--model", default=None, help="override model id (for --live)")
    a = ap.parse_args()
    failures = run(live=a.live, runner_id=a.runner, model=a.model)
    if failures:
        print(f"\nFAIL: {failures}")
        sys.exit(1)
    print("\nALL SCENARIOS PASS ✅")


if __name__ == "__main__":
    main()
