"""
A loaded trip comes back with its conversation (Dec 2026).

- chat messages carry the chat's conversation_id; when a trip is planned in a chat, the
  chat's messages without a trip are linked to it (link_conversation_to_trip)
- POST /api/chat/open_trip pins a trip (the user's own) to the chat and returns its messages
- /api/chat with active_trip_id re-pins the trip after a server restart
- /api/chat/history only for the user's own trip

The SQL runs on an in-memory SQLite database, so the UPDATE / INSERT semantics are real.
"""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

import navigation.chat_handler as ch
import tools.server as server

ALICE = "aaaaaaaa-0000-0000-0000-000000000001"
BOB = "bbbbbbbb-0000-0000-0000-000000000002"
TRIP_A = "11111111-0000-0000-0000-00000000000a"
TRIP_B = "11111111-0000-0000-0000-00000000000b"
BOBS_TRIP = "22222222-0000-0000-0000-00000000000c"


def make_db(with_conversation=True):
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    conv_col = ", conversation_id TEXT" if with_conversation else ""
    with engine.begin() as c:
        c.execute(text("CREATE TABLE trips (id TEXT PRIMARY KEY, user_id TEXT, title TEXT)"))
        c.execute(text(f"""CREATE TABLE chat_messages (id TEXT PRIMARY KEY, user_id TEXT, trip_id TEXT,
                          role TEXT, content TEXT, tool_calls TEXT{conv_col},
                          created_at TEXT)"""))
    return engine


def add_trip(engine, trip_id, user_id, title="Trip"):
    with engine.begin() as c:
        c.execute(text("INSERT INTO trips VALUES (:i, :u, :t)"), {"i": trip_id, "u": user_id, "t": title})


def add_msg(engine, trip_id, role, content, created_at, user_id=ALICE, conv=None):
    with engine.begin() as c:
        c.execute(text("INSERT INTO chat_messages (id, user_id, trip_id, role, content, tool_calls, "
                       "conversation_id, created_at) VALUES (:id, :u, :t, :r, :c, '[]', :conv, :at)"),
                  {"id": f"{content}-{created_at}", "u": user_id, "t": trip_id, "r": role,
                   "c": content, "conv": conv, "at": created_at})


def rows(engine):
    with engine.connect() as c:
        return c.execute(text("SELECT content, trip_id, conversation_id FROM chat_messages "
                              "ORDER BY rowid")).fetchall()


@pytest.fixture
def db(monkeypatch):
    engine = make_db()
    monkeypatch.setattr(ch, "get_engine", lambda: engine)
    monkeypatch.setattr(server, "get_engine", lambda: engine)
    monkeypatch.setattr(ch, "_HAS_CONVERSATION_COLUMN", True)
    return engine


def chat_session(user_id=ALICE, conv="page-1"):
    return {"user_id": user_id, "conversation_id": conv, "history": [], "active_trip_id": None}


# ── Storing + linking ─────────────────────────────────────────

def test_messages_store_the_conversation_id(db):
    ch._store_message(ALICE, None, "user", "hi", conversation_id="page-1")
    ch._store_message(ALICE, None, "assistant", "hello")  # old call shape still works
    ch._store_message(TRIP_A, "user", "old signature")
    assert rows(db) == [("hi", None, "page-1"), ("hello", None, None), ("old signature", TRIP_A, None)]


def test_store_without_migration_still_stores(monkeypatch):
    engine = make_db(with_conversation=False)
    monkeypatch.setattr(ch, "get_engine", lambda: engine)
    monkeypatch.setattr(ch, "_HAS_CONVERSATION_COLUMN", True)
    ch._store_message(ALICE, None, "user", "hi", conversation_id="page-1")
    with engine.connect() as c:
        assert c.execute(text("SELECT content FROM chat_messages")).fetchall() == [("hi",)]
    assert ch._HAS_CONVERSATION_COLUMN is False
    # ...and linking quietly does nothing
    assert ch.link_conversation_to_trip(chat_session(), TRIP_A) == 0


def test_messages_before_planning_get_the_trip(db):
    add_trip(db, TRIP_A, ALICE)
    s = chat_session()
    ch._store_message(ALICE, None, "user", "I want to go to Paris", conversation_id="page-1")
    ch._store_message(ALICE, None, "assistant", "How many days?", conversation_id="page-1")
    ch._store_message(ALICE, None, "user", "other tab", conversation_id="page-2")
    ch._store_message(BOB, None, "user", "bob, same conv id", conversation_id="page-1")
    assert ch.link_conversation_to_trip(s, TRIP_A) == 2
    assert rows(db) == [("I want to go to Paris", TRIP_A, "page-1"), ("How many days?", TRIP_A, "page-1"),
                        ("other tab", None, "page-2"), ("bob, same conv id", None, "page-1")]


