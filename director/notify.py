"""Task completion, idle-track, and stalled-path notifications."""
import os
import subprocess
from . import db


def _should_notify_os() -> bool:
    return not (os.environ.get("VOYAGE_DISABLE_OS_NOTIFY") or
                os.environ.get("PYTEST_CURRENT_TEST"))


def notify_task_completion(conn, task_id: str, thread_id: str = None,
                           status: str = "done") -> bool:
    """Notify completion once per task. Add chat msg + OS notification."""
    if db.is_task_notified(conn, task_id):
        return False
    task = db.get_task(conn, task_id)
    if not task:
        return False
    db.mark_task_notified(conn, task_id)
    title = task.get("title", "Task")
    summary = f"**Task complete:** {title} → `{status}`"
    if thread_id:
        db.add_message(conn, thread_id=thread_id, role="assistant",
                      content=summary)
    if _should_notify_os():
        try:
            subprocess.run(
                ["osascript", "-e",
                 f'display notification "{title}" with title "VOYAGE — Task Done"'],
                capture_output=True, timeout=5)
        except Exception:
            pass
    return True


def format_milestone_pulse(*, task_title, phase, elapsed_s,
                           status_line) -> str:
    secs = max(0, int(float(elapsed_s or 0)))
    if secs >= 3600:
        elapsed = f"{secs // 3600}h {(secs % 3600) // 60}m"
    elif secs >= 60:
        elapsed = f"{secs // 60}m {secs % 60}s"
    else:
        elapsed = f"{secs}s"
    return (f"**Milestone Pulse** — {task_title}\n"
            f"- Phase: {phase}\n"
            f"- Elapsed: {elapsed}\n"
            f"- Status: {status_line}")


def notify_milestone_pulse(conn, *, run_id, task_id, task_title, person_id,
                           project_id, phase, elapsed_s, status_line,
                           content=None) -> str:
    """Post a concise human-readable milestone pulse to the canonical thread."""
    if not content:
        content = format_milestone_pulse(
            task_title=task_title, phase=phase, elapsed_s=elapsed_s,
            status_line=status_line)
    thread_id = db.get_or_create_project_thread(conn, person_id, project_id)
    db.add_message(
        conn, thread_id=thread_id, role="assistant", content=content,
        card={"kind": "milestone_pulse", "task_id": task_id,
              "run_id": run_id, "phase": phase,
              "elapsed_s": round(float(elapsed_s or 0.0), 1)})
    db.add_event(conn, run_id=run_id, kind="milestone_pulse",
                 phase="monitor",
                 line=(f"milestone pulse: phase={phase} "
                       f"elapsed={round(float(elapsed_s or 0.0), 1)}s "
                       f"status={str(status_line or '')[:160]}"),
                 stream="monitor")
    return thread_id


def notify_idle_track(conn_factory, track_id: str, track_name: str) -> None:
    """Log a structured idle-track alert to agent_events (once per state change)."""
    try:
        with conn_factory() as c:
            db.add_event(c, run_id=f"monitor-idle-{track_id}",
                         kind="idle_track", phase="monitor",
                         line=f"IDLE TRACK: '{track_name}' [{track_id}] has 0 active work",
                         stream="monitor")
    except Exception:
        pass


def notify_stalled_path(conn_factory, task_id: str, task_title: str) -> None:
    """Log a structured stalled-path alert to agent_events (once per state change)."""
    try:
        with conn_factory() as c:
            db.add_event(c, run_id=f"monitor-stall-{task_id}",
                         kind="stalled_path", phase="monitor",
                         line=f"STALLED PATH: task '{task_title[:80]}' finished with no next step",
                         stream="monitor")
    except Exception:
        pass
