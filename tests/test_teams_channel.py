"""Teams as the phone channel: only his words are commands, and text only ever
goes to a Microsoft workflow host."""

from __future__ import annotations

import asyncio

import pytest

from app import chat_watch, store, teams_bridge, teams_channel

HOOK = "https://prod-00.westeurope.logic.azure.com/workflows/abc/triggers/manual/paths/invoke"
CHAT = "Asta channel"


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("ASTA_TEAMS_CHANNEL_CHAT", CHAT)
    monkeypatch.setenv("ASTA_TEAMS_WEBHOOK_URL", HOOK)
    monkeypatch.setattr(teams_bridge, "enabled", lambda: True)


class _Resp:
    def __init__(self, code):
        self.status_code = code


class _Client:
    """Stands in for httpx.AsyncClient and records every POST."""
    posts: list = []
    code = 202

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None):
        _Client.posts.append((url, json))
        return _Resp(_Client.code)


@pytest.fixture
def http(monkeypatch):
    _Client.posts = []
    _Client.code = 202
    monkeypatch.setattr(teams_channel.httpx, "AsyncClient", _Client)
    return _Client


@pytest.mark.parametrize("url,ok", [
    (HOOK, True),
    ("https://default123.environment.api.powerplatform.com/powerautomate/automations/x", True),
    ("http://prod-00.westeurope.logic.azure.com/workflows/abc", False),       # not https
    ("https://logic.azure.com.attacker.example/workflows", False),            # lookalike
    ("https://attacker.example/?h=.logic.azure.com", False),                  # host is what counts
    ("https://hooks.slack.com/services/x", False),
    ("", False),
])
def test_only_microsoft_workflow_hosts_are_accepted(url, ok):
    assert teams_channel.webhook_ok(url) is ok


def test_off_without_a_chat(monkeypatch):
    monkeypatch.delenv("ASTA_TEAMS_CHANNEL_CHAT", raising=False)
    monkeypatch.setattr(teams_bridge, "enabled", lambda: True)
    assert not teams_channel.enabled()