def test_second_trip_in_the_same_chat_keeps_the_first_trips_messages(db):
    add_trip(db, TRIP_A, ALICE)
    add_trip(db, TRIP_B, ALICE)
    s = chat_session()
    ch._store_message(ALICE, None, "user", "plan Paris", conversation_id="page-1")
    ch.link_conversation_to_trip(s, TRIP_A)
    ch._store_message(ALICE, TRIP_A, "assistant", "Paris planned", conversation_id="page-1")
    ch._store_message(ALICE, None, "user", "now Rome", conversation_id="page-1")
    ch.link_conversation_to_trip(s, TRIP_B)
    assert [(c, t) for c, t, _ in rows(db)] == [("plan Paris", TRIP_A), ("Paris planned", TRIP_A),
                                                ("now Rome", TRIP_B)]


def test_anonymous_or_foreign_trip_links_nothing(db):
    add_trip(db, BOBS_TRIP, BOB)
    ch._store_message(ALICE, None, "user", "hi", conversation_id="page-1")
    assert ch.link_conversation_to_trip({"user_id": "anon", "conversation_id": "page-1"}, TRIP_A) == 0
    assert ch.link_conversation_to_trip(chat_session(), BOBS_TRIP) == 0  # not Alice's trip
    assert ch.link_conversation_to_trip(chat_session(), "not-saved-anon-trip") == 0
    assert rows(db) == [("hi", None, "page-1")]


def test_planning_a_trip_in_the_chat_links_the_chat(db, monkeypatch):
    """The hook in _run_tool (chat and start-form paths both plan through it)."""
    add_trip(db, TRIP_A, ALICE)
    ch._store_message(ALICE, None, "user", "Poznań to Paris, 3 days", conversation_id="page-1")
    monkeypatch.setattr(ch, "dispatch", lambda name, args: {
        "status": "success", "trip": {"id": TRIP_A}, "daily_schedules": []})
    s = chat_session()
    call = SimpleNamespace(id="call_1", function=SimpleNamespace(
        name="plan_route", arguments=json.dumps({"origin": "Poznań", "destination": "Paris"})))
    ch._run_tool(s, call, [])
    assert s["active_trip_id"] == TRIP_A
    assert rows(db) == [("Poznań to Paris, 3 days", TRIP_A, "page-1")]


# ── Endpoints ─────────────────────────────────────────────────

@pytest.fixture
def client(db, monkeypatch):
    def fake_create(user_id=None, trip_id=None, lang="pl", load_history=True):
        return {"history": [{"role": "system", "content": "PROMPT"}], "user_id": user_id,
                "trip_id": trip_id, "lang": lang, "active_trip_id": trip_id}

    sent = []

    def fake_send(chat, message, trip_id=None, user_location=None):
        sent.append({"trip_id": trip_id, "active": chat.get("active_trip_id"),
                     "history": list(chat["history"])})
        return {"status": "success", "text": "ok", "tool_calls": []}

    monkeypatch.setattr(server, "create_chat_session", fake_create)
    monkeypatch.setattr(server, "send_message", fake_send)
    server._CHAT_SESSIONS.clear()
    add_trip(db, TRIP_A, ALICE, "Poznań to Paryż")
    add_trip(db, BOBS_TRIP, BOB, "Bob's")
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        c.sent = sent
        yield c
    server._CHAT_SESSIONS.clear()


def login(c, user_id=ALICE):
    with c.session_transaction() as s:
        s["user_id"] = user_id


def open_trip(c, trip_id, conv="page-1"):
    return c.post("/api/chat/open_trip", json={"trip_id": trip_id, "conversation_id": conv})


def test_open_trip_needs_login_and_own_trip(client):
    assert open_trip(client, TRIP_A).status_code == 401
    login(client)
    assert open_trip(client, BOBS_TRIP).status_code == 404
    assert open_trip(client, "not-a-uuid").status_code == 404
    assert open_trip(client, "33333333-0000-0000-0000-000000000000").status_code == 404
    assert client.post("/api/chat/open_trip", json={}).status_code == 404


