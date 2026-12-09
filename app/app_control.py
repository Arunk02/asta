"""Closing apps and steering what is playing — said in a few words, done at once.

9 Dec, his list: close the app, change the song, close the YouTube tab, change
the song in the SAME tab, not a new one. None of it had a door of its own:

  * "close calculator" went to a brain (23–53 s), which then asked for a yes
    because quitting "can't be undone". His asking to close it IS the yes, and
    an app with unsaved work asks him itself before it quits.
  * every "play X on youtube" ran `open <url>`, which is a new Chrome tab each
    time; there was no "next song" and no "close the tab".
  * Spotify had no next / previous / pause / resume at all.

Everything here is deterministic: no model, a few hundred milliseconds, and each
reply says what is TRUE afterwards (still running, now playing), never what was
merely asked for.
"""
from __future__ import annotations

import asyncio
import json
import re
import time

from . import apps, store

#: What was put on last, so "next song" knows where to go.
_MEDIA_KEY = "media_last"
#: A "next" said this long after the last play is not about it any more.
MEDIA_FRESH_SECONDS = 6 * 3600

#: Apps never quit from a chat line: quitting them breaks Asta itself or the Mac.
_NEVER_QUIT = {"finder", "loginwindow", "dock", "systemuiserver", "python", "python3",
               "lm studio", "voicebox"}


# --- what he said ---------------------------------------------------------------

_POLITE = r"^\W*(?:hey\s+|asta[,\s]+)?(?:can you\s+|could you\s+|please\s+|pls\s+)?"

_CLOSE = re.compile(_POLITE + r"(?:close|quit|exit|shut\s+down)\s+(?:the\s+|my\s+)?"
                    r"(?P<what>[\w .&+-]{2,40}?)(?:\s+(?:app|application|window))?\W*$", re.I)

_TAB_WORDS = re.compile(r"^(?:youtube(?:\s+(?:tab|video|song|songs|music))?|"
                        r"(?:the\s+|that\s+|this\s+)?(?:tab|video|song|songs|music)"
                        r"(?:\s+(?:tab|on\s+youtube))?|youtube\s+in\s+chrome)$", re.I)

_NOUN = r"(?:one|song|songs|track|video|music)"
_NEXT = re.compile(_POLITE + r"(?:(?:play\s+)?(?:the\s+)?(?:next|another|a\s+different|different)\s+"
                   + _NOUN + r"|skip(?:\s+(?:this|the|that))?(?:\s+" + _NOUN + r")?"
                   r"|change\s+(?:the|this|that)\s+" + _NOUN + r"|next)\W*$", re.I)
_PREV = re.compile(_POLITE + r"(?:play\s+)?(?:the\s+)?previous\s+" + _NOUN + r"\W*$", re.I)
_PAUSE = re.compile(_POLITE + r"(?:pause(?:\s+(?:the\s+)?(?:music|song|spotify|playback|video))?"
                    r"|stop\s+(?:the\s+)?(?:music|song|songs|spotify|playback))\W*$", re.I)
_RESUME = re.compile(_POLITE + r"(?:(?:resume|continue|unpause)(?:\s+(?:the\s+)?(?:music|song|"
                     r"spotify|playback))?|play\s+(?:it|the\s+music|the\s+song)\s+again)\W*$", re.I)
#: "change the song to X", "play X instead" — a new search in the same place.
_CHANGE_TO = re.compile(_POLITE + r"(?:change|switch)\s+(?:the\s+)?(?:song|music|track|video)\s+"
                        r"to\s+(?P<q>.{2,80}?)\W*$|" + _POLITE + r"play\s+(?P<q2>.{2,80}?)\s+instead\W*$",
                        re.I)
#: Lines that name the music, so they are about it even with nothing remembered.
_SPOKEN_MEDIA = re.compile(r".*\b(?:song|songs|track|music|spotify|playback)\W*$", re.I)
#: A bare "next" counts only this soon after something was put on.
BARE_NEXT_SECONDS = 30 * 60


def close_ask(text: str) -> str | None:
    """What he wants closed: "youtube-tab", or an app's name. None when it is not
    a close of an app or tab ("close the PR", "close task 12" are not)."""
    m = _CLOSE.match(" ".join((text or "").split()))
    if not m:
        return None
    what = m.group("what").strip(" .!,")
    if _TAB_WORDS.match(what):
        return "youtube-tab"
    if re.search(r"\d|\b(pr|pull|task|ticket|issue|incident|thread|chat|call|meeting)\b", what, re.I):
        return None
    app, _ = apps.find_app(what)
    return app.stem if app is not None else None


