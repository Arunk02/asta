"""Close an app, steer what is playing, one YouTube tab (9 Dec)."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from app import app_control, app_tasks, apps, store


@pytest.fixture
def mac(monkeypatch):
    """A fake Mac: which apps exist, which are running, every script sent."""
    installed = {"spotify": "Spotify", "calculator": "Calculator", "intellij": "IntelliJ IDEA",
                 "outlook": "Microsoft Outlook", "finder": "Finder"}
    running = {"com.example.spotify", "com.example.calculator"}
    sent: list[str] = []
    replies: dict[str, str] = {}

    def find_app(name):
        key = (name or "").strip().lower()
        stem = installed.get(key) or next((v for v in installed.values() if v.lower() == key), None)
        return (Path(f"/Applications/{stem}.app"), []) if stem else (None, [])

    async def running_bundles():
        return set(running)

    async def osa(script, args):
        sent.append(script)
        for key, out in replies.items():
            if key in script:
                if key == "to quit":
                    running.discard("com.example." + script.split('"')[1].lower())
                return out
        return ""

    monkeypatch.setattr(apps, "find_app", find_app)
    monkeypatch.setattr(apps, "running_bundles", running_bundles)
    monkeypatch.setattr(apps, "bundle_id", lambda app: "com.example." + app.stem.lower())
    monkeypatch.setattr(apps, "_osascript", osa)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(app_control.asyncio, "sleep", lambda s: real_sleep(0))
    return sent, replies, running


# --- what counts as a close -------------------------------------------------------

@pytest.mark.parametrize("said,want", [
    ("close spotify", "Spotify"), ("quit calculator", "Calculator"),
    ("please close intellij", "IntelliJ IDEA"), ("close the youtube tab", "youtube-tab"),
    ("close youtube", "youtube-tab"), ("close the tab", "youtube-tab"),
])
def test_closes_he_means(mac, said, want):
    assert app_control.close_ask(said) == want


@pytest.mark.parametrize("said", ["close the PR", "close task 12", "close the incident",
                                  "close this chat", "close the call", "close it", "closed"])
def test_closes_that_are_not_about_an_app(mac, said):
    assert app_control.close_ask(said) is None


def test_closing_quits_and_checks_it_is_gone(mac):
    sent, replies, running = mac
    replies["to quit"] = ""
    out = asyncio.run(app_control.close_it("Calculator"))
    assert out == "🛑 Calculator is closed."
    assert sent == ['ignoring application responses\ntell application "Calculator" to quit\nend ignoring']


def test_an_app_that_will_not_quit_is_reported_not_forced(mac, monkeypatch):
    sent, replies, running = mac
    replies["to quit"] = ""
    async def still(name):
        return True

    monkeypatch.setattr(app_control, "_running", still)
    out = asyncio.run(app_control.close_it("Calculator"))
    assert "still open" in out and "asking you whether to save" in out and "never discard" in out


def test_closing_something_not_running_says_so(mac):
    assert asyncio.run(app_control.close_it("IntelliJ IDEA")) == "IntelliJ IDEA wasn't open."


def test_finder_is_never_quit_from_chat(mac):
    sent, *_ = mac
    assert "don't quit" in asyncio.run(app_control.close_it("Finder")) and sent == []


# --- media ----------------------------------------------------------------------

def test_a_bare_word_is_media_only_after_something_was_put_on(mac):
    store.kv_set(app_control._MEDIA_KEY, "null")
    assert app_control.media_ask("pause") is None
    assert app_control.media_ask("next") is None
    assert app_control.media_ask("skip") is None


def test_a_line_naming_the_music_is_media_even_with_nothing_remembered(mac):
    store.kv_set(app_control._MEDIA_KEY, "null")
    assert app_control.media_ask("next song") == ("next", "")
    assert app_control.media_ask("pause the music") == ("pause", "")
    assert app_control.media_ask("please resume the music") == ("resume", "")
    assert app_control.media_ask("what is the next song in the release") is None


def test_next_song_with_nothing_remembered_steers_an_open_spotify(mac):
    sent, replies, _ = mac
    store.kv_set(app_control._MEDIA_KEY, "null")
    replies["next track"] = "playing | Example Song — Example Artist"
    out = asyncio.run(app_control.media_it("next"))
    assert out == "⏭ Now playing on Spotify: Example Song — Example Artist."


def test_next_song_with_nothing_open_says_so(mac):
    sent, replies, running = mac
    store.kv_set(app_control._MEDIA_KEY, "null")
    running.discard("com.example.spotify")
    assert asyncio.run(app_control.media_it("next")) == "Nothing is playing — tell me what to put on."
    assert not any("next track" in s for s in sent)


def test_an_app_that_is_slow_to_start_is_waited_for(monkeypatch):
    from app import app_tasks
    answers = iter([False, False, True])
    calls = []

    async def ans(app):
        calls.append(app)
        return next(answers)

    async def no_sleep(s):
        return None
    monkeypatch.setattr(app_tasks, "_answers", ans)
    monkeypatch.setattr(app_tasks.asyncio, "sleep", no_sleep)
    assert asyncio.run(app_tasks.awake("Spotify")) == ""
    assert calls == ["Spotify"] * 3


def test_an_app_that_never_answers_is_said_plainly(monkeypatch):
    from app import app_tasks

    async def ans(app):
        return False

    async def no_sleep(s):
        return None
    monkeypatch.setattr(app_tasks, "_answers", ans)
    monkeypatch.setattr(app_tasks.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(app_tasks, "WAKE_SECONDS", 0)
    out = asyncio.run(app_tasks.awake("Spotify"))
    assert out.startswith("Not done — Spotify is open but not answering")


@pytest.mark.parametrize("said,verb", [
    ("next song", "next"), ("play another song", "next"), ("skip", "next"),
    ("change the song", "next"), ("previous song", "previous"), ("pause", "pause"),
    ("stop the music", "pause"), ("resume", "resume"), ("play it again", "resume"),
])
def test_media_words(mac, said, verb):
    app_control.remember("spotify", "tamil songs")
    assert app_control.media_ask(said)[0] == verb


@pytest.mark.parametrize("said", ["stop", "stop task 12", "play tamil songs on youtube",
                                  "what's next?", "next steps for the PR"])
def test_lines_that_are_not_media(mac, said):
    app_control.remember("spotify", "tamil songs")
    assert app_control.media_ask(said) is None


def test_change_the_song_to_something_named(mac):
    app_control.remember("youtube", "tamil songs", ["a" * 11])
    assert app_control.media_ask("change the song to ilaiyaraaja hits") == ("change", "ilaiyaraaja hits")


def test_a_bare_next_long_after_is_not_media(mac):
    store.kv_set(app_control._MEDIA_KEY, json.dumps(
        {"app": "spotify", "query": "x", "videos": [], "index": 0,
         "at": time.time() - app_control.BARE_NEXT_SECONDS - 5}))
    assert app_control.media_ask("next") is None
    assert app_control.media_ask("next song")[0] == "next"


def test_spotify_next_reports_what_is_now_playing(mac):
    sent, replies, _ = mac
    replies["next track"] = "playing | Example Song — Example Artist"
    app_control.remember("spotify", "tamil songs")
    out = asyncio.run(app_control.media_it("next"))
    assert out == "⏭ Now playing on Spotify: Example Song — Example Artist."


def test_spotify_pause_is_checked(mac):
    sent, replies, _ = mac
    replies["pause"] = "paused | Example Song — Example Artist"
    app_control.remember("spotify", "x")
    assert asyncio.run(app_control.media_it("pause")) == "⏸ Spotify paused."


def test_youtube_next_goes_to_the_next_result_in_the_same_tab(mac):
    sent, replies, _ = mac
    replies["youtube.com/watch"] = "same"
    app_control.remember("youtube", "tamil songs", ["aaaaaaaaaaa", "bbbbbbbbbbb"], 0)
    out = asyncio.run(app_control.media_it("next"))
    assert "same tab" in out
    assert "watch?v=bbbbbbbbbbb" in sent[-1] and "set URL of t to target" in sent[-1]
    assert app_control.last_media()["index"] == 1


def test_a_new_youtube_song_replaces_the_one_playing(mac, monkeypatch):
    sent, replies, _ = mac
    replies["youtube.com/watch"] = "same"

    async def found(q):
        return ["ccccccccccc", "ddddddddddd"]

    monkeypatch.setattr(app_control, "videos", found)
    out = asyncio.run(app_control.play_youtube("tamil songs"))
    assert out == "🎵 Playing “tamil songs” on YouTube in the same tab."
    assert 'if URL of t contains "youtube.com" then' in sent[-1]


def test_closing_the_youtube_tab(mac):
    sent, replies, _ = mac
    replies['whose URL contains "youtube.com"'] = "1"
    app_control.remember("youtube", "x", ["aaaaaaaaaaa"])
    assert asyncio.run(app_control.close_it("youtube-tab")) == "🛑 Closed 1 YouTube tab."
    assert app_control.last_media() is None


# --- IntelliJ and Outlook -----------------------------------------------------------

def test_intellij_opens_first_then_explains():
    got = app_tasks.intellij_open_first(
        "open project example-service in intellij and explain what ExampleController does")
    assert got == "project example-service"
    assert app_tasks.intellij_open_first("open project example-service in intellij") == ""
    assert app_tasks.intellij_open_first("explain ExampleController") == ""


@pytest.mark.parametrize("said,opens", [
    ("open example-service in intellij and explain what the service does", "project example-service"),
    ("open the example-service in idea and walk me through it", "project example-service"),
    ("open ExampleController.java in intellij and explain it", "file ExampleController.java"),
    ("open repo example-service in intellij and explain it", "repo example-service"),
])
def test_a_bare_name_still_opens_first(said, opens):
    assert app_tasks.intellij_open_first(said) == opens


def test_important_mail_is_what_asta_ranked(monkeypatch):
    now = time.time()
    with store._connect() as conn:
        for i, (pri, state, what) in enumerate([(0, "notified", "Prod incident on example-service"),
                                                (1, "new", "Review asked for example PR"),
                                                (2, "new", "Newsletter"),
                                                (0, "acted", "Already handled")]):
            conn.execute("INSERT INTO attention(key, source, who, what, priority, state, "
                         "first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?)",
                         (f"k{i}", "outlook", "Alex Example", what, pri, state, now, now))
    ranked = app_tasks.ranked_mail()
    assert ranked.splitlines() == ["- Prod incident on example-service (from Alex Example)",
                                   "- Review asked for example PR (from Alex Example)"]


def test_spotify_previous_goes_to_the_song_before_not_the_start_of_this_one(mac):
    sent, replies, _ = mac
    replies["previous track"] = "playing | Earlier Song — Example Artist"
    app_control.remember("spotify", "tamil songs")
    out = asyncio.run(app_control.media_it("previous"))
    assert out == "⏮ Now playing on Spotify: Earlier Song — Example Artist."
    script = next(s for s in sent if "previous track" in s)
    assert script.index("set player position to 0") < script.index("previous track")


@pytest.mark.parametrize("code,out,awake", [
    (0, "1.3.5", True),
    (1, "execution error: Example got an error: Can’t get version. (-1728)", True),
    (1, "execution error: Spotify got an error: AppleEvent timed out. (-1712)", False),
    (1, "execution error: Spotify got an error: Connection is invalid. (-609)", False),
    (124, "timed out", False),
])
def test_any_reply_means_the_app_is_awake(code, out, awake):
    from app import app_tasks
    assert app_tasks.answered(code, out) is awake


def test_important_mail_in_the_new_outlook_is_named_not_scripted(monkeypatch):
    from app import apps
    now = time.time()
    with store._connect() as conn:
        conn.execute("INSERT INTO attention(key, source, who, what, priority, state, "
                     "first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?)",
                     ("k1", "outlook", "Alex Example", "Prod incident on example-service", 0, "new", now, now))

    async def yes():
        return True

    async def opened(name, asked=True):
        return {"said": "Microsoft Outlook is open."}

    async def never(*a, **k):
        raise AssertionError("no script for the new Outlook")
    monkeypatch.setattr(apps, "enabled", lambda: True)
    monkeypatch.setattr(app_tasks, "resolve", lambda n: (Path("/Applications/Microsoft Outlook.app"), ""))
    monkeypatch.setattr(app_tasks, "new_outlook", yes)
    monkeypatch.setattr(apps, "open_app", opened)
    monkeypatch.setattr(app_tasks, "_ask_model", never)
    out = asyncio.run(app_tasks.do("outlook", "open the important mail for me"))
    assert out.startswith("🖥 Microsoft Outlook is open. The important mail right now")
    assert "- Prod incident on example-service (from Alex Example)" in out
    assert "doesn't let me open a message myself" in out


def test_a_closed_app_is_opened_by_the_dock_s_way_then_asked(monkeypatch):
    from app import app_tasks
    steps = []

    async def start(app, path):
        steps.append(("open", app, str(path)))

    async def ans(app):
        steps.append(("ask", app))
        return True
    monkeypatch.setattr(app_tasks, "_start_if_closed", start)
    monkeypatch.setattr(app_tasks, "_answers", ans)
    assert asyncio.run(app_tasks.awake("Spotify", Path("/Applications/Spotify.app"))) == ""
    assert steps == [("open", "Spotify", "/Applications/Spotify.app"), ("ask", "Spotify")]


def test_readiness_is_asked_of_the_app_not_read_from_its_bundle():
    assert "count windows" in app_tasks._READY and "version" not in app_tasks._READY


def test_the_brain_is_told_intellij_already_opened_the_project(monkeypatch):
    from app import main
    started = []

    async def opened(goal, context=""):
        return "🧠 Opened example-service in IntelliJ."
    monkeypatch.setattr(apps, "enabled", lambda: True)
    monkeypatch.setattr(app_tasks, "in_intellij", opened)
    monkeypatch.setattr(main, "_start_turn", lambda conv, text, sink, channel: started.append(text))

    class Sink:
        sent: list = []

        async def send(self, payload):
            self.sent.append(payload)
    conv = store.create_conversation(model="claude_cli", workspace=None)
    sink = Sink()
    asyncio.run(main._dispatch(conv, "open example-service in intellij and explain what it does",
                               sink, "web"))
    assert {"type": "note", "text": "🧠 Opened example-service in IntelliJ."} in sink.sent
    assert len(started) == 1 and started[0].startswith("open example-service in intellij")
    assert "Already done by Asta, before this turn: 🧠 Opened example-service in IntelliJ." in started[0]
