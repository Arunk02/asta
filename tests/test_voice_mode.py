"""Voice mode: two switches — Asta's voice (⌃⌥A) and Asta's mic (⌃⌥M).

His design, 2 Oct: voice on with the mic off is the film-on case — Asta can
tell him things and nothing in the room can reach it; both on is a
conversation; both off is WhatsApp, as before. Every rule below is one he set:
start off, release the mic, close it when idle, never butt into his talk with
someone else, never let voice alone approve what needs a tap.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from app import main, notify, store, voice_mode as vm
from app.voice import speak as real_voice_speak


class _Helper:
    """The menu-bar app, as the server sees it: a websocket."""

    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    def said(self) -> list[str]:
        return [m["text"] for m in self.sent if m.get("type") == "say"]


@pytest.fixture
def helper(monkeypatch):
    h = _Helper()
    vm._STATE.update(speaker=False, mic=False, busy=False, mic_on_at=0.0, last_heard=0.0,
                     last_spoke=0.0, barged_at=0.0, helper=h)
    vm._QUEUE.clear()
    vm._HEARD.clear()
    vm._SPOKEN.clear()
    vm._STATE["barge_heard"] = 0.0
    vm._TURN.update(parts=[], gen=0, first_at=0.0, speaking=False, pending=0,
                    continued=False)

    async def speak(text, **k):
        return b"RIFFfake"

    from app import voice
    monkeypatch.setattr(voice, "speak", speak)
    yield h
    vm._STATE.update(speaker=False, mic=False, busy=False, helper=None)
    vm._QUEUE.clear()


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _existing_claude_talker(monkeypatch):
    """Existing voice behavior stays covered independently of the host's model."""
    monkeypatch.setattr(vm, "_talker_selected", lambda: True)


# --- the switches -----------------------------------------------------------------------

def test_both_switches_start_off_and_he_hears_if_they_had_been_on():
    vm._STATE.update(speaker=True, mic=True)
    store.kv_set(vm._KV, json.dumps({"speaker": True, "mic": True}))
    store.kv_set("voice_conversation", "old-sitting")
    assert vm.startup() is True
    assert vm.state()["speaker"] is False and vm.state()["mic"] is False
    assert not store.kv_get("voice_conversation")
    assert vm.startup() is False, "already off: nothing to tell"


def test_a_switch_tells_the_helper_so_the_icon_and_chime_follow(helper):
    run(vm.toggle("speaker", why="hotkey"))
    run(vm.toggle("mic", why="hotkey"))
    states = [m for m in helper.sent if m["type"] == "state"]
    assert states[-1]["speaker"] and states[-1]["mic"] and states[-1]["why"] == "hotkey"


@pytest.mark.parametrize("said, which, value", [
    ("voice on", "speaker", True), ("Voice off", "speaker", False),
    ("mic on", "mic", True), ("asta mic off", "mic", False), ("speaker on.", "speaker", True),
])
def test_he_can_flip_them_from_whatsapp(helper, said, which, value):
    reply = run(vm.command(said))
    assert reply and vm.state()[which] is value


def test_ordinary_messages_are_not_switch_commands(helper):
    for said in ("turn the voice note on for Vinish", "is my mic on in the call?", "voice"):
        assert run(vm.command(said)) == ""


def test_a_switch_without_the_menu_bar_app_says_so():
    vm._STATE.update(helper=None)
    assert "not running" in run(vm.command("voice on"))


def test_the_chat_route_answers_the_switch_without_a_brain(helper, monkeypatch):
    def no_brain(*a, **k):
        raise AssertionError("a brain was asked to flip a switch")

    monkeypatch.setattr(main, "_start_turn", no_brain)

    class Sink:
        def __init__(self):
            self.sent = []

        async def send(self, p):
            self.sent.append(p)

    conv = store.create_conversation(model="claude_cli", workspace=None)
    sink = Sink()
    run(main._dispatch(conv, "voice on", sink, "teams"))
    assert vm.state()["speaker"] is True and "Voice on" in str(sink.sent)


# --- what is said, and how --------------------------------------------------------------

def test_an_answer_is_said_short_without_links_code_or_markup():
    text = ("*Booking PR 1429* is still open — Vinish hasn't reviewed yet. AP PR 1252 is "
            "mergeable. Both need a review.\nhttps://github.com/x/y/pull/1429\n```\ncode\n```")
    said = vm.speakable(text)
    assert "http" not in said and "*" not in said and "code" not in said
    assert said.startswith("Booking PR 1429 is still open")
    assert said.endswith("The details are in the chat.")


def test_hindi_is_said_as_written():
    assert vm.speakable("ठीक है, मैं देखता हूँ।") == "ठीक है, मैं देखता हूँ।"


def test_with_voice_on_an_update_is_said_instead_of_pushed(helper, monkeypatch):
    pushed: list[str] = []

    async def deliver(text, **k):
        pushed.append(text)
        return {"teams": True}

    monkeypatch.setattr(notify, "deliver", deliver)
    vm._STATE.update(speaker=True)
    out = run(notify.notify("✅ Task #205 done — no H69 booking in UAT either.", "task",
                            urgency="direct", considered=True))
    assert out.get("spoken") and pushed == []
    assert helper.said() and helper.sent[-1]["chime"] is True


def test_a_question_still_goes_to_his_phone_while_the_mic_is_off(helper, monkeypatch):
    pushed: list[str] = []

    async def deliver(text, **k):
        pushed.append(text)
        return {"teams": True}

    monkeypatch.setattr(notify, "deliver", deliver)
    vm._STATE.update(speaker=True, mic=False)
    run(notify.notify("Vinish asked for a 2-min call. Shall I send “give me 5 mins”?", "answer",
                      urgency="direct", considered=True))
    assert helper.said(), "said aloud"
    assert pushed, "and on WhatsApp — a tap is the only way he can answer it"


def test_what_does_not_concern_him_is_never_said(helper, monkeypatch):
    async def deliver(text, **k):
        return {"teams": True}

    monkeypatch.setattr(notify, "deliver", deliver)
    vm._STATE.update(speaker=True)
    run(notify.notify("Health check — LM Studio not running", "health", urgency="direct",
                      considered=True))
    run(notify.notify("CI green on someone's branch", "ci", urgency="ambient", considered=True))
    assert helper.said() == []


def test_voice_off_means_whatsapp_exactly_as_before(helper, monkeypatch):
    pushed: list[str] = []

    async def deliver(text, **k):
        pushed.append(text)
        return {"teams": True}

    monkeypatch.setattr(notify, "deliver", deliver)
    run(notify.notify("✅ Task #205 done", "task", urgency="direct", considered=True))
    assert pushed and helper.said() == []


def test_during_a_call_updates_wait_and_come_as_one_summary(helper):
    vm._STATE.update(speaker=True)
    run(vm.set_busy(True))
    run(vm.say("Task 205 is done.", kind="update"))
    run(vm.say("CI is red on booking PR 1429.", kind="update"))
    assert helper.said() == [], "nothing over his call"
    run(vm.set_busy(False))
    assert len(helper.said()) == 1 and "2 updates" in helper.said()[0]


def test_without_the_asta_voice_the_mac_voice_reads_the_text(helper, monkeypatch):
    from app import voice

    async def down(text, **k):
        raise RuntimeError("voicebox is down")

    monkeypatch.setattr(voice, "speak", down)
    vm._STATE.update(speaker=True)
    assert run(vm.say("Task 205 is done."))
    assert helper.sent[-1]["audio"] == "" and helper.sent[-1]["text"] == "Task 205 is done."


# --- what is heard ----------------------------------------------------------------------

@pytest.mark.parametrize("said", ["Thank you.", "you", "Hmm", "uh", "", "the", "Yeah.", "okay",
                                  "Go Go Go Go Go Go", "Продолжение следует..."])
def test_noise_and_silence_are_never_turns(said):
    assert vm.is_noise(said)


@pytest.mark.parametrize("said", ["send", "Yes.", "no", "approve", "what's pending",
                                  "Asta"])
def test_a_one_word_answer_is_an_answer(said):
    assert not vm.is_noise(said)


def test_go_offline_closes_the_mic(helper):
    vm._STATE.update(speaker=True, mic=True)
    out = run(vm.handle("Asta, go offline"))
    assert out["did"] == "mic_off" and vm.state()["mic"] is False
    assert helper.said() == ["Okay, mic off."]


def test_be_quiet_turns_the_voice_off(helper):
    vm._STATE.update(speaker=True, mic=True)
    assert run(vm.handle("stop talking please"))["did"] == "speaker_off"
    assert vm.state()["speaker"] is False


def test_with_the_mic_off_nothing_heard_is_acted_on(helper):
    vm._STATE.update(speaker=True, mic=False)
    assert run(vm.handle("what is pending"))["did"] == "ignored"


def test_talk_with_someone_else_is_not_for_asta(helper, monkeypatch):
    from app import memory

    async def verdict(prompt, max_tokens=8, timeout=25):
        return "OTHER"

    monkeypatch.setattr(memory, "quick_verdict", verdict)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time() - 600,
                     last_heard=time.time() - 600, last_spoke=time.time() - 600)
    assert run(vm.handle("yeah I'll send you the deck after lunch"))["did"] == "not_for_asta"
    assert run(vm.meant_for_asta("Asta what's pending")), "his name always counts"


def test_a_follow_up_within_the_window_needs_no_name(helper, monkeypatch):
    from app import memory

    async def verdict(prompt, max_tokens=8, timeout=25):
        raise AssertionError("no check needed inside the window")

    monkeypatch.setattr(memory, "quick_verdict", verdict)
    vm._STATE.update(last_spoke=time.time() - 20)
    assert run(vm.meant_for_asta("and check UAT as well"))


def test_a_sentence_for_asta_runs_through_the_same_pipeline_and_is_answered_aloud(helper, monkeypatch):
    seen: list[tuple] = []

    async def dispatch(conv, text, sink, channel):
        seen.append((text, channel))
        await sink.send({"type": "delta", "text": "Booking PR 1429 is open. AP PR 1252 is open."})
        return None

    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    out = run(vm.handle("what's pending with my PRs"))
    assert out["did"] == "answered" and seen == [("what's pending with my PRs", "voice")]
    assert helper.said() == ["Booking PR 1429 is open.", "AP PR 1252 is open."], \
        "the first sentence goes the moment it is written"


def test_a_long_turn_says_on_it_once_then_the_answer(helper, monkeypatch):
    monkeypatch.setattr(vm, "ACK_SECONDS", 0.05)

    async def dispatch(conv, text, sink, channel):
        async def work():
            await asyncio.sleep(0.2)
            await sink.send({"type": "delta", "text": "No H69 booking in UAT."})
        return asyncio.ensure_future(work())

    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    run(vm.handle("check H69LMCN6KZY in UAT"))
    assert helper.said() == ["On it.", "No H69 booking in UAT."]