def media_ask(text: str) -> tuple[str, str] | None:
    """("next"|"previous"|"pause"|"resume"|"change", query) for a line about what is
    playing — only while something Asta put on is fresh, so a bare "next" in a
    conversation about tasks is left alone."""
    t = " ".join((text or "").split())
    last = last_media()
    if not t:
        return None
    if last is None:
        # Nothing of Asta's is playing, but "next song" / "pause the music" can
        # only mean music: answered here (Spotify, if it is open), never by a
        # brain (9 Dec: one said "Bash is blocked").
        if _SPOKEN_MEDIA.match(t):
            for verb, pattern in (("next", _NEXT), ("previous", _PREV), ("pause", _PAUSE),
                                  ("resume", _RESUME)):
                if pattern.match(t):
                    return verb, ""
        return None
    m = _CHANGE_TO.match(t)
    if m:
        return "change", (m.group("q") or m.group("q2") or "").strip()
    if re.fullmatch(r"\W*next\W*", t, re.I) and time.time() - float(last.get("at") or 0) > BARE_NEXT_SECONDS:
        return None
    for verb, pattern in (("next", _NEXT), ("previous", _PREV), ("pause", _PAUSE),
                          ("resume", _RESUME)):
        if pattern.match(t):
            return verb, ""
    return None


# --- what is playing --------------------------------------------------------------

def remember(app: str, query: str, videos: list[str] | None = None, index: int = 0) -> None:
    store.kv_set(_MEDIA_KEY, json.dumps({"app": app, "query": query, "videos": videos or [],
                                         "index": index, "at": time.time()}))


def last_media(now: float | None = None) -> dict | None:
    try:
        got = json.loads(store.kv_get(_MEDIA_KEY) or "null")
    except (ValueError, TypeError):
        return None
    now = time.time() if now is None else now
    if not got or now - float(got.get("at") or 0) > MEDIA_FRESH_SECONDS:
        return None
    return got


# --- closing ----------------------------------------------------------------------

async def _running(name: str) -> bool | None:
    app, _ = apps.find_app(name)
    if app is None:
        return None
    seen = await apps.running_bundles()
    if seen is None:
        return None
    return apps.bundle_id(app).lower() in {b.lower() for b in seen}


async def close_it(what: str) -> str:
    if what == "youtube-tab":
        return await close_youtube_tab()
    if what.lower() in _NEVER_QUIT:
        return f"⚠️ I don't quit {what} from chat — Asta needs it."
    if await _running(what) is False:
        return f"{what} wasn't open."
    try:
        # Not waiting for the answer: an app with unsaved work holds the quit
        # open on its save prompt (9 Dec: Numbers, reported as "may be showing
        # a permission dialog" after 25 s). Whether it went is checked below.
        await apps._osascript(f'ignoring application responses\n'
                              f'tell application "{_q(what)}" to quit\nend ignoring', [])
    except apps.AppError as exc:
        return f"⚠️ {what} did not close — {exc}"
    for _ in range(20):
        if await _running(what) is False:
            if (last_media() or {}).get("app") == "spotify" and what.lower() == "spotify":
                store.kv_set(_MEDIA_KEY, "null")
            return f"🛑 {what} is closed."
        await asyncio.sleep(0.5)
    if await _running(what) is None:
        return f"🛑 Asked {what} to quit (I can't see the process list to confirm)."
    return (f"⚠️ {what} is still open — it is asking you whether to save your changes. "
            f"Answer it there; I never discard work.")


async def close_youtube_tab() -> str:
    script = '''tell application "Google Chrome"
  set n to 0
  repeat with w in windows
    set ts to (tabs of w whose URL contains "youtube.com")
    repeat with t in ts
      close t
      set n to n + 1
    end repeat
  end repeat
  return n
end tell'''
    try:
        said = (await apps._osascript(script, [])).strip()
    except apps.AppError as exc:
        return f"⚠️ The YouTube tab is still open — {exc}"
    if (last_media() or {}).get("app") == "youtube":
        store.kv_set(_MEDIA_KEY, "null")
    n = int(said) if said.isdigit() else 0
    return ("No YouTube tab was open." if n == 0
            else f"🛑 Closed {n} YouTube tab{'s' if n > 1 else ''}.")


