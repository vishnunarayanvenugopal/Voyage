"""Phase 2c: natural chat, auto-track inference, per-user tracks, track-wise cost."""
from director import chat, db


# ---- auto-track inference --------------------------------------------------

def _board(harness):
    with harness.conn() as c:
        return db.board(c, scope=harness.scope)


def test_infer_track_matches_work(harness):
    board = _board(harness)
    inf = chat.infer_track(board, "let's improve coverage please")
    assert inf and inf["track_id"] == "track-coverage"
    assert inf["confident"] is True


def test_infer_track_main_release(harness):
    inf = chat.infer_track(_board(harness), "start the functional migration")
    assert inf and inf["track_id"] == "track-func-migration"


def test_infer_track_unclear_returns_none(harness):
    assert chat.infer_track(_board(harness), "zxqw blorptang") is None


def test_smalltalk_detection():
    assert chat.is_smalltalk("hi")
    assert chat.is_smalltalk("hello there")
    assert not chat.is_smalltalk("promote the release to main right now please")


# ---- natural chat replies (never robotic) ----------------------------------

def test_chat_greeting_is_warm_not_robotic(harness):
    _, b = harness.route("POST", "/api/chat", {"content": "hi"})
    reply = b["assistant"]["content"]
    assert "Name a track" not in reply
    assert "Captain" not in reply  # rebranded to VOYAGE — no Captain anywhere


def test_chat_infers_track_and_returns_it(harness):
    _, b = harness.route("POST", "/api/chat", {"content": "improve coverage"})
    assert b["inferred"] and b["inferred"]["track_id"] == "track-coverage"
    assert b["assistant"]["card"]["kind"] == "track_infer"


def test_chat_unclear_asks_which_track(harness):
    _, b = harness.route("POST", "/api/chat", {"content": "zxqw blorptang"})
    reply = b["assistant"]["content"]
    assert b["inferred"] is None
    assert "Which one fits" in reply


# ---- per-user configurable tracks ------------------------------------------

def test_create_edit_delete_track(harness):
    s, b = harness.route("POST", "/api/tracks", {
        "name": "Performance & Load", "description": "load tests",
        "sub_tracks": "Baseline, Soak Test"})
    assert s == 200 and b["ok"]
    tid = b["track_id"]
    _, tr = harness.route("GET", "/api/tracks", None)
    t = next(x for x in tr["tracks"] if x["id"] == tid)
    assert t["name"] == "Performance & Load"
    assert len(t["sub_tracks"]) == 2

    harness.route("POST", "/api/tracks/edit", {"track_id": tid, "name": "Perf"})
    _, tr2 = harness.route("GET", "/api/tracks", None)
    assert next(x for x in tr2["tracks"] if x["id"] == tid)["name"] == "Perf"

    ss, sb = harness.route("POST", "/api/subtracks", {"track_id": tid, "name": "Spike"})
    assert sb["ok"]
    harness.route("POST", "/api/subtracks/delete", {"sub_track_id": sb["sub_track_id"]})

    harness.route("POST", "/api/tracks/delete", {"track_id": tid})
    _, tr3 = harness.route("GET", "/api/tracks", None)
    assert not any(x["id"] == tid for x in tr3["tracks"])


def test_create_track_requires_name(harness):
    s, _ = harness.route("POST", "/api/tracks", {"name": "  "})
    assert s == 400


# ---- cost by work track -----------------------------------------------------

def test_cost_breakdown_by_track(harness):
    harness.route("POST", "/api/dispatch", {
        "intent": "fill coverage gaps", "track_id": "track-coverage",
        "runner": "claude_cli", "branch": "develop"})
    s, body = harness.route("GET", "/api/cost", None)
    assert s == 200
    assert "by_track" in body and "by_category" in body
    names = [r["track"] for r in body["by_track"]]
    assert "Coverage Enhancement" in names
    costs = [r["cost"] or 0 for r in body["by_track"]]
    assert costs == sorted(costs, reverse=True)