def test_idle_rule_closes_the_mic(helper, monkeypatch):
    told: list[str] = []

    async def note(text, *a, **k):
        told.append(text)
        return {}

    monkeypatch.setattr(notify, "notify", note)
    vm._STATE.update(mic=True, last_heard=time.time() - vm.MIC_IDLE_SECONDS - 5)
    calls = {"n": 0}
    real = asyncio.sleep

    async def tick(_s):
        calls["n"] += 1
        if calls["n"] > 1:
            raise asyncio.CancelledError
        await real(0)

    monkeypatch.setattr(vm.asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        run(vm.idle_loop())
    assert vm.state()["mic"] is False and told and "Mic off" in told[0]


# --- the helper's connection ------------------------------------------------------------

def test_the_websocket_wants_the_token_and_speaks_the_protocol(monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("ASTA_TOKEN", "t0k")
    vm._STATE.update(speaker=False, mic=False, helper=None)
    notices = []

    async def notify_mic_error(text, *args, **kwargs):
        notices.append(text)
        return {}

    monkeypatch.setattr(notify, "notify", notify_mic_error)
    client = TestClient(main.app)
    with pytest.raises(Exception):
        with client.websocket_connect("/ws/voice-mode?token=wrong") as ws:
            ws.receive_text()

    async def transcribe(data, filename="", language=""):
        assert data == b"RIFFwav"
        return "what is pending"

    from app import voice
    monkeypatch.setattr(voice, "transcribe", transcribe)
    with client.websocket_connect("/ws/voice-mode?token=t0k") as ws:
        first = json.loads(ws.receive_text())
        assert first["type"] == "state" and first["speaker"] is False and first["helper"] is True
        assert json.loads(ws.receive_text())["type"] == "vocab", "the Mac's recognizer is primed"
        ws.send_text(json.dumps({"type": "toggle", "what": "mic"}))
        assert json.loads(ws.receive_text())["mic"] is True
        ws.send_text(json.dumps({"type": "utterance", "dry": True,
                                 "wav": base64.b64encode(b"RIFFwav").decode()}))
        heard = json.loads(ws.receive_text())
        assert heard == {"type": "heard", "text": "what is pending", "did": "dry"}
        ws.send_text(json.dumps({"type": "locked"}))
        assert json.loads(ws.receive_text())["mic"] is False, "screen locked: mic off"
        ws.send_text(json.dumps({"type": "toggle", "what": "mic"}))
        assert json.loads(ws.receive_text())["mic"] is True
        ws.send_text(json.dumps({"type": "mic_error", "reason": "no audio after retry"}))
        assert json.loads(ws.receive_text())["mic"] is False, "failed input: mic off"
        assert notices and "no audio reached Asta" in notices[0]
        ws.send_text(json.dumps({"type": "toggle", "what": "mic"}))
        assert json.loads(ws.receive_text())["mic"] is True
        ws.send_text(json.dumps({"type": "mic_error", "reason":
                                 "Microphone could not start: CoreAudio error 1937010544"}))
        assert json.loads(ws.receive_text())["mic"] is False
        assert "Restart the Mac" in notices[-1] and "Switching it on again" in notices[-1]
    assert vm.state()["helper"] is False
    vm._STATE.update(speaker=False, mic=False, helper=None)


def test_the_menu_bar_helper_builds(tmp_path):
    import sys
    if sys.platform != "darwin" or not shutil.which("swiftc") or not shutil.which("zsh"):
        pytest.skip("the helper is a macOS app (AppKit, Carbon) — built on a Mac only")
    root = Path(main.__file__).resolve().parents[1]
    out = subprocess.run(["zsh", str(root / "deploy" / "voice" / "install.sh"), "--build"],
                         capture_output=True, text=True, timeout=600,
                         env={**__import__("os").environ, "ASTA_VOICE_APP": str(tmp_path / "AstaVoice.app")})
    assert out.returncode == 0, out.stderr[-800:]
    plist = (tmp_path / "AstaVoice.app" / "Contents" / "Info.plist").read_text()
    assert "NSMicrophoneUsageDescription" in plist and "<key>LSUIElement</key><true/>" in plist
    src = (root / "deploy" / "voice" / "AstaVoice.swift").read_text()
    assert "kVK_ANSI_A" in src and "kVK_ANSI_M" in src, "⌃⌥A and ⌃⌥M"
    assert "setVoiceProcessingEnabled(useVoiceProcessing)" in src, "echo cancelling on the input"
    assert "firstChannel" in src, "the 9-channel echo-cancelled input is reduced to its first channel"
    assert "reopening the mic without echo cancelling" in src, "and falls back when it cannot start"
    assert "mic produced no usable audio after retry" in src, "no input frames must stop the mic"
    assert "Microphone could not start:" in src, "engine start failure must not look like quiet"
    assert "AVSpeechSynthesizer" in src, "the Mac's voice when Asta's is down"


# --- back and forth without lag ---------------------------------------------------------

def test_a_question_is_acknowledged_within_a_second_with_audio_made_beforehand(helper, monkeypatch):
    monkeypatch.setattr(vm, "ACK_SECONDS", 0.05)
    vm._CACHE["Let me check."] = "UkVBRFk="

    async def dispatch(conv, text, sink, channel):
        async def work():
            await asyncio.sleep(0.2)
            await sink.send({"type": "delta", "text": "Nothing pending."})
        return asyncio.ensure_future(work())

    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    run(vm.handle("what is pending with my PRs?"))
    first = [m for m in helper.sent if m.get("type") == "say"][0]
    assert first["text"] == "Let me check." and first["audio"] == "UkVBRFk=", "no synthesis wait"
    vm._CACHE.clear()


def test_the_first_sentence_is_said_while_the_rest_is_still_being_written(helper, chat, monkeypatch):
    monkeypatch.setattr(vm, "ACK_SECONDS", 5)
    said_at: list[float] = []

    async def dispatch(conv, text, sink, channel):
        async def work():
            await sink.send({"type": "delta", "text": "Booking PR 1429 is still waiting on Vinish. "})
            await sink.send({"type": "delta", "text": "AP"})
            said_at.append(len(helper.said()))
            await asyncio.sleep(0.05)
            await sink.send({"type": "delta", "text": " PR 1252 is mergeable. And more detail here."})
        return asyncio.ensure_future(work())

    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    run(vm.handle("status of my PRs?"))
    assert said_at == [1], "said before the answer was finished"
    assert helper.said() == ["Booking PR 1429 is still waiting on Vinish.",
                             "AP PR 1252 is mergeable. The details are in the chat."]
    assert len(chat) == 1 and "And more detail here." in chat[0]


def test_voice_has_its_own_session_and_keeps_the_selected_model(helper, monkeypatch):
    phone = store.create_conversation(model="copilot", workspace="booking")
    store.kv_set("teams_channel_conversation", phone["id"])
    store.kv_set("chat_model_preference", "copilot")
    store.kv_set("voice_conversation", "")
    monkeypatch.setattr(main, "_channel_model", lambda conv: conv["model"])
    seen = []

    async def dispatch(conv, text, sink, channel):
        seen.append((conv["id"], conv["model"], conv.get("workspace"), text, channel))
        await sink.send({"type": "delta", "text": "I heard you."})
        return None

    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    run(vm.turn("First voice question?"))
    run(vm.turn("Follow-up?"))
    assert seen[0][0] == seen[1][0] != phone["id"]
    assert seen[0][1:] == ("copilot", None, "First voice question?", "voice")
    assert seen[1][3] == "Follow-up?"
    assert store.kv_get("teams_channel_conversation") == phone["id"]
    run(vm.set_mode(mic=False, why="finished talking"))
    assert not store.kv_get("voice_conversation")
    run(vm.set_mode(mic=True, why="new sitting"))
    run(vm.turn("New topic?"))
    assert seen[-1][0] not in (phone["id"], seen[0][0])


def test_talking_over_asta_drops_the_rest_of_that_answer(helper, monkeypatch):
    monkeypatch.setattr(vm, "ACK_SECONDS", 5)

    async def dispatch(conv, text, sink, channel):
        async def work():
            await sink.send({"type": "delta", "text": "Booking PR 1429 is still waiting on Vinish. "})
            await sink.send({"type": "delta", "text": "x"})
            vm._STATE["barged_at"] = time.time() + 1          # he started talking
            await sink.send({"type": "delta", "text": " AP PR 1252 is mergeable."})
        return asyncio.ensure_future(work())

    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time(), barged_at=0.0)
    run(vm.handle("status of my PRs?"))
    assert helper.said() == ["Booking PR 1429 is still waiting on Vinish."]


def test_a_comment_while_asta_works_is_folded_into_that_work(helper, monkeypatch):
    """The dispatcher already does this for WhatsApp; voice goes through it."""
    seen: list[str] = []

    async def dispatch(conv, text, sink, channel):
        seen.append(text)
        await sink.send({"type": "note", "text": "✚ adding that to what I'm doing — same task, no restart."})
        return None

    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    run(vm.handle("also check UAT"))
    assert seen == ["also check UAT"]
    assert helper.said() == ["adding that to what I'm doing — same task, no restart."]


def test_acks_are_prepared_when_the_voice_comes_on(helper, monkeypatch):
    vm._CACHE.clear()
    run(vm.warm_acks())
    assert set(vm._CACHE) == set(vm.ACKS.values())
    vm._CACHE.clear()


def test_the_helper_interrupts_and_queues_lines():
    src = (Path(main.__file__).resolve().parents[1] / "deploy" / "voice" / "AstaVoice.swift").read_text()
    assert "func interrupt()" in src and "waiting.removeAll()" in src
    assert "onBargeIn" in src and '"type": "barge"' in src


def test_a_voice_turn_answers_even_when_no_brain_can_be_chosen(helper, monkeypatch):
    """CI, 2 Oct: no Claude CLI on the runner, so picking the brain raised and the
    turn died. The conversation's own model carries on."""
    def no_pick(conv):
        raise RuntimeError("tests must not reach a hosted model")

    async def dispatch(conv, text, sink, channel):
        await sink.send({"type": "delta", "text": "Nothing pending right now."})
        return None

    monkeypatch.setattr(main, "_channel_model", no_pick)
    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    assert run(vm.handle("what is pending?"))["did"] == "answered"
    assert helper.said() == ["Nothing pending right now."]


def test_copilot_voice_answer_uses_shared_chat_pipeline_not_claude_talker(
        helper, monkeypatch):
    from app import voice_talker
    monkeypatch.setattr(vm, "_talker_selected", lambda: False)
    monkeypatch.setattr(main, "_channel_model", lambda conv: "copilot")
    monkeypatch.setattr(main, "_preferred_model", lambda: "copilot")
    async def decide(text, context=None):
        return voice_talker.ANSWER
    async def no_local_answer(text):
        return False
    async def no_talker(*args, **kwargs):
        raise AssertionError("the Claude talker must not answer Copilot voice")
        yield
    async def dispatch(conv, text, sink, channel):
        assert conv["model"] == "copilot" and channel == "voice"
        await sink.send({"type": "delta", "text": "The integration uses the selected Copilot brain."})
        return None
    monkeypatch.setattr(voice_talker, "route", decide)
    monkeypatch.setattr(voice_talker, "sentences", no_talker)
    monkeypatch.setattr(vm, "answer_question", no_local_answer)
    monkeypatch.setattr(vm, "jobs_answer", lambda text: "")
    monkeypatch.setattr(vm, "pr_answer", lambda text: "")
    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    result = run(vm.handle("Asta, explain the integration"))
    assert result["did"] == "answered"
    assert helper.said() == ["The integration uses the selected Copilot brain."]


def test_a_claude_limit_stops_retrying_the_voice_talker(monkeypatch):
    from app import agent, call_mind, voice_talker
    async def limited(*args, **kwargs):
        raise call_mind.Unavailable("You've hit your session limit; resets 11:30am")
    monkeypatch.setattr(call_mind, "spawn", limited)
    monkeypatch.setattr(voice_talker, "_TALKER", dict(voice_talker._TALKER))
    assert run(voice_talker._start()) is None
    assert agent.quota_down("claude_cli")


def test_explicit_claude_tier_reaches_the_warm_voice_talker(monkeypatch):
    from app import agent, call_mind, voice_talker
    agent.set_tier("claude_cli", "opus")
    chosen = []
    async def spawn(system, model):
        chosen.append(model)
        return object()
    async def brief(mind):
        return ""
    monkeypatch.setattr(call_mind, "spawn", spawn)
    monkeypatch.setattr(voice_talker, "_brief", brief)
    monkeypatch.setattr(voice_talker, "_TALKER", dict(voice_talker._TALKER))
    run(voice_talker._start())
    assert chosen == ["opus"]


def test_spoken_switch_bypasses_router_and_changes_shared_preference(helper, monkeypatch):
    from app import agent, voice_talker
    monkeypatch.setattr(agent, "model_registry", lambda: {
        "copilot": {"available": True, "label": "Copilot"},
        "claude_cli": {"available": True, "label": "Claude CLI"}})
    async def no_router(*args, **kwargs):
        raise AssertionError("a model command must not reach the voice router")
    async def switched(brain):
        return "work switched"
    async def warm():
        return None
    monkeypatch.setattr(voice_talker, "route", no_router)
    monkeypatch.setattr(voice_talker, "warm", warm)
    from app import tasks
    monkeypatch.setattr(tasks, "use_brain", switched)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    run(vm.handle("Asta, use Claude"))
    assert store.kv_get("chat_model_preference") == "claude_cli"
    run(vm.handle("Asta, use Copilot"))
    assert store.kv_get("chat_model_preference") == "copilot"


def test_voice_acknowledges_while_dispatch_is_still_starting(helper, monkeypatch):
    monkeypatch.setattr(main, "_channel_model", lambda conv: "copilot")
    monkeypatch.setattr(vm, "ACK_SECONDS", 0.02)
    entered = asyncio.Event()
    continue_dispatch = asyncio.Event()

    async def dispatch(conv, text, sink, channel):
        assert conv["model"] == "copilot" and channel == "voice"
        entered.set()
        await continue_dispatch.wait()
        await sink.send({"type": "delta", "text": "The booking PR is ready for review."})
        return None

    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())

    async def check():
        answer = asyncio.create_task(vm.turn("Asta, is the booking PR ready?"))
        await entered.wait()
        for _ in range(100):
            if helper.said():
                break
            await asyncio.sleep(0.01)
        assert helper.said() == ["Let me check."], "the dispatcher must not delay first words"
        continue_dispatch.set()
        await answer
        assert helper.said() == ["Let me check.", "The booking PR is ready for review."]

    run(check())


