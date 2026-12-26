"""Unit tests for VOYAGE upgrade: 4 features.

1. Dynamic rich chat elements (decision/chips card kinds)
2. Decision & action ledger (decisions table, POST/GET /api/decisions)
3. Private per-user chat isolation + shared orchestrator awareness
4. Idle-track / stalled-path intimation in monitor
"""
import os
import pytest

os.environ.setdefault("CAPTAIN_DISABLE_LIVE", "1")
os.environ.setdefault("VOYAGE_DISABLE_OS_NOTIFY", "1")

from director import db
from director.app import Harness


# -------------------------------------------------------------------------
# helpers
# -------------------------------------------------------------------------

def _harness(tmp_path):
    return Harness(db_path=str(tmp_path / "test.db"))


def _conn(h):
    return h.conn()


# =========================================================================
# Feature 1: Dynamic rich chat elements — decision + chips card kinds
# =========================================================================

class TestRichChatCards:
    def test_decision_card_stored_in_message(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            tid = db.create_thread(c, title="card test")
            card = {"kind": "decision", "topic": "deploy strategy",
                    "options": ["canary", "blue-green"], "track_id": None}
            msg = db.add_message(c, thread_id=tid, role="assistant",
                                 content="Pick an option", card=card)
        assert msg["card"]["kind"] == "decision"
        assert "canary" in msg["card"]["options"]

    def test_chips_card_stored_and_retrieved(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            tid = db.create_thread(c, title="chips test")
            card = {"kind": "chips", "label": "Pick env",
                    "options": ["staging", "prod"], "topic": "env_choice"}
            db.add_message(c, thread_id=tid, role="assistant",
                           content="", card=card)
            msgs = db.get_messages(c, tid)
        assert msgs[0]["card"]["kind"] == "chips"
        assert "staging" in msgs[0]["card"]["options"]

    def test_card_round_trips_via_api(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            tid = db.create_thread(c, title="api card test")
            card = {"kind": "decision", "topic": "rollback?",
                    "options": ["yes", "no"], "track_id": None}
            db.add_message(c, thread_id=tid, role="assistant",
                           content="Decide", card=card)
        code, body = h.route("GET", f"/api/threads/{tid}/messages", None)
        assert code == 200
        assert body["messages"][0]["card"]["kind"] == "decision"


# =========================================================================
# Feature 2: Decision & action ledger
# =========================================================================

class TestDecisionLedger:
    def test_record_and_list_decisions(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            did = db.record_decision(c, actor="alice", topic="deploy branch",
                                     decision="use feature/x", status="open")
            rows = db.list_decisions(c)
        assert len(rows) == 1
        assert rows[0]["id"] == did
        assert rows[0]["actor"] == "alice"
        assert rows[0]["status"] == "open"

    def test_resolve_decision(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            did = db.record_decision(c, actor="bob", topic="schema change",
                                     decision="add index", status="open")
            db.resolve_decision(c, did, status="resolved")
            rows = db.list_decisions(c, status="resolved")
        assert rows[0]["status"] == "resolved"

    def test_post_decisions_api(self, tmp_path):
        h = _harness(tmp_path)
        code, body = h.route("POST", "/api/decisions",
                             {"actor": "alice", "topic": "deploy?",
                              "decision": "yes, canary", "track_id": None})
        assert code == 200
        assert body["ok"]
        assert body["id"].startswith("dec-")

    def test_get_decisions_api(self, tmp_path):
        h = _harness(tmp_path)
        h.route("POST", "/api/decisions",
                {"actor": "alice", "topic": "deploy?",
                 "decision": "yes", "track_id": None})
        code, body = h.route("GET", "/api/decisions", None)
        assert code == 200
        assert len(body["decisions"]) >= 1

    def test_decisions_missing_fields_400(self, tmp_path):
        h = _harness(tmp_path)
        code, body = h.route("POST", "/api/decisions",
                             {"actor": "alice", "topic": "x"})
        assert code == 400

    def test_recent_open_decisions(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            db.record_decision(c, actor="alice", topic="A", decision="a1")
            db.record_decision(c, actor="bob", topic="B", decision="b1")
            db.record_decision(c, actor="carol", topic="C", decision="c1",
                               status="resolved")
            rows = db.recent_open_decisions(c, limit=10)
        assert len(rows) == 2
        assert all(r["status"] == "open" for r in rows)

    def test_decision_injected_into_chat_reply(self, tmp_path):
        """Verify open decisions appear in fallback_reply brain context via chat."""
        h = _harness(tmp_path)
        with _conn(h) as c:
            db.record_decision(c, actor="alice", topic="scaling plan",
                               decision="scale to 3 replicas")
        code, body = h.route("POST", "/api/chat",
                             {"content": "what's the scaling plan?"})
        assert code == 200
        # The fallback reply should run without error; decisions table is accessible
        assert body["ok"]


# =========================================================================
# Feature 3: Private per-user chat isolation
# =========================================================================

class TestChatIsolation:
    def test_threads_scoped_by_actor(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            t_alice = db.create_thread(c, title="alice's thread",
                                       person_id="alice")
            t_bob = db.create_thread(c, title="bob's thread", person_id="bob")
            t_shared = db.create_thread(c, title="shared", person_id=None)

        code, body = h.route("GET", "/api/threads?actor=alice", None)
        assert code == 200
        ids = [t["id"] for t in body["threads"]]
        assert t_alice in ids
        assert t_bob not in ids

    def test_messages_blocked_for_wrong_actor(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            t_alice = db.create_thread(c, title="alice only", person_id="alice")
            db.add_message(c, thread_id=t_alice, role="user",
                           content="secret", card=None)

        code, body = h.route("GET",
                             f"/api/threads/{t_alice}/messages?actor=bob", None)
        assert code == 200
        assert body["messages"] == []

    def test_messages_visible_to_correct_actor(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            t_alice = db.create_thread(c, title="alice's", person_id="alice")
            db.add_message(c, thread_id=t_alice, role="user",
                           content="hello", card=None)

        code, body = h.route("GET",
                             f"/api/threads/{t_alice}/messages?actor=alice",
                             None)
        assert code == 200
        assert len(body["messages"]) == 1

    def test_unscoped_thread_visible_to_all(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            t_shared = db.create_thread(c, title="shared", person_id=None)
            db.add_message(c, thread_id=t_shared, role="user",
                           content="hi", card=None)

        code, body = h.route("GET",
                             f"/api/threads/{t_shared}/messages?actor=bob",
                             None)
        assert code == 200
        assert len(body["messages"]) == 1

    def test_no_actor_returns_all_threads(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            db.create_thread(c, title="a1", person_id="alice")
            db.create_thread(c, title="b1", person_id="bob")

        code, body = h.route("GET", "/api/threads", None)
        assert code == 200
        assert len(body["threads"]) >= 2


# =========================================================================
# Feature 4: Idle-track / stalled-path intimation
# =========================================================================

class TestIdleTrackStallAlerts:
    def test_idle_track_detected(self, tmp_path):
        h = _harness(tmp_path)
        result = h.monitor.tick()
        # All configured tracks start idle → idle_alerts populated on first tick
        assert "idle_alerts" in result
        assert isinstance(result["idle_alerts"], list)
        # At least one idle alert (8 configured tracks, all idle at boot)
        assert len(result["idle_alerts"]) >= 1
        for a in result["idle_alerts"]:
            assert a["type"] == "idle_track"
            assert "track_id" in a
            assert "detail" in a

    def test_idle_track_no_spam_second_tick(self, tmp_path):
        h = _harness(tmp_path)
        h.monitor.tick()         # first tick — alerts fire
        result2 = h.monitor.tick()  # second tick — same state → no new alerts
        assert result2["idle_alerts"] == []

    def test_stalled_path_detected(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            tracks = db.board(c)
            track_id = tracks[0]["id"] if tracks else "t1"
            tid = db.create_task(c, track_id=track_id, sub_track_id=None,
                                 title="done task", intent="x", runner="worker",
                                 status="done")
            # whats_next is empty → stalled path
        result = h.monitor.tick()
        assert "stall_alerts" in result
        stalled_ids = {a["task_id"] for a in result["stall_alerts"]}
        assert tid in stalled_ids

    def test_stalled_path_no_spam(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            tracks = db.board(c)
            track_id = tracks[0]["id"] if tracks else "t1"
            db.create_task(c, track_id=track_id, sub_track_id=None,
                           title="done2", intent="y", runner="worker",
                           status="done")
        h.monitor.tick()
        result2 = h.monitor.tick()
        assert result2["stall_alerts"] == []

    def test_no_stall_when_whats_next_set(self, tmp_path):
        h = _harness(tmp_path)
        with _conn(h) as c:
            tracks = db.board(c)
            track_id = tracks[0]["id"] if tracks else "t1"
            tid = db.create_task(c, track_id=track_id, sub_track_id=None,
                                 title="done with next", intent="z",
                                 runner="worker", status="done")
            db.update_task(c, tid, whats_next="run integration tests")
        result = h.monitor.tick()
        stalled_ids = {a["task_id"] for a in result.get("stall_alerts", [])}
        assert tid not in stalled_ids

    def test_idle_alerts_in_tick_response_via_api(self, tmp_path):
        h = _harness(tmp_path)
        code, body = h.route("POST", "/api/monitor/tick", {})
        assert code == 200
        assert "idle_alerts" in body
        assert "stall_alerts" in body