def test_open_trip_pins_the_trip_and_returns_its_conversation(client, db):
    for i in range(40):
        add_msg(db, TRIP_A, "user" if i % 2 == 0 else "assistant", f"m{i:02d}", f"2026-11-01 10:{i:02d}:00")
    add_msg(db, TRIP_A, "system", "internal note", "2026-11-01 11:00:00")
    add_msg(db, BOBS_TRIP, "user", "bob's message", "2026-11-01 10:00:00", user_id=BOB)
    login(client)
    client.post("/api/chat", json={"message": "earlier chat", "conversation_id": "page-1"})
    server._CHAT_SESSIONS[f"{ALICE}:page-1"]["slot_state"] = {"destination": "Rome"}

    r = open_trip(client, TRIP_A)
    assert r.status_code == 200
    data = r.get_json()
    assert data["trip_id"] == TRIP_A and data["title"] == "Poznań to Paryż"
    assert [m["content"] for m in data["messages"]] == [f"m{i:02d}" for i in range(40)]  # no system
    assert set(data["messages"][0]) == {"role", "content", "created_at"}

    chat = server._CHAT_SESSIONS[f"{ALICE}:page-1"]
    assert chat["active_trip_id"] == TRIP_A and chat["trip_id"] == TRIP_A
    assert chat["slot_state"] is None
    assert chat["history"][0] == {"role": "system", "content": "PROMPT"}
    assert len(chat["history"]) == 1 + server._TRIP_CHAT_FOR_MODEL
    assert chat["history"][1]["content"] == "m10" and chat["history"][-1]["content"] == "m39"
    assert all(m["content"] != "earlier chat" for m in chat["history"])
    with client.session_transaction() as s:
        assert s["active_trip_id"] == TRIP_A

    # The next message goes to the model with the trip
    client.post("/api/chat", json={"message": "add a McDonald's on day 3", "conversation_id": "page-1"})
    assert client.sent[-1]["trip_id"] == TRIP_A


def test_ui_gets_at_most_the_last_100_messages(client, db):
    for i in range(120):
        add_msg(db, TRIP_A, "user", f"m{i:03d}", f"2026-11-01 {10 + i // 60:02d}:{i % 60:02d}:00")
    login(client)
    msgs = open_trip(client, TRIP_A).get_json()["messages"]
    assert len(msgs) == server._TRIP_CHAT_FOR_UI == 100
    assert msgs[0]["content"] == "m020" and msgs[-1]["content"] == "m119"


def test_trip_without_messages_opens_with_an_empty_list(client):
    login(client)
    data = open_trip(client, TRIP_A).get_json()
    assert data["status"] == "success" and data["messages"] == []


def test_chat_after_server_restart_repins_the_shown_trip(client, db):
    add_msg(db, TRIP_A, "user", "plan Paris", "2026-11-01 10:00:00")
    login(client)
    server._CHAT_SESSIONS.clear()  # restart
    client.post("/api/chat", json={"message": "add a McDonald's on day 3",
                                   "conversation_id": "page-1", "active_trip_id": TRIP_A})
    sent = client.sent[-1]
    assert sent["trip_id"] == TRIP_A and sent["active"] == TRIP_A
    assert [m["content"] for m in sent["history"][1:]] == ["plan Paris"]


def test_chat_ignores_someone_elses_trip_in_the_payload(client):
    login(client)
    for bad in (BOBS_TRIP, "not-a-uuid"):
        client.post("/api/chat", json={"message": "hi", "conversation_id": f"conv-{bad[:4]}",
                                       "active_trip_id": bad})
        assert client.sent[-1]["trip_id"] is None and client.sent[-1]["active"] is None


def test_chat_ignores_the_payload_trip_when_logged_out(client):
    client.post("/api/chat", json={"message": "hi", "conversation_id": "page-x", "active_trip_id": TRIP_A})
    assert client.sent[-1]["trip_id"] is None


def test_chat_keeps_the_session_when_it_already_has_the_trip(client, db):
    login(client)
    open_trip(client, TRIP_A)
    client.post("/api/chat", json={"message": "one", "conversation_id": "page-1", "active_trip_id": TRIP_A})
    chat = server._CHAT_SESSIONS[f"{ALICE}:page-1"]
    chat["history"].append({"role": "user", "content": "one"})
    client.post("/api/chat", json={"message": "two", "conversation_id": "page-1", "active_trip_id": TRIP_A})
    # not reloaded from the DB (would have dropped "one")
    assert client.sent[-1]["history"][-1]["content"] == "one"


