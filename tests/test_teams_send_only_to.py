"""ASTA_TEAMS_SEND_ONLY_TO: during a live test nothing can reach a colleague."""

from __future__ import annotations

import asyncio

import pytest

from app import teams_bridge


def test_unset_allows_any_chat(monkeypatch):
    monkeypatch.delenv("ASTA_TEAMS_SEND_ONLY_TO", raising=False)
    teams_bridge.check_send_target("Alex Example")


def test_set_refuses_every_other_chat(monkeypatch):
    monkeypatch.setenv("ASTA_TEAMS_SEND_ONLY_TO", "Asta, Second Chat")
    teams_bridge.check_send_target("asta")
    teams_bridge.check_send_target("Second Chat")
    with pytest.raises(teams_bridge.SendHeld):
        teams_bridge.check_send_target("Alex Example")


@pytest.mark.parametrize("send", ["send_message", "send_voice_note", "send_automatic"])
def test_every_send_path_is_refused_before_anything_opens(monkeypatch, send):
    monkeypatch.setenv("ASTA_TEAMS_SEND_ONLY_TO", "Asta")

    def must_not_open(*a, **k):
        raise AssertionError("opened Teams for a refused send")

    monkeypatch.setattr(teams_bridge, "teams_page", must_not_open)
    from app import voice
    monkeypatch.setattr(voice, "speak", must_not_open)
    with pytest.raises(teams_bridge.SendHeld):
        asyncio.run(getattr(teams_bridge, send)("Alex Example", "hello"))