@pytest.mark.parametrize("heard", ["موسيقى موسيقى موسيقى موسيقى", "[Music]", "♪ la la la ♪",
                                   "okay okay okay okay", "谢谢大家"])
def test_music_and_other_rooms_noise_are_not_turns(heard):
    assert vm.is_noise(heard)


@pytest.mark.parametrize("heard", ["मेरे pull request का क्या हाल है?", "Asta, check UAT please",
                                   "booking PR 1429 status"])
def test_his_english_and_hindi_still_are(heard):
    assert not vm.is_noise(heard)


# --- the talker in front, the worker behind ----------------------------------------------

@pytest.fixture
def talker(monkeypatch):
    """A scripted talker: each call to `sentences` plays the next reply."""
    from app import voice_talker
    replies: list[list[str]] = []
    asked: list[tuple] = []

    async def sentences(text, kind="said", timeout=30, context=""):
        asked.append((text, kind) if not context else (text, kind, context))
        for line in (replies.pop(0) if replies else []):
            yield line

    monkeypatch.setattr(voice_talker, "sentences", sentences)
    return replies, asked


def test_casual_words_and_the_room_get_silence(helper, talker):
    replies, _ = talker
    replies.append([QUIET := "[QUIET]"])
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    assert run(vm.handle("haha okay cool, I'll send you the deck after lunch"))["did"] == "not_for_asta"
    assert helper.said() == [] and QUIET


def test_a_status_question_is_answered_by_the_talker_without_the_worker(helper, talker, monkeypatch):
    async def dispatch(*a, **k):
        raise AssertionError("the worker was not needed")

    monkeypatch.setattr(main, "_dispatch", dispatch)
    replies, _ = talker
    replies.append(["Booking PR 1429 — the RFP mandatory validations one.",
                    "You've a message queued to Vinish Monday 9am."])
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    assert run(vm.handle("which of my PRs is waiting on Vinish?"))["did"] == "answered"
    assert helper.said() == ["Booking PR 1429 — the RFP mandatory validations one.",
                             "You've a message queued to Vinish Monday 9am."]


def test_work_is_acknowledged_once_and_the_outcome_said_once(helper, talker, monkeypatch):
    replies, asked = talker
    replies.append(["Checking now.", "[DO]"])
    dispatched: list[str] = []

    async def dispatch(conv, text, sink, channel):
        dispatched.append(text)
        await sink.send({"type": "delta", "text": "Checked Loki in UAT for H69LMCN6KZY: no hits in 72h."})
        return None

    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())

    async def go():
        out = await vm.handle("check if booking H69LMCN6KZY reached UAT")
        for _ in range(20):
            await asyncio.sleep(0.01)
        return out

    assert run(go())["did"] == "handed_on"
    assert dispatched == ["check if booking H69LMCN6KZY reached UAT"], "his words, unchanged, to the worker"
    assert helper.said() == ["Checking now.", "Checked Loki in UAT for H69LMCN6KZY: no hits in 72h."], \
        "the worker's own words, no second pass through Claude"


def test_talking_over_the_talker_stops_it(helper, talker):
    replies, _ = talker
    replies.append(["Booking PR 1429 is waiting on Vinish.", "AP PR 1252 is mergeable."])
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time(), barged_at=time.time() + 5)
    run(vm.handle("status of my PRs?"))
    assert helper.said() == []


def test_without_a_talker_the_old_path_still_answers(helper, monkeypatch):
    from app import voice_talker

    async def none(text, kind="said", timeout=30):
        raise RuntimeError("no talker")
        yield ""                                                # pragma: no cover

    async def dispatch(conv, text, sink, channel):
        await sink.send({"type": "delta", "text": "Nothing pending."})
        return None

    monkeypatch.setattr(voice_talker, "sentences", none)
    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    assert run(vm.handle("what is pending?"))["did"] == "answered"
    assert helper.said() == ["Nothing pending."]


def test_the_talker_reads_every_reply_to_its_end(monkeypatch):
    """Stopping at [QUIET] once left the rest in the pipe; the next question got it."""
    from app import call_mind, voice_talker

    class Mind:
        def __init__(self):
            self.proc = type("P", (), {"returncode": None})()
            self.reads = 0

        async def _stream(self, message, timeout):
            for piece in ["[QUIET]", " (and some", " trailing text)"]:
                self.reads += 1
                yield piece
            yield call_mind._COMPLETE

    m = Mind()
    voice_talker._TALKER.update(mind=m, briefed_at=time.time())

    async def go():
        got = [s async for s in voice_talker.sentences("yeah")]
        await asyncio.sleep(0.01)
        return got

    assert run(go()) == ["[QUIET]"]
    assert m.reads == 3, "the whole reply was consumed, so the next answer starts clean"
    voice_talker._TALKER.update(mind=None)


def test_the_talker_brief_keeps_its_promises():
    from app import voice_talker
    p = voice_talker.PERSONA
    assert "[QUIET]" in p and "[DO]" in p and "[RESULT]" in p
    for phrase in ("On it.", "Checking now.", "Let me look."):
        assert phrase in p and phrase in vm.ACKS.values(), "acknowledgements are pre-recorded"


# --- the instant local decision -----------------------------------------------------------

@pytest.fixture
def decide(monkeypatch):
    from app import voice_talker
    box = {"next": None}

    async def route(text, context=None):
        box.setdefault("contexts", []).append(context)
        return box["next"]

    monkeypatch.setattr(voice_talker, "route", route)
    return box


def test_quiet_decided_locally_never_reaches_claude(helper, decide, talker):
    from app import voice_talker
    decide["next"] = voice_talker.QUIET
    replies, asked = talker
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    assert run(vm.handle("one sec, I'm on a call"))["did"] == "not_for_asta"
    assert asked == [] and helper.said() == []


def test_being_called_is_answered_at_once(helper, decide):
    from app import voice_talker
    decide["next"] = voice_talker.LISTEN
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    assert run(vm.handle("Asta, listen to me"))["did"] == "listening"
    assert helper.said() == ["I'm listening."]


def test_work_decided_locally_starts_one_job_and_a_repeat_starts_none(helper, decide, monkeypatch):
    from app import voice_talker
    decide["next"] = voice_talker.DO
    started: list[str] = []

    async def dispatch(conv, text, sink, channel):
        started.append(text)

        async def work():
            await asyncio.sleep(0.3)
            await sink.send({"type": "delta", "text": "done"})
        return asyncio.ensure_future(work())

    async def no_result(*a, **k):
        if False:
            yield ""

    monkeypatch.setattr(main, "_dispatch", dispatch)
    monkeypatch.setattr(voice_talker, "sentences", no_result)
    vm._JOBS.clear()
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())

    async def go():
        a = await vm.handle("check if booking H69LMCN6KZY reached UAT")
        await asyncio.sleep(0.05)
        b = await vm.handle("check booking H69LMCN6KZY reached UAT")
        await asyncio.sleep(0.5)
        return a, b

    a, b = run(go())
    assert a["did"] == "handed_on" and b["did"] == "already_on_it"
    assert started == ["check if booking H69LMCN6KZY reached UAT"]
    assert helper.said()[:2] == ["On it.", "Still on that — I'll tell you."]
    vm._JOBS.clear()


