"""Playing music he describes, not a link he pastes (9 Dec).

"open spotify and play tamil songs" came back as a question asking him for a
Spotify link. The writer now picks a public playlist and Asta checks the link is
real before it plays; a paused player is not proof that music is playing."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app import app_tasks, apps

REAL = "37i9dQZF1DX0000000REAL"
FAKE = "37i9dQZF1DX0000000FAKE"


@pytest.fixture
def spotify(monkeypatch):
    briefs: list[str] = []
    plans: list[dict] = []
    ran: list[str] = []
    state = {"check": "playing: Example Song — Example Artist"}

    async def ask(text):
        briefs.append(text)
        return plans.pop(0)

    async def osa(script, timeout=60):
        ran.append(script)
        if script.startswith("delay") or "player state" in script:
            return 0, state["check"]
        return 0, ""

    async def title(kind, ident):
        return "Example Hits" if ident == REAL else ""

    monkeypatch.setattr(apps, "enabled", lambda: True)
    monkeypatch.setattr(app_tasks, "resolve", lambda n: (Path("/Applications/Spotify.app"), ""))
    monkeypatch.setattr(app_tasks, "dictionary", lambda path, goal="": "play track: plays a URI")
    monkeypatch.setattr(app_tasks, "_ask_model", ask)
    monkeypatch.setattr(app_tasks, "osascript", osa)
    monkeypatch.setattr(app_tasks, "_spotify_title", title)
    return briefs, plans, ran, state


def _plan(ident: str) -> dict:
    return {"script": f'tell application "Spotify"\nactivate\nplay track "spotify:playlist:{ident}"\nend tell',
            "check": 'delay 2\ntell application "Spotify" to return player state as string',
            "changes": "plays a playlist", "destructive": False, "question": ""}


def test_the_writer_is_told_spotify_cannot_search_and_never_to_ask(spotify):
    briefs, plans, ran, _ = spotify
    plans.append(_plan(REAL))
    asyncio.run(app_tasks.do("spotify", "play tamil songs"))
    assert "cannot search" in briefs[0] and "Never ask him for a link" in briefs[0]


def test_a_made_up_link_is_replaced_before_anything_plays(spotify):
    briefs, plans, ran, _ = spotify
    plans += [_plan(FAKE), _plan(REAL)]
    out = asyncio.run(app_tasks.do("spotify", "play tamil songs"))
    assert "Done in Spotify" in out and "playing: Example Song" in out
    assert not any(FAKE in r for r in ran), "the made-up link never reached Spotify"
    assert any(REAL in r for r in ran)
    assert FAKE in briefs[1] and "does not exist" in briefs[1]


def test_two_made_up_links_end_honestly(spotify):
    briefs, plans, ran, _ = spotify
    plans += [_plan(FAKE), _plan(FAKE)]
    out = asyncio.run(app_tasks.do("spotify", "play tamil songs"))
    assert out.startswith("Not done") and ran == []


def test_not_playing_is_not_done(spotify):
    briefs, plans, ran, state = spotify
    plans.append(_plan(REAL))
    state["check"] = "not playing"
    out = asyncio.run(app_tasks.do("spotify", "play tamil songs"))
    assert "couldn't verify" in out and "Done in" not in out


def test_other_apps_get_no_spotify_notes_and_no_link_check():
    assert asyncio.run(app_tasks.bad_link("Numbers", 'play track "spotify:playlist:x"')) == ""
    assert "numbers" not in app_tasks._APP_HINTS
