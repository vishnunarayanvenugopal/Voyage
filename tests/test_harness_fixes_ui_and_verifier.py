"""Unit tests for UI load fix and stub verifier."""
import pytest
from pathlib import Path
from director.runners import Handoff


def test_ui_index_html_exists():
    """Verify UI index.html is in the static dir."""
    static = Path(__file__).resolve().parent.parent / "director" / "static"
    index = static / "index.html"
    assert index.exists(), "index.html missing from static/"


def test_ui_loads_api_endpoints():
    """Verify index.html loads config and member APIs on DOMContentLoaded."""
    static = Path(__file__).resolve().parent.parent / "director" / "static"
    index = static / "index.html"
    html = index.read_text()
    assert "/api/config" in html, "index.html missing /api/config call"
    assert "/api/team/members" in html, "index.html missing /api/team/members call"
    assert "/api/threads" in html, "index.html missing /api/threads call"


def test_server_binds_to_0_0_0_0():
    """Verify server.py binds to 0.0.0.0 (not localhost-only)."""
    server_py = Path(__file__).resolve().parent.parent / "director" / "server.py"
    code = server_py.read_text()
    assert 'HOST = os.environ.get("DIRECTOR_HOST", "0.0.0.0")' in code, \
        "server.py not binding to 0.0.0.0"


def test_handoff_verify_not_stub_detects_dry_run():
    """Test stub verifier detects dry_run marker."""
    h = Handoff(
        runner="test", status="done",
        summary="[test] dry_run mode planned work",
        whats_done="Planned work for: test", whats_next="")
    diag = h.verify_not_stub()
    assert diag is not None, "should detect dry_run marker"
    assert "FAKE_SUCCESS_OR_STUB" in diag


def test_handoff_verify_not_stub_detects_planned_marker():
    """Test stub verifier detects 'Planned work for:' marker."""
    h = Handoff(
        runner="test", status="done",
        summary="test summary",
        whats_done="Planned work for: test intent", whats_next="")
    diag = h.verify_not_stub()
    assert diag is not None, "should detect 'Planned work for:' marker"
    assert "FAKE_SUCCESS_OR_STUB" in diag


def test_handoff_verify_not_stub_detects_unconfigured():
    """Test stub verifier detects unconfigured runner."""
    h = Handoff(
        runner="test", status="done",
        summary="backend not configured; nothing executed",
        whats_done="No live backend call", whats_next="")
    diag = h.verify_not_stub()
    assert diag is not None, "should detect unconfigured marker"
    assert "FAKE_SUCCESS_OR_STUB" in diag


def test_handoff_verify_not_stub_ignores_blocked():
    """Test stub verifier skips blocked status."""
    h = Handoff(
        runner="test", status="blocked",
        summary="dry_run mode", whats_done="Planned work", whats_next="")
    diag = h.verify_not_stub()
    assert diag is None, "should not flag blocked status even with dry_run markers"


def test_handoff_verify_not_stub_accepts_valid_done():
    """Test stub verifier accepts valid done status."""
    h = Handoff(
        runner="test", status="done",
        summary="[test] live run exit=0 model=test\nActual work completed",
        whats_done="Executed the task", whats_next="ACK the result")
    diag = h.verify_not_stub()
    assert diag is None, "should not flag genuine done status"