def test_two_different_jobs_run_side_by_side(helper, decide, monkeypatch):
    from app import voice_talker
    decide["next"] = voice_talker.DO
    running_now: list[int] = []
    peak = {"n": 0}

    async def dispatch(conv, text, sink, channel):
        async def work():
            running_now.append(1)
            peak["n"] = max(peak["n"], len(running_now))
            await asyncio.sleep(0.2)
            running_now.pop()
            await sink.send({"type": "delta", "text": f"result for {text}"})
        return asyncio.ensure_future(work())

    async def no_result(*a, **k):
        if False:
            yield ""

    monkeypatch.setattr(main, "_dispatch", dispatch)
    monkeypatch.setattr(voice_talker, "sentences", no_result)
    vm._JOBS.clear()
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())

    async def go():
        await vm.handle("check H69LMCN6KZY in UAT")
        await vm.handle("draft a reminder to Vinish about booking PR 1429")
        await asyncio.sleep(0.5)

    run(go())
    assert peak["n"] == 2, "the second did not wait for the first"
    assert len({j["cid"] for j in vm._JOBS.values()}) == 2, "each in its own conversation"
    vm._JOBS.clear()


def test_a_question_gets_claudes_answer_with_no_filler_before_it(helper, decide, talker, monkeypatch):
    from app import frontdesk, voice_talker
    decide["next"] = voice_talker.ANSWER
    monkeypatch.setattr(frontdesk, "answer_from_state", lambda text: None)
    replies, asked = talker
    replies.append(["Just booking PR 1429."])
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    run(vm.handle("which of my PRs is waiting on Vinish?"))
    # 2 Oct: "Let me see." before every answer — then, often, nothing.
    assert helper.said() == ["Just booking PR 1429."]
    assert asked[0][1] == "to_you", "routed as a question for Asta: answered, never silence"


def test_what_asta_already_knows_is_answered_without_a_brain(helper, decide, talker, monkeypatch):
    from app import frontdesk, voice_talker
    decide["next"] = voice_talker.ANSWER
    monkeypatch.setattr(frontdesk, "answer_from_state",
                        lambda text: "Waiting on you:\n• #201 Fix Contract Test failure on email PR 675 — plan")
    replies, asked = talker
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    assert run(vm.handle("what's pending"))["did"] == "answered_from_state"
    assert asked == [] and helper.said() and "201" in helper.said()[0]


def test_the_same_request_in_other_words_is_still_the_same():
    assert vm.same_request("check if booking H69LMCN6KZY reached UAT",
                           "Asta check booking H69LMCN6KZY in UAT again")
    assert not vm.same_request("check booking H69LMCN6KZY in UAT",
                               "check booking H69LMCN6KZY in pre-prod")


def test_his_prs_are_answered_from_what_asta_holds(monkeypatch):
    from app import prname, reminders
    monkeypatch.setattr(prname, "his_open_prs", lambda limit=15: (
        "• booking PR 1429 — feat: fail RFP on missing mandatory downstream fields\n"
        "• AP PR 1252 — Derive ATA/ATD order-level references from TMS execution events"))
    reminders.schedule_send("Vinish Kumar", "bro can u merge these", time.time() + 3600)
    said = vm.pr_answer("which of my PRs is waiting on Vinish?")
    assert said.startswith("Your message to Vinish about them goes out"), "the part he asked about first"
    assert "You have 2 open PRs." in said and "booking PR 1429" in said
    assert vm.pr_answer("what's pending with my PRs?").startswith("You have 2 open PRs.")
    assert vm.pr_answer("check booking H69 in UAT") == ""


def test_a_wrong_language_guess_is_transcribed_again_as_english(monkeypatch):
    from app import voice
    calls: list[str] = []

    async def transcribe(data, filename="", language=""):
        calls.append(language)
        return "Hérsta er þú der." if not language else "Hey Asta, are you there?"

    monkeypatch.setattr(voice, "transcribe", transcribe)
    out = run(vm.heard(b"RIFF", dry=True))
    assert out["text"] == "Hey Asta, are you there?" and calls == ["", "en"]


def test_hindi_and_english_are_kept_as_heard(monkeypatch):
    from app import voice
    calls: list[str] = []

    async def transcribe(data, filename="", language=""):
        calls.append(language)
        return "मेरे pull request का क्या हाल है?"

    monkeypatch.setattr(voice, "transcribe", transcribe)
    assert run(vm.heard(b"RIFF", dry=True))["text"] == "मेरे pull request का क्या हाल है?"
    assert calls == [""]


# --- a turn is what he said, whole (2 Oct, 11:52-11:58 live) ----------------------------

@pytest.fixture
def decided(monkeypatch):
    """What reaches the decision, instead of deciding."""
    got: list[str] = []

    async def handle(text):
        got.append(text)
        return {"text": text, "did": "decided"}

    monkeypatch.setattr(vm, "handle", handle)
    monkeypatch.setattr(vm, "HOLD_SECONDS", 0.1)
    monkeypatch.setattr(vm, "HOLD_UNFINISHED_SECONDS", 0.4)
    return got


def test_a_sentence_cut_at_a_pause_is_joined_with_the_rest(helper, decided):
    async def go():
        first = asyncio.ensure_future(vm.assemble("So I want to do debug on booking like a"))
        await asyncio.sleep(0.2)                    # he goes on, inside the hold
        second = await vm.assemble("the one Rajendra shared yesterday.")
        return await first, second

    first, second = run(go())
    assert first["did"] == "joined" and second["did"] == "decided"
    assert decided == ["So I want to do debug on booking like a the one Rajendra shared yesterday."]


def test_a_still_cut_off_question_is_not_sent_as_a_new_turn(helper, decided):
    vm._STATE.update(speaker=True, mic=True)
    result = run(vm.assemble("Did you send the finish the booking and"))
    assert result["did"] == "unfinished"
    assert decided == []
    assert "finish your question" in helper.said()[-1]


def test_voice_context_cap_is_below_the_slow_recorded_prompt(monkeypatch):
    monkeypatch.setenv("ASTA_SESSION_MAX_TOKENS", "100000")
    assert main.session_max_tokens("voice") == 24000
    assert main.session_max_tokens("teams") == 100000
    monkeypatch.delenv("ASTA_SESSION_MAX_TOKENS")
    assert main.session_max_tokens("teams") == 70000
    monkeypatch.setenv("ASTA_SESSION_MAX_TOKENS", "100000")
    monkeypatch.setenv("ASTA_SESSION_MAX_TOKENS", "16000")
    assert main.session_max_tokens("voice") == 16000
    monkeypatch.setenv("ASTA_SESSION_MAX_TOKENS", "0")
    assert main.session_max_tokens("voice") == 0


def test_a_turn_waits_while_he_is_still_talking(helper, decided):
    async def go():
        vm._TURN["speaking"] = True
        task = asyncio.ensure_future(vm.assemble("Check the booking."))
        await asyncio.sleep(0.5)
        held = list(decided)
        vm._TURN["speaking"] = False
        await task
        return held

    assert run(go()) == [] and decided == ["Check the booking."]


def test_a_turn_waits_for_a_piece_still_being_transcribed(helper, decided):
    async def go():
        vm._TURN["pending"] = 1
        task = asyncio.ensure_future(vm.assemble("Check the booking."))
        await asyncio.sleep(0.4)
        held = list(decided)
        vm._TURN["pending"] = 0
        await task
        return held

    assert run(go()) == [] and decided == ["Check the booking."]


def test_a_30_second_clip_waits_for_the_rest_even_past_the_normal_hold(helper, decided, monkeypatch):
    monkeypatch.setattr(vm, "HOLD_MAX_SECONDS", 0.1)
    monkeypatch.setattr(vm, "TURN_MAX_SECONDS", 0.1)

    async def go():
        vm._TURN["continued"] = True
        vm._TURN["speaking"] = True
        first = asyncio.create_task(vm.assemble("Check the Activityplan service and"))
        await asyncio.sleep(0.25)
        assert not first.done() and decided == []
        vm._TURN["speaking"] = False
        second = await vm.assemble("tell me whether Vinish received my reply.")
        return await first, second

    first, second = run(go())
    assert first["did"] == "joined" and second["did"] == "decided"
    assert decided == ["Check the Activityplan service and tell me whether Vinish received my reply."]
    assert vm._TURN["continued"] is False


def test_segments_are_joined_in_recording_order_when_transcription_finishes_out_of_order(
        helper, decided, monkeypatch):
    from fastapi.testclient import TestClient
    from app import voice

    monkeypatch.setenv("ASTA_TOKEN", "voice-test-token")

    async def transcribe(data, filename="", language=""):
        if data == b"RIFFfirst":
            await asyncio.sleep(0.2)
            return "Check the Activityplan service and"
        assert data == b"RIFFlast"
        await asyncio.sleep(0.01)
        return "tell me whether Vinish received my reply."

    monkeypatch.setattr(voice, "transcribe", transcribe)
    with TestClient(main.app).websocket_connect("/ws/voice-mode?token=voice-test-token") as ws:
        assert json.loads(ws.receive_text())["type"] == "state"
        assert json.loads(ws.receive_text())["type"] == "vocab"
        ws.send_text(json.dumps({"type": "toggle", "what": "mic"}))
        assert json.loads(ws.receive_text())["mic"] is True
        for wav, continued in ((b"RIFFfirst", True), (b"RIFFlast", False)):
            ws.send_text(json.dumps({"type": "utterance", "wav": base64.b64encode(wav).decode(),
                                     "continued": continued, "asta": False}))
        for _ in range(40):
            if decided:
                break
            time.sleep(0.05)
    assert decided == ["Check the Activityplan service and tell me whether Vinish received my reply."]


@pytest.mark.skipif(os.environ.get("ASTA_SELF_TALK_TEST") != "1",
                    reason="uses the local Voicebox to let Asta speak to Asta")
def test_asta_voice_speaks_hears_and_answers_its_other_voice(helper, monkeypatch):
    from app import voice

    monkeypatch.setattr(voice, "BASE", voice.CONFIGURED_BASE)
    monkeypatch.setattr(voice, "DEFAULT_PROFILE", "Asta (male)")
    monkeypatch.setattr(voice, "speak", real_voice_speak)
    monkeypatch.delitem(vm._CACHE, vm.ACKS["listening"], raising=False)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())

    async def exchange():
        prompt = await voice.speak("Hello, hello.", profile="Asta (male)")
        assert prompt, "Asta's test voice produced no audio"
        started = time.monotonic()
        result = await vm.heard(prompt, asta=False)
        took = time.monotonic() - started
        replies = [m for m in helper.sent if m.get("type") == "say"]
        assert result["did"] == "listening", (result, [
            r["detail"] for r in store.recent_outcomes(5) if r["outcome"] == "stt_failed"])
        assert len(replies) == 1 and replies[0]["text"] == "I'm listening."
        assert replies[0]["audio"], "Asta replied with text, but produced no voice"
        words = await voice.transcribe(base64.b64decode(replies[0]["audio"]),
                                       filename="asta-answer.wav")
        assert "listening" in words.lower(), f"Asta's reply was not intelligible: {words!r}"
        return result["text"], words, took

    heard, answered, seconds = run(exchange())
    print(f"Asta-to-Asta voice: heard {heard!r}, replied {answered!r} in {seconds:.2f}s")