def test_history_endpoint_checks_the_owner(client, db):
    # created_at NULL: SQLite returns timestamps as text, the (unchanged) endpoint expects datetimes
    add_msg(db, TRIP_A, "user", "alice's", None)
    add_msg(db, BOBS_TRIP, "user", "bob's", "2026-11-01 10:00:00", user_id=BOB)
    assert client.get(f"/api/chat/history?trip_id={TRIP_A}").status_code == 401
    assert client.get("/api/chat/history").get_json() == {"status": "success", "messages": []}
    login(client)
    assert client.get(f"/api/chat/history?trip_id={BOBS_TRIP}").status_code == 404
    assert client.get("/api/chat/history?trip_id=not-a-uuid").status_code == 404
    r = client.get(f"/api/chat/history?trip_id={TRIP_A}")
    assert r.status_code == 200
    assert [m["content"] for m in r.get_json()["messages"]] == ["alice's"]
    assert set(r.get_json()["messages"][0]) == {"id", "role", "content", "created_at"}


def test_send_message_and_form_store_with_the_chat_id(monkeypatch):
    stored = []
    monkeypatch.setattr(ch, "_store_message", lambda *a, **k: stored.append((a, k)))
    s = ch.create_chat_session(user_id=ALICE, load_history=False)
    s["conversation_id"] = "page-1"
    s["client"] = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **k: (_ for _ in ()).throw(RuntimeError("offline")))))
    ch.send_message(s, "Hello")
    assert stored[0] == ((ALICE, None, "user", "Hello"), {"conversation_id": "page-1"})

    stored.clear()
    monkeypatch.setattr(ch, "_run_tool", lambda *a, **k: None)
    monkeypatch.setattr(ch, "_finish_after_tools", lambda *a, **k: {"status": "success", "tool_calls": []})
    ch.send_form(s, {"mode": "direct", "origin": "Poznań", "destination": "Paris", "days": 3})
    assert stored and stored[0][1] == {"conversation_id": "page-1"}


def test_restored_assistant_messages_have_no_slot_state_block(client, db):
    add_msg(db, TRIP_A, "assistant",
            'Your trip is planned.\n<slot_state>{"trip_type": "one_way"}</slot_state>', "2026-11-01 10:00:00")
    add_msg(db, TRIP_A, "user", "keep <slot_state> as typed", "2026-11-01 10:01:00")
    login(client)
    msgs = open_trip(client, TRIP_A).get_json()["messages"]
    assert [m["content"] for m in msgs] == ["Your trip is planned.", "keep <slot_state> as typed"]
    chat = server._CHAT_SESSIONS[f"{ALICE}:page-1"]
    assert chat["history"][1]["content"] == "Your trip is planned."


def test_reply_after_tools_is_stored_without_the_slot_state_block(monkeypatch):
    stored = []
    monkeypatch.setattr(ch, "_store_message", lambda *a, **k: stored.append(a))
    reply = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content='Planned!\n<slot_state>{"pace": "relaxed"}</slot_state>', tool_calls=None))])
    s = ch.create_chat_session(user_id=ALICE, load_history=False)
    s["client"] = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: reply)))
    result = ch._finish_after_tools(s, [{"function_name": "plan_route", "arguments": {}, "result": {}}], None)
    assert result["text"] == "Planned!"
    assert stored[-1][3] == "Planned!"


# ── A new trip planned after another trip was loaded (review 2) ──

from openai.types.chat import ChatCompletionMessage, ChatCompletionMessageToolCall  # noqa: E402

FORM = {"mode": "direct", "origin": "Poznań", "destination": "Rome", "days": 3}


def _reply(text=None, plan=False):
    calls = [ChatCompletionMessageToolCall(id="call_plan", type="function", function={
        "name": "plan_route", "arguments": json.dumps({"origin": "Poznań", "destination": "Rome"})})] \
        if plan else None
    return SimpleNamespace(choices=[SimpleNamespace(message=ChatCompletionMessage(
        role="assistant", content=text, tool_calls=calls))])


