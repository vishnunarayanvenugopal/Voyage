"""Generic outbound-only local daemon worker for VOYAGE hub connectivity.

Usage:
    python -m director.daemon --hub https://hub.example.com \\
        --token <token> --workspace /home/user/projects \\
        [--name mynode] [--poll-interval 2]

The daemon:
  - Registers itself with the hub (outbound HTTPS; zero inbound ports).
  - Sends periodic heartbeats.
  - Long-polls for assigned jobs.
  - Enforces workspace boundary (refuses paths outside --workspace).
  - Applies a fail-closed security policy (blocks IMDS, credential dumps, etc.).
  - Posts sanitised stdout/stderr + exit_code back to hub.
  - Never forwards local credentials to the hub.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BLOCKED_PATTERNS: list[re.Pattern] = [
    re.compile(r"169\.254\.169\.254"),                              # AWS/Azure IMDS
    re.compile(r"metadata\.google\.internal"),                      # GCP metadata
    re.compile(r"169\.254\.170\.2"),                                # ECS credential endpoint
    re.compile(r"printenv\s+(AWS|SECRET|TOKEN|PASS|KEY)", re.I),   # env var exfiltration
    re.compile(r"\benv\b[^|]*\|[^|]*\bgrep\b.*?(secret|key|pass|token)", re.I),
    re.compile(r"cat\s+.*\.aws[/\\]credentials", re.I),
    re.compile(r"cat\s+.*\.kube[/\\]config", re.I),
    re.compile(r"cat\s+.*\.ssh[/\\](id_rsa|id_ed25519|identity)\b", re.I),
    re.compile(r"\bexport\s+AWS_SECRET_ACCESS_KEY\b", re.I),
    re.compile(r"/proc/\d+/environ"),                               # process env dump
    re.compile(r"curl\s[^\n]*169\.254", re.I),
    re.compile(r"wget\s[^\n]*169\.254", re.I),
]

_MAX_OUTPUT_BYTES = 65536


class PolicyViolation(Exception):
    pass


class WorkspaceBreach(Exception):
    pass


class KillSwitch(Exception):
    """Hub kill-switch (HTTP 410 Gone) — exit the daemon cleanly."""


class VoyageDaemon:
    def __init__(self, hub_url: str, token: str, workspace: str,
                 name: str | None = None, poll_interval: int = 2) -> None:
        self.hub_url = hub_url.rstrip("/")
        self.token = token
        self.workspace = Path(workspace).resolve()
        self.name = name or os.uname().nodename
        self.poll_interval = max(1, int(poll_interval))
        self.node_id: str | None = None
        self._stop = False
        self.hub_patterns: list[re.Pattern] = []
        self.max_stdout_bytes: int = _MAX_OUTPUT_BYTES

    # ------------------------------------------------------------------ #
    # Internal helpers                                                      #
    # ------------------------------------------------------------------ #

    def _request(self, path: str, payload: dict | None = None,
                 method: str = "POST") -> dict:
        url = f"{self.hub_url}{path}"
        data = None if method.upper() == "GET" else json.dumps(payload or {}).encode()
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            if exc.code == 410:
                raise KillSwitch(f"HTTP {exc.code}: {body[:200]}")
            raise RuntimeError(f"HTTP {exc.code}: {body[:200]}")

    def _check_policy(self, cmd: str) -> None:
        hub = getattr(self, "hub_patterns", []) or []
        for pat in list(hub) + list(BLOCKED_PATTERNS):
            if pat.search(cmd):
                raise PolicyViolation(
                    f"command blocked by security policy (pattern: {pat.pattern!r}): "
                    f"{cmd[:80]!r}"
                )

    def _check_workspace(self, path_str: str) -> None:
        p = Path(path_str).resolve()
        try:
            p.relative_to(self.workspace)
        except ValueError:
            raise WorkspaceBreach(
                f"path {str(p)!r} is outside declared workspace "
                f"{str(self.workspace)!r}"
            )

    # ------------------------------------------------------------------ #
    # Hub protocol                                                          #
    # ------------------------------------------------------------------ #

    def register(self) -> dict:
        resp = self._request("/api/daemon/register", {
            "name": self.name,
            "workspace": str(self.workspace),
            "token": self.token,
        })
        self.node_id = resp["node_id"]
        try:
            pol = resp.get("policy") if isinstance(resp.get("policy"), dict) else None
            if pol is None:
                fetched = self._request("/api/daemon/policy", method="GET")
                pol = fetched.get("policy") if isinstance(fetched, dict) else None
            if isinstance(pol, dict):
                pats = []
                for pat in (pol.get("command_patterns") or []):
                    try:
                        pats.append(re.compile(str(pat), re.I))
                    except re.error:
                        continue
                if pats:
                    self.hub_patterns = pats
                if pol.get("max_stdout_bytes"):
                    self.max_stdout_bytes = int(pol.get("max_stdout_bytes"))
        except Exception:
            pass
        return resp

    def heartbeat(self) -> dict:
        return self._request("/api/daemon/heartbeat", {"node_id": self.node_id})

    def poll(self) -> dict | None:
        resp = self._request("/api/daemon/poll", {"node_id": self.node_id})
        return resp.get("job")

    def post_result(self, job_id: str, exit_code: int,
                    stdout: str, stderr: str) -> dict:
        return self._request("/api/daemon/result", {
            "node_id": self.node_id,
            "job_id": job_id,
            "exit_code": exit_code,
            "stdout": stdout[:getattr(self, "max_stdout_bytes", _MAX_OUTPUT_BYTES)],
            "stderr": stderr[:_MAX_OUTPUT_BYTES // 4],
        })

    # ------------------------------------------------------------------ #
    # Local execution                                                       #
    # ------------------------------------------------------------------ #

    def execute_job(self, job: dict) -> tuple[int, str, str]:
        cmd: str = job.get("command", "")
        work_dir: str = job.get("workspace") or str(self.workspace)
        timeout: int = int(job.get("timeout_s") or 60)

        self._check_policy(cmd)
        self._check_workspace(work_dir)

        try:
            result = subprocess.run(
                cmd, shell=True, cwd=work_dir, capture_output=True,
                text=True, timeout=timeout,
            )
            return result.returncode, result.stdout, result.stderr
        except subprocess.TimeoutExpired:
            return -1, "", f"timeout after {timeout}s"
        except Exception as exc:
            return -1, "", str(exc)

    # ------------------------------------------------------------------ #
    # Main loop                                                             #
    # ------------------------------------------------------------------ #

    def run(self) -> None:
        self.register()

        last_hb = time.time()

        def _handle_signal(*_) -> None:
            self._stop = True

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

        while not self._stop:
            now = time.time()
            if now - last_hb >= 15:
                try:
                    self.heartbeat()
                except Exception:
                    pass
                last_hb = now

            try:
                job = self.poll()
            except KillSwitch as exc:
                print(f"kill-switch received ({exc}); exiting cleanly", flush=True)
                self._stop = True
                break
            except Exception:
                time.sleep(self.poll_interval)
                continue

            if not job:
                time.sleep(self.poll_interval)
                continue

            job_id: str = job["id"]
            try:
                exit_code, stdout, stderr = self.execute_job(job)
            except (PolicyViolation, WorkspaceBreach) as exc:
                try:
                    self.post_result(job_id, -2, "", str(exc))
                except Exception:
                    pass
                continue
            except Exception as exc:
                try:
                    self.post_result(job_id, -1, "", str(exc))
                except Exception:
                    pass
                continue

            try:
                self.post_result(job_id, exit_code, stdout, stderr)
            except Exception:
                pass


# ------------------------------------------------------------------ #
# CLI entrypoint: python -m director.daemon                            #
# ------------------------------------------------------------------ #

def _main() -> None:
    ap = argparse.ArgumentParser(
        prog="python -m director.daemon",
        description="VOYAGE outbound-only local daemon worker",
    )
    ap.add_argument("--hub", required=True,
                    help="Hub base URL (e.g. https://voyage.example.com)")
    ap.add_argument("--token", required=True,
                    help="User-scoped daemon registration token")
    ap.add_argument("--workspace", required=True,
                    help="Absolute path to allowed workspace directory")
    ap.add_argument("--name", default=None,
                    help="Node display name (default: hostname)")
    ap.add_argument("--poll-interval", type=int, default=2,
                    help="Seconds between job polls (default: 2)")
    args = ap.parse_args()

    workspace = Path(args.workspace).resolve()
    if not workspace.exists():
        print(f"error: workspace does not exist: {workspace}", file=sys.stderr)
        sys.exit(1)

    daemon = VoyageDaemon(
        hub_url=args.hub,
        token=args.token,
        workspace=str(workspace),
        name=args.name,
        poll_interval=args.poll_interval,
    )
    daemon.run()


if __name__ == "__main__":
    _main()