def test_a_finished_sentence_is_decided_at_once(helper, decided, monkeypatch):
    monkeypatch.setattr(vm, "HOLD_UNFINISHED_SECONDS", 3.0)
    started = time.time()
    run(vm.assemble("What are you working on?"))
    assert decided == ["What are you working on?"] and time.time() - started < 2.0


def test_room_noise_does_not_join_or_break_a_turn(helper, decided):
    assert run(vm.assemble("Go Go Go Go Go Thank you."))["did"] == "ignored"
    assert decided == [] and vm._TURN["parts"] == []


def test_what_reads_unfinished():
    assert vm.unfinished("So I want to do debug on booking like a")
    assert vm.unfinished("Check the booking and")
    assert vm.unfinished("Rajendra shared a booking,")
    assert not vm.unfinished("Did you check the Rajendra booking?")
    assert not vm.unfinished("Can you ask Vinish when he will be free?")
    assert not vm.unfinished("What are you working on?")
    assert vm.unfinished("I asked Rajendra to share the.")


def test_a_repeated_word_with_a_tail_is_still_noise():
    assert vm.is_noise("Go Go Go Go Go Thank you.")
    assert not vm.is_noise("no no, I meant the pre-prod one")


def test_the_decision_sees_the_conversation(helper, decide, talker):
    from app import voice_talker
    decide["next"] = voice_talker.LISTEN
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    run(vm.handle("Hey Asta, are you there?"))
    run(vm.handle("Did you check it?"))
    last = decide["contexts"][-1]
    assert "Arun: Hey Asta, are you there?" in last and "Asta: I'm listening." in last


def test_mid_exchange_a_question_is_never_taken_for_room_talk(helper, decide, talker, monkeypatch):
    from app import frontdesk, voice_talker
    decide["next"] = voice_talker.QUIET
    monkeypatch.setattr(frontdesk, "answer_from_state", lambda text: None)
    replies, asked = talker
    replies.append(["The H69 one, in UAT."])
    vm._STATE.update(speaker=True, mic=True, mic_on_at=0.0, last_heard=0.0, last_spoke=time.time() - 10)
    out = run(vm.handle("Did you check the Rajendra booking or like which booking you checked?"))
    assert out["did"] == "answered" and helper.said() == ["The H69 one, in UAT."]
    # Not mid-exchange, room talk stays room talk.
    vm._STATE.update(last_spoke=0.0, last_heard=0.0)
    assert run(vm.handle("did you see the match yesterday?"))["did"] == "not_for_asta"


def test_what_are_you_working_on_is_answered_from_the_jobs(helper, decide, talker):
    from app import voice_talker
    decide["next"] = voice_talker.ANSWER
    replies, asked = talker
    vm._JOBS.clear()
    now = time.time()
    vm._JOBS[1] = {"id": 1, "text": "Can you ask Vinish when he will be free?", "started": now - 20,
                   "done_at": 0.0, "cid": "", "result": ""}
    vm._STATE.update(speaker=True, mic=True, mic_on_at=now)
    out = run(vm.handle("What are you working on?"))
    assert out["did"] == "answered_from_state" and asked == []
    assert "ask Vinish when he will be free" in helper.said()[0]
    vm._JOBS[1].update(done_at=time.time(), result="✅ Sent to Vinish Kumar. Waiting for his reply.")
    assert "Sent to Vinish Kumar" in vm.jobs_answer("any update?")
    assert "Sent to Vinish Kumar" in vm.jobs_line()
    assert vm.jobs_answer("what is the weather") == ""
    assert vm.jobs_answer("How long it will take?")
    assert vm.jobs_answer("Which booking you are taking on?"), "live 2 Oct wording"
    vm._JOBS.clear()


def test_a_job_carries_what_was_said_just_before(helper, decide, talker, monkeypatch):
    from app import voice_talker
    seen: list[str] = []

    async def dispatch(conv, text, sink, channel):
        seen.append(text)
        return None

    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._JOBS.clear()
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    decide["next"] = voice_talker.ANSWER
    replies, _ = talker
    replies.append(["Which booking?"])
    run(vm.handle("Yesterday, Rajendra shared a booking in Teams."))
    decide["next"] = voice_talker.DO

    async def go():
        await vm.handle("Debug it, check whether we received it.")
        await asyncio.sleep(0.1)

    run(go())
    assert seen and seen[0].startswith("Debug it, check whether we received it.")
    assert "Arun: Yesterday, Rajendra shared a booking in Teams." in seen[0]
    assert "Asta: Which booking?" in seen[0]
    assert vm._JOBS[1]["text"] == "Debug it, check whether we received it.", "duplicates compare his words"
    vm._JOBS.clear()


def test_a_slow_answer_gets_one_moment_and_a_fast_one_nothing(helper, decide, monkeypatch):
    from app import frontdesk, voice_talker
    decide["next"] = voice_talker.ANSWER
    monkeypatch.setattr(frontdesk, "answer_from_state", lambda text: None)
    monkeypatch.setattr(vm, "FILLER_SECONDS", 0.1)
    delay = {"s": 0.3}

    async def sentences(text, kind="said", timeout=30, context=""):
        await asyncio.sleep(delay["s"])
        yield "Booking PR 1429."

    monkeypatch.setattr(voice_talker, "sentences", sentences)
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    run(vm.handle("which PR is waiting on Vinish?"))
    assert helper.said() == ["One moment.", "Booking PR 1429."]
    helper.sent.clear()
    delay["s"] = 0.0
    run(vm.handle("which PR is waiting on Komal?"))
    assert helper.said() == ["Booking PR 1429."]


def test_the_router_is_shown_the_conversation(monkeypatch):
    from app import memory, voice_talker
    sent: list[dict] = []

    class Resp:
        def json(self):
            return {"choices": [{"message": {"content": "[ANSWER]"}}]}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json):
            sent.append(json)
            return Resp()

    import httpx
    monkeypatch.setattr(memory, "local_llm_model", lambda: "gemma")
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    out = run(voice_talker.route("which one did you check?", ["Arun: check the booking", "Asta: On it."]))
    assert out == voice_talker.ANSWER
    last = sent[0]["messages"][-1]["content"]
    assert "Asta: On it." in last and last.endswith('He said: "which one did you check?"')


# --- the Mac's own ears -------------------------------------------------------------------

@pytest.fixture
def whisper(monkeypatch):
    from app import voice
    box = {"text": "from whisper", "calls": 0}

    async def transcribe(wav, filename="", language=""):
        box["calls"] += 1
        return box["text"]

    monkeypatch.setattr(voice, "transcribe", transcribe)
    return box


def test_the_macs_words_are_used_when_it_is_sure_and_whisper_is_skipped(whisper):
    out = run(vm.heard(b"RIFF", dry=True, said="Check the booking Rajendra shared.", confidence=0.86))
    assert out["text"] == "Check the booking Rajendra shared." and whisper["calls"] == 0


def test_an_unsure_mac_hands_the_clip_to_whisper(whisper):
    out = run(vm.heard(b"RIFF", dry=True, said="Mary pull request car Kia hall hey", confidence=0.21))
    assert out["text"] == "from whisper" and whisper["calls"] == 1


def test_no_mac_words_is_whisper_as_before(whisper):
    assert run(vm.heard(b"RIFF", dry=True))["text"] == "from whisper"


def test_when_whisper_hears_nothing_the_macs_words_still_count(whisper):
    whisper["text"] = ""
    out = run(vm.heard(b"RIFF", dry=True, said="Asta are you there", confidence=0.3))
    assert out["text"] == "Asta are you there"


def test_the_vocabulary_is_his_people_and_his_work():
    store.save_teams_messages([
        {"key": f"k{i}", "chat": "c", "sender": "Rajendra Kumar", "text": "hi"} for i in range(3)] + [
        {"key": "v1", "chat": "c", "sender": "Vinish Kumar", "text": "hi"}])
    words = vm.vocabulary()
    for w in ("Rajendra Kumar", "Rajendra", "Vinish", "ATA", "ATD", "UAT", "booking PR", "AP PR"):
        assert w in words, w
    assert len(words) <= 100 and len({w.lower() for w in words}) == len(words)


def test_the_helper_is_given_the_vocabulary_when_it_connects():
    class WS:
        def __init__(self):
            self.sent: list[dict] = []

        async def send_text(self, text):
            self.sent.append(json.loads(text))

        async def receive_text(self):
            raise RuntimeError("closed")

    ws = WS()
    run(vm.serve(ws))
    kinds = [m["type"] for m in ws.sent]
    assert "vocab" in kinds and "Asta" in next(m for m in ws.sent if m["type"] == "vocab")["words"]


def test_a_second_ear_asks_the_helper_and_waits_for_its_words(helper):
    async def go():
        async def answer():
            while not [m for m in helper.sent if m.get("type") == "transcribe"]:
                await asyncio.sleep(0.01)
            ask = [m for m in helper.sent if m["type"] == "transcribe"][0]
            vm.transcript({"type": "transcript", "id": ask["id"], "text": "No, the activity plan one.",
                           "confidence": 0.8})
        asyncio.ensure_future(answer())
        return await vm.second_ear(b"RIFFwav")

    assert run(go()) == "No, the activity plan one."


def test_a_second_ear_without_a_helper_or_an_answer_is_empty(helper, monkeypatch):
    vm._STATE["helper"] = None
    assert run(vm.second_ear(b"RIFF")) == ""
    vm._STATE["helper"] = helper
    assert run(vm.second_ear(b"RIFF", timeout=0.1)) == ""