def test_send_posts_one_adaptive_card(on, http):
    assert asyncio.run(teams_channel.send("Build is green")) is True
    (url, body), = http.posts
    assert url == HOOK
    att, = body["attachments"]
    assert att["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert att["content"]["body"][0]["text"] == "Build is green"


def test_send_refuses_a_non_microsoft_webhook(on, http, monkeypatch):
    monkeypatch.setenv("ASTA_TEAMS_WEBHOOK_URL", "https://attacker.example/hook")
    assert asyncio.run(teams_channel.send("secret booking details")) is False
    assert http.posts == []


def test_send_reports_a_failed_post(on, http):
    http.code = 400
    assert asyncio.run(teams_channel.send("x")) is False


def test_without_a_webhook_the_reply_goes_into_the_chat_as_automatic(on, http, monkeypatch):
    monkeypatch.delenv("ASTA_TEAMS_WEBHOOK_URL")
    sent = []

    async def fake_send_automatic(chat, text, files=None, allow_group=False):
        sent.append((chat, text, files, allow_group))
        return "ok"

    monkeypatch.setattr(teams_bridge, "send_automatic", fake_send_automatic)
    assert asyncio.run(teams_channel.send("hello")) is True
    # His chat with Asta may be a group chat (him + the Flow bot).
    assert sent == [(CHAT, "hello", None, True)] and http.posts == []


def test_a_file_goes_into_his_chat_as_an_attachment(on, monkeypatch, tmp_path):
    from app import attachments
    f = tmp_path / "plan.pdf"
    f.write_bytes(b"%PDF-1.4")
    sent = []

    async def fake_send_automatic(chat, text, files=None, allow_group=False):
        sent.append((chat, text, files, allow_group))
        return "ok"

    monkeypatch.setattr(attachments, "check", lambda paths, home=None: [str(f)])
    monkeypatch.setattr(teams_bridge, "send_automatic", fake_send_automatic)
    assert asyncio.run(teams_channel.send_file(str(f), "Plan #1")) is True
    assert sent == [(CHAT, "Plan #1", [str(f)], True)]


def test_a_group_chat_send_still_obeys_the_send_only_list(monkeypatch):
    monkeypatch.setenv("ASTA_TEAMS_SEND_ONLY_TO", "Asta")
    with pytest.raises(teams_bridge.SendHeld):
        asyncio.run(teams_bridge.send_automatic("Team Room", "x", allow_group=True))


def _row(key, at, text, sender="Arun"):
    return {"key": key, "sent_at": at, "text": text, "sender": sender}


def test_only_his_new_unhandled_words_are_commands(monkeypatch):
    monkeypatch.setattr(chat_watch, "written_by_him",
                        lambda r, chat="": r["sender"] == "Arun" and r["key"] != "auto")
    rows = [
        _row("old", 100, "before the watermark"),
        _row("bot", 210, "Build is green", sender="Workflows"),
        _row("other", 220, "do something for me", sender="Someone Else"),
        _row("auto", 230, "a line Asta sent as him"),
        _row("blank", 240, "   "),
        _row("b", 260, "second"),
        _row("a", 250, "first"),
    ]
    got = teams_channel.new_commands(rows, CHAT, seen=200)
    assert [r["key"] for r in got] == ["a", "b"]


def test_a_handled_message_is_not_run_twice(monkeypatch):
    monkeypatch.setattr(chat_watch, "written_by_him", lambda r, chat="": True)
    teams_channel._mark_handled("a")
    got = teams_channel.new_commands([_row("a", 300, "status?")], CHAT, seen=0)
    assert got == []


def test_first_start_does_not_replay_history(on, monkeypatch):
    store.kv_set(teams_channel.SEEN_KEY, "")
    monkeypatch.setattr(chat_watch, "written_by_him", lambda r, chat="": True)
    turns = []

    async def read_history(chat, limit=20):
        return [_row("old", 1.0, "an old message")]

    async def handle(text):
        turns.append(text)
        raise asyncio.CancelledError     # stop the loop after one pass

    async def no_sleep(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(teams_bridge, "read_history", read_history)
    monkeypatch.setattr(teams_channel.asyncio, "sleep", no_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(teams_channel.poll_loop(handle))
    assert turns == []


def test_the_sweep_never_treats_his_channel_chat_as_a_colleague(monkeypatch):
    """Live, 8 Dec: Asta's own health post in his channel chat came back as a
    'teams-chat' attention item — a loop in the making."""
    monkeypatch.setenv("ASTA_TEAMS_CHANNEL_CHAT", "Asta")
    assert chat_watch._is_his_channel("Asta") and chat_watch._is_his_channel(" asta ")
    assert not chat_watch._is_his_channel("Alex Example")
    monkeypatch.setenv("ASTA_TEAMS_CHANNEL_CHAT", "")
    assert not chat_watch._is_his_channel("Asta")


@pytest.mark.parametrize("threads_on", ["1", "0"])
def test_a_hot_read_of_his_channel_chat_opens_nothing(monkeypatch, threads_on):
    """Live, 9 Dec: the rail watcher saw the Asta chat bold and swept it directly,
    past candidates()'s filter; Asta's own Workflows cards came back as pushes
    ("Workflows in Asta: …") three times in one morning."""
    monkeypatch.setenv("ASTA_TEAMS_CHANNEL_CHAT", "Asta")
    monkeypatch.setenv("ASTA_THREADS", threads_on)
    opened = []

    async def new_in(chat, *a, **k):
        opened.append(chat)
        return []
    monkeypatch.setattr(chat_watch, "new_in", new_in)
    monkeypatch.setattr(chat_watch, "_held_all", lambda: ["Asta"])
    monkeypatch.setattr(chat_watch, "_inflight_all", lambda: ["Asta"])
    asyncio.run(chat_watch.sweep(only=["Asta"]))
    assert opened == []


# --- Asta's cards stay unread for him (9 Dec) ---------------------------------

def test_his_asta_chat_is_given_back_unread_after_a_read(monkeypatch):
    monkeypatch.setenv("ASTA_TEAMS_CHANNEL_CHAT", CHAT)
    cards = [{"sender": "Workflows", "text": "📅 Standup in 10 min"}]
    assert teams_bridge.gives_back_unread(CHAT, cards)
    room = [{"sender": "Alex Example", "text": "ready"}, {"sender": "Sam Example", "text": "fyi"}]
    assert not teams_bridge.gives_back_unread("Example Team Room", room)


def test_an_unread_asta_chat_is_read_once_then_only_on_the_recheck():
    assert teams_channel.due(False, None, 1000.0)
    assert teams_channel.due(None, None, 1000.0), "rail not reporting: read as before"
    assert teams_channel.due(True, None, 1000.0), "first pass while unread: read once"
    assert not teams_channel.due(True, 1000.0, 1020.0)
    assert not teams_channel.due(True, 1000.0, 1000.0 + teams_channel.UNREAD_RECHECK_SECONDS - 1)
    assert teams_channel.due(True, 1000.0, 1000.0 + teams_channel.UNREAD_RECHECK_SECONDS)


def test_the_poll_stops_opening_an_unread_asta_chat(monkeypatch):
    """Card lands → chat bold for him → one read (catches a command sent just
    before it) → no more opening while it stays bold → he reads it → normal."""
    monkeypatch.setenv("ASTA_TEAMS_CHANNEL_CHAT", CHAT)
    reads: list[float] = []
    clock = {"t": 10_000.0}
    bold = {"on": True}
    passes = {"n": 0}

    async def read_history(chat, limit=20):
        reads.append(clock["t"])
        return []

    async def tick(_):
        passes["n"] += 1
        clock["t"] += teams_channel.POLL_SECONDS
        if passes["n"] == 5:
            bold["on"] = False                 # he opened the chat
        if passes["n"] >= 7:
            raise asyncio.CancelledError

    async def handle(text):
        return ""

    monkeypatch.setattr(teams_bridge, "read_history", read_history)
    monkeypatch.setattr(teams_channel.asyncio, "sleep", tick)
    monkeypatch.setattr(teams_channel.time, "time", lambda: clock["t"])
    monkeypatch.setattr(teams_channel, "unread_for_him", lambda chat: bold["on"])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(teams_channel.poll_loop(handle))
    start = 10_000.0
    step = teams_channel.POLL_SECONDS
    assert reads[0] == start, "read once when it turned unread"
    assert all(t >= start + 5 * step for t in reads[1:]), reads
    assert len(reads) == 3, "back to every pass once he has read it"


def test_unread_comes_from_the_rail_without_opening_anything(monkeypatch):
    monkeypatch.setattr(chat_watch, "rail_alive", lambda now=None: True)
    monkeypatch.setitem(chat_watch._RAIL, "unread", {CHAT})
    assert teams_channel.unread_for_him(CHAT.lower()) is True
    monkeypatch.setitem(chat_watch._RAIL, "unread", set())
    assert teams_channel.unread_for_him(CHAT) is False
    monkeypatch.setattr(chat_watch, "rail_alive", lambda now=None: False)
    assert teams_channel.unread_for_him(CHAT) is None


# --- "hold all sends" is about colleagues, never his own Asta chat (9 Dec) ------

def test_the_send_hold_never_blocks_his_own_asta_chat(monkeypatch):
    from app import steward
    monkeypatch.setenv("ASTA_TEAMS_CHANNEL_CHAT", CHAT)
    steward.hold_sends(True)
    try:
        assert not steward.held_for(CHAT), "a plan PDF to his own chat must go"
        assert steward.held_for("Alex Example"), "a colleague stays held"
    finally:
        steward.hold_sends(False)


def test_a_file_to_his_asta_chat_reaches_the_browser_while_sends_are_held(monkeypatch, tmp_path):
    from app import steward
    monkeypatch.setenv("ASTA_TEAMS_CHANNEL_CHAT", CHAT)
    monkeypatch.setattr(teams_channel, "enabled", lambda: True)
    pdf = tmp_path / "plan-1.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    monkeypatch.setattr("app.attachments.check", lambda paths: [str(pdf)])
    sent: list[tuple] = []

    async def send_message(chat, text, allow_group=False, files=None):
        sent.append((chat, files))
        return chat

    monkeypatch.setattr(teams_bridge, "send_message", send_message)
    steward.hold_sends(True)
    try:
        assert asyncio.run(teams_channel.send_file(str(pdf), "Plan #1 — test"))
        assert sent == [(CHAT, [str(pdf)])]
        sent.clear()
        with pytest.raises(PermissionError):
            asyncio.run(teams_bridge.send_automatic("Alex Example", "hi", files=[str(pdf)]))
        assert sent == []
    finally:
        steward.hold_sends(False)


def test_a_stale_hold_on_his_asta_chat_never_wakes_the_watcher(monkeypatch):
    """9 Dec: one of Asta's own cards was held at 11:44; the sweeps skip his chat,
    so it was never released and was 'due' every second for six hours."""
    import json
    monkeypatch.setenv("ASTA_TEAMS_CHANNEL_CHAT", CHAT)
    store.kv_set(chat_watch._HELD_KEY, json.dumps({
        CHAT: {"since": 1.0, "why": "still writing", "first": 1.0, "msgs": []},
        "Alex Example": {"since": 1.0, "why": "still writing", "first": 1.0, "msgs": []}}))
    assert list(chat_watch._held_all()) == ["Alex Example"]
    assert chat_watch._held_due(10_000.0) == ["Alex Example"]


# --- a file Asta posted is never read back as his command (9 Dec) ---------------

def test_a_caption_with_a_file_card_is_marked_as_asta_s():
    raw = [{"sender": "Me", "iso": "2026-01-01T10:00:05Z",
            "text": "Plan #12 — example change plan-12.pdf PDF"}]
    started = teams_bridge._to_epoch("2026-01-01T10:00:04Z")
    assert not teams_bridge._automatic_receipt("Asta channel", "Plan #12 — example change", raw, started)
    assert teams_bridge._automatic_receipt("Asta channel", "Plan #12 — example change", raw, started,
                                           files=["plan-12.pdf"])


def test_a_message_carrying_a_file_asta_posted_is_not_a_command(monkeypatch):
    monkeypatch.setenv("ASTA_TEAMS_CHANNEL_CHAT", CHAT)
    monkeypatch.setattr(chat_watch, "written_by_him", lambda r, chat: True)
    teams_channel._note_posted_file("plan-12.pdf")
    rows = [_row("a", 300, "Plan #12 — example change plan-12.pdf"),
            _row("b", 301, "status?")]
    got = teams_channel.new_commands(rows, CHAT, seen=200)
    assert [r["text"] for r in got] == ["status?"]


def test_the_words_ride_beside_the_card_for_a_message_workflow(on, http):
    assert asyncio.run(teams_channel.send("Build is green\nPR <b>12</b> & more")) is True
    (_, body), = http.posts
    assert body["attachments"][0]["content"]["body"][0]["text"] == body["text"]
    assert "Build is green" in body["text"]
    assert body["html"].startswith("Build is green<br>")
    assert "&lt;b&gt;" in body["html"] and "&amp;" in body["html"]