@pytest.fixture(params=[True, False], ids=["migrated", "no-migration"])
def turn_db(request, monkeypatch):
    engine = make_db(with_conversation=request.param)
    monkeypatch.setattr(ch, "get_engine", lambda: engine)
    monkeypatch.setattr(ch, "_HAS_CONVERSATION_COLUMN", True)
    for name in ("_build_system_injections",):
        monkeypatch.setattr(ch, name, lambda *a, **k: [])
    for name in ("extract_memories_from_message", "log_interaction", "log_chat_turn"):
        monkeypatch.setattr(ch, name, lambda *a, **k: None)
    monkeypatch.setattr(ch, "dispatch", lambda name, args: {
        "status": "success", "trip": {"id": TRIP_B}, "daily_schedules": []})
    add_trip(engine, TRIP_A, ALICE, "Poznań to Paris")
    add_trip(engine, TRIP_B, ALICE, "Poznań to Rome")
    return engine


def session_on_loaded_trip_a(replies):
    """A chat session as after /api/chat/open_trip(A) in page-2."""
    s = ch.create_chat_session(user_id=ALICE, load_history=False)
    s.update(conversation_id="page-2", trip_id=TRIP_A, active_trip_id=TRIP_A, slot_state=None)
    queue = list(replies)
    s["client"] = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **k: queue.pop(0))))
    return s


def trip_rows(engine):
    with engine.connect() as c:
        return c.execute(text("SELECT content, trip_id FROM chat_messages ORDER BY rowid")).fetchall()


def test_new_trip_planned_in_the_chat_after_loading_another(turn_db):
    s = session_on_loaded_trip_a([_reply("Day 2 is Berlin."), _reply(plan=True), _reply("Rome trip planned."),
                                  _reply("You're welcome.")])
    assert ch.send_message(s, "What's on day 2?", trip_id=TRIP_A)["status"] == "success"
    assert ch.send_message(s, "Plan a new trip to Rome", trip_id=TRIP_A)["status"] == "success"
    assert s["trip_id"] == s["active_trip_id"] == TRIP_B
    # next turn: the server passes the chat's active trip
    ch.send_message(s, "thanks", trip_id=s["active_trip_id"])
    assert trip_rows(turn_db) == [
        ("What's on day 2?", TRIP_A), ("Day 2 is Berlin.", TRIP_A),
        ("Plan a new trip to Rome", TRIP_B), ("Rome trip planned.", TRIP_B),
        ("thanks", TRIP_B), ("You're welcome.", TRIP_B)]


def test_new_trip_from_the_form_after_loading_another(turn_db):
    s = session_on_loaded_trip_a([_reply("Day 2 is Berlin."), _reply("Rome trip planned.")])
    ch.send_message(s, "What's on day 2?", trip_id=TRIP_A)
    result = ch.send_form(s, FORM)
    assert result["status"] == "success"
    assert s["trip_id"] == s["active_trip_id"] == TRIP_B
    rows_ = trip_rows(turn_db)
    assert rows_[:2] == [("What's on day 2?", TRIP_A), ("Day 2 is Berlin.", TRIP_A)]
    assert [t for _, t in rows_[2:]] == [TRIP_B, TRIP_B] and rows_[3][0] == "Rome trip planned."


def test_changing_the_loaded_trip_keeps_it(turn_db, monkeypatch):
    """modify_route of the loaded trip returns the same id: nothing moves."""
    monkeypatch.setattr(ch, "dispatch", lambda name, args: {
        "status": "success", "trip": {"id": TRIP_A}, "daily_schedules": []})
    s = session_on_loaded_trip_a([_reply(plan=True), _reply("Updated.")])
    ch.send_message(s, "Make it 4 days", trip_id=TRIP_A)
    assert s["trip_id"] == s["active_trip_id"] == TRIP_A
    assert trip_rows(turn_db) == [("Make it 4 days", TRIP_A), ("Updated.", TRIP_A)]


def test_someone_elses_trip_id_from_a_tool_moves_nothing(turn_db, monkeypatch):
    add_trip(turn_db, BOBS_TRIP, BOB)
    monkeypatch.setattr(ch, "dispatch", lambda name, args: {
        "status": "success", "trip": {"id": BOBS_TRIP}, "daily_schedules": []})
    s = session_on_loaded_trip_a([_reply(plan=True), _reply("Planned.")])
    ch.send_message(s, "Plan something", trip_id=TRIP_A)
    # Nothing of Alice's chat lands in Bob's trip
    assert trip_rows(turn_db) == [("Plan something", TRIP_A), ("Planned.", TRIP_A)]
    assert s["trip_id"] == TRIP_A