def test_a_fresh_talker_is_swapped_in_after_many_turns_and_told_the_conversation(monkeypatch):
    from app import call_mind, voice_talker

    class FakeMind:
        def __init__(self, name):
            self.name, self.asked, self.closed = name, [], False
            self.proc = type("P", (), {"returncode": None})()

        async def _ask(self, text, timeout):
            self.asked.append(text)
            return "ok"

        async def _stream(self, text, timeout):
            self.asked.append(text)
            yield "Sure."
            yield call_mind._COMPLETE

        async def close(self):
            self.closed = True

    made: list[FakeMind] = []

    async def spawn(system, model=""):
        made.append(FakeMind(f"m{len(made)}"))
        return made[-1]

    monkeypatch.setattr(call_mind, "spawn", spawn)
    monkeypatch.setattr(voice_talker, "briefing", lambda: "")
    monkeypatch.setattr(voice_talker, "REFRESH_TURNS", 3)
    vm._HEARD.clear()
    vm.remember("Arun", "check the booking Rajendra shared")

    async def go():
        await voice_talker.close()
        voice_talker._TALKER.update(failed_at=0.0)
        for i in range(3):
            async for _ in voice_talker.sentences(f"question {i}"):
                pass
        await asyncio.sleep(0.05)
        async for _ in voice_talker.sentences("question 3"):
            pass

    run(go())
    first, second = made[0], made[1]
    assert first.closed and voice_talker._TALKER["mind"] is second
    told_first = [t for t in first.asked if "question 0" in t][0]
    assert "[Conversation so far]" in told_first and "Rajendra" in told_first
    told_second = [t for t in second.asked if "question 3" in t][0]
    assert "[Conversation so far]" in told_second, "the swapped-in talker is told too"
    run(voice_talker.close())
    vm._HEARD.clear()


# --- Asta's own voice, heard back (2 Oct 13:05, on speakers) ------------------------------

def test_asta_hearing_its_own_answer_is_echo_not_him():
    vm._SPOKEN[:] = [(time.time(), "You have fifteen open PRs. Booking PR 1429 is waiting on Vinish.")]
    assert vm.echo("Booking PR 1429 is waiting on Vinish.") == ""
    assert vm.echo("you have fifteen open PRs") == ""
    assert vm.echo("Did Vinish respond to my message?") == "Did Vinish respond to my message?"
    vm._SPOKEN.clear()


def test_a_short_answer_is_his_unless_asta_was_talking_over_it():
    vm._SPOKEN[:] = [(time.time(), "Send it?")]
    assert vm.echo("Send it.") == "Send it.", "his yes to Asta's question"
    assert vm.echo("Send it.", while_speaking=True) == ""
    vm._SPOKEN.clear()


def test_his_words_after_astas_tail_are_kept():
    vm._SPOKEN[:] = [(time.time(), "Booking PR 1429 is waiting on Vinish.")]
    assert vm.echo("waiting on Vinish stop, check the AP one instead", while_speaking=True) == \
        "stop, check the AP one instead"
    assert vm.echo("waiting on Vinish, which one?", while_speaking=True) == "which one?"
    vm._SPOKEN.clear()


def test_old_lines_are_not_echo():
    vm._SPOKEN[:] = [(time.time() - 300, "Booking PR 1429 is waiting on Vinish.")]
    assert vm.echo("Booking PR 1429 is waiting on Vinish.") != ""
    vm._SPOKEN.clear()


def test_a_line_heard_back_late_is_still_echo_but_his_own_use_of_its_words_is_his():
    # 13:46:56: Asta's own line came back 68 s after it was sent, as a request.
    vm._SPOKEN[:] = [(time.time() - 68, "AP PR 1252 derived ATA ATD service plan refs open. "
                                        "Both already have the Monday 0900 reminder queued, no CI red flags.")]
    assert vm.echo("PPR 1252 derived ATA ATD service plan refs open both already have the Monday 0900") == ""
    assert vm.echo("only track AP PR 1252 and booking PR 1429 from now") != ""
    vm._SPOKEN.clear()


def test_the_same_thing_is_not_said_twice_in_a_minute(helper):
    vm._STATE.update(speaker=True)
    run(vm.say("Got it — only booking PR 1429 and AP PR 1252 stay tracked.", kind="answer"))
    run(vm.say("Got it, tracking only booking PR 1429 and AP PR 1252.", kind="answer"))
    run(vm.say("I'm listening.", kind="answer"))
    run(vm.say("I'm listening.", kind="answer"))
    assert helper.said() == ["Got it — only booking PR 1429 and AP PR 1252 stay tracked.",
                             "I'm listening.", "I'm listening."]
    vm.remember("Arun", "what did you say about the PRs?")
    run(vm.say("Got it, tracking only booking PR 1429 and AP PR 1252.", kind="answer"))
    assert len(helper.said()) == 4, "asked again: said again"


def test_the_helper_waits_while_he_talks():
    src = (Path(main.__file__).resolve().parents[1] / "deploy" / "voice" / "AstaVoice.swift").read_text()
    assert "if speaking || held {" in src and "self.mouth?.hold(true)" in src and "mouth?.hold(false)" in src


def test_sound_over_asta_that_was_its_own_echo_turns_it_back_up(helper, whisper, monkeypatch):
    got: list[str] = []

    async def assemble(text):
        got.append(text)
        return {"did": "decided"}

    monkeypatch.setattr(vm, "assemble", assemble)
    vm._SPOKEN[:] = [(time.time(), "You have fifteen open PRs, most recent is the topic refresh one.")]
    vm._STATE.update(barge_heard=time.time(), barged_at=0.0)
    out = run(vm.heard(b"RIFF", said="You have fifteen open PRs, most recent is", confidence=0.98))
    assert out["did"] == "echo" and got == []
    assert {"type": "unduck"} in helper.sent and vm._STATE["barged_at"] == 0.0


def test_sound_over_asta_that_is_him_stops_asta_and_is_his_turn(helper, whisper, monkeypatch):
    got: list[str] = []

    async def assemble(text):
        got.append(text)
        return {"did": "decided"}

    monkeypatch.setattr(vm, "assemble", assemble)
    vm._SPOKEN[:] = [(time.time(), "You have fifteen open PRs.")]
    vm._STATE.update(barge_heard=time.time(), barged_at=0.0)
    run(vm.heard(b"RIFF", said="Stop, did Vinish reply?", confidence=0.9))
    assert got == ["Stop, did Vinish reply?"] and {"type": "hush"} in helper.sent
    assert vm._STATE["barged_at"] > 0


def test_the_helper_turns_asta_down_first_and_stops_on_hush():
    src = (Path(main.__file__).resolve().parents[1] / "deploy" / "voice" / "AstaVoice.swift").read_text()
    assert "self?.mouth.duck()" in src and 'case "hush":' in src and 'case "unduck":' in src
    assert "mouth?.speaking == true && !inSpeech" in src, "his words over Asta are gathered"


# --- the 2 Oct 13:04-13:20 session -------------------------------------------------------

@pytest.fixture
def chat(monkeypatch):
    from app import notify
    pushed: list[str] = []

    async def wa_send(text, done=False):
        pushed.append(text)
        return True

    monkeypatch.setattr(notify, "phone_send", wa_send)
    return pushed


LONG = ("PR 1459 (booking): Komal replied to four of your six blocking comments. "
        "Line 463 still needs the actual change. The migration is not planned. "
        "Two comments have no reply at all.")


def test_said_to_be_in_the_chat_means_it_is_in_the_chat(helper, chat):
    vm._STATE.update(speaker=True)

    async def go():
        await vm.say_lines(LONG)
        await asyncio.sleep(0.05)

    run(go())
    assert helper.said()[-1] == vm.IN_CHAT and chat == ["🎙 " + LONG]


def test_a_failed_chat_delivery_is_not_claimed_aloud(helper, monkeypatch):
    from app import notify

    async def unavailable(text, done=False):
        return False

    monkeypatch.setattr(notify, "phone_send", unavailable)
    vm._STATE.update(speaker=True)
    run(vm.say_lines(LONG))
    assert vm.IN_CHAT not in helper.said()
    assert "couldn't send" in helper.said()[-1]

    helper.sent.clear()
    run(vm.say(LONG))
    assert vm.IN_CHAT not in helper.said()[0]
    assert "couldn't send" in helper.said()[0]


def test_a_short_answer_is_not_also_pushed(helper, chat):
    vm._STATE.update(speaker=True)

    async def go():
        await vm.say_lines("Booking PR 1429 is waiting on Vinish.")
        await asyncio.sleep(0.05)

    run(go())
    assert chat == []


def test_a_truncated_copilot_turn_sends_full_answer_to_chat(helper, chat, monkeypatch):
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    monkeypatch.setattr(main, "_channel_model", lambda conv: "copilot")
    async def dispatch(conv, text, sink, channel):
        await sink.send({"type": "delta", "text": LONG})
        return None
    monkeypatch.setattr(main, "_dispatch", dispatch)
    run(vm.turn("tell me the PR status"))
    assert chat == ["🎙 " + LONG]
    assert any(vm.IN_CHAT in line for line in helper.said())


def test_a_question_is_asked_out_loud_and_on_the_phone(helper):
    vm._STATE.update(speaker=True, mic=True)
    q = "Could you give me the booking ID, or confirm you mean H69LMCN6KZY?"
    assert run(vm.update(q, "action", "direct")) is False, "pushed as well"
    assert helper.said() and "booking ID" in helper.said()[0]


def test_a_long_update_is_pushed_as_well_as_said(helper):
    vm._STATE.update(speaker=True, mic=True)
    assert run(vm.update(LONG, "task", "direct")) is False
    assert run(vm.update("Task 201 is done.", "task", "direct")) is True


def test_his_spoken_reply_answers_the_question_asta_asked_out_loud(helper, decide):
    from app import asking, voice_talker
    decide["next"] = voice_talker.DO
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    q = store.create_question("Could you give me the booking ID, or confirm you mean H69LMCN6KZY?", "chat")
    run(vm.say(q["text"], kind="update"))
    got: dict = {}

    def answer(qid, text):
        got.update(id=qid, text=text)
        return True

    import pytest as _p
    mp = _p.MonkeyPatch()
    mp.setattr(asking, "answer", answer)
    try:
        out = run(vm.handle("The H69 one."))
    finally:
        mp.undo()
    assert out["did"] == "answered_question"
    assert got == {"id": q["id"], "text": "The H69 one."}, "his words alone"
    assert helper.said()[-1] == "Got it."
    store.close_question(q["id"], "x")


def test_a_question_only_on_the_phone_is_not_answered_by_voice(helper, decide, monkeypatch):
    from app import voice_talker
    decide["next"] = voice_talker.DO
    q = store.create_question("Which booking?", "chat")
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    assert run(vm.answer_question("the H69 one please")) is False
    store.close_question(q["id"], "x")


def test_his_reply_to_a_job_that_asked_goes_back_into_that_job(helper, decide, monkeypatch):
    from app import voice_talker
    seen: list[tuple[str, str]] = []

    async def dispatch(conv, text, sink, channel):
        seen.append((conv["id"], text))
        return None

    monkeypatch.setattr(main, "_dispatch", dispatch)
    conv = store.create_conversation(model="claude_cli", workspace=None)
    vm._JOBS.clear()
    vm._JOBS[1] = {"id": 1, "text": "do we consume it", "started": time.time() - 30, "done_at": time.time() - 5,
                   "cid": conv["id"], "result": "What's the booking, and which event are we checking?"}
    decide["next"] = voice_talker.ANSWER
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())

    async def go():
        out = await vm.handle("The H69LMCN6KZY booking, the ATD event")
        await asyncio.sleep(0.1)
        return out

    assert run(go())["did"] == "followed_up"
    assert seen == [(conv["id"], "The H69LMCN6KZY booking, the ATD event")]
    vm._JOBS.clear()


