def test_chat_creates_thread_and_messages(harness):
    s, body = harness.route("POST", "/api/chat", {"content": "Status of dev verification?"})
    assert s == 200 and body["ok"]
    tid = body["thread_id"]
    assert body["user"]["role"] == "user"
    assert body["assistant"]["role"] == "assistant"
    s2, msgs = harness.route("GET", f"/api/threads/{tid}/messages", None)
    assert s2 == 200 and len(msgs["messages"]) == 2


def test_chat_empty_content_400(harness):
    s, _ = harness.route("POST", "/api/chat", {"content": "   "})
    assert s == 400


def test_chat_continues_existing_thread(harness):
    _, b1 = harness.route("POST", "/api/chat", {"content": "hi"})
    tid = b1["thread_id"]
    harness.route("POST", "/api/chat", {"thread_id": tid, "content": "again"})
    _, msgs = harness.route("GET", f"/api/threads/{tid}/messages", None)
    assert len(msgs["messages"]) == 4


def test_threads_list_endpoint(harness):
    harness.route("POST", "/api/chat", {"content": "first"})
    s, body = harness.route("GET", "/api/threads", None)
    assert s == 200 and len(body["threads"]) >= 1


def test_dispatch_with_thread_appends_dispatch_card(harness):
    _, t = harness.route("POST", "/api/threads", {"title": "work"})
    tid = t["thread_id"]
    s, d = harness.route("POST", "/api/dispatch", {
        "intent": "verify dev build", "track_id": "track-dev-verify",
        "runner": "claude_cli", "branch": "develop", "thread_id": tid})
    assert s == 200 and d["ok"]
    _, msgs = harness.route("GET", f"/api/threads/{tid}/messages", None)
    cards = [m["card"] for m in msgs["messages"] if m["card"]]
    assert cards and cards[0]["kind"] == "dispatch"
    assert cards[0]["task_id"] == d["task_id"]


def test_dispatch_card_shows_gate_on_protected_branch(harness):
    _, t = harness.route("POST", "/api/threads", {"title": "promo"})
    tid = t["thread_id"]
    harness.route("POST", "/api/dispatch", {
        "intent": "promote to main", "track_id": "track-main-release",
        "runner": "claude_cli", "branch": "main", "thread_id": tid})
    _, msgs = harness.route("GET", f"/api/threads/{tid}/messages", None)
    card = next(m["card"] for m in msgs["messages"] if m["card"])
    assert card["requires_gate"] is True
    assert card["status"] == "blocked"


def test_orchestrator_runner_preferred(harness, monkeypatch):
    from director import chat, db
    monkeypatch.delenv("CAPTAIN_DISABLE_LIVE", raising=False)
    calls = []

    def fake_live_reply(config, system, content, runner=None):
        calls.append(runner)
        return "orchestrator says hi"

    monkeypatch.setattr(chat, "live_reply", fake_live_reply)
    with harness.conn() as c:
        board = db.board(c)
    text, _inferred, _action = chat.reply(harness, board, "hello")
    assert text.startswith("orchestrator says hi")
    assert "### 🧭 Work Tracks" in text  # deterministic format footer appended
    orch_id = harness.config["program"]["orchestrator_runner"]
    assert calls and calls[0]["id"] == orch_id


def test_route_runner_tiering(harness):
    from director import chat
    cfg = harness.config
    assert chat.route_runner(cfg, "let's plan the architecture refactor") == "aihub"
    assert chat.route_runner(cfg, "check ci pipeline status") == "bash"
    assert chat.route_runner(cfg, "fix a small bug in module") == "opencode"


def test_chat_persists_under_me_actor_and_reload_lists_history(harness, monkeypatch):
    monkeypatch.delenv("DIRECTOR_DEFAULT_USER", raising=False)
    s, me = harness.route("GET", "/api/me", None, headers={})
    assert s == 200
    actor = me["person_id"]
    s, chat = harness.route("POST", "/api/chat", {
        "content": "Status of dev verification?", "actor": actor,
        "mode": "dry_run"})
    assert s == 200
    tid = chat["thread_id"]
    # Simulated page reload: list threads for ME.person_id and fetch messages.
    s, tl = harness.route("GET", f"/api/threads?actor={actor}", None)
    assert s == 200
    match = [t for t in tl["threads"] if t["id"] == tid]
    assert match and match[0]["person_id"] == actor
    s, msgs = harness.route(
        "GET", f"/api/threads/{tid}/messages?actor={actor}", None)
    assert s == 200
    assert [m["role"] for m in msgs["messages"]] == ["user", "assistant"]
    assert msgs["messages"][0]["content"] == "Status of dev verification?"


def test_chat_without_actor_tags_me_identity(harness):
    headers = {"Cf-Access-Authenticated-User-Email": "vishnu@example.com"}
    s, me = harness.route("GET", "/api/me", None, headers=headers)
    assert s == 200 and me["person_id"] == "vishnu@example.com"
    s, chat = harness.route("POST", "/api/chat", {
        "content": "hello", "mode": "dry_run"}, headers=headers)
    assert s == 200
    tid = chat["thread_id"]
    s, tl = harness.route(
        "GET", "/api/threads?actor=vishnu@example.com", None)
    assert s == 200
    assert any(t["id"] == tid and t["person_id"] == "vishnu@example.com"
               for t in tl["threads"])
    s, msgs = harness.route(
        "GET", f"/api/threads/{tid}/messages?actor=vishnu@example.com", None)
    assert s == 200 and len(msgs["messages"]) == 2