def _q(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace('"', '\\"')


# --- YouTube in one tab -----------------------------------------------------------

async def videos(query: str) -> list[str]:
    """The top results for a search, as video ids, best first."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/126 Safari/537.36",
                "Accept-Language": "en-US"}) as client:
            r = await client.get("https://www.youtube.com/results", params={"search_query": query})
    except Exception:                                          # noqa: BLE001
        return []
    out: list[str] = []
    for vid in re.findall(r'"videoId":"([\w-]{11})"', r.text or ""):
        if vid not in out:
            out.append(vid)
    return out[:20]


async def show_in_youtube_tab(url: str) -> str:
    """Put `url` in the YouTube tab already open in Chrome — the same tab, his ask —
    or a new tab when there is none. Returns "same" or "new"."""
    script = f'''tell application "Google Chrome"
  set target to "{_q(url)}"
  repeat with w in windows
    set i to 0
    repeat with t in tabs of w
      set i to i + 1
      if URL of t contains "youtube.com" then
        set URL of t to target
        set active tab index of w to i
        set index of w to 1
        activate
        return "same"
      end if
    end repeat
  end repeat
  if (count of windows) is 0 then
    make new window
    set URL of active tab of front window to target
  else
    tell front window to make new tab with properties {{URL:target}}
  end if
  activate
  return "new"
end tell'''
    return (await apps._osascript(script, [])).strip()


async def play_youtube(query: str) -> str:
    """Play on YouTube in the one YouTube tab. One line for him."""
    found = await videos(query)
    if not found:
        return await apps.play(query)          # the old door: results page in a tab
    url = f"https://www.youtube.com/watch?v={found[0]}&autoplay=1"
    try:
        where = await show_in_youtube_tab(url)
    except apps.AppError:
        return await apps.play(query)          # Chrome will not take orders: old door
    remember("youtube", query, found, 0)
    return (f"🎵 Playing “{query}” on YouTube"
            + (" in the same tab." if where == "same" else " in Chrome."))


async def _youtube_step(step: int) -> str:
    last = last_media() or {}
    vids = list(last.get("videos") or [])
    if not vids:
        vids = await videos(last.get("query") or "popular songs")
    i = int(last.get("index") or 0) + step
    if i < 0:
        return "That was the first one — there is no previous song."
    if i >= len(vids):
        vids += [v for v in await videos((last.get("query") or "songs") + " new") if v not in vids]
        if i >= len(vids):
            return "No more results for that — tell me what to play next."
    try:
        where = await show_in_youtube_tab(f"https://www.youtube.com/watch?v={vids[i]}&autoplay=1")
    except apps.AppError as exc:
        return f"⚠️ Could not change the song — {exc}"
    remember("youtube", last.get("query") or "", vids, i)
    return ("⏭ Next song on YouTube" if step > 0 else "⏮ Previous song on YouTube") + \
        (", same tab." if where == "same" else " (the old tab was gone, so a new one).")


# --- Spotify ----------------------------------------------------------------------

async def _spotify(command: str) -> str:
    script = f'''tell application "Spotify"
  {command}
  delay 1.5
  set s to player state as string
  try
    return s & " | " & (name of current track) & " — " & (artist of current track)
  on error
    return s
  end try
end tell'''
    return (await apps._osascript(script, [])).strip()


async def media_it(verb: str, query: str = "") -> str:
    last = last_media() or {}
    app = last.get("app")
    if app == "youtube":
        if verb in ("next", "previous"):
            return await _youtube_step(1 if verb == "next" else -1)
        if verb == "change":
            return await play_youtube(query)
        return ("⚠️ I can't pause YouTube from here without clicking in the page — say "
                "“close the YouTube tab” to stop it.")
    if app == "spotify":
        if verb == "change":
            from . import app_tasks
            return await app_tasks.do("spotify", f"play {query}")
        # Spotify's "previous track" more than 3 s into a song only restarts it
        # (9 Dec: "previous song" stayed on the same song): go back to its start
        # first, so one step back is always the song before.
        command = {"next": "next track",
                   "previous": "set player position to 0\n  previous track",
                   "pause": "pause", "resume": "play"}[verb]
        try:
            said = await _spotify(command)
        except apps.AppError as exc:
            return f"⚠️ Spotify did not respond — {exc}"
        state, _, track = said.partition(" | ")
        if verb == "pause":
            return "⏸ Spotify paused." if state == "paused" else f"⚠️ Spotify is still {state}."
        if state != "playing":
            return f"⚠️ Spotify is {state or 'not answering'} — nothing is playing."
        head = {"next": "⏭", "previous": "⏮", "resume": "▶️"}[verb]
        return f"{head} Now playing on Spotify: {track or 'a track'}."
    if verb != "change" and await _running("spotify"):
        remember("spotify", "")
        return await media_it(verb, query)
    return "Nothing is playing — tell me what to put on."


def note_spotify_played(goal: str) -> None:
    """app_tasks played something in Spotify: "next" now means Spotify."""
    remember("spotify", goal)