def test_asked_again_after_the_answer_it_is_said_again_not_redone(helper, decide, monkeypatch):
    from app import voice_talker
    started: list[str] = []

    async def dispatch(conv, text, sink, channel):
        started.append(text)
        return None

    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._JOBS.clear()
    vm._JOBS[1] = {"id": 1, "text": "Ask the update on the Rajendra booking, investigated or not yet",
                   "started": time.time() - 60, "done_at": time.time() - 30, "cid": "c",
                   "result": "H69LMCN6KZY was stuck: Kafka had too few in-sync replicas. A restart fixes it."}
    decide["next"] = voice_talker.DO
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    out = run(vm.handle("What is the update on the Rajendra booking?"))
    assert out["did"] == "said_again" and started == []
    assert "Kafka" in " ".join(helper.said())

    async def again():
        o = await vm.handle("Check the Rajendra booking again")
        await asyncio.sleep(0.05)
        return o

    assert run(again())["did"] == "handed_on" and started, "'again' is a fresh check"
    vm._JOBS.clear()


def test_a_status_question_picks_the_job_it_is_about():
    vm._JOBS.clear()
    now = time.time()
    vm._JOBS[1] = {"id": 1, "text": "check the Rajendra booking", "started": now - 100, "done_at": now - 60,
                   "cid": "", "result": "H69LMCN6KZY: Kafka replicas were too few."}
    vm._JOBS[2] = {"id": 2, "text": "review comments on PR 1459", "started": now - 50, "done_at": now - 10,
                   "cid": "", "result": "Komal replied to four of six."}
    assert "Kafka" in vm.jobs_answer("any update on the Rajendra booking?")
    vm._JOBS.clear()


def test_called_by_any_spelling_of_her_name_is_never_room_talk(helper, decide, talker, monkeypatch):
    from app import frontdesk, voice_talker
    decide["next"] = voice_talker.QUIET
    monkeypatch.setattr(frontdesk, "answer_from_state", lambda text: None)
    replies, _ = talker
    replies.append(["Yes, I'm here."])
    vm._STATE.update(speaker=True, mic=True, mic_on_at=0.0, last_heard=0.0, last_spoke=0.0)
    assert run(vm.handle("Hello Aastha, are you responding?"))["did"] == "answered"
    for spelling in ("Asta", "Aastha", "Astha", "Aasta"):
        assert vm.named(f"hey {spelling} listen"), spelling


def test_mid_exchange_a_real_sentence_is_for_asta_and_okay_fine_is_not(helper, decide, talker, monkeypatch):
    from app import frontdesk, voice_talker
    decide["next"] = voice_talker.QUIET
    monkeypatch.setattr(frontdesk, "answer_from_state", lambda text: None)
    replies, asked = talker
    replies.append(["Sending it now."])
    replies.append(["[QUIET]"])
    vm._STATE.update(speaker=True, mic=True, mic_on_at=0.0, last_heard=0.0, last_spoke=time.time() - 50)
    assert run(vm.handle("I haven't received anything in the chat"))["did"] == "answered"
    assert asked[-1][1] == "said", "a second look: the talker may still stay quiet"
    assert run(vm.handle("haha okay cool, I'll send you the deck after lunch"))["did"] == "not_for_asta"
    assert run(vm.handle("Okay, then, fine"))["did"] == "not_for_asta"


def test_half_a_thought_is_not_a_job(helper, decide, talker, monkeypatch):
    from app import frontdesk, voice_talker
    decide["next"] = voice_talker.DO
    monkeypatch.setattr(frontdesk, "answer_from_state", lambda text: None)
    replies, asked = talker
    replies.append(["Add what?"])
    vm._JOBS.clear()
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    assert run(vm.handle("Then also add"))["did"] == "answered" and vm._JOBS == {}


def test_a_short_mac_result_is_checked_by_whisper(whisper):
    # 2 Oct 13:41: "Hello Asta" x3 came back from the Mac as "Hello", 98-100% sure.
    whisper["text"] = "Hello Asta"
    assert run(vm.heard(b"RIFF", dry=True, said="Hello", confidence=1.0))["text"] == "Hello Asta"
    assert whisper["calls"] == 1


def test_a_lone_hello_is_him_calling_not_noise():
    for word in ("Hello", "Hello.", "hi", "Hey"):
        assert not vm.is_noise(word), word


@pytest.mark.parametrize("greeting", ["Hello", "Hello?", "Hello Aastha", "hello, hello, hello, hello",
                                      "Hey Asta!", "Asta"])
def test_a_greeting_answers_locally_even_when_voice_router_is_down(helper, monkeypatch, greeting):
    from app import voice_talker

    async def no_router(*args, **kwargs):
        raise AssertionError("wake-only greetings must not consult the voice router")

    async def no_dispatch(*args, **kwargs):
        raise AssertionError("wake-only greetings must not start a chat turn")

    monkeypatch.setattr(voice_talker, "route", no_router)
    monkeypatch.setattr(main, "_dispatch", no_dispatch)
    vm._STATE.update(speaker=True, mic=True)
    assert run(vm.handle(greeting))["did"] == "listening"
    assert helper.said() == ["I'm listening."]


def test_repeated_greeting_survives_utterance_assembly(helper, monkeypatch):
    from app import voice_talker

    async def no_router(*args, **kwargs):
        raise AssertionError("wake-only greeting must not consult the router")

    monkeypatch.setattr(voice_talker, "route", no_router)
    vm._STATE.update(speaker=True, mic=True)
    assert run(vm.assemble("Hello, hello, hello, hello"))["did"] == "listening"
    assert helper.said() == ["I'm listening."]


@pytest.mark.parametrize("utterance", ["Hello Asta, check the booking PR", "Hey, how is the CI?",
                                        "Hello, can you hear me?"])
def test_a_greeting_with_a_request_is_not_wake_only(utterance):
    assert not vm.wake_only(utterance)


def test_a_command_inside_a_long_sentence_is_not_a_command(helper, decide, talker):
    from app import voice_talker
    decide["next"] = voice_talker.QUIET
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    run(vm.handle("That set up is not on me right, we said whenever he brings you be quiet in meetings"))
    assert vm._STATE["speaker"] is True and vm._STATE["mic"] is True
    run(vm.handle("Asta, be quiet"))
    assert vm._STATE["speaker"] is False


def test_the_pr_shortcut_is_only_for_his_prs_as_a_whole(monkeypatch):
    from app import prname
    monkeypatch.setattr(prname, "his_open_prs", lambda: "• booking PR 1429 — RFP validations")
    assert vm.pr_answer("what's pending with my PRs?")
    assert vm.pr_answer("मेरे pull request का क्या हाल है?")
    assert vm.pr_answer("check that Rajendra booking, debug it in pre-prod, any PR for it?") == ""
    assert vm.pr_answer("what about PR 1252?") == ""


def test_a_call_by_name_is_answered_at_once_even_with_the_room_noisy(helper, decided):
    vm._TURN["speaking"] = True                     # the room, read as talking
    started = time.time()
    run(vm.assemble("Hello Asta"))
    assert decided == ["Hello Asta"] and time.time() - started < 1.0
    vm._TURN["speaking"] = False


def test_room_sound_holds_a_piece_at_most_a_few_seconds(helper, decided, monkeypatch):
    monkeypatch.setattr(vm, "HOLD_MAX_SECONDS", 0.5)
    vm._TURN["speaking"] = True
    started = time.time()
    run(vm.assemble("Is there anything for me to look at today."))
    assert decided and time.time() - started < 1.5
    vm._TURN["speaking"] = False


def test_her_name_as_the_mac_heard_it_beats_whispers_guess(whisper):
    # 2 Oct 17:46, live: Mac right, Whisper wrong, three calls ignored.
    for mac, conf, wrong in (("Aastha", 0.33, "y hasta y hasta"), ("Hey Aastha", 0.52, "Yeah, stop."),
                             ("Sastha", 0.40, "He hasta.")):
        whisper["text"] = wrong
        assert run(vm.heard(b"RIFF", dry=True, said=mac, confidence=conf))["text"] == mac
    assert whisper["calls"] == 0


def test_every_spelling_heard_live_is_her_name():
    for heard in ("Aastha", "Hey Aastha", "Sastha", "He hasta.", "y hasta", "Hasta.", "Asta", "Astha", "Hei Astao"):
        assert vm.named(heard), heard
    for other in ("pasta", "master", "last", "fast"):
        assert not vm.named(other), other


def test_a_cough_over_asta_is_not_him_talking(helper, whisper, monkeypatch):
    # 17:47:41: "Thank you." (Whisper's word for a noise) hushed an answer mid-sentence.
    got: list[str] = []

    async def assemble(text):
        got.append(text)
        return {"did": "decided"}

    monkeypatch.setattr(vm, "assemble", assemble)
    whisper["text"] = "Thank you."
    vm._STATE.update(barge_heard=time.time(), barged_at=0.0)
    out = run(vm.heard(b"RIFF"))
    assert out["did"] == "echo" and got == [] and {"type": "unduck"} in helper.sent
    assert {"type": "hush"} not in helper.sent and vm._STATE["barged_at"] == 0.0


def test_asta_waits_for_him_but_never_more_than_a_moment():
    src = (Path(main.__file__).resolve().parents[1] / "deploy" / "voice" / "AstaVoice.swift").read_text()
    assert "static let holdMax: TimeInterval = 2.5" in src and "self.hold(false)" in src


def test_still_on_that_with_nothing_running_becomes_the_work(helper, decide, talker, monkeypatch):
    from app import frontdesk, voice_talker
    decide["next"] = voice_talker.ANSWER
    monkeypatch.setattr(frontdesk, "answer_from_state", lambda text: None)
    started: list[str] = []

    async def dispatch(conv, text, sink, channel):
        started.append(text)
        return None

    monkeypatch.setattr(main, "_dispatch", dispatch)
    replies, _ = talker
    replies.append(["Still on that."])
    vm._JOBS.clear()
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())

    async def go():
        out = await vm.handle("We have a whole project knowledge base, can't you read it from there?")
        await asyncio.sleep(0.05)
        return out

    assert run(go())["did"] == "handed_on" and started
    assert helper.said() == ["On it."]
    vm._JOBS.clear()


def test_with_nothing_running_asta_says_so():
    vm._JOBS.clear()
    assert vm.jobs_answer("How long it will take?").startswith("Nothing's running")


def test_misheard_echo_is_still_echo_and_his_own_lines_are_his():
    # Live, 2 Oct 17:52, echo cancelling off.
    now = time.time()
    vm._SPOKEN[:] = [(now - 60, "Found it — there's a telikos-docs-space Copilot Space."),
                     (now - 20, "I found it though — it's the Telikos Inland Booking API in your docs space."),
                     (now - 10, "Sorry about that, audio's choppy on my end too."),
                     (now - 5, "Yes, straight from the project knowledge — the telikos-docs-space Copilot Space."),
                     (now - 3, "The Teams tools are disconnected right now (MCP server dropped), so I can't pull it.")]
    for echo_ in ("Telecos Dark Space Copa", "Lycos Dock Space Cobalt", "API in your dark space",
                  "project knowledge, the Telecos Dark Space co-pilot space.", "audio is choppy on my end too"):
        assert vm.echo(echo_) == "", echo_
    for his in ("Why you breaking in between, I wouldn't able to hear you properly",
                "Is there anything for me?", "How long it will take?",
                "check the booking Rajendra shared",
                "Hello, why you keep on talking the same stuff again and again",
                "You are from my workspace knowledge, not from the teams"):
        assert vm.echo(his) == his, his
    vm._SPOKEN.clear()


def test_a_greeting_is_never_the_question_asked_again():
    vm._JOBS.clear()
    vm._JOBS[2] = {"id": 2, "text": "I gave you a project knowledge, right? Hello? Hello?",
                   "started": time.time() - 90, "done_at": time.time() - 30, "cid": "c",
                   "result": "Found it — there's a telikos-docs-space Copilot Space."}
    assert vm.answered_before("Hello?") is None
    vm._JOBS.clear()


def test_echo_cancelling_is_tried_again_each_time_the_mic_opens():
    src = (Path(main.__file__).resolve().parents[1] / "deploy" / "voice" / "AstaVoice.swift").read_text()
    assert "if !useVoiceProcessing && !retriedProcessing { useVoiceProcessing = true }" in src


def test_helper_does_not_release_its_hold_while_speech_is_detected():
    src = (Path(main.__file__).resolve().parents[1] / "deploy" / "voice" / "AstaVoice.swift").read_text()
    assert "self.heldAt == mine && self.isUserSpeaking?() != true" in src
    assert "mouth.isUserSpeaking = { [weak self] in self?.ears.inSpeechNow ?? false }" in src


def test_helper_delivers_pending_segment_before_restarting_recognition():
    src = (Path(main.__file__).resolve().parents[1] / "deploy" / "voice" / "AstaVoice.swift").read_text()
    start = src.index("    func begin(_ samples: [Int16]) {")
    body = src[start:src.index("    func feed(_ samples:", start)]
    assert body.index("if waiting != nil {") < body.index("complete()") < body.index("guard let r = recognizer")
    assert '"continued": continued' in src


def test_a_voice_job_reads_the_project_he_means(monkeypatch):
    from app import policy
    from app.workspace import registry
    monkeypatch.setattr(registry, "infer", lambda text="", **k: "booking" if "booking" in text.lower() else None)
    monkeypatch.setattr(policy, "prefer", lambda key: "booking")
    conv = vm._job_conversation("what is Telikos Inland Booking?")
    assert conv["workspace"] == "booking"
    assert store.get_conversation(conv["id"])["workspace"] == "booking"


def test_an_answer_just_said_is_never_replayed_its_echo_looped(helper):
    vm._JOBS.clear()
    now = time.time()
    vm._JOBS[4] = {"id": 4, "text": "Telecos docs space copilot space", "started": now - 60, "done_at": now - 40,
                   "cid": "c", "result": "That confirms it — you're referring to the telikos-docs-space."}
    vm._SPOKEN[:] = [(now - 5, "That confirms it — you're referring to the telikos-docs-space.")]
    assert vm.answered_before("Telecos Dark Space co-pilot space.") is None
    vm._SPOKEN.clear()
    vm._JOBS.clear()


def test_asked_again_needs_the_same_question_not_one_shared_word():
    vm._JOBS.clear()
    vm._JOBS[6] = {"id": 6, "text": "I want to know what the booking can you give a brief about it",
                   "started": time.time() - 90, "done_at": time.time() - 60, "cid": "c",
                   "result": "Booking is too broad for me to give a brief."}
    assert vm.answered_before("Do you know how to get a book?") is None
    vm._JOBS.clear()


def test_said_while_asta_was_silent_is_never_echo(helper, whisper, monkeypatch):
    # 17:55:37: "Can you explain the booking service?" was dropped as echo of an answer
    # given a minute before — while Asta was silent.
    got: list[str] = []

    async def assemble(text):
        got.append(text)
        return {"did": "decided"}

    monkeypatch.setattr(vm, "assemble", assemble)
    vm._SPOKEN[:] = [(time.time() - 50, "telikos-booking-service is the core booking service")]
    whisper["text"] = "Can you explain the booking service?"
    run(vm.heard(b"RIFF", asta=False))
    assert got == ["Can you explain the booking service?"]
    vm._SPOKEN.clear()


def test_the_helper_stamps_whether_asta_was_audible():
    src = (Path(main.__file__).resolve().parents[1] / "deploy" / "voice" / "AstaVoice.swift").read_text()
    assert '"asta": audible' in src and "astaAudible = astaNow()" in src


def test_one_moment_then_let_me_look_is_said_once(helper, decide, monkeypatch):
    from app import frontdesk, voice_talker
    decide["next"] = voice_talker.ANSWER
    monkeypatch.setattr(frontdesk, "answer_from_state", lambda text: None)
    monkeypatch.setattr(vm, "FILLER_SECONDS", 0.05)

    async def sentences(text, kind="said", timeout=30, context=""):
        await asyncio.sleep(0.2)
        yield "Let me look."
        yield voice_talker.DO

    async def dispatch(conv, text, sink, channel):
        return None

    monkeypatch.setattr(voice_talker, "sentences", sentences)
    monkeypatch.setattr(main, "_dispatch", dispatch)
    vm._JOBS.clear()
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time(), filler_at=0.0)

    async def go():
        await vm.handle("tell me something about the rate card job please")
        await asyncio.sleep(0.05)

    run(go())
    assert helper.said() == ["One moment."]
    vm._JOBS.clear()


def test_a_job_that_asked_then_said_more_still_takes_his_reply():
    vm._JOBS.clear()
    now = time.time()
    vm._JOBS[1] = {"id": 1, "text": "what is telikos inland booking", "started": now - 30, "done_at": now - 5,
                   "cid": "c1", "result": "I don't have that term. Could you tell me where you saw it — a "
                                          "ticket, email, or chat? I'll look there."}
    assert vm.asking_job(now) is vm._JOBS[1]
    vm._JOBS[1]["result"] = "Done. All three PRs are green."
    assert vm.asking_job(now) is None
    vm._JOBS.clear()


def test_her_name_from_the_mac_wins_even_at_zero_confidence(whisper):
    whisper["text"] = "Yeah, stop."
    assert run(vm.heard(b"RIFF", dry=True, said="Yeah, Astha", confidence=0.0))["text"] == "Yeah, Astha"
    whisper["text"] = "Hey Asta, what is pending?"
    assert run(vm.heard(b"RIFF", dry=True, said="Hey Astha what", confidence=0.0))["text"] == \
        "Hey Asta, what is pending?", "Whisper heard the name too: its fuller sentence stays"


def test_an_offer_at_the_end_of_a_job_is_not_a_question_waiting_on_him():
    vm._JOBS.clear()
    now = time.time()
    vm._JOBS[1] = {"id": 1, "text": "tell about the booking service", "started": now - 30, "done_at": now - 5,
                   "cid": "c1", "result": "It owns booking and RFP. Want me to go deeper on the RFP flow?"}
    assert vm.asking_job(now) is None
    vm._JOBS.clear()


def test_correcting_asta_is_taken_not_turned_into_work(helper, decide, talker, monkeypatch):
    from app import frontdesk, voice_talker
    decide["next"] = voice_talker.DO
    monkeypatch.setattr(frontdesk, "answer_from_state", lambda text: None)
    replies, asked = talker
    replies.append(["Right — emails go only on booking confirmation and execution."])
    vm._JOBS.clear()
    vm._STATE.update(speaker=True, mic=True, mic_on_at=0.0, last_heard=0.0, last_spoke=time.time() - 5)
    learned: list = []
    from app import project_knowledge
    monkeypatch.setattr(project_knowledge, "learn", lambda said, restated="", where="": learned.append(
        (said, restated)) or True)
    out = run(vm.handle("Not on it. It's an issue. You have to correct it."))
    assert out["did"] == "answered" and vm._JOBS == {}
    assert "On it." not in helper.said()
    assert learned and "emails go only on booking confirmation" in learned[0][1]


def test_a_whole_explanation_mid_exchange_is_always_answered(helper, decide, talker, monkeypatch):
    from app import frontdesk, voice_talker
    decide["next"] = voice_talker.QUIET
    monkeypatch.setattr(frontdesk, "answer_from_state", lambda text: None)
    replies, asked = talker
    replies.append(["Got it — one trigger, then each milestone in turn."])
    vm._STATE.update(speaker=True, mic=True, mic_on_at=0.0, last_heard=0.0, last_spoke=time.time() - 8)
    out = run(vm.handle("The trigger once, and then we process everything each milestone one by one, "
                        "if it's not completed, I think it's very lacking"))
    assert out["did"] == "answered" and asked[-1][1] == "to_you"


def test_a_new_turn_drops_what_was_still_queued(helper, decide, talker):
    from app import voice_talker
    decide["next"] = voice_talker.LISTEN
    vm._STATE.update(speaker=True, mic=True, mic_on_at=time.time())
    run(vm.handle("Asta, listen"))
    kinds = [m["type"] for m in helper.sent]
    assert "flush" in kinds and kinds.index("flush") < kinds.index("say")


def test_a_late_answer_after_he_moved_on_is_one_line_and_the_chat(helper, monkeypatch, chat):
    async def dispatch(conv, text, sink, channel):
        async def work():
            vm._STATE["his_turn_at"] = time.time() + 5        # he spoke about something else
            await sink.send({"type": "delta", "text": "Booking-service consumes IOM service-plan events."})
        return asyncio.ensure_future(work())

    monkeypatch.setattr(main, "_dispatch", dispatch)
    monkeypatch.setattr(vm, "LATE_SECONDS", 0.0)
    vm._JOBS.clear()
    vm._STATE.update(speaker=True)

    async def go():
        await vm._work("how does booking get created")
        await asyncio.sleep(0.05)

    run(go())
    assert helper.said() == ["The answer on how does booking get created is in your chat."]
    assert chat and "IOM" in chat[0]
    vm._JOBS.clear()


def test_the_helper_drops_queued_lines_on_flush():
    src = (Path(main.__file__).resolve().parents[1] / "deploy" / "voice" / "AstaVoice.swift").read_text()
    assert 'case "flush":' in src and "func flush()" in src
