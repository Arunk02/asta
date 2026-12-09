"""Teams web bridge (Playwright) — read chats + send messages until Azure AD arrives.

How it works: a persistent Chromium profile at data/teams_profile/ holds your
Teams web session. You log in ONCE (your organisation's SSO, done by you, in a visible
window); after that Asta drives Teams web headlessly with deterministic scripts —
no LLM tokens are spent unless you ask Asta to reason about what it read.

One-time login (opens a browser window — complete the SSO yourself):
    .venv/bin/python -m app.teams_bridge login

Enable in .env:  TEAMS_BRIDGE=1
Scope by design: read chat threads, send messages. NO meeting joins (your name
would appear in the participant list while you're absent — professional risk;
use Teams' own recording/recap and ask Asta to summarize the transcript instead).

Security note: data/teams_profile/ contains your corporate session cookies.
Same exposure class as your normal browser profile — keep FileVault on, and
remember org token policy will expire the session every few weeks; Asta
notifies you when a re-login is needed.

Fragility note: Teams web DOM changes without notice. Selectors below try
several fallbacks and fail with a clear error instead of guessing.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
import time
import re
import sys
from pathlib import Path

from . import audit, quiet, store, wake

PROFILE_DIR = Path(__file__).resolve().parent.parent / "data" / "teams_profile"
TEAMS_URL = "https://teams.microsoft.com/v2/"
SESSION_CHECK_SECONDS = 1800  # 30 min
_lock = asyncio.Lock()  # one browser at a time — Chromium profiles are single-writer


def enabled() -> bool:
    return os.environ.get("TEAMS_BRIDGE", "1").lower() in ("1", "true", "yes")


def logged_in_once() -> bool:
    return (PROFILE_DIR / "Default").exists() or (PROFILE_DIR / "Cookies").exists()


def status() -> dict:
    return {
        "enabled": enabled(),
        "profile": logged_in_once(),
        "session_ok": store.kv_get("teams_session_ok") != "0",
        "hint": (
            "set TEAMS_BRIDGE=1 in .env" if not enabled()
            else ("run: .venv/bin/python -m app.teams_bridge login" if not logged_in_once()
                  else ("session expired — rerun: python -m app.teams_bridge login"
                        if store.kv_get("teams_session_ok") == "0" else "ok"))
        ),
    }


async def _launch(headless: bool = True):
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    # The INSTALLED Google Chrome, not Playwright's bundled "Chrome for Testing".
    #
    # macOS attributes microphone access per binary, and only lists an app in
    # System Settings once that app has ASKED for the permission — there is no way
    # to add one by hand. Chrome for Testing never asks in a way that registers,
    # so it can never be granted, so every call it places is silent. The
    # colleague answered on 2026-09-07, spoke, and heard nothing.
    #
    # Real Chrome is already granted. Same profile directory either way, so the
    # Teams session carries over; ASTA_BROWSER_CHANNEL="" falls back to the
    # bundled build if Chrome is ever missing.
    channel = os.environ.get("ASTA_BROWSER_CHANNEL", "chrome").strip()
    await _wait_profile_free()
    ctx = await _launch_ctx(pw, channel, headless)
    return pw, ctx


async def _wait_profile_free(timeout: float = 8.0) -> None:
    """Wait — without killing anything — for the profile's last browser to exit.

    Real Chrome and Chrome for Testing differ here, and the difference is why
    switching binaries broke every launch. Given a `--user-data-dir` somebody
    still owns, Chrome for Testing fails loudly with "Failed to create a
    ProcessSingleton". Real Chrome HANDS THE COMMAND OFF to the owning instance
    and exits 0 — so Playwright is handed a context that is already closed, and
    the next call dies with "TargetClosedError: BrowserContext.new_page".

    From the outside that is a window appearing and vanishing: "Chrome getting
    close while coming up only".

    `close_pool` returns as soon as it has asked the browser to go; the process
    is still exiting. So this waits for it. Deliberately no reaping — that kills
    live work, which is a mistake already made once today.
    """
    import asyncio as _asyncio
    deadline = _asyncio.get_event_loop().time() + timeout
    while profile_processes() and _asyncio.get_event_loop().time() < deadline:
        await _asyncio.sleep(0.25)


async def _launch_ctx(pw, channel: str, headless: bool):
    """Launch, and on a profile-lock failure free the profile and try once more.

    Try-then-recover, NOT free-then-launch. `reap_orphans` kills every browser on
    the profile, and its own docstring says to call it only when we hold no
    pooled browser of our own — so doing it before every launch means a second
    operation kills the first one's browser mid-use. It did: two consecutive
    voice checks, the first fine, the second dead with TargetClosedError.

    Recovering only from the error that names the problem keeps the reap rare and
    keeps the invariant true: if the launch failed for the lock, nothing of ours
    is successfully holding it.
    """
    try:
        return await _open_ctx(pw, channel, headless)
    except Exception as exc:                                   # noqa: BLE001
        if "ProcessSingleton" not in str(exc):
            raise
        await free_profile()
        return await _open_ctx(pw, channel, headless)


async def _open_ctx(pw, channel: str, headless: bool):
    ctx = await _open_ctx_bare(pw, channel, headless)
    # Asta's own microphone and the call's own statistics, in every page and
    # frame, before Teams loads. See app/call_rtc.py for why the Mac's
    # microphone chain is no longer what a call depends on.
    from . import call_rtc
    if call_rtc.enabled():
        await call_rtc.install(ctx)
    return ctx


def _no_http2() -> bool:
    """Whether to fall back to HTTP/1.1 for every site this browser drives.

    Solar's API calls die with net::ERR_HTTP2_PROTOCOL_ERROR here — the booking
    list showed "Error in fetching bookings" with no HTTP status behind it,
    because the requests never got a response. One browser is shared, so this is
    a browser-wide setting; a site asks for it by setting "http1" in
    data/sites.json, and the environment variable still forces it.
    """
    if os.environ.get("ASTA_BROWSER_NO_HTTP2", "1").strip().lower() in ("1", "true", "yes"):
        return True
    try:
        from . import sites
        return any(s.get("http1") for s in sites.all_sites().values())
    except Exception:                                           # noqa: BLE001
        return False


async def _open_ctx_bare(pw, channel: str, headless: bool):
    return await pw.chromium.launch_persistent_context(
        str(PROFILE_DIR),
        headless=headless,
        **({"channel": channel} if channel else {}),
        viewport={"width": 1440, "height": 900},
        # Teams cannot start a call without getUserMedia, and a fresh Playwright
        # context denies microphone access SILENTLY — the call button clicks
        # fine, Teams asks the browser for a mic, is refused, and simply never
        # starts a call. From the outside that looks exactly like a bad
        # selector, which is where two hours went.
        permissions=["microphone", "camera"],
        args=[
            "--disable-blink-features=AutomationControlled",
            # Belt and braces: suppress the media picker Chromium would
            # otherwise raise, which nothing is there to click.
            "--use-fake-ui-for-media-stream",
            # Kills the yellow "You are using an unsupported command-line flag"
            # infobar. It appeared the moment Asta switched from Playwright's
            # bundled build to the real Chrome — Chrome for Testing never showed
            # it — and it sits over the Teams window Arun can see. `--test-type`
            # is what suppresses it; `--disable-infobars` no longer does.
            "--test-type",
            # Asta's microphone is an AudioContext, and Chrome starts one
            # suspended until a person clicks something. Nobody clicks here.
            "--autoplay-policy=no-user-gesture-required",
            # Solar's own API calls die with net::ERR_HTTP2_PROTOCOL_ERROR in
            # this browser — the booking list shows "Error in fetching bookings"
            # with no HTTP status behind it, because the request never got a
            # response. Off by default: HTTP/1.1 is slower, and this only helps
            # if the fault is the HTTP/2 negotiation rather than the service.
            *(["--disable-http2"] if _no_http2() else []),
        ],
    )


# --- one browser, kept alive --------------------------------------------------
#
# Every Teams operation used to launch Chromium, boot the Teams SPA, do its work
# and throw the whole thing away: 2.49 seconds measured — 0.74s launch, 1.75s app
# boot — paid before any actual work, on every read, every send, every poll of the
# activity feed. With a five-minute poll that overhead is invisible; the moment
# Arun asks for something it is most of the wait.
#
# The context is now kept and reused. What makes that safe rather than clever is
# that it is VERIFIED live before every hand-out and discarded on any doubt: a
# stale context costs one relaunch, while a stale context believed healthy costs
# a silent failure in front of somebody.
#
# Headed contexts (calls) are deliberately never pooled — a call owns its window
# for as long as the call lasts, and closing it is what hanging up means.

_POOL: dict = {}
#: Recycled on this cadence regardless of health. A browser alive for hours grows,
#: and Teams' own session handling is happier with a fresh app boot now and then.
POOL_MAX_AGE = float(os.environ.get("TEAMS_POOL_MAX_AGE", "1800"))


#: Recycled past this much memory as well. Teams grows: 3-4 GB on 1 Oct, on a Mac
#: whose swap was full — memory pressure is what made it hot. But a FRESH Teams is
#: already ~3.2 GB (2 Oct: the tab alone 1.7 GB, 28 s after launch), so the old
#: 3000 MB limit relaunched Chrome on nearly every check — constant reloads, more
#: heat, and the chats re-read instead of read. The limit is now growth: well past
#: what this browser settled at, and never below this floor.
POOL_MAX_MB = 6000
#: How much past its settled size a browser may grow before it is recycled.
POOL_GROWTH = 1.6
#: A browser this young is still loading Teams — its size means nothing yet.
POOL_SETTLE_SECONDS = 120
_SIZE: dict = {"at": 0.0, "mb": 0.0, "base": 0.0, "born": 0.0}


def profile_mb() -> float:
    """Resident memory of every browser process on Asta's profile, in MB."""
    import subprocess
    try:
        out = subprocess.run(["ps", "-Ao", "rss,command"], capture_output=True,
                             text=True, timeout=5, check=False).stdout
    except Exception:                                          # noqa: BLE001
        return 0.0
    marker = str(PROFILE_DIR)
    return sum(int(line.split(None, 1)[0]) for line in out.splitlines()[1:]
               if marker in line and line.split(None, 1)[0].isdigit()) / 1024


def _too_big() -> bool:
    """Checked once a minute at most; never while a call holds the browser."""
    if in_a_call() or time.time() - _SIZE["at"] < 60:
        return False
    born = _POOL.get("born", 0.0)
    if time.time() - born < POOL_SETTLE_SECONDS:
        return False
    _SIZE.update(at=time.time(), mb=profile_mb())
    if _SIZE["born"] != born:
        _SIZE.update(born=born, base=_SIZE["mb"])      # what this browser settled at
    return _SIZE["mb"] > max(POOL_MAX_MB, _SIZE["base"] * POOL_GROWTH)


async def _pool_alive() -> bool:
    """Whether the pooled page can still be used. Cheap, and never optimistic."""
    page = _POOL.get("page")
    if page is None:
        return False
    if time.time() - _POOL.get("born", 0) > POOL_MAX_AGE:
        _WHY["discard"] = _WHY["discard"] or "recycled: older than the pool's max age"
        return False
    if _too_big():
        _WHY["discard"] = f"browser grew past {POOL_MAX_MB} MB"
        return False
    try:
        # A real round-trip to the page. `page.is_closed()` alone lies: the tab can
        # be open while the renderer behind it is gone. Bounded: after a night
        # with the lid shut, a round-trip to a browser whose connection died in
        # sleep can wait forever — and it waits holding the one Teams lock.
        return bool(await asyncio.wait_for(
            page.evaluate("() => !!document.querySelector('body')"), timeout=10))
    except Exception as exc:
        # WHY it went stale, kept: 3 Oct 17:30-17:41 it relaunched every 45 s and
        # the record said only "pool went stale".
        _WHY["discard"] = ("pool went stale: " + (
            "page did not answer in 10 s" if isinstance(exc, asyncio.TimeoutError)
            else f"{type(exc).__name__}: {str(exc).splitlines()[0][:100] if str(exc) else ''}"))
        return False


#: Why the pooled browser was last thrown away — read when the next one launches,
#: so every relaunch is recorded with its cause. The Outlook collision that
#: killed the Teams browser every five minutes was found from timestamps alone.
_WHY: dict[str, str] = {"discard": ""}


async def _discard_pool(why: str = "") -> None:
    if why:
        _WHY["discard"] = why
    ctx, pw = _POOL.get("ctx"), _POOL.get("pw")
    _POOL.clear()
    for closer in (ctx, pw):
        if closer is None:
            continue
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                closer.close() if hasattr(closer, "close") else closer.stop(), timeout=20)


def in_a_call() -> bool:
    """Is a call live? Then the shared browser is not available."""
    try:
        from . import meetings
        return bool(meetings._CALL)
    except Exception:                                          # noqa: BLE001
        return False


async def _pooled_page():
    """A live, authenticated Teams page — reused when possible, rebuilt when not."""
    if await _pool_alive():
        return _POOL["page"]
    # A call OWNS the profile, and Chromium tolerates one writer. Launching a
    # second browser here is not a slow read — it contends with the call, and
    # real Chrome resolves that by handing off and exiting silently, leaving a
    # dead context on one side or the other.
    #
    # Three calls died this way: dialled, then eleven seconds later
    # "TargetClosedError: Keyboard.press" while still searching for the person's
    # name. One guard here rather than one per loop, because there are four
    # background readers and the next one added would not know to ask.
    if in_a_call():
        raise RuntimeError("a call is in progress — the Teams browser is busy")
    had = bool(_POOL)
    await _discard_pool()
    # Bounded, like every step that holds the lock: a launch that never returns
    # froze Teams AND Outlook from 00:26 to 10:30 (1 Oct) — the Mac had briefly
    # woken for maintenance with the lid shut, and Chrome never came up.
    pw, ctx = await asyncio.wait_for(_launch(headless=True), timeout=LAUNCH_TIMEOUT)
    store.record_outcome("browser", "launched", subject="teams",
                         detail=(_WHY["discard"] or ("pool went stale" if had else "cold start"))[:200])
    _WHY["discard"] = ""
    try:
        page = await asyncio.wait_for(_open_teams(ctx), timeout=LAUNCH_TIMEOUT)
    except Exception:
        with contextlib.suppress(Exception):
            await ctx.close()
        with contextlib.suppress(Exception):
            await pw.stop()
        raise
    _POOL.update(pw=pw, ctx=ctx, page=page, born=time.time())
    # A ringing call reaches him the moment Teams shows it, not at the next poll.
    with contextlib.suppress(Exception):
        from . import incoming
        await incoming.attach(ctx, page)
    # …and so does a chat turning unread: the page reports it, nothing polls.
    with contextlib.suppress(Exception):
        from . import chat_watch
        await chat_watch.attach_rail(ctx, page)
    return page


class NotFound(RuntimeError):
    """The chat could not be found or opened — a clean refusal, taken before
    anything was typed. The browser is fine; only the page needs to go home."""


class Ambiguous(NotFound):
    """The name matches more than one chat — refused before anything was typed.
    A browser problem it is not: 2 Oct, one such refusal every 12 s threw the
    whole browser away 500 times in a day, and nothing else got read."""


#: When the Teams lock was last taken — 0 when free — and by whom. The watchdog
#: reads it. "who" exists because 86 resets in a week (to 14 Oct) all said "an
#: operation held the browser" and none could say which one.
_HELD: dict = {"since": 0.0, "who": "", "task": None}
#: Launching Chrome and loading Teams, at most this long.
LAUNCH_TIMEOUT = 150.0
#: Any one operation holding the browser longer than this is stuck (a live call
#: excepted — it owns the browser for as long as it lasts). Was 600: a single
#: read takes under a minute, and ten minutes of a held lock is ten minutes in
#: which no chat, mention or ring is seen.
STUCK_SECONDS = float(os.environ.get("ASTA_TEAMS_STUCK_SECONDS", "240"))


def _caller() -> str:
    """module.function of whoever asked for the browser, for the watchdog's report."""
    # asyncio's own frames too: every hold was reported as "tasks.wait_for" —
    # asyncio/tasks.py — which named nobody (16 Oct).
    f = sys._getframe(1)
    while f is not None and (f.f_code.co_filename.endswith(("teams_bridge.py", "contextlib.py"))
                             or f"{os.sep}asyncio{os.sep}" in f.f_code.co_filename):
        f = f.f_back
    return f"{Path(f.f_code.co_filename).stem}.{f.f_code.co_name}" if f is not None else "?"


def holder() -> str:
    """Who has the browser right now, '' when nobody does."""
    return _HELD.get("who", "") if _HELD.get("since") else ""


def peek_page():
    """The open Teams page WITHOUT taking the lock, or None.

    For the one job that cannot queue: noticing a ring and picking it up. A ring
    lasts ~30 s; the lock can be held for minutes by a chat read. Reading the
    page's text (and clicking Accept) alongside another operation is safe enough
    — the cost of interleaving is that operation failing, the cost of waiting is
    a missed call."""
    page = _POOL.get("page")
    try:
        return None if page is None or page.is_closed() else page
    except Exception:                                          # noqa: BLE001
        return None


def _cancel_holder(why: str) -> bool:
    """Take the lock back from an operation that holds it with no browser to fail.

    16 Oct: a wake reset closed the browser at 04:07 with something still
    holding the lock. `reset` frees a hold by closing the browser — with none
    open it did nothing, every reader waited behind the hold, and Teams and
    Outlook went unread for seven hours, every daemon "alive". Cancelling the
    holder releases the lock; a daemon so cancelled is restarted, not stopped."""
    task = _HELD.get("task")
    if task is None or task.done() or task is asyncio.current_task():
        return False
    name = task.get_name()
    if name.startswith("daemon:"):
        from . import daemon
        daemon.freed(name.removeprefix("daemon:"))
    store.record_outcome("browser", "cancelled holder", subject="teams",
                         detail=f"{why} — {holder() or name}"[:200])
    task.cancel()
    return True


async def free(why: str) -> None:
    """Free a stuck hold: close the browser if one is open (the operation fails
    and lets go); with none open, cancel the holder."""
    if in_a_call():
        return
    if _POOL:
        await reset(why)
    else:
        _cancel_holder(why)


async def reset(why: str) -> None:
    """Throw the browser away WITHOUT waiting for the lock — the way to free a
    lock held by an operation that will never finish: closing the browser makes
    it fail, and failing releases the lock. Never during a call."""
    if in_a_call() or not _POOL:
        return
    store.record_outcome("browser", "reset", subject="teams", detail=why[:200])
    await _discard_pool(why)


def stuck_for() -> float:
    """Seconds the current holder has had the browser, 0 when free."""
    since = _HELD.get("since") or 0.0
    return time.time() - since if since else 0.0


@contextlib.asynccontextmanager
async def teams_page(work_timeout: float | None = None):
    """The one way a headless operation gets at Teams.

    Serialised by the same lock as before — a Chromium profile is single-writer —
    but the expensive part now happens once rather than per operation.

    `work_timeout` limits the time spent HOLDING the browser, never the wait for
    it: queued behind another reader is not slow. Expiring raises TimeoutError
    and keeps the page, as a cancelled read always has.
    """
    who = _caller()
    async with _lock:
        _HELD["since"] = time.time()
        _HELD["who"] = who
        _HELD["task"] = asyncio.current_task()
        try:
            page = await _pooled_page()
        except BaseException:
            _HELD["since"] = 0.0
            raise
        limit = asyncio.timeout(work_timeout) if work_timeout else contextlib.nullcontext()
        try:
            async with limit:
                yield page
        except NotFound as exc:
            # Nothing was typed and the browser is healthy — a search result
            # that did not match. Relaunching Chrome for it (29 Sep: twelve
            # relaunches in ten minutes, each "no person match for 'Followed
            # threads'") costs seconds and the whole pooled session; going back
            # to the chat list costs one navigation.
            if isinstance(exc, ActivityOffline):
                try:
                    await page.locator('button[aria-label^="Chat"]:visible').first.click(timeout=5000)
                    if not await wait_for_rail(page, timeout=5):
                        raise RuntimeError("chat rail did not return")
                except Exception as restore_exc:
                    store.record_outcome(
                        "teams", "activity_restore_failed",
                        detail=f"{type(restore_exc).__name__}: {str(restore_exc)[:120]}")
            elif isinstance(exc, ActivityUnavailable):
                try:
                    await page.goto(TEAMS_URL, wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_selector(APP_MARKERS, timeout=15000)
                    if not await wait_for_rail(page, timeout=10):
                        raise RuntimeError("Teams chat rail did not return")
                except Exception as reload_exc:
                    await _discard_pool(f"Activity failed and Teams did not reload: "
                                        f"{type(reload_exc).__name__}: {str(reload_exc)[:100]}")
            else:
                with contextlib.suppress(Exception):
                    await page.goto(TEAMS_URL, wait_until="domcontentloaded", timeout=60000)
            raise
        except Exception:
            if work_timeout and limit.expired():
                raise           # out of time, not broken: kept, as a cancelled read was
            # The operation failed with the page in an unknown state: half-typed
            # into a composer, a dialog open, a navigation in flight. Reusing that
            # is how one failure becomes several, so it is thrown away.
            import sys as _sys
            exc = _sys.exc_info()[1]
            await _discard_pool(f"operation failed: {type(exc).__name__}: {str(exc)[:120]}")
            raise
        finally:
            _HELD["since"] = 0.0


@contextlib.asynccontextmanager
async def site_page(url: str, timeout: int = 60000, watch=None, failed_watch=None):
    """A page on ANOTHER corporate site, in the same profile and under the same lock.

    Solar sits behind the same SSO as Teams, so it needs the same cookies — and
    a Chromium profile is single-writer, which is why a second process opening
    it got "Target page, context or browser has been closed" mid-read. One
    browser, one lock, a throwaway tab per operation.
    """
    who = _caller()
    async with _lock:
        _HELD["since"] = time.time()
        _HELD["who"] = who
        _HELD["task"] = asyncio.current_task()
        await _pooled_page()                      # makes sure a context exists
        ctx = _POOL.get("ctx")
        if ctx is None:
            raise RuntimeError("no browser context")
        tab = await ctx.new_page()
        try:
            if failed_watch is not None:
                # A request that never got a response at all — DNS, TLS, CORS,
                # an abort. There is no `response` event for those, which is why
                # a screen saying "error in fetching" can come with an empty list
                # of failed responses.
                tab.on("requestfailed", failed_watch)
            if watch is not None:
                # Attached BEFORE the navigation, or it misses the very calls
                # worth watching: the first read of Solar's booking list showed
                # "Error in fetching bookings" on screen and no failed request,
                # because the listener went on after `goto` had finished.
                tab.on("response", watch)
            await tab.goto(url, wait_until="domcontentloaded", timeout=timeout)
            yield tab
        finally:
            _HELD["since"] = 0.0
            with contextlib.suppress(Exception):
                await asyncio.wait_for(tab.close(), timeout=15)


#: No Teams read for this long, while awake, means something is wedged.
STALE_SECONDS = 1200.0


def _last_read() -> float:
    try:
        return float(store.kv_get("attention_scrape:teams-chat") or 0)
    except ValueError:
        return 0.0


async def watchdog_loop() -> None:
    """Nothing may hold Teams forever, and Teams may not go quiet unnoticed.

    1 Oct: a Chrome launch during a maintenance wake never returned. It held the
    one browser lock, and Teams chats, the Activity feed, calls and Outlook all
    waited behind it for ten hours — every loop "alive", nothing read. So:

      * an operation holding the browser past STUCK_SECONDS has it taken away
        (closing the browser fails the operation, which frees the lock);
      * no successful Teams read for STALE_SECONDS while awake gets a fresh
        browser; if that does not bring reading back, he is told once, and Asta
        restarts itself when no task is running (launchd brings it back).
    """
    import time as _t
    from . import wake
    started = _t.time()
    reset_at = 0.0
    told = False
    while True:
        woke = await wake.sleep(60)
        if woke:
            started = _t.time()            # a fresh start of the clock after sleep
            # An operation that was mid-flight when the lid closed is talking to
            # a page that froze under it; waiting out STUCK_SECONDS after waking
            # is minutes of unread Teams for nothing.
            if stuck_for() > 0 and not in_a_call():
                await free(f"held across sleep by {holder() or '?'}")
                reset_at = _t.time()
            continue
        try:
            held = stuck_for()
            if held > STUCK_SECONDS and not in_a_call():
                await free(f"an operation held the browser for {int(held)}s ({holder() or '?'})")
                reset_at = _t.time()
                continue
            if not (enabled() and logged_in_once()) or in_a_call():
                continue
            since = _t.time() - max(_last_read(), started)
            if since < STALE_SECONDS:
                reset_at, told = 0.0, False
                continue
            if not reset_at:
                await reset(f"no Teams read for {int(since // 60)} min")
                reset_at = _t.time()
                continue
            if _t.time() - reset_at > STALE_SECONDS and not told:
                told = True
                from . import notify, tasks
                live = tasks.queue_summary()
                busy = live.get("running") or live.get("queued")
                await notify.notify(
                    f"🩺 Teams reading has been stuck for {int(since // 60)} min and a fresh "
                    f"browser did not fix it. "
                    + ("Restarting Asta now." if not busy else
                       "Not restarting while a task is running — say “restart” when it is safe."),
                    "health", urgency="direct")
                if not busy:
                    store.record_outcome("browser", "self_restart", subject="teams",
                                         detail=f"stale {int(since)}s")
                    os._exit(3)                # launchd KeepAlive starts a clean process
        except Exception:                                      # noqa: BLE001
            continue


async def close_pool() -> None:
    """Drop the pooled browser — on shutdown, or when the session is re-logged."""
    async with _lock:
        await _discard_pool()


def profile_processes() -> list[int]:
    """PIDs of the top-level Chromium processes holding OUR Teams profile.

    Renderers and GPU helpers carry the same `--user-data-dir` on their command
    line, so they are filtered out: killing a parent takes its children with it,
    and counting them would report eighteen browsers as fifty-four.
    """
    import subprocess
    try:
        out = subprocess.run(["ps", "-Ao", "pid=,command="],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    marker = str(PROFILE_DIR)
    pids = []
    for line in out.splitlines():
        if marker not in line or "--type=" in line:
            continue
        head = line.strip().split(None, 1)
        if head and head[0].isdigit():
            pids.append(int(head[0]))
    return pids


def reap_orphans() -> int:
    """Kill every browser still holding our profile. Returns how many died.

    The invariant that makes this safe rather than reckless: call it only when we
    hold no pooled browser of our own — at startup, or straight after
    `_discard_pool`. Anything on OUR profile directory at that moment is a leak
    from a call that never cleaned up, and every one of them is a writer
    contending for a store that tolerates exactly one.

    Silent by design. A leak that has already been cleaned up is not news, and
    this is the rung that should fix things before he ever hears about them.
    """
    import os as _os
    import signal
    killed = 0
    for pid in profile_processes():
        try:
            _os.kill(pid, signal.SIGTERM)
            killed += 1
        except (ProcessLookupError, PermissionError):
            continue
    if killed:
        store.record_outcome("recovery", "reaped", subject="teams",
                             detail=f"{killed} orphaned browser(s) on the profile")
    return killed


async def free_profile(timeout: float = 6.0) -> None:
    """Make the profile launchable: reap holders, wait for them, drop stale locks.

    Chromium tolerates exactly one writer per `--user-data-dir`, and enforces it
    with `SingletonLock`/`SingletonSocket`/`SingletonCookie`. Two ways that
    becomes a failed call:

    * a browser from an earlier operation still holds it — `reap_orphans` SIGTERMs
      those but does not WAIT, so a launch straight afterwards can still lose the
      race; and
    * the lock files outlive a browser that was killed rather than closed, so the
      profile looks busy while nothing is using it.

    Both were live on 2026-09-07: a test call died with "Failed to create a
    ProcessSingleton for your profile directory" while nothing was running. The
    workaround was to clear it by hand, which is not available to a call placed at
    two in the morning.
    """
    import asyncio as _asyncio
    # NEVER while a call is live. `reap_orphans` kills every browser on the
    # profile, and a call's browser is on the profile — so the 60-second chat
    # sweep, finding the profile locked BY the call, would recover by killing it.
    # That is what ended the 18:42 test call: "TargetClosedError:
    # Keyboard.press: Target page, context or browser has been closed", twelve
    # seconds after dialling, while it was still searching for her name.
    #
    # A background poll must never be able to hang up on a colleague.
    from . import meetings as _m
    if getattr(_m, "_CALL", None):
        return
    reap_orphans()
    deadline = _asyncio.get_event_loop().time() + timeout
    while profile_processes() and _asyncio.get_event_loop().time() < deadline:
        await _asyncio.sleep(0.25)
    if profile_processes():
        return                       # something is genuinely alive — do not unlock it
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        with contextlib.suppress(OSError):
            (PROFILE_DIR / name).unlink(missing_ok=True)


def _teams_leveldb() -> Path:
    """Teams' own IndexedDB store — the thing that gets wedged by co-writers."""
    return (PROFILE_DIR / "Default" / "IndexedDB"
            / "https_teams.microsoft.com_0.indexeddb.leveldb")


def repair_rungs() -> list[tuple[str, object]]:
    """How the Teams watcher can be repaired, cheapest first.

    Declared here, next to the resource it repairs, and handed to the generic
    ladder in `recovery`. A Teams-specific recovery loop would leave Outlook, the
    bridges and everything added next year with the same hole — which is exactly
    how this became a recurring bug rather than a one-off one.
    """
    async def recycle() -> bool:
        """Drop the browser and prove the feed, not just the app shell, works."""
        await close_pool()
        reap_orphans()
        await read_activity_rows()
        return True

    async def restart() -> bool:
        """Same, but insist on a genuinely new app boot rather than a reused tab."""
        await close_pool()
        reap_orphans()
        _POOL.clear()
        await read_activity_rows()
        return True

    async def repair_profile() -> bool:
        """Last resort: clear Teams' wedged local store. The LOGIN SURVIVES —
        cookies live elsewhere, so this costs a re-sync, not an SSO round."""
        import shutil
        await close_pool()
        reap_orphans()
        target = _teams_leveldb()
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            store.record_outcome("recovery", "cleared_indexeddb", subject="teams",
                                 detail=str(target.name))
        return await check_session()

    return [("recycle", recycle), ("restart", restart), ("repair_profile", repair_profile)]


# Markers that only exist in the authenticated Teams app (NOT its pre-redirect shell
# or the Microsoft login page — generic ones like #app match those too).
APP_MARKERS = '[data-tid="app-bar"], [data-tid="chat-list"], [data-tid="app-layout-area--main"]'


#: Teams asking to be restarted before it will show the app.
_RESTART_ASKED = re.compile(r"please restart teams|restart teams to see|language changes detected", re.I)


async def _answer_restart_banner(page) -> bool:
    """Teams' own "restart Teams" banner, answered once: its Restart/Apply
    button, else a reload. 19 Oct: "Language changes detected (English). Please
    restart Teams to see the change." stood in front of the app on relaunch, and
    every Outlook read for 12½ hours failed with "Teams app did not load"."""
    try:
        text = await page.evaluate("() => (document.body ? document.body.innerText : '').slice(0, 600)")
    except Exception:                                          # noqa: BLE001
        return False
    if not _RESTART_ASKED.search(text or ""):
        return False
    how = "reloaded"
    try:
        button = page.get_by_role("button", name=re.compile(r"restart|apply|reload|refresh", re.I)).first
        if await button.count():
            await button.click(timeout=5000)
            how = "pressed its restart"
        else:
            await page.reload(wait_until="domcontentloaded", timeout=60000)
    except Exception:                                          # noqa: BLE001
        with contextlib.suppress(Exception):
            await page.reload(wait_until="domcontentloaded", timeout=60000)
    store.record_outcome("browser", "restart banner", subject="teams",
                         detail=f"{how}: {' '.join((text or '').split())[:120]}")
    return True


async def _open_teams(ctx, timeout: float = 75.0):
    """Navigate to Teams; poll until the authenticated app renders or we land on login."""
    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    await page.goto(TEAMS_URL, wait_until="domcontentloaded", timeout=60000)
    deadline = asyncio.get_event_loop().time() + timeout
    answered = False
    while asyncio.get_event_loop().time() < deadline:
        url = page.url
        if "microsoftonline" in url or "/login" in url or "signin" in url:
            raise RuntimeError("SESSION_EXPIRED")
        try:
            if await page.query_selector(APP_MARKERS):
                return page
        except Exception:
            pass  # navigation in flight — poll again once the new document is up
        if not answered and await _answer_restart_banner(page):
            answered = True
            deadline = max(deadline, asyncio.get_event_loop().time() + 45)
        await asyncio.sleep(1)
    # Say WHAT is on screen, not just that the marker never appeared. The URL
    # alone cannot tell a slow render from an account picker from a dialog, and
    # a headed call window is the one place nobody is watching. Cheap, and only
    # on the failure path.
    seen = ""
    with contextlib.suppress(Exception):
        title = await page.title()
        text = await page.evaluate(
            "() => (document.body ? document.body.innerText : '').slice(0, 400)")
        text = " ".join((text or "").split())
        seen = f" · title={title[:60]!r} · on screen: {text[:220]!r}"
    raise RuntimeError(
        f"Teams app did not load within {int(timeout)}s (url: {page.url[:100]}){seen}")


#: How long to wait for the thread header to catch up with the click (10 × 0.4s).
_TITLE_ATTEMPTS = 10
_TITLE_POLL = 0.4


def _title_matches(title: str, wanted: str) -> bool:
    """Whether the open conversation is the one that was asked for.

    Any token, not all: he asks for "Alex" and the header reads "Alex Kumar",
    he asks for "Daily deployment slot" and the header carries the full name with
    the environments appended.
    """
    return any(tok in (title or "").lower() for tok in wanted.split())


async def _chat_title(page) -> str:
    """Name of the conversation currently open (empty string if undetermined)."""
    return await page.evaluate(
        """() => {
            for (const s of ['[data-tid="chat-header-title"]', '[data-tid="threadHeaderTitle"]', 'h2']) {
                for (const el of document.querySelectorAll(s)) {
                    const t = (el.innerText || '').trim();
                    if (t && t.length < 120 && t.toLowerCase() !== 'chat') return t;
                }
            }
            return '';
        }""")


def _display_name(o: dict) -> str:
    """The name Teams shows, without the role/participant tail it appends."""
    return (o.get("text") or "").split("\n")[0].strip()


def _matches(o: dict, wanted: str) -> bool:
    """Whole-word match, not substring.

    Substring was matching "Alexa Vijay Shetty" for "Alex" — a different
    person entirely, who then counted as a rival candidate and made an
    unambiguous name look ambiguous. Names are words; "Alex" is not a partial
    spelling of anybody, it is somebody.
    """
    hay = f"{o.get('aria', '')} {o.get('text', '')}".lower()
    words = set(re.findall(r"[a-z0-9]+", hay))
    return all(tok in words for tok in re.findall(r"[a-z0-9]+", wanted.lower()))


#: The rail on the left, in the order Teams shows it — most recent first. Leaf
#: rows only: the section containers ("Chats", "Favorites") are treeitems too and
#: their text is every child concatenated.
_CHAT_ROWS = """
    () => Array.from(document.querySelectorAll('[role="treeitem"]'))
        .filter(n => !n.querySelector('[role="treeitem"]'))
        .map(n => (n.innerText || '').split('\\n').map(t => t.trim()).find(Boolean) || '')
        .filter(t => t && t.length < 80)
"""

#: The same rail rows, but keeping what `_CHAT_ROWS` throws away.
#:
#: Reading the Activity feed was always the wrong reader, and Arun said why:
#: "if they didnt tag , still if it one to one chat na , that message is for me
#: correct , sometimes the first message they tag and second message they wont tag
#: in both personal one to one chat as well as group chat this is basic thing".
#:
#: He is right, and it is basic. Teams' Activity feed lists mentions, replies,
#: reactions and invites — never an ordinary message. So every untagged follow-up
#: in a 1:1, which is most of a conversation, was structurally invisible.
#:
#: Unread state is not exposed by one dependable attribute across Teams versions,
#: so this returns every SIGNAL it can see and lets Python decide. A row is unread
#: if any of them says so; guessing one selector and trusting it is how the call
#: buttons broke twice.
_CHAT_ROWS_FULL = """
    () => Array.from(document.querySelectorAll('[role="treeitem"]'))
        .filter(n => !n.querySelector('[role="treeitem"]'))
        .map(n => {
            const txt = (n.innerText || '').trim();
            const marks = Array.from(n.querySelectorAll('*'))
                .map(e => ((e.getAttribute('data-tid') || '') + ' ' +
                           (e.className && e.className.baseVal !== undefined
                              ? e.className.baseVal : (e.className || '')))).join(' ');
            return {
                name: txt.split('\\n')[0].trim(),
                text: txt.slice(0, 400),
                aria: (n.getAttribute('aria-label') || '').slice(0, 300),
                tid: (n.getAttribute('data-tid') || ''),
                marks: marks.slice(0, 600),
                bold: !!n.querySelector('[class*="bold" i], strong, b'),
            };
        })
        .filter(r => r.name && r.name.length < 80)
"""

# NOTE: there is deliberately no unread-styling reader here.
#
# The first attempt at this read the rail for an unread marker. Against his live
# Teams there is none to read: `role="treeitem"` rows carry an empty aria-label,
# an empty data-tid, and hashed Fluent class names (`___8rueir0`), and the row
# text is the contact name alone — no preview, no timestamp, no badge. A detector
# built on that would have reported "nothing unread" forever while looking like it
# worked.
#
# `chat_watch` uses Asta's own high-water mark instead, which is both robust and
# the behaviour he asked for: what matters is whether ASTA has handled a message,
# not whether Teams believes he has seen it.


#: The rail is lazy: `_open_teams` returns as soon as the app shell exists, and
#: the chat list paints seconds later. Reading it immediately finds nothing — the
#: same trap that made a headed call search report "no person match for 'Alex'
#: (saw: nothing)" on a name that resolves fine.
async def wait_for_rail(page, timeout: float = 20.0) -> int:
    """Wait until the chat rail has painted. Returns how many rows it ended with."""
    deadline = time.time() + timeout
    count = 0
    while time.time() < deadline:
        try:
            count = await page.evaluate(
                '() => document.querySelectorAll(\'[role="treeitem"]\').length')
        except Exception:
            count = 0
        if count:
            return count
        await asyncio.sleep(0.5)
    return count


async def rail_diagnostic(limit: int = 12) -> list[dict]:
    """What the rail actually exposes, for checking the unread signals are real.

    Exists because the alternative is guessing a selector and believing it. Runs
    through the pooled page like every other read, so it never competes with the
    server for the single-writer profile.
    """
    async with teams_page() as page:
        found = await wait_for_rail(page)
        try:
            rows = await page.evaluate(_CHAT_ROWS_FULL)
        except Exception as exc:
            return [{"error": str(exc)[:200]}]
        if not rows:
            return [{"error": f"rail painted {found} treeitem(s) but none parsed",
                     "url": page.url[:120]}]
    return (rows or [])[:limit]
#: Watches the chat list from inside the page and reports, through the
#: `astaRail` binding, every chat in it with "*" in front of the unread ones —
#: whenever that picture changes. Measured on 1 Oct against the minute sweep:
#: new messages seen 9-59 s sooner, and muted chats marked unread seen at all
#: (the sweep never saw them: marking unread does not move a chat up).
#:
#: Chats only. Teams groups the rail by `aria-level="1"` sections — Quick views,
#: Favourites, Chats, Teams and channels — and channels are not watched.
#: Unread is the chat's name in bold (600+); nothing else on a compact rail says it.
RAIL_WATCH_JS = """
(() => {
  if (window.__astaRailWatch) return;
  window.__astaRailWatch = true;
  const SKIP = /^(quick views|teams and channels|teams|communities)$/i;
  let last = '', sent = 0;
  const scan = (force) => {
    const rows = document.querySelectorAll('[role="treeitem"][aria-level="2"]');
    if (!rows.length) return;
    const out = [];
    for (const n of rows) {
      const sec = n.parentElement && n.parentElement.closest('[role="treeitem"][aria-level="1"]');
      const section = sec ? (sec.innerText || '').split('\\n')[0].trim() : '';
      // The first line that has words: a muted chat's row can begin with an
      // empty line (the muted icon), and the row was skipped as nameless.
      const name = (n.innerText || '').split('\\n').map(t => t.trim()).find(Boolean) || '';
      const mentions = /^quick views$/i.test(section) && /^mentions$/i.test(name);
      if (SKIP.test(section) && !mentions) continue;
      if (!name || /^see (more|all)/i.test(name) || n.querySelector('[role="treeitem"]')) continue;
      let bold = false;
      for (const e of n.querySelectorAll('span, div, p')) {
        if (e.childElementCount === 0 && (e.textContent || '').trim() === name
            && (parseInt(getComputedStyle(e).fontWeight) || 400) >= 600) { bold = true; break; }
      }
      out.push((bold ? '*' : '') + (mentions ? '!' : '') + name);
    }
    const sig = out.join('\\n');
    if (sig === last && !force) return;
    last = sig;
    sent = Date.now();
    try { if (window.astaRail) window.astaRail(out); } catch (e) {}
  };
  let queued = false;
  const kick = () => {
    if (queued) return;
    queued = true;
    setTimeout(() => { queued = false; scan(); }, 1500);
  };
  const start = () => {
    new MutationObserver(kick).observe(document.documentElement,
      {subtree: true, childList: true, characterData: true});
    setInterval(() => scan(false), 15000);
    // A heartbeat: the same picture once a minute, so a quiet afternoon is
    // never mistaken for a watcher that died.
    setInterval(() => scan(Date.now() - sent > 55000), 60000);
    scan(true);
  };
  if (document.documentElement) start(); else document.addEventListener('DOMContentLoaded', start);
})();
"""

#: Is this row's name in bold — unread for him — right now?
_ROW_UNREAD_JS = """
(wanted) => {
  for (const n of document.querySelectorAll('[role="treeitem"][aria-level="2"]')) {
    if (((n.innerText || '').split('\\n').map(t => t.trim()).find(Boolean) || '').toLowerCase() !== wanted) continue;
    for (const e of n.querySelectorAll('span, div, p')) {
      if (e.childElementCount === 0 && (e.textContent || '').trim().toLowerCase() === wanted
          && (parseInt(getComputedStyle(e).fontWeight) || 400) >= 600) return true;
    }
    return false;
  }
  return false;
}
"""


async def row_unread(page, chat: str) -> bool:
    """Bold on the rail: he has not read it. False when the row is not there."""
    try:
        return bool(await page.evaluate(_ROW_UNREAD_JS, (chat or "").strip().lower()))
    except Exception:                                          # noqa: BLE001
        return False


async def park(page) -> None:
    """Leave the open chat for the Saved view.

    A chat left open in Asta's page is a chat Teams considers read: every new
    message in it was marked read on his phone and laptop the moment it arrived,
    and never turned bold for anyone — including the watcher (1 Oct)."""
    with contextlib.suppress(Exception):
        if not await _chat_title(page):
            return
        row = page.locator('[role="treeitem"][aria-level="2"]', has_text="Saved").first
        await row.click(timeout=3000)
        await asyncio.sleep(0.4)


async def mark_unread(page, chat: str) -> bool:
    """Put a chat back to unread for him — the rail row's own "Mark as unread".

    Asta reading a chat is not him reading it. Called after `park`, so the chat
    is not open while it is marked."""
    wanted = (chat or "").strip().lower()
    try:
        if await page.evaluate(_MARK_RAIL_ROW, wanted) != 1:
            return False
        await page.click('[data-asta-row="1"]', button="right", timeout=4000)
        item = page.locator('[role="menuitem"]', has_text="Mark as unread").first
        await item.click(timeout=3000)
        await asyncio.sleep(0.3)
        return True
    except Exception:                                          # noqa: BLE001
        with contextlib.suppress(Exception):
            await page.keyboard.press("Escape")
        return False


async def give_back_unread(chat: str) -> bool:
    """Mark a chat unread for him, from the list — after Asta answered someone
    in it on its own, so he sees there is a conversation (his ask, 2 Oct)."""
    _refuse_blank(chat)
    async with teams_page() as page:
        await park(page)
        return await mark_unread(page, chat)


#: Rail entries that are furniture rather than conversations.
_NOT_A_CHAT = {"copilot", "mentions", "discover", "drafts", "saved", "chats",
               "favorites", "quick views", "new chat", "unread"}


#: Names ever seen on his rail, newest first. Persisted because the rail is
#: VIRTUALISED — only the rendered rows are readable, so two identical runs can
#: see different halves of it. Live-only, "Casey" resolved on one poll and
#: refused on the next with nothing changed but scroll position, and an assistant
#: that answers differently to the same question twice cannot be trusted with
#: either answer. Remembering makes it monotonic: the set only grows, and it
#: grows toward exactly the people he deals with.
_RAIL_KEY = "teams_rail_names"
_RAIL_MAX = 400


async def recent_chats(page) -> set[str]:
    """Lowercased names of the conversations he actually has, most recent first.

    This is the difference between who Arun talks to and who exists at Maersk. The
    directory has three Alex Kumars and five Frankies; his rail has one of each,
    because it is a record of real conversations rather than a name index. When he
    means somebody new he types the full name — so the common case is someone
    already here, and that is the case worth being right about.
    """
    try:
        rows = await page.evaluate(_CHAT_ROWS)
    except Exception:
        rows = []               # no rail is a reason to fall back, not to fail
    live = [r.strip().lower() for r in rows
            if r.strip().lower() and r.strip().lower() not in _NOT_A_CHAT]
    try:
        remembered = json.loads(store.kv_get(_RAIL_KEY) or "[]")
    except Exception:
        remembered = []
    # Live first so the most recent conversations stay at the head when capped.
    merged = list(dict.fromkeys([*live, *remembered]))[:_RAIL_MAX]
    if merged != remembered:
        store.kv_set(_RAIL_KEY, json.dumps(merged))
    return set(merged)


def _known(o: dict, chats: set[str]) -> bool:
    """Whether this candidate is someone he already has a conversation with."""
    name = _display_name(o).lower()
    if not name:
        return False
    # "Alex Kumar" on the rail should match the search row for Alex Kumar even
    # when one of them carries a trailing "(You)" or an alias in brackets.
    return any(name == c or name.startswith(c) or c.startswith(name) for c in chats)


def _is_top_hit(o: dict) -> bool:
    """Whether Teams itself ranked this as a top hit rather than a directory row.

    Teams splits its own suggestions: TOPHITS is who you actually deal with,
    PEOPLE is everyone else in a 100,000-person company who shares the name. Arun
    has one Alex; the directory has three plus a Alexa. Using Teams' own
    ranking beats inventing a heuristic, because it is derived from his real
    interaction history rather than from my guess about names.
    """
    return "TOPHITS" in (o.get("tid") or "").upper()


def _dedupe(options) -> list[dict]:
    """One entry per person/group. Teams lists the same person more than once
    (chat result, contact card, directory hit) and three rows for one human must
    not read as three candidates."""
    seen: dict[str, dict] = {}
    for o in options:
        seen.setdefault(_display_name(o).lower(), o)
    return list(seen.values())


def _one_of(matches: list[dict], asked: str, noun: str,
            chats: set[str] | None = None) -> dict:
    """Narrow to one, or refuse and name the candidates.

    Taking the first of several was the old behaviour, and it is the failure with
    the worst ending: "Kumar" quietly opened Alex Kumar's chat while four other
    Kumars sat behind it in the same list. Nobody finds out from Asta — they find
    out from the person who received it.

    Four rounds, ordered from fact to inference:

      1. One match. Nothing to decide.
      2. The exact name, so "Alex Kumar" is not made ambiguous by a "Alex
         Kumar Balaji" also existing in a company of a hundred thousand people.
      3. Someone he is ALREADY talking to. This is the one that carries the
         common case, and it is Arun's own reasoning: a half-name is nearly
         always somebody in his rail, because when he means a stranger he types
         the full name. An open conversation is a fact about him; directory
         ranking is a guess about the org.
      4. Teams' own top hit — the fallback when the rail is unreadable or the
         person is new.

    Anything still ambiguous is genuinely ambiguous: two people he really does
    both talk to. The names go back to him rather than to a coin toss.
    """
    if len(matches) == 1:
        return matches[0]
    wanted = asked.strip().lower()
    exact = [m for m in matches if _display_name(m).lower() == wanted]
    if len(exact) == 1:
        return exact[0]
    known = [m for m in matches if _known(m, chats or set())]
    if len(known) == 1:
        return known[0]
    top = [m for m in (known or matches) if _is_top_hit(m)]
    if len(top) == 1:
        return top[0]
    pool = known or top or matches
    names = ", ".join(sorted(_display_name(m) or "?" for m in pool))
    talks = " (you have open chats with both)" if len(known) > 1 else ""
    raise Ambiguous(
        f"'{asked}' matches {len(pool)} {noun} in Teams{talks} — {names}. "
        f"Refusing to guess: ask Arun which one he means and use the full name.")


def gives_back_unread(chat: str, rows: list[dict] | None = None) -> bool:
    """After Asta read it, does a chat that was unread for him go back to unread?
    A person's own chat, and his chat with Asta — that one holds Asta's cards to
    him. A group is left read (his call, 2 Oct)."""
    from . import chat_watch
    return one_to_one(chat, rows) or chat_watch._is_his_channel(chat)


def one_to_one(chat: str, rows: list[dict] | None = None) -> bool:
    """A person's own chat, not a group: named like a person (no separators,
    a few words), and everyone else who wrote in it is that person."""
    n = (chat or "").strip()
    if not n or _is_member_list(n) or re.search(r"[:,|&@/#()\[\]]|\+\d|\band\b", n, re.I) \
            or len(n.split()) > 4:
        return False
    from . import chat_watch
    others = {(r.get("sender") or "").strip().lower() for r in rows or []
              if r.get("sender") and not chat_watch.is_from_him(r.get("sender", ""))}
    if others:
        return others == {n.lower()}
    return chat_watch._looks_one_to_one(n)


#: Words that sit where a name could but name nobody. 17 Nov: a draft "for and"
#: searched Teams for "and", which matched the group "Team Planning and Delivery".
_NOT_A_NAME = {"and", "or", "to", "the", "this", "that", "it", "msg", "pr", "ur", "a", "an"}


def _refuse_blank(chat: str) -> None:
    """No name, no search: an empty search matches Teams' own filter buttons,
    and a bare function word matches every chat whose title contains it.
    Who asked is recorded, so a caller passing '' is found, not guessed at."""
    if re.search(r"\w", chat or "") and (chat or "").strip().lower() not in _NOT_A_NAME:
        return
    import traceback
    caller = " < ".join(f"{f.name}" for f in traceback.extract_stack(limit=8)[:-2][::-1])
    with contextlib.suppress(Exception):
        store.record_outcome("browser", "blank_chat", detail=caller[:200])
    raise NotFound("no chat name given — nothing opened")


async def _find_chat(page, chat: str, allow_group: bool = False,
                     group_only: bool = False) -> str:
    """Open a chat by name and return the title of what actually opened.

    SAFETY: Teams' search dropdown starts with FILTER CHIPS ("Chats", "Channels",
    "Group chats"), not results. Clicking blindly on the first [role="option"]
    selects a filter, leaves the previously-open thread active, and anything typed
    then goes into THAT thread — which is how a 1:1 message once landed in a team
    channel. So: pick the result by its aria-label role, never by position, and
    verify the opened conversation before the caller types anything.

    Person (1:1 DM) always wins. Groups/channels are only considered when the
    caller explicitly asked for one.
    """
    _refuse_blank(chat)
    # Read the rail BEFORE opening search — once search takes over, the list of
    # his real conversations is no longer on screen to read.
    chats = await recent_chats(page)
    await page.keyboard.press("Control+E" if sys.platform != "darwin" else "Meta+E")
    box = None
    for sel in ('input[data-tid="searchInput"]', 'input[type="search"]',
                'input[placeholder*="Search"]', '#searchInputField'):
        try:
            box = await page.wait_for_selector(sel, timeout=4000)
            break
        except Exception:
            continue
    if not box:
        raise RuntimeError("search box not found — Teams UI changed; selectors need an update")
    await box.fill("")
    await box.type(chat, delay=25)
    await asyncio.sleep(2.5)  # let suggestions render

    options = await page.evaluate(
        """() => Array.from(document.querySelectorAll('[role="option"]')).map((o, i) => ({
               i, aria: o.getAttribute('aria-label') || '', text: (o.innerText || '').trim(),
               tid: o.getAttribute('data-tid') || '',
           }))""")
    wanted = chat.strip().lower()

    def _kind(o: dict) -> str:
        a = o["aria"].strip().lower()
        for k in ("person", "group chat", "channel", "suggestion", "meeting", "file", "image"):
            if a.startswith(k):
                return k
        return "other"

    people = _dedupe(o for o in options if _kind(o) == "person" and _matches(o, wanted))
    groups = _dedupe(o for o in options
                     if _kind(o) in ("group chat", "channel") and _matches(o, wanted))

    if group_only:
        # He named a GROUP. A person who shares a word with it is not that
        # group: "Shabda Anubhav, Vinish, +2" went to Shabda's 1:1 because
        # people always won the search (1 Oct) — the CT finding meant for four
        # people reached one, and Shabda answered "sorry saw the ping now".
        if not groups:
            raise NotFound(f"no group named '{chat}' in Teams search — nothing sent")
        pick = _one_of(groups, chat, "groups", chats)
    elif people:
        pick = _one_of(people, chat, "people", chats)
    elif allow_group and groups:
        pick = _one_of(groups, chat, "groups", chats)
    elif groups:
        raise RuntimeError(
            f"'{chat}' only matches a group/channel ({groups[0]['text'][:60]!r}) — refusing: "
            "Arun's rule is 1:1 unless he names the group explicitly")
    else:
        found = ", ".join(f"{_kind(o)}:{o['text'][:30]}" for o in options[:6]) or "nothing"
        raise NotFound(f"no person match for '{chat}' in Teams search (saw: {found})")

    # Mark and click, rather than index into a fresh query_selector_all(). The
    # options were read by an earlier evaluate(), and Teams streams its results
    # in — files, meetings and Loop cards arrive after the people do. Anything
    # that re-resolves the list by POSITION is reading an index from one render
    # against the DOM of a later one, which is how a message ends up in the wrong
    # thread. Choosing and marking happen in the same evaluate, so no re-render
    # can land between them, and page.click then re-resolves the marker itself
    # with Playwright's own auto-retry.
    marked = await page.evaluate(
        """(i) => {
            const opts = document.querySelectorAll('[role="option"]');
            document.querySelectorAll('[data-asta-pick]').forEach(
                e => e.removeAttribute('data-asta-pick'));
            if (!opts[i]) return false;
            opts[i].setAttribute('data-asta-pick', '1');
            return true;
        }""", pick["i"])
    if not marked:
        raise RuntimeError(
            f"the Teams search results changed while picking '{chat}' — nothing opened")
    before = await _chat_title(page)
    await page.click('[data-asta-pick="1"]', timeout=10000)
    try:
        await page.wait_for_selector(
            '[data-tid="messageBodyContent"], [data-tid="chat-pane-message"], [role="main"]',
            timeout=20000)
    except Exception as exc:                                   # noqa: BLE001
        # Nothing was typed: the result opened something that is not a chat.
        # As NotFound the page goes home; as anything else the whole browser was
        # thrown away and relaunched — twelve times between 15:00 and 15:20 on
        # 1 Oct, half a minute each, while every other chat waited to be read.
        raise NotFound(f"'{chat}' did not open as a chat ({type(exc).__name__})") from exc

    # Wait for the header to actually BECOME the thread asked for, rather than
    # sleeping two seconds and hoping. That selector above is already satisfied by
    # whichever conversation was open before the click, so on a page that already
    # had one, the old wait proved nothing and the title read straight back the
    # PREVIOUS chat — which the check below then reported as opening the wrong
    # thread. The guard was right; the wait underneath it was the bug.
    title = before
    for _ in range(_TITLE_ATTEMPTS):
        title = await _chat_title(page)
        if title and title != before and _title_matches(title, wanted):
            return title
        await asyncio.sleep(_TITLE_POLL)

    # Last line of defence: if the open conversation is not the one asked for,
    # fail loudly rather than let the caller type into the wrong thread.
    if title and not _title_matches(title, wanted):
        raise NotFound(f"opened '{title}' instead of '{chat}' — aborted without typing")
    return title or chat


_MARK_RAIL_ROW = """
    (wanted) => {
        document.querySelectorAll('[data-asta-row]').forEach(e => e.removeAttribute('data-asta-row'));
        const rows = Array.from(document.querySelectorAll('[role="treeitem"]'))
            .filter(n => !n.querySelector('[role="treeitem"]'))
            .filter(n => (((n.innerText || '').split('\\n').map(t => t.trim()).find(Boolean) || '').toLowerCase()) === wanted);
        if (rows.length !== 1) return rows.length;
        rows[0].setAttribute('data-asta-row', '1');
        return 1;
    }
"""


def _is_member_list(chat: str) -> bool:
    """"Shabda Anubhav, Vinish, +2" — a group chat with no name of its own,
    listed by its members. Channels and communities are on the same rail and are
    NOT this: they stay reachable only through search, which keeps them out.

    Commas only. "Team Booking and Execution" also reads as "A and B", and
    opening it by its row sent every read of it down this path (30 Sep)."""
    return bool(re.search(r",\s*\+\d+$|,\s+\S", (chat or "").strip()))


def _maybe_member_list(chat: str) -> bool:
    """"Rekha and Rini": two people — or a room named that way. Tried by its row
    only after search found nothing."""
    return bool(re.search(r"^\S+(?:\s\S+)?\s+and\s+\S+(?:\s\S+)?$", (chat or "").strip()))


def _rail_title_ok(title: str, chat: str, strict: bool = False) -> bool:
    """Is the conversation that opened the rail row that was clicked?

    A named chat must show its name. A members-list row ("A, B, +2") shows the
    members in full in the header, so its first member is what is checked —
    or, for a SEND (`strict`), every member the row names."""
    title, chat = (title or "").lower(), (chat or "").lower()
    if not title:
        return False
    if "," in chat:
        names = [p.split()[0] for p in chat.split(",")
                 if p.strip() and not re.match(r"^\s*\+\d+\s*$", p)]
        if strict:
            return bool(names) and all(n in title for n in names)
        return bool(names) and names[0] in title
    if strict:
        return chat in title
    return _title_matches(title, chat)


async def _open_from_rail(page, chat: str, strict: bool = False) -> bool:
    """Open a chat by clicking its own row on the rail.

    True when exactly one row carries that name and the conversation that
    opened is that one. Anything else — no row, two rows, a header that does
    not match — is False, and the caller falls back to search (a read) or
    refuses (a send, which passes `strict`)."""
    wanted = (chat or "").strip().lower()
    if not wanted:
        return False
    try:
        if await page.evaluate(_MARK_RAIL_ROW, wanted) != 1:
            return False
        await page.click('[data-asta-row="1"]', timeout=8000)
        await page.wait_for_selector(
            '[data-tid="messageBodyContent"], [data-tid="chat-pane-message"], [role="main"]',
            timeout=15000)
        for _ in range(_TITLE_ATTEMPTS):
            if _rail_title_ok(await _chat_title(page), chat, strict=strict):
                # A row with unread messages opens at the LAST-READ position, not
                # the bottom — the newest messages would be off screen.
                with contextlib.suppress(Exception):
                    await page.evaluate(_BOTTOM_JS)
                    await asyncio.sleep(0.8)
                return True
            await asyncio.sleep(_TITLE_POLL)
    except Exception:                                          # noqa: BLE001
        return False
    return False


#: Pull every message out of the open thread WITH the time Teams attached to it.
#:
#: The old version of this read `innerText` and nothing else, which is why a
#: question with a "when" in it could never be answered. Teams exposes the time
#: in more than one shape depending on client version, so every known shape is
#: tried and the first machine-readable one wins:
#:
#:   1. <time datetime="..."> — an ISO string, authoritative when present;
#:   2. a title/aria-label on the timestamp element, which carries the full date
#:      even when the visible text is just "9:14 PM";
#:   3. the message id, which in Teams web is the send time in epoch millis.
#:
#: If none of them yields a time, the message is still returned with sent_at
#: null. Guessing would be worse: a message assigned to the wrong evening is a
#: confident wrong answer, and the whole point of this change is not giving one.
_MESSAGE_JS = """
(limit) => {
  const ITEM = '[data-tid="chat-pane-item"]';
  const nodes = document.querySelectorAll(
    '[data-tid="chat-pane-message"], [data-tid="messageBodyContent"]');
  const seen = new Set();
  const out = [];
  for (const n of Array.from(nodes)) {
    const item = n.closest(ITEM) || n;
    if (seen.has(item)) continue;
    seen.add(item);

    const author = item.querySelector(
      '[data-tid="message-author-name"], [data-tid="threadBodyDisplayName"]');
    const body = item.querySelector('[data-tid="messageBodyContent"]') || n;
    // A REPLY renders the message it answers inside its own body, so innerText
    // returned the quoted sentence and the reply glued together — and the
    // notification showed the QUOTED half under the replier's name, which put
    // Arun's own words in Blake's mouth. Clone and drop the quote, so the text is
    // only ever what this person typed. Several selectors because which one Teams
    // uses has moved; if none matches, `chat_watch.clean_message` still refuses to
    // show a quote as if it were a message.
    let src = body;
    try {
      const clone = body.cloneNode(true);
      const quotes = clone.querySelectorAll(
        '[data-tid="quoted-reply"], [data-tid="message-quote"], blockquote, ' +
        '[class*="quotedReply" i], [class*="messageQuote" i], [class*="replyPreview" i]');
      if (quotes.length) { quotes.forEach(q => q.remove()); src = clone; }
      // Teams shows a long link shortened ("…/namespaces/telikos-temporal-prod/workf…")
      // and innerText kept only that, so the workflow id Vinish shared was never
      // read by anyone (13 Oct). The address is on the anchor: use it.
      const links = Array.from(clone.querySelectorAll('a[href]')).filter(a => {
        const h = a.getAttribute('href') || '', t = (a.innerText || a.textContent || '').trim();
        return /^https?:/i.test(h) && t !== h && (/(…|\\.\\.\\.)$/.test(t) || /^https?:/i.test(t));
      });
      if (links.length) {
        links.forEach(a => { a.textContent = a.getAttribute('href'); });
        src = clone;
      }
      // A link CARD shows a page title, not the address,
      // and the address carried the booking (17 Nov: a colleague's booking-UI link — Asta
      // read the title and the favicon, and asked him which booking). Keep the
      // title and add the address after it.
      const cards = Array.from(clone.querySelectorAll('a[href]')).filter(a => {
        const h = a.getAttribute('href') || '', t = (a.innerText || a.textContent || '').trim();
        return /^https?:/i.test(h) && t && t !== h && !links.includes(a) && !t.includes(h);
      });
      if (cards.length) {
        cards.forEach(a => {
          a.textContent = (a.innerText || a.textContent || '').trim() + ' ' + a.getAttribute('href');
        });
        src = clone;
      }
    } catch (e) { src = body; }
    const text = (src.innerText || '').trim();
    // Screenshots and pasted images: tagged so the reader can photograph each
    // one (element screenshot — no auth token needed). Emoji, avatars and tiny
    // icons are not images anyone sent.
    const images = [];
    try {
      for (const im of Array.from(body.querySelectorAll('img'))) {
        const w = im.naturalWidth || im.width || 0, h = im.naturalHeight || im.height || 0;
        const hint = ((im.className || '') + ' ' + (im.alt || '') + ' ' + (im.getAttribute('itemtype') || ''));
        if (w < 48 || h < 48 || /emoji|avatar|profile|reaction/i.test(hint)) continue;
        const id = 'ai' + Math.random().toString(36).slice(2, 10);
        im.setAttribute('data-asta-img', id);
        images.push(id);
      }
    } catch (e) {}
    if (!text && !images.length) continue;

    let iso = '', stamp = '';
    const t = item.querySelector('time[datetime], [data-tid="message-timestamp"]');
    if (t) {
      stamp = (t.getAttribute('title') || t.innerText || '').trim();
      iso = t.getAttribute('datetime') || '';
      if (!iso) {
        // "11 August 2026 9:14 PM" in a title attribute parses fine; the bare
        // "9:14 PM" in innerText does not, and must not be treated as a date.
        const label = t.getAttribute('title') || t.getAttribute('aria-label') || '';
        if (label && !isNaN(Date.parse(label))) iso = new Date(label).toISOString();
      }
    }
    if (!iso) {
      // What this Teams build actually ships. There is no <time> element
      // anywhere in a message; the send time is the id of the content div,
      // as `content-1786525691522` — epoch milliseconds. Verified against the
      // live DOM rather than assumed, because the assumed version returned
      // every message with no time at all and looked like it worked.
      const holder = item.querySelector('[id^="content-"], [id^="timestamp-"]')
                     || item;
      const id = holder.id || item.getAttribute('data-mid') || item.id || '';
      const ms = (id.match(/(\\d{13})/) || [])[1];
      if (ms) {
        const d = new Date(Number(ms));
        // A 13-digit number that is not a plausible send time is some other
        // id that happens to be the right length.
        if (!isNaN(d) && d.getFullYear() > 2015) iso = d.toISOString();
      }
    }
    out.push({
      sender: (author?.innerText || 'me').trim(),
      text: text,
      iso: iso,
      stamp: stamp,
      images: images,
    });
  }
  return limit > 0 ? out.slice(-limit) : out;
}
"""

#: Teams virtualises the thread: what is not on screen is not in the DOM. To
#: reach last night's message we have to make Teams render it, which means
#: scrolling the pane up and letting it fetch. Capped so a thread with five
#: years of history cannot turn one question into an unbounded crawl.
_SCROLL_JS = """
() => {
  const sel = ['[data-tid="message-pane-list-viewport"]',
               '[data-tid="messages-pane"]',
               '[role="log"]', '[role="list"]'];
  for (const s of sel) {
    for (const el of document.querySelectorAll(s)) {
      if (el.scrollHeight > el.clientHeight + 50) { el.scrollTop = 0; return true; }
    }
  }
  return false;
}
"""

_BOTTOM_JS = """
() => {
  const sel = ['[data-tid="message-pane-list-viewport"]',
               '[data-tid="messages-pane"]',
               '[role="log"]', '[role="list"]'];
  for (const s of sel) {
    for (const el of document.querySelectorAll(s)) {
      if (el.scrollHeight > el.clientHeight + 50) { el.scrollTop = el.scrollHeight; return true; }
    }
  }
  return false;
}
"""

MAX_SCROLLBACKS = int(os.environ.get("TEAMS_MAX_SCROLLBACK", "12"))
SCROLL_SETTLE_SECONDS = 1.2


def _msg_key(chat: str, m: dict) -> str:
    """Stable identity for one message, so re-reading a thread never duplicates it."""
    import hashlib
    basis = f"{chat}|{m.get('sender','')}|{m.get('iso','')}|{m.get('text','')}"
    return hashlib.sha1(basis.encode("utf-8", "replace")).hexdigest()[:20]


def _to_epoch(iso: str) -> float | None:
    if not iso:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


MEDIA = Path(__file__).resolve().parent.parent / "data" / "media"
_IMAGE_MARK = re.compile(r"\[image: [^\]]+\]")


async def _photograph_images(page, chat: str, raw: list[dict]) -> None:
    """Save each image a message carries, and mark the message with its path.

    A screenshot of a stack trace IS the message, and until 30 Sep Teams
    dropped it: an image-only message had no text, so it was skipped. The key is
    fixed BEFORE the marker is added, so a message is the same message either way.
    """
    import hashlib
    for m in raw:
        ids = m.get("images") or []
        m["_key"] = _msg_key(chat, m)
        if not ids:
            continue
        marks = []
        for i, img_id in enumerate(ids):
            name = hashlib.sha1(f"{chat}|{m.get('iso')}|{m.get('sender')}|{i}".encode()).hexdigest()[:16]
            path = MEDIA / f"teams-{name}.png"
            if not path.exists():
                try:
                    MEDIA.mkdir(parents=True, exist_ok=True)
                    await page.locator(f'[data-asta-img="{img_id}"]').first.screenshot(
                        path=str(path), timeout=5000)
                except Exception:                              # noqa: BLE001
                    continue
            marks.append(f"[image: {path}]")
        if marks:
            m["text"] = ((m.get("text") or "") + "\n" + " ".join(marks)).strip()


def _capture(chat: str, raw: list[dict]) -> list[dict]:
    """Turn scraped rows into storable ones and persist them."""
    rows = []
    for m in raw:
        rows.append({
            "key": m.get("_key") or _msg_key(chat, m),
            "chat": chat,
            "sender": m.get("sender", ""),
            "text": m.get("text", ""),
            "sent_at": _to_epoch(m.get("iso", "")),
            "stamp": m.get("stamp", ""),
        })
    if rows:
        try:
            store.save_teams_messages(rows)
        except Exception:
            # History is a bonus on top of the read, never a reason to fail it.
            pass
        _settle_answered(chat, rows)
    return rows


def _settle_answered(chat: str, rows: list[dict]) -> None:
    """A reply of his in this chat settles what they raised before it.

    The watcher skips his own messages, so the only thing that settled an ask
    was seeing his reply at the moment their message was read. 13 Nov: their
    question was read four seconds before his answer and sat on his list as
    "waiting" for two and a half hours. Only person rows match: attention rows
    are keyed by sender, so a group title never settles anything here."""
    try:
        from . import attention, chat_watch
        his = [float(r["sent_at"]) for r in rows
               if r.get("sent_at") and chat_watch.written_by_him(r, chat)]
        if his:
            attention.settle_with(chat, why="he replied", before=max(his))
    except Exception:                                          # noqa: BLE001
        pass


def fmt_message(r: dict) -> str:
    """'[Mon 21:14] Alex Kumar: …' — time first, because that is what was missing."""
    import datetime as _dt
    when = r.get("sent_at")
    if when:
        prefix = _dt.datetime.fromtimestamp(when).strftime("[%a %d %b %H:%M] ")
    elif r.get("stamp"):
        prefix = f"[{r['stamp']}] "
    else:
        prefix = ""
    return f"{prefix}{r.get('sender') or 'me'}: {r.get('text', '')}"


async def read_chat(chat: str, limit: int = 15) -> list[str]:
    """Return the last `limit` messages of a chat as timestamped lines.

    Still returns strings, so every existing caller keeps working — but each one
    now carries when it was sent, and every message read is written to history
    on the way past.
    """
    rows = await read_history(chat, limit=limit)
    return [fmt_message(r) for r in rows]


#: The most one chat read may hold the browser (plus a little per scroll back).
#: 14 Oct, once holders were named: chat_watch.new_in held it 666 s — eleven
#: minutes of no other Teams read and no ring check. A read past this is
#: cancelled, which releases the lock.
READ_TIMEOUT = float(os.environ.get("ASTA_TEAMS_READ_TIMEOUT", "90"))


async def read_history(chat: str, since: float | None = None, limit: int = 200,
                       max_scrolls: int = MAX_SCROLLBACKS) -> list[dict]:
    """`_read_history`, holding the browser no longer than READ_TIMEOUT plus 3 s
    per scroll back. The wait for the browser does not count: 13 Nov, all 116
    "timeouts" in six days were 90 s budgets, 61 of them while the watcher's own
    pass held the browser — reads failed in the queue without touching Teams.
    A hold that never ends is the watchdog's (STUCK_SECONDS)."""
    budget = READ_TIMEOUT + 3 * max(0, max_scrolls or 0)
    try:
        return await _read_history(chat, since=since, limit=limit, max_scrolls=max_scrolls,
                                   budget=budget)
    except TimeoutError:
        store.record_outcome("teams", "read_timeout", subject=(chat or "")[:80],
                             detail=f"gave up after {int(budget)}s")
        raise RuntimeError(f"reading {chat} took over {int(budget)}s — gave up so other "
                           f"Teams work and the ring check are not blocked")


async def _read_history(chat: str, since: float | None = None, limit: int = 200,
                        max_scrolls: int = MAX_SCROLLBACKS,
                        budget: float | None = None) -> list[dict]:
    """Read a thread, scrolling back far enough to cover `since`.

    Returns message dicts oldest-first. Everything read is persisted, so the
    next question about the same thread can often be answered without opening a
    browser at all.
    """
    _refuse_blank(chat)
    async with teams_page(work_timeout=budget) as page:
        # Whether HE had read it, before Asta opening it says he has.
        was_unread = await row_unread(page, chat)
        # The rail row itself, when the chat is on it. A group chat nobody named
        # is listed by its members — "Shabda Anubhav, Vinish, +2" — and search
        # has no such result, so it was marked unopenable for a day and a whole
        # group where he is one of four went unread (30 Sep: "create a new
        # topic" — read by nobody). Reading needs no search: click the row.
        #
        # Every chat, not only those: the sweep picked these names off the rail
        # a moment ago, so the row is there, and clicking it is one step where
        # search is four. Search is what is left for a chat that is not on it.
        if await _open_from_rail(page, chat):
            title = chat
        else:
            try:
                await _find_chat(page, chat, allow_group=True)  # reading a group is harmless
                title = await _chat_title(page) or chat
                # A chat opened from search lands where he last read it, not at
                # the newest message. Shabda's 1:1 read back as June's messages
                # (1 Oct), so the reply Arun sent at 14:50 was never seen and
                # "sorry saw the ping now" looked like an opening.
                with contextlib.suppress(Exception):
                    await page.evaluate(_BOTTOM_JS)
                    await asyncio.sleep(0.8)
            except NotFound:
                # Search has nothing for it — a chat created this morning ("AP
                # Changes Related to Soft Closure", 1 Oct) is on the rail before
                # search has indexed it, and "Rekha and Rini" may be two people.
                # Its own row on the rail is the way in; reading opens nothing new.
                if not await _open_from_rail(page, chat):
                    raise
                title = chat

        raw = await page.evaluate(_MESSAGE_JS, 0)
        # Only a time-windowed question justifies scrolling. "The last 15
        # messages" is already on screen, and paying seconds to fetch older
        # ones nobody asked for is how a read turns into half a minute.
        for _ in range(max(0, max_scrolls) if since is not None else 0):
            # Stop as soon as the thread reaches back past what was asked
            # for — scrolling further would cost seconds and buy nothing.
            if raw:
                oldest = _to_epoch(raw[0].get("iso", ""))
                if oldest is not None and oldest <= since:
                    break
            if not await page.evaluate(_SCROLL_JS):
                break
            await asyncio.sleep(SCROLL_SETTLE_SECONDS)
            grown = await page.evaluate(_MESSAGE_JS, 0)
            # No new messages loaded means we are at the top of the thread;
            # continuing would spin against an unmoving pane.
            if len(grown) <= len(raw):
                raw = grown
                break
            raw = grown

        await _photograph_images(page, title, raw)
        store.kv_set("teams_session_ok", "1")
        rows = _capture(title, raw)
        # Never left open (see `park`). A 1:1 that was unread for him is given
        # back unread — a person wrote to HIM. A group is left read: anything in
        # it for him is caught and brought to him, and an unread mark he never
        # acts on only keeps Asta re-opening it (his call, 2 Oct). His own chat
        # with Asta is given back too: it holds Asta's cards to him, and reading
        # it for his commands marked every card seen within 20 s (9 Dec).
        await park(page)
        if was_unread and gives_back_unread(chat, rows) and await mark_unread(page, chat):
            with contextlib.suppress(Exception):
                from . import chat_watch
                chat_watch.note_restored(chat)

    if since is not None:
        rows = [r for r in rows if r["sent_at"] is not None and r["sent_at"] >= since]
    return rows[-limit:] if limit > 0 else rows


async def _open_target(page, chat: str, to_group: bool) -> str:
    """Open exactly what a send to `chat` means, or refuse. Returns the title.

    A person: their 1:1, found by search, people first — as always.
    A group he named: its own row on the chat list, the exact name, and the
    header checked to be it; search is tried for groups only. Never a person:
    a group that cannot be opened is a refusal, not a guess at someone in it."""
    if _is_member_list(chat):
        to_group = True
    if not to_group:
        return await _find_chat(page, chat, allow_group=False)
    with contextlib.suppress(Exception):
        await wait_for_rail(page, timeout=10)
    if await _open_from_rail(page, chat, strict=True):
        return await _chat_title(page) or chat
    if _is_member_list(chat):
        # Listed by its members: search has no result for it, and a search for
        # those names finds the PEOPLE. The row is the only way in.
        raise NotFound(f"the group '{chat}' is not on the chat list right now — "
                       f"nothing sent")
    return await _find_chat(page, chat, allow_group=True, group_only=True)


#: Every message this process put into Teams: (time, chat it landed in). What a
#: reply claiming "sent" is checked against.
SENT: list[tuple[float, str]] = []
#: When each send began — a send the brain started a moment ago may still be
#: on its way when the brain says so.
STARTED: list[float] = []
#: The same starts with the chat each was addressed to — so "a send happened"
#: can be asked about one recipient, not the whole turn.
STARTED_TO: list[tuple[float, str]] = []
_automatic_send: contextvars.ContextVar[str] = contextvars.ContextVar(
    "teams_automatic_send", default="")
#: Asked once the browser is ours, before anything is typed: a reason to hold
#: the send, or "". A send queued behind a long read can go out a minute after
#: it was decided — long enough for him to have said it was the wrong message.
send_gate: contextvars.ContextVar = contextvars.ContextVar("teams_send_gate", default=None)


class SendHeld(RuntimeError):
    """Nothing was typed: the send's gate said to hold it."""


def send_only_to() -> list[str]:
    """ASTA_TEAMS_SEND_ONLY_TO: when set, the only chats any Teams send may reach
    (comma-separated names). For a live test: nothing can reach a colleague,
    approved or not, whatever path the send came from."""
    raw = os.environ.get("ASTA_TEAMS_SEND_ONLY_TO", "")
    return [c.strip().lower() for c in raw.split(",") if c.strip()]


def check_send_target(chat: str) -> None:
    """Raises SendHeld when the send-only list is set and `chat` is not on it."""
    only = send_only_to()
    if only and (chat or "").strip().lower() not in only:
        store.record_outcome("teams", "send refused: not on ASTA_TEAMS_SEND_ONLY_TO",
                             subject=(chat or "")[:80])
        raise SendHeld(f"sends are limited to {', '.join(only)} (ASTA_TEAMS_SEND_ONLY_TO)")


async def send_automatic(chat: str, text: str, files: list[str] | None = None,
                         allow_group: bool = False) -> str:
    """Send an unapproved acknowledgement and attribute only its verified message.

    `files` — local paths already passed by app/attachments.check.
    `allow_group` — only for his own Teams channel chat (app/teams_channel.py)."""
    from . import steward, writing
    if steward.held_for(chat):
        store.record_outcome("thread", "held back", subject=chat[:80],
                             detail=f"he said hold all sends — not said: {text}"[:200])
        raise PermissionError("Arun has held all of Asta's own sends")
    text = writing.fit_address(text, chat)    # every caller, not only chat_watch._say
    token = _automatic_send.set(chat)
    try:
        if files or allow_group:
            return await send_message(chat, text, allow_group=allow_group, files=files)
        return await send_message(chat, text)
    finally:
        _automatic_send.reset(token)


def _automatic_receipt(chat: str, text: str, raw: list[dict], started_at: float,
                       files: list[str] | None = None) -> bool:
    """Mark the message Asta just sent as Asta's, so it is never read back as his.

    A message with a file reads as the caption AND the file card (9 Dec: the
    plan PDF's caption came back as a command from him), so with files the
    caption — or, with none, a file name — only has to be IN the message."""
    from .chat_watch import is_from_him
    normalized = " ".join(text.split())

    def ours(m: dict) -> bool:
        said = " ".join((m.get("text") or "").split())
        if said == normalized:
            return True
        if not files:
            return False
        return (bool(normalized) and normalized in said) or \
            (not normalized and any(f in said for f in files))

    match = next((m for m in reversed(raw)
                  if (_to_epoch(m.get("iso", "")) or 0) >= started_at - 2
                  and (is_from_him(m.get("sender", ""))
                       or m.get("sender", "").lower() == "me")
                  and ours(m)), None)
    if not match:
        return False
    store.record_automatic_teams_message(_msg_key(chat, match), chat)
    return True


_ATTACH_BUTTON = ('button[data-tid="file-attach-button"]',
                  'button[data-tid*="FileAttachment"]',
                  'button[aria-label="Attach file"]',
                  'button[aria-label*="Attach"]',
                  'button[title*="Attach"]')
_UPLOAD_FROM_DEVICE = ('[role="menuitem"]:has-text("Upload from this device")',
                       '[role="menuitem"]:has-text("Upload from my computer")',
                       'button:has-text("Upload from this device")',
                       # 9 Dec: the attach menu (recent files first) no longer
                       # matched either wording, so no chooser ever opened. Any
                       # item that STARTS with "Upload" — anchored, so a recent
                       # file with "upload" in its name is never clicked. No backslashes: CSS
                       # strings eat them.
                       '[role="menuitem"]:text-matches("^upload [a-z]", "i")',
                       '[role="option"]:text-matches("^upload [a-z]", "i")',
                       'button:text-matches("^upload [a-z]", "i")')


#: The attach-related controls on screen right now: buttons whose label, title or
#: data-tid mentions attaching, files or uploads, and every visible menu item.
#: Labels only — never message text.
_ATTACH_SEEN_JS = """
() => {
  const want = /attach|file|upload|device|onedrive|computer|insert|actions|more/i;
  const label = e => [e.getAttribute('data-tid'), e.getAttribute('aria-label'),
                      e.getAttribute('title')].filter(Boolean).join(' / ').slice(0, 80);
  const visible = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const buttons = Array.from(document.querySelectorAll('button')).filter(visible)
    .map(label).filter(t => want.test(t));
  const items = Array.from(document.querySelectorAll('[role="menuitem"], [role="menuitemradio"], [role="option"]'))
    .filter(visible).map(e => ((e.innerText || '').trim().split('\\n')[0] || label(e)).slice(0, 60));
  return 'menu: ' + [...new Set(items)].slice(-15).join(' | ') +
         ' ;; buttons: ' + [...new Set(buttons)].slice(0, 12).join(' | ');
}
"""


#: Drop files onto the composer, as dragging them in from Finder does. No picker
#: is involved, so it works whatever picker Teams uses (9 Dec: its "Upload from
#: this device" opened no chooser Playwright could see).
_DROP_JS = """
async ([items, level]) => {
  // Where a drop may land, nearest first: the editor, its containers, then the
  // chat pane. Teams listens on one of them; which one is not ours to know.
  const box = document.querySelector('[data-tid="ckeditor"] [contenteditable="true"]')
           || document.querySelector('[contenteditable="true"][role="textbox"]')
           || document.querySelector('[contenteditable="true"]');
  if (!box) return null;
  const targets = [box];
  let up = box.parentElement;
  for (let i = 0; i < 6 && up; i++, up = up.parentElement) targets.push(up);
  for (const sel of ['[data-tid="message-pane-list-viewport"]', '[data-tid*="chat-pane"]', '[role="main"]']) {
    const el = document.querySelector(sel);
    if (el && !targets.includes(el)) targets.push(el);
  }
  const target = targets[level];
  if (!target) return null;
  const dt = new DataTransfer();
  for (const it of items) {
    const bin = Uint8Array.from(atob(it.b64), c => c.charCodeAt(0));
    dt.items.add(new File([bin], it.name, {type: it.type || 'application/octet-stream'}));
  }
  const r = target.getBoundingClientRect();
  const at = {clientX: r.left + r.width / 2, clientY: r.top + r.height / 2};
  for (const type of ['dragenter', 'dragover', 'drop']) {
    target.dispatchEvent(new DragEvent(type, {bubbles: true, cancelable: true, composed: true,
                                              dataTransfer: dt, ...at}));
  }
  return (target.tagName.toLowerCase() + ' ' + (target.getAttribute('data-tid') || '')).trim();
}
"""

#: How many places a drop is tried (the editor, six containers, three panes).
DROP_TARGETS = 10

#: What the composer shows after a drop: its controls' data-tid and any dialog
#: or alert line. Labels only — never message text.
_COMPOSER_SEEN_JS = """
() => {
  const box = document.querySelector('[data-tid="ckeditor"]');
  let root = box;
  for (let i = 0; i < 5 && root && root.parentElement; i++) root = root.parentElement;
  const tids = root ? [...new Set(Array.from(root.querySelectorAll('[data-tid]'))
      .map(e => e.getAttribute('data-tid')))].slice(0, 30) : [];
  const dialogs = Array.from(document.querySelectorAll('[role="dialog"], [role="alertdialog"], [role="alert"]'))
      .map(e => (e.getAttribute('aria-label') || (e.innerText || '').split('\\n')[0] || '').slice(0, 100))
      .filter(Boolean).slice(0, 5);
  return 'composer: ' + tids.join(' | ') + ' ;; dialogs: ' + dialogs.join(' | ');
}
"""


#: Teams' upload may call the File System Access picker, which Playwright cannot
#: see. Swapped, for this page, for a plain file input — whose chooser it can.
_PICKER_SHIM_JS = """
() => {
  if (window.__astaPickerShim) return;
  window.__astaPickerShim = true;
  window.showOpenFilePicker = async (opts) => {
    const input = document.createElement('input');
    input.type = 'file';
    input.multiple = !!(opts && opts.multiple);
    input.style.display = 'none';
    document.body.appendChild(input);
    const picked = new Promise(r => input.addEventListener('change', r, {once: true}));
    input.click();
    await picked;
    const out = Array.from(input.files).map(f => ({kind: 'file', name: f.name,
      getFile: async () => f, queryPermission: async () => 'granted',
      requestPermission: async () => 'granted'}));
    input.remove();
    return out;
  };
}
"""


_COUNT_JS = """(names) => {
    const t = document.body.innerText || '';
    return names.map(n => t.split(n).length - 1);
}"""


async def _counts(page, names: list[str]) -> list[int]:
    """How often each name shows on the page now."""
    try:
        return list(await page.evaluate(_COUNT_JS, names))
    except Exception:                                          # noqa: BLE001
        return [0] * len(names)


async def _uploaded(page, names: list[str], seconds: float,
                    before: list[int] | None = None) -> bool:
    """Every file named once MORE than before, nothing still uploading.

    More than before, not merely present: a name already in the chat (the same
    file sent earlier) passed the old check at once, and the message went with
    no file (9 Dec)."""
    before = before or [0] * len(names)
    deadline = time.time() + seconds
    while time.time() < deadline:
        now = await _counts(page, names)
        busy = False
        with contextlib.suppress(Exception):
            busy = bool(await page.evaluate("() => !!document.querySelector('[role=\"progressbar\"]')"))
        if all(n > b for n, b in zip(now, before)) and not busy:
            return True
        await asyncio.sleep(1.0)
    return False


#: What sits under a point, mid-drag: the element and its parents' ids/roles.
#: Labels only — never message text.
_UNDER_JS = """([x, y]) => {
  let e = document.elementFromPoint(x, y); const out = [];
  for (let i = 0; e && i < 6; i++, e = e.parentElement) {
    out.push([e.tagName.toLowerCase(), e.getAttribute('data-tid') || '', e.getAttribute('role') || '',
              (e.className && e.className.baseVal === undefined ? String(e.className) : '').split(' ')[0]]
             .filter(Boolean).join('.'));
  }
  return out.join(' < ');
}"""

#: Where a trusted drop is aimed, in order: the editor, then its viewport.
_DROP_AT = ('[data-tid="ckeditor"] [contenteditable="true"]', '[data-tid="compose-editor-viewport"]',
            '[data-tid="ckeditor"]')


async def _trusted_drop(page, files: list[str], names: list[str], before: list[int]) -> str:
    """Drag the files in the way Finder does: Chrome's own input, so the events
    are trusted and carry the real files from disk.

    9 Dec: this Teams ignored every drop made by page script (untrusted events)
    at every level of the composer, with no dialog, and its "Upload from this
    device" opens no chooser Playwright can see."""
    try:
        cdp = await page.context.new_cdp_session(page)
    except Exception:                                          # noqa: BLE001
        return ""
    data = {"items": [], "files": [str(Path(f).resolve()) for f in files], "dragOperationsMask": 1}
    try:
        for sel in _DROP_AT:
            box = await page.locator(sel).first.bounding_box(timeout=2000) \
                if await page.locator(sel).count() else None
            if not box:
                continue
            x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            # Paced like a hand: Teams raises its own drop layer on the way in,
            # and that layer is what takes the drop (9 Dec: enter-over-drop in
            # one instant was ignored).
            await cdp.send("Input.dispatchDragEvent",
                           {"type": "dragEnter", "x": x - 20, "y": y - 10, "data": data})
            for i in range(6):
                await asyncio.sleep(0.15)
                await cdp.send("Input.dispatchDragEvent",
                               {"type": "dragOver", "x": x - 20 + 4 * i, "y": y - 10 + 2 * i, "data": data})
            await asyncio.sleep(0.3)
            under = ""
            with contextlib.suppress(Exception):
                under = await page.evaluate(_UNDER_JS, [x, y])
            await cdp.send("Input.dispatchDragEvent", {"type": "drop", "x": x, "y": y, "data": data})
            if await _uploaded(page, names, 8, before):
                return f"trusted {sel}"
            store.record_outcome("teams", "trusted_drop_ignored", detail=f"{sel} at {x:.0f},{y:.0f}: {under}"[:600])
    except Exception as exc:                                   # noqa: BLE001
        store.record_outcome("teams", "trusted_drop_failed", detail=str(exc)[:300])
        return ""
    finally:
        with contextlib.suppress(Exception):
            await cdp.detach()
    return ""


async def _drop(page, files: list[str], before: list[int]) -> str:
    """Drop the files where Teams takes them. The place that worked, or ''."""
    import base64
    import mimetypes
    names = [Path(f).name for f in files]
    trusted = await _trusted_drop(page, files, names, before)
    if trusted:
        return trusted
    items = [{"name": n, "type": mimetypes.guess_type(f)[0] or "",
              "b64": base64.b64encode(Path(f).read_bytes()).decode()} for n, f in zip(names, files)]
    for level in range(DROP_TARGETS):
        try:
            where = await page.evaluate(_DROP_JS, [items, level])
        except Exception:                                      # noqa: BLE001
            return ""
        if where is None:
            return ""
        if await _uploaded(page, names, 4, before):
            return where
    return ""


async def _attach(page, files: list[str]) -> None:
    """Put the files in the composer and wait until Teams has uploaded them.

    Raises before anything is sent: a message that goes without the file it
    talks about is worse than one held back."""
    names = [Path(f).name for f in files]
    before = await _counts(page, names)
    # Dropping first: no picker to miss. A drop Teams ignores leaves nothing in
    # the box, and the attach menu below is tried as before.
    where = await _drop(page, files, before)
    if where and await _uploaded(page, names, 60, before):
        store.record_outcome("teams", "attached", detail=f"dropped {len(names)} file(s) on {where}")
        return
    seen = ""
    with contextlib.suppress(Exception):
        seen = await page.evaluate(_COMPOSER_SEEN_JS)
    store.record_outcome("teams", "drop_ignored", detail=seen[:1500])
    with contextlib.suppress(Exception):
        await page.evaluate(_PICKER_SHIM_JS)
    chosen = False
    try:
        async with page.expect_file_chooser(timeout=8000) as fc:
            if not await _click_any(page, _ATTACH_BUTTON, timeout=3000):
                raise RuntimeError("no attach button in the composer")
            await asyncio.sleep(0.5)
            # The menu, when this Teams shows one; with none, the click above
            # already opened the chooser and this finds nothing.
            await _click_any(page, _UPLOAD_FROM_DEVICE, timeout=2500)
        chooser = await fc.value
        await chooser.set_files(files)
        chosen = True
    except Exception as exc:                                   # noqa: BLE001
        why = exc
    if not chosen:
        seen = ""
        with contextlib.suppress(Exception):
            seen = await page.evaluate(_ATTACH_SEEN_JS)
        with contextlib.suppress(Exception):
            await page.keyboard.press("Escape")
        inp = await page.query_selector('input[type="file"]')
        if not inp:
            # What Teams offered instead, so the next selector is read off the
            # page rather than guessed (9 Dec: the chooser stopped opening).
            store.record_outcome("teams", "attach_failed", detail=f"saw: {seen}"[:1500])
            raise RuntimeError(f"could not attach {', '.join(names)} — {why}. Nothing was sent.")
        await inp.set_input_files(files)
    if await _uploaded(page, names, 90, before):
        store.record_outcome("teams", "attached", detail=f"chose {len(names)} file(s)")
        return
    raise RuntimeError(f"{', '.join(names)} did not finish uploading in 90 s — nothing was sent")


async def _clear_composer(page) -> None:
    """Empty the box after a failed attach, so nothing half-made goes later."""
    with contextlib.suppress(Exception):
        await page.keyboard.press("Meta+A")
        await page.keyboard.press("Backspace")


@audit.outward("teams.message", target="chat", text="text")
async def send_message(chat: str, text: str, allow_group: bool = False,
                       files: list[str] | None = None) -> str:
    """Send a message to a person's 1:1 chat. Returns the chat it landed in.

    `files` — local paths already passed by app/attachments.check; they go in
    the same message as the text, or nothing goes.

    Groups/channels require allow_group=True — Arun's standing rule is that a
    "ping X" means X's personal chat, never a team channel. A group is opened
    by its own row and never resolved to a person in it.
    """
    from . import senior
    check_send_target(chat)
    senior.check(chat)        # manager and above: only with his yes, whoever calls
    started_at = time.time()
    STARTED.append(started_at)
    del STARTED[:-50]
    STARTED_TO.append((started_at, chat))
    del STARTED_TO[:-50]
    async with teams_page() as page:
        gate = send_gate.get()
        why = gate() if gate else ""
        if why:
            raise SendHeld(why)
        title = await _open_target(page, chat, allow_group)
        box = None
        for sel in ('[data-tid="ckeditor"] [contenteditable="true"]',
                    'div[contenteditable="true"][role="textbox"]',
                    '[data-tid="message-input"]'):
            try:
                box = await page.wait_for_selector(sel, timeout=6000)
                break
            except Exception:
                continue
        if not box:
            raise RuntimeError("message box not found — Teams UI changed")
        await box.click()
        await box.focus()
        # Teams' ckeditor sends the message on a bare Enter — it does NOT
        # insert a newline. box.type() presses a real Enter for every "\n"
        # in the string, so a multi-line message used to go out as one
        # fragmented, garbled send per line. Shift+Enter inserts a soft
        # line break instead.
        #
        # insert_text (not type) puts each line in as ONE atomic input event.
        # type() streams per-character keystrokes, and the first few were
        # landing before the editor had finished focusing — the "iff got
        # truncated" instead of "1) Diff got truncated" that reached Alex.
        # As a bonus, insert_text doesn't fire the keypress that turns a
        # leading "- " into an auto-list, so bullet lines stay literal.
        lines = text.split("\n")
        for i, line in enumerate(lines):
            if line:
                await page.keyboard.insert_text(line)
            if i < len(lines) - 1:
                await page.keyboard.press("Shift+Enter")
        if files:
            try:
                await _attach(page, files)
            except Exception:
                await _clear_composer(page)
                raise
        # A line starting with "- " or "* " auto-converts to a bullet list
        # in ckeditor; once that happens, a bare Enter just adds another
        # list item instead of submitting, so the message never sends.
        # The Send button always submits regardless of list state — prefer
        # it, and only fall back to Enter if the UI doesn't expose one.
        sent_via_button = False
        for sel in ('button[data-tid="sendMessageCommand"]',
                    'button[aria-label="Send"]',
                    'button[aria-label*="Send message"]'):
            try:
                send_btn = await page.wait_for_selector(sel, timeout=2000)
                if send_btn:
                    await send_btn.click()
                    sent_via_button = True
                    break
            except Exception:
                continue
        if not sent_via_button:
            await page.keyboard.press("Enter")
        await asyncio.sleep(2.5)  # let the send complete before verifying
        # Verify rather than assume: read the thread back and confirm the
        # text is really the last thing in it. "Sent ✅" must mean sent.
        landed = await page.evaluate(
            """(txt) => {
                const nodes = document.querySelectorAll(
                  '[data-tid="chat-pane-message"], [data-tid="messageBodyContent"]');
                const tail = Array.from(nodes).slice(-4)
                    .map(n => (n.innerText || '').replace(/\\s+/g, ' ').trim());
                const want = txt.replace(/\\s+/g, ' ').trim();
                return tail.some(t => t.includes(want));
            }""", text)
        if not landed:
            raise RuntimeError(
                f"message does not appear in '{title}' after sending — treat as NOT sent")
        if files:
            names = [Path(f).name for f in files]
            shown = await page.evaluate(
                """(names) => {
                    const nodes = document.querySelectorAll('[data-tid="chat-pane-message"]');
                    const tail = Array.from(nodes).slice(-3).map(n => n.innerText || '').join(' ');
                    return names.filter(n => tail.includes(n));
                }""", names)
            missing = [n for n in names if n not in (shown or [])]
            if missing:
                raise RuntimeError(f"the text reached '{title}' but {', '.join(missing)} "
                                   f"does not show in the chat — check before resending")
        if _automatic_send.get() == chat:
            try:
                raw = await page.evaluate(_MESSAGE_JS, 6)
                if not _automatic_receipt(chat, text, raw, started_at,
                                          files=[Path(f).name for f in (files or [])]):
                    store.record_outcome("teams", "receipt missing", subject=chat[:80],
                                         detail="automatic send landed but has no timed message identity")
            except Exception as exc:
                quiet.note("teams.automatic_receipt", exc)
        store.kv_set("teams_session_ok", "1")
        await park(page)
        SENT.append((time.time(), title))
        del SENT[:-50]
        return title


async def resolve_target(chat: str, allow_group: bool = False) -> dict:
    """Open what a send WOULD target, and report it — without typing anything.

    The send path already refuses to type into a thread it cannot verify, but
    that check happens with the message in hand. This runs the identical
    resolution with nothing to send, which is the only way to answer "who would
    this actually reach" before committing to it — and the only way to exercise
    group targeting without putting a test message in front of fourteen people.
    """
    async with teams_page() as page:
        title = await _open_target(page, chat, allow_group)
        store.kv_set("teams_session_ok", "1")
        return {"asked": chat, "opened": title,
                "allow_group": allow_group or _is_member_list(chat)}


# --- presence ----------------------------------------------------------------
#
# Teams' own words, lowercased. Matched on the menu's ACCESSIBLE TEXT rather than
# a data-tid, because the me-control's internal ids have changed twice in the life
# of this file while the visible labels have not. Aliases are what Arun actually
# says — "dnd", "away", "brb" — mapped to the label the menu shows.
PRESENCE_STATES = {
    "available": "Available",
    "online": "Available",
    "free": "Available",
    "busy": "Busy",
    "in a meeting": "Busy",
    "dnd": "Do not disturb",
    "do not disturb": "Do not disturb",
    "focus": "Do not disturb",
    "brb": "Be right back",
    "be right back": "Be right back",
    "away": "Appear away",
    "appear away": "Appear away",
    "offline": "Appear offline",
    "appear offline": "Appear offline",
}

# Finds a clickable element by its visible or accessible text. Kept as one JS
# helper because every presence step is the same shape: open a menu, click the
# item that says X.
_CLICK_BY_TEXT = """
(want) => {
    const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
    const target = norm(want);
    const nodes = document.querySelectorAll(
        'button, [role="menuitem"], [role="menuitemradio"], [role="option"], a');
    for (const el of nodes) {
        const label = norm(el.getAttribute('aria-label')) || norm(el.innerText);
        if (label === target || label.startsWith(target)) { el.click(); return true; }
    }
    return false;
}
"""

_ME_CONTROL = ('[data-tid="me-control-avatar"], #idna-me-control, '
               '[data-tid="me-control"], button[aria-label*="profile" i], '
               'button[aria-label*="your profile" i]')


def presence_label(wanted: str) -> str:
    """Map what he said to the label Teams shows. Raises on anything unknown.

    Refusing beats guessing here: silently setting "Busy" when he asked for
    something this doesn't recognise would make him look available to nobody and
    unavailable to everybody, and he would have no reason to check.
    """
    key = re.sub(r"\s+", " ", (wanted or "").strip().lower())
    if key in PRESENCE_STATES:
        return PRESENCE_STATES[key]
    raise RuntimeError(f"'{wanted}' isn't a Teams status — one of: "
                       + ", ".join(sorted(set(PRESENCE_STATES.values()))))


async def read_presence() -> str:
    """His current Teams status, as Teams reports it ("" when undetermined)."""
    async with teams_page() as page:
        return await page.evaluate(
            """() => {
                const el = document.querySelector(
                    '[data-tid="me-control-avatar"], #idna-me-control, [data-tid="me-control"]');
                const label = (el && el.getAttribute('aria-label')) || '';
                const m = label.match(
                    /(Available|Busy|Do not disturb|Be right back|Away|Offline)/i);
                return m ? m[1] : '';
            }""")


async def set_presence(wanted: str) -> str:
    """Set his Teams status. Returns what it actually reads afterwards.

    Verified, not assumed — the same rule send_message follows. A status change
    that silently failed is worse than one that never ran: he thinks he is on Do
    Not Disturb and takes the call he was avoiding.
    """
    label = presence_label(wanted)
    async with teams_page() as page:
        opened = False
        for sel in _ME_CONTROL.split(", "):
            try:
                await (await page.wait_for_selector(sel, timeout=4000)).click()
                opened = True
                break
            except Exception:
                continue
        if not opened:
            raise RuntimeError("couldn't open the Teams profile menu — UI changed")
        await asyncio.sleep(1.2)
        # The menu shows the CURRENT status as the submenu trigger, so the
        # target label may need one hop through whatever it currently says.
        if not await page.evaluate(_CLICK_BY_TEXT, label):
            for trigger in ("Available", "Busy", "Do not disturb", "Be right back",
                            "Away", "Offline", "Set status"):
                if await page.evaluate(_CLICK_BY_TEXT, trigger):
                    await asyncio.sleep(1.0)
                    break
            if not await page.evaluate(_CLICK_BY_TEXT, label):
                raise RuntimeError(f"couldn't find '{label}' in the status menu")
        await asyncio.sleep(2.0)
        now = await page.evaluate(
            """() => {
                const el = document.querySelector(
                    '[data-tid="me-control-avatar"], #idna-me-control, [data-tid="me-control"]');
                const m = ((el && el.getAttribute('aria-label')) || '').match(
                    /(Available|Busy|Do not disturb|Be right back|Away|Offline)/i);
                return m ? m[1] : '';
            }""")
        store.kv_set("teams_session_ok", "1")
        if now and now.lower() not in label.lower():
            raise RuntimeError(
                f"asked for {label} but Teams still reads {now} — treat as NOT set")
        return now or label


#: How many times to re-try opening the Activity tab before giving up on a poll.
_ACTIVITY_ATTEMPTS = 3


class ActivityUnavailable(NotFound):
    """The Activity tab could not be opened, but the browser is alive: the page
    goes home, it is not thrown away. 3 Oct: every miss relaunched Chrome."""


class ActivityOffline(ActivityUnavailable):
    """The app shell responds, but a live Teams connection could not be verified."""


#: The Activity button — its label carries the shortcut ("Activity (⌃ ⇧ 1)").
_ACTIVITY_BUTTON = 'button[aria-label^="Activity"]:visible'
_ACTIVITY_LIST = '[data-tid="activity-list-container"], [data-tid="activity-feed-list-item"]'


async def _page_state(page) -> dict:
    """Bounded, non-message diagnostics for the Activity navigation."""
    try:
        return await asyncio.wait_for(page.evaluate("""markers => {
            const t = (document.body && document.body.innerText || '').trim();
            const d = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"]')]
                .filter(e => e.offsetWidth || e.offsetHeight)
                .map(e => e.getAttribute('aria-label') || e.getAttribute('role'));
            const b = [...document.querySelectorAll('button[aria-label^="Activity"]')]
                .find(e => e.getClientRects().length);
            let top = '';
            if (b) { const r = b.getBoundingClientRect();
                     const e = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                     top = e && !b.contains(e) && e !== b
                        ? (e.tagName + ' ' + (e.getAttribute('aria-label') || e.getAttribute('data-tid') || '')).slice(0, 80) : ''; }
            const url = location.origin + location.pathname;
            const heading = [...document.querySelectorAll('h1')].map(e => e.innerText.trim()).join(' ');
            return {url: url.slice(0, 120), title: document.title.slice(0, 80),
                    app: !!document.querySelector(markers),
                    oops: /app failed to load/i.test(t.slice(0, 400)),
                    signin: /login\\.microsoftonline\\.com|\\/login\\b|\\/signin\\b/i.test(url)
                        || /^(Pick an account|Sign in to your account)$/i.test(heading),
                    offline: !navigator.onLine,
                    button: !!b, covered_by: top, dialogs: d.slice(0, 3)};
        }""", APP_MARKERS), timeout=5)
    except Exception as exc:
        return {"inspection_error": f"{type(exc).__name__}: {str(exc)[:120]}"}


def _activity_failure(state: dict, last: str) -> str:
    store.record_outcome("teams", "activity_unavailable",
                         detail=json.dumps({"last": last[:450], **state})[:900])
    return (f"could not open the Teams Activity feed: {last[:250]} "
            f"(page: {state.get('title') or state.get('url', '?')}"
            + (f"; covered by {state['covered_by']}" if state.get("covered_by") else "")
            + (f"; dialogs {state['dialogs']}" if state.get("dialogs") else "") + ")")


async def _activity_connected(page) -> bool:
    """Check the server, not cached page markup or Chromium's online hint."""
    from urllib.parse import urlsplit

    url = urlsplit(page.url)
    if url.scheme != "https" or url.hostname not in (
            "teams.microsoft.com", "teams.cloud.microsoft"):
        return False
    origin = f"{url.scheme}://{url.netloc}/"
    try:
        response = await page.context.request.get(
            origin, headers={"Cache-Control": "no-store"},
            params={"asta_connectivity": str(time.time_ns())},
            max_redirects=0, timeout=5000)
        try:
            # Any answer from the Teams server is connectivity. Its front page
            # answers 302 (to /v2 or "unsupported-browser"), so requiring 2xx
            # reported Teams "offline" all evening on 7 Oct while chats were
            # being read and sent normally.
            return response.status < 500 and urlsplit(response.url).hostname == url.hostname
        finally:
            await response.dispose()
    except Exception:
        return False


async def _open_activity(page) -> None:
    """Click through to the Activity feed, surviving Teams re-rendering under us.

    History: a held element handle was DETACHED by Teams' re-render before the
    click landed (dead for an unknown time); then `page.click('[aria-label*=
    "Activity"]')` timed out whenever the page was not the app shell — a
    sign-in redirect, "Oops, app failed to load", a dialog over the rail — and
    every miss relaunched Chrome (3 Oct, ~15 times). Now: clear dialogs, click
    the VISIBLE button or use Teams' own shortcut, recover "Oops" with its
    Retry, and say what the page showed when none of that works.
    """
    last = ""
    for attempt in range(_ACTIVITY_ATTEMPTS):
        if page.is_closed():
            raise RuntimeError("the Teams page was closed under the Activity read")
        state = await _page_state(page)
        if state.get("signin"):
            _activity_failure(state, "Teams is showing a sign-in page")
            raise RuntimeError("SESSION_EXPIRED: Teams is showing a sign-in page")
        if state.get("oops"):
            try:
                await page.get_by_role("button", name="Retry").click(timeout=5000)
            except Exception as exc:
                last = f"Teams Retry failed: {str(exc)[:350]}"
            await asyncio.sleep(2)
            continue
        if not state.get("app"):
            last = f"Teams app shell not ready: {state.get('inspection_error') or state.get('url', '?')}"
            await asyncio.sleep(2 * (attempt + 1))
            continue
        if state.get("dialogs"):
            await page.keyboard.press("Escape")
        try:
            await page.locator(_ACTIVITY_BUTTON).first.click(timeout=8000)
        except Exception as exc:
            if page.is_closed():
                raise
            last = f"click: {str(exc)[:450]}"
            try:
                await page.keyboard.press("Control+Shift+1")
            except Exception as shortcut_exc:
                last += f"; shortcut: {str(shortcut_exc)[:150]}"
        try:
            await page.wait_for_selector(_ACTIVITY_LIST, timeout=15000)
            if state.get("offline") and not await _activity_connected(page):
                raise ActivityOffline(_activity_failure(
                    state, "Teams reports offline; the visible feed may be cached"))
            if state.get("offline"):
                store.record_outcome("teams", "offline_signal_false",
                                     detail="Activity opened; Teams origin answered a live request")
            return
        except ActivityOffline:
            raise
        except Exception as exc:
            last = f"{last}; " if last else ""
            last += f"no feed: {str(exc)[:350]}"
            await asyncio.sleep(2 * (attempt + 1))
    state = await _page_state(page)
    problem = _activity_failure(state, last or "feed did not render")
    if state.get("app") and not state.get("oops"):
        if state.get("offline"):
            raise ActivityOffline(problem)
        raise ActivityUnavailable(problem)
    raise RuntimeError(problem)


async def _back_to_chat(page) -> None:
    """Leave the page on Chat: the chat-list watcher reads that view, and an
    Activity tab left open makes it think the rail went quiet."""
    try:
        await page.locator('button[aria-label^="Chat"]:visible').first.click(timeout=5000)
        if await wait_for_rail(page, timeout=10):
            return
    except Exception:
        pass
    await page.goto(TEAMS_URL, wait_until="domcontentloaded", timeout=30000)
    await page.wait_for_selector(APP_MARKERS, timeout=15000)
    if not await wait_for_rail(page, timeout=10):
        raise RuntimeError("Teams chat rail did not return after the Activity read")


_ACTIVITY_ROWS_JS = """() => {
    const root = [...document.querySelectorAll('[data-tid="activity-list-container"]')]
      .find(e => e.getClientRects().length);
    const items = [...document.querySelectorAll('[data-tid="activity-feed-list-item"]')]
      .filter(e => e.getClientRects().length);
    let box = root && (root.matches('[role="listbox"]') ? root
      : root.querySelector('[role="listbox"]') || root.closest('[role="listbox"]'));
    if (!box && root && !items.length) {
      const boxes = [...document.querySelectorAll('[role="listbox"]')]
        .filter(b => !b.closest('[data-tid="ms-searchux-popup"]')
          && b.getClientRects().length && b.innerText.trim().length > 20);
      if (boxes.length === 1) box = boxes[0];
    }
    let nodes = items.length ? items : box ? [...box.querySelectorAll('[role="option"]')] : [];
    if (!nodes.length && box) nodes = [...box.querySelectorAll(':scope > div > div')];
    const empty = root && /you're all caught up|no activity|nothing to see here/i
      .test(root.innerText || '');
    if (!nodes.length) return {rows: [], valid: !!empty};
    const out = [];
    for (const n of nodes) {
      const lines = n.innerText.split('\\n').map(s => s.trim()).filter(Boolean);
      if (lines.length < 2) continue;
      const label = (n.getAttribute('aria-label') || '') + ' ' +
                    (n.getAttribute('aria-describedby') || '');
      const marked = /unread/i.test(label)
        || !!n.querySelector('[data-tid*="unread" i], [class*="unread" i]');
      out.push({text: lines.slice(0, 4).join(' — '), unread: marked});
    }
    return {rows: out, valid: !!out.length};
}"""


_ACTIVITY_SCROLL_JS = """() => {
    const root = document.querySelector('[data-tid="activity-list-container"]')
        || document.querySelector('[data-tid="activity-feed-list-item"]');
    const first = root && (root.querySelector('[role="listbox"]') || root);
    for (let node = first; node; node = node.parentElement) {
        if (node.scrollHeight <= node.clientHeight + 4) continue;
        const before = node.scrollTop;
        node.scrollTop += Math.max(200, node.clientHeight - 80);
        return node.scrollTop > before;
    }
    return false;
}"""

ACTIVITY_BACKLOG_KEY = "teams_activity_backlog_anchor"


class ActivityRows(list):
    def __init__(self, rows: list[dict], *, complete: bool = True):
        super().__init__(rows)
        self.complete = complete


async def _activity_catch_up(page, rows: list[dict], limit: int) -> ActivityRows:
    """Walk a bounded virtualized feed until a previously processed row appears."""
    raw = store.kv_get(ACTIVITY_BACKLOG_KEY) or store.kv_get(ACTIVITY_SEEN_KEY)
    try:
        seen = set(json.loads(raw)) if raw else set()
    except (TypeError, ValueError):
        seen = set()
    if not seen or any(_activity_key(row["text"]) in seen for row in rows[:limit]):
        store.kv_set(ACTIVITY_BACKLOG_KEY, "")
        return ActivityRows(rows[:limit])
    if len(rows) < 25 and not store.kv_get(ACTIVITY_BACKLOG_KEY):
        return ActivityRows(rows[:limit])

    rows = rows[:limit]
    found = {_activity_key(row["text"]) for row in rows}
    for _ in range(8):
        if len(rows) >= limit or not await page.evaluate(_ACTIVITY_SCROLL_JS):
            break
        await asyncio.sleep(0.7)
        batch = await page.evaluate(_ACTIVITY_ROWS_JS)
        if not isinstance(batch, dict) or batch.get("valid") is not True:
            break
        for row in batch["rows"]:
            key = _activity_key(row["text"])
            if key not in found:
                rows.append(row)
                found.add(key)
        if found & seen:
            store.kv_set(ACTIVITY_BACKLOG_KEY, "")
            return ActivityRows(rows[:limit])

    if not store.kv_get(ACTIVITY_BACKLOG_KEY):
        store.kv_set(ACTIVITY_BACKLOG_KEY, json.dumps(list(seen)))
    store.record_outcome("teams", "activity_backlog_incomplete",
                         detail=f"read {len(rows)} rows without reaching a previously seen row")
    return ActivityRows(rows[:limit], complete=False)


async def read_activity_rows(limit: int = 25) -> list[dict]:
    """Activity feed rows as {text, unread}, newest first. Zero LLM tokens.

    Read state matters because he reads Teams on his phone too: a mention he has
    already opened must stop being pushed. `unread` is None when the page gave no
    usable signal — the caller must then suppress nothing.
    """
    async with teams_page() as page:
        await _open_activity(page)
        await asyncio.sleep(3)  # virtualized feed renders after the header
        result = await page.evaluate(_ACTIVITY_ROWS_JS)
        if not isinstance(result, dict) or result.get("valid") is not True:
            raise ActivityUnavailable(_activity_failure(
                await _page_state(page), "Activity rendered but its rows could not be read"))
        rows = result["rows"]
        collected = (await _activity_catch_up(page, rows, limit)
                     if limit > 25 else ActivityRows(rows[:limit]))
        await _back_to_chat(page)
        store.kv_set("teams_session_ok", "1")
        # If NOTHING is marked unread the selectors probably just missed on this
        # build — that is unknown, not "he has read everything". Saying unknown
        # keeps the old behaviour (push it) instead of going silent on him.
        if collected and not any(r.get("unread") for r in collected):
            for r in collected:
                r["unread"] = None
        return collected


async def read_activity(limit: int = 25) -> list[str]:
    """Scrape the Teams Activity feed (mentions, replies, calls — muted chats
    included). Returns one-line strings, newest first. Zero LLM tokens."""
    return [r["text"] for r in await read_activity_rows(limit)]


# Background poll is the SAFETY NET (so a mention can reach you on WhatsApp when
# you're not asking). On-demand reads — "any messages for me?" — go through
# read_activity() directly and are always live. 0 disables the poll entirely.
# Someone pinging Arun on Teams is the most time-sensitive thing Asta watches, and
# it was the slowest: half an hour meant a colleague could ask, wait, and give up
# before he was told. Five minutes is the promise; the poll has to match it.
# Sixty seconds, not five minutes. The old interval was chosen when every poll
# cost a browser launch — 2.49s of pure overhead — so polling often was expensive.
# With the context pooled a poll costs 0.01s plus the read, and Arun's actual
# complaint was that a ping does not reach him immediately. Five minutes was the
# thing standing between someone asking him a question and him knowing about it.
#
# Five minutes again, 1 Oct — now that it is not the way in. Chats come from the
# rail watcher in seconds, and a channel @mention turns "Mentions" bold, which
# reads the feed at once (MENTIONED). This poll is the net, and every minute of
# it was a navigation of the shared page: heat, and a lock everyone else waited on.
ACTIVITY_POLL_SECONDS = int(os.environ.get("TEAMS_ACTIVITY_POLL", "300"))
#: Set when "Mentions" turns bold on the rail.
MENTIONED: dict = {"ev": None}


def mentioned() -> asyncio.Event:
    if MENTIONED["ev"] is None:
        MENTIONED["ev"] = asyncio.Event()
    return MENTIONED["ev"]


async def _activity_wait(seconds: float) -> None:
    ev = mentioned()
    sleeper = asyncio.ensure_future(wake.sleep(seconds))
    waiter = asyncio.ensure_future(ev.wait())
    try:
        await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for f in (sleeper, waiter):
            if not f.done():
                f.cancel()
    ev.clear()
ACTIVITY_SEEN_KEY = "teams_activity_seen"
# feed entries worth pinging about; reactions are deliberately excluded as noise
_ACTIVITY_INTERESTING = ("mentioned you", "missed call", "invited you", "replied to")
# Addressed to Arun personally → always delivered, even if he's at the laptop.
# "mentioned Everyone" / "mentioned General" are channel-wide shouts, not him.
_DIRECT_MARKERS = ("mentioned you", "missed call", "in chat with you", "replied to you")


def _activity_key(item: str) -> str:
    """Dedup identity for a feed row.

    Was `item[:150]` — the raw rendering, which carries the item's relative age
    ("2m", "1h", "Yesterday"). That drifts on its own, so the same mention keyed
    differently on every poll, looked new each time, and was pushed again for as
    long as it sat in the feed. Keying on the time-stripped text ends that.
    """
    from . import triage
    return triage.stable_key(item)




#: Feed rows that describe a MESSAGE — the thing `chat_watch` now reads directly.
_A_MESSAGE = ("mentioned you", "replied to you", "in chat with you")

#: Feed rows for things that never appear as a message in a thread, so the feed is
#: the only place they can be seen at all.
_FEED_ONLY = ("missed call", "invited you", "updated", "reacted to")


def duplicates_chat_watch(item: str) -> bool:
    """Would `chat_watch` deliver this same message, with better text?

    The chat reader does not open channels. Only a feed row explicitly naming
    a chat with Arun can be safely left to it; an ambiguous mention stays in
    Activity rather than being silently lost.

    Missed calls, invites and reactions are NOT messages in any thread, so they
    stay with the feed, which is the only thing that can see them.
    """
    from . import chat_watch
    t = (item or "").lower()
    if "invited you" in t and _outlook_reading():
        # A meeting invite is also an email, and the mail reader already tells
        # him about it — with the title in full. Both at once was the same
        # BRAD2026 session arriving twice in one batch, once per surface.
        return True
    if not chat_watch.enabled():
        return False                      # the feed is the only reader; keep it all
    if any(k in t for k in _FEED_ONLY):
        return False
    if "in a channel" in t or "in the channel" in t:
        return False
    return (bool(re.search(r"(?:^| — )in chat with you(?:$| — )", t))
            and any(k in t for k in _A_MESSAGE))


def _outlook_reading(within: float = 3600.0) -> bool:
    """Has the mail reader read the inbox recently? Only then may it be relied on
    to carry what both surfaces show."""
    import time
    from . import attention
    try:
        return time.time() - attention.last_scrape("outlook") < within
    except Exception:                                          # noqa: BLE001
        return False


def _activity_wanted(item: str) -> bool:
    t = item.lower()
    if "reacted to your message" in t:
        return False
    if ("in a channel" in t or "in the channel" in t) \
            and "mentioned you" not in t:
        from . import chat_watch
        if not chat_watch.mentions_him(item.partition(" — ")[2]):
            return False
    if duplicates_chat_watch(item):
        return False
    if any(p in t for p in _ACTIVITY_INTERESTING):
        return True
    from . import msnotify
    return any(k in t for k in msnotify.keywords())


async def _push_activity(notify, wanted: list[str]) -> None:
    """One Teams message: real asks first, everything else a quiet line each.

    Being @mentioned is not the same as being asked for something, so the split is
    now on whether anyone actually wants a move from him — not merely on whether
    his name appeared.
    """
    from . import attention, responder, triage
    verdicts = []
    #: Investigations this batch started, so he is told the checking is under way
    #: rather than merely that someone asked. "X is asking about Y" is another
    #: thing on his list; "X is asking about Y, I'm checking" is one fewer.
    started: list[str] = []
    keys: list[str] = []            # the ledger items this push is about
    for it in wanted[:12]:
        if not _activity_wanted(it):
            continue
        who, _, rest = it.partition(" — ")
        addressed = any(m in it.lower() for m in _DIRECT_MARKERS)
        v = triage.classify(who, rest or it, addressed=addressed)
        v = await triage.refine(v, who, rest or it)
        led_key = attention.key_for(it)
        # `critical` was never passed here, only from the mail path — so an
        # outage posted in a channel scored "no ask detected" (nobody ASKS
        # anything when prod falls over), landed under "FYI, nothing needed from
        # you", and went out ambient, which presence suppresses while he is at
        # the laptop. Same detector as mail now, so both sources agree.
        pri, why, due = attention.rank(v.action, it, addressed=addressed,
                                       key=led_key, who=who)
        if not attention.consider("teams", led_key, who=who, what=v.one_line,
                                  why=why, priority=pri, due_at=due):
            continue
        verdicts.append(v.ranked(pri, why, due) if attention.enabled() else v)
        keys.append(led_key)
        # The actuator. Everything above this line decides how loudly to tell
        # him; this is the part that goes and finds out. Read-only, so it needs
        # no permission, and it does not consult presence — he asked for this to
        # happen "whether im online or not".
        # `who` here is the whole feed row — the " — " split above does not fire on
        # most renderings — so the name is pulled out properly for anything that
        # ends up in a title he reads hours later.
        asker = responder.asker_from(it, who)
        task = responder.respond("teams", asker, it, priority=pri, key=led_key)
        if task:
            started.append(responder.line_for(task, asker, responder.what_it_asks(it)))
    text, needs = triage.summarize(verdicts, "💬 Teams")
    if started:
        text = (text + "\n\n" if text else "") + "\n".join(started)
    if text:
        ranks = [v.priority for v in verdicts if v.priority is not None]
        top = min(ranks) if ranks else None
        # Work started on his behalf is always worth an interrupt: it is the
        # difference between a queue he must drain and one that is draining.
        # Urgency from the RANK too, not only from whether triage found an ask
        # verb. "hi Arunkumar K" parses as no-ask, so `needs` was False and the
        # push went ambient — which notify holds while he is at the laptop. Being
        # tagged has already floored this to P_TODAY; the urgency decision has to
        # read that, or the floor only changes a number nobody acts on.
        wants_him = needs or started or (top is not None and top <= attention.P_TODAY)
        await notify.notify(text, "teams",
                            urgency="direct" if wants_him else "fyi",
                            priority=top,
                            considered=True,   # attention.consider ran above
                            keys=tuple(keys))


async def activity_watch_loop() -> None:
    """Poll the Activity feed and push NEW mentions/replies/missed calls.

    Replaces the macOS-banner watcher's blind spots: works for muted chats,
    DND, and with notifications disabled — it reads Teams itself.
    """
    import json as _json
    from . import attention, notify, recovery
    attention.note_watching("teams")     # running, and expected to succeed
    # A previous run that crashed or was killed leaves its browsers behind, still
    # holding the profile. Starting up is the one moment we are certain we own
    # none of them, so it is the safest possible time to clear the ground.
    reap_orphans()
    consecutive_failures = 0
    while True:
        # wake.sleep, not asyncio.sleep: when the lid opens after eight hours
        # this returns immediately instead of idling out the remainder of a
        # five-minute timer that was set before the machine went under.
        # …or sooner: the moment "Mentions" turns bold on the rail (chat_watch
        # sets the event), the feed is read — a channel @mention is not left
        # for the next five-minute look.
        retry_after = (min(ACTIVITY_POLL_SECONDS,
                           min(300, 30 * 2 ** min(consecutive_failures - 1, 4)))
                       if consecutive_failures else ACTIVITY_POLL_SECONDS)
        await _activity_wait(retry_after)
        if (in_a_call() or not enabled() or not logged_in_once()
                or store.kv_get("teams_session_ok") == "0"):
            continue
        try:
            rows = await read_activity_rows(limit=200)
        except Exception as exc:
            # Still swallowed — a transient DOM hiccup must not kill the loop.
            # But the REASON is kept now. This handler ran silently every five
            # minutes while the watcher was dead, and nothing anywhere said so.
            attention.note_scrape_error("teams", exc)
            consecutive_failures += 1
            if "SESSION_EXPIRED" in str(exc):
                was_ok = store.kv_get("teams_session_ok") != "0"
                try:
                    session_ok = await check_session()
                except Exception as session_exc:
                    attention.note_scrape_error("teams", session_exc)
                else:
                    if not session_ok and was_ok:
                        await notify.notify(
                            "Teams session expired — run `.venv/bin/python -m app.teams_bridge login` "
                            "to reconnect (your organisation's SSO).", "warn")
                    if not session_ok:
                        continue
            # A failed Activity selector has already reloaded the Teams page;
            # retry that page once, not Chrome every ten minutes. Only a broken
            # browser or app shell justifies rebuilding the browser. Neither
            # case is evidence that Teams' durable IndexedDB needs erasing.
            async def verify_feed() -> bool:
                await read_activity_rows()
                return True

            if isinstance(exc, ActivityUnavailable):
                rungs = [("retry_activity", verify_feed)]
            else:
                rungs = repair_rungs()[:2]
            # …and keeping the reason is still not fixing it. Every previous round
            # on this bug added a better sensor; on 26 August the store held the
            # exact cause, the exact age and the exact subsystem, and nothing
            # happened for fourteen hours because every path ended in "tell Arun"
            # and Arun was asleep. This is the part that acts.
            repaired = await recovery.ladder("teams", rungs, consecutive_failures,
                                             notify=notify.notify)
            if repaired["healed"]:
                mentioned().set()  # process the verified feed now, not five minutes later
            continue
        if getattr(rows, "complete", True):
            consecutive_failures = 0
            recovery.note_escalated("teams", False)
            recovery.note_escalated("teams-activity-backlog", False)
            attention.note_scrape("teams")
        else:
            consecutive_failures += 1
            attention.note_scrape_error(
                "teams", ActivityUnavailable("Activity backlog could not be verified"))
            if consecutive_failures >= 3 and not recovery.already_escalated("teams-activity-backlog"):
                recovery.note_escalated("teams-activity-backlog", True)
                await notify.notify(
                    "⚠️ Teams Activity is readable, but its older rows could not be "
                    "checked after an interruption. Check channel mentions in Teams "
                    "manually until the Activity backlog recovers.", "warn")
        if not rows:
            continue
        items = [r["text"] for r in rows]
        raw = store.kv_get(ACTIVITY_SEEN_KEY)
        seen: set[str] | None = set(_json.loads(raw)) if raw else None
        fresh = [] if seen is None else [it for it in items if _activity_key(it) not in seen]
        keys = [_activity_key(it) for it in items]
        if seen is not None:
            keys = keys + [k for k in seen if k not in keys][:300 - len(keys)]
        # He reads Teams on his phone too — anything he has already opened is
        # settled, and pushing it again is exactly the noise he complained about.
        opened = {_activity_key(r["text"]) for r in rows if r.get("unread") is False}
        fresh = [it for it in fresh if _activity_key(it) not in opened]
        # He opened it on his phone. That was already known here and thrown away
        # after suppressing the re-push — but it is also the cheapest honest
        # answer to "was that interruption worth making", so the ledger gets told.
        for r in rows:
            if r.get("unread") is False:
                attention.note_read(attention.key_for(r["text"]))
        wanted = [it for it in fresh if _activity_wanted(it)]
        for offset in range(0, len(wanted), 12):
            await _push_activity(notify, wanted[offset:offset + 12])
        store.kv_set(ACTIVITY_SEEN_KEY, _json.dumps(keys[:300]))


async def check_session() -> bool:
    """Is the stored Teams session still valid?

    This function used to launch its own browser and never close it. No `finally`,
    on any path — success or failure — while `session_watch_loop` called it every
    thirty minutes. On the night of 26 August that leaked one Chromium and one
    Playwright driver per call: eighteen live browsers by lunchtime, 1.2 GB, all
    of them writing to a single-writer profile directory. Teams' IndexedDB grew to
    76 files where Outlook's had 11, the SPA could no longer initialise its token
    store, and every Teams operation failed with "did not load within 75s" for
    fourteen and a half hours while Outlook — which re-auths from cookies — kept
    working and made it look like a Teams-specific fault.

    It now goes through the pooled accessor like everything else, which owns the
    browser's lifetime and discards it on any error.
    """
    try:
        async with teams_page():
            store.kv_set("teams_session_ok", "1")
            return True
    except RuntimeError as exc:
        if "SESSION_EXPIRED" in str(exc):
            store.kv_set("teams_session_ok", "0")
            return False
        raise


#: A read this recent already proves the session — see `session_watch_loop`.
SESSION_PROVEN_BY_READ = SESSION_CHECK_SECONDS


async def session_watch_loop() -> None:
    """Verify the session — but only when the real work has not already proved it.

    The cheapest browser launch is the one that does not happen. `read_activity_rows`
    sets `teams_session_ok=1` every sixty seconds and Outlook's poll sets it every
    five minutes; a synthetic probe on top of that is redundant work competing with
    real work for a resource that only tolerates one writer. So the probe now runs
    only when nothing has read successfully inside the window — which, on a healthy
    day, is never.
    """
    from . import attention, notify
    while True:
        # A suspended laptop is the most likely moment for the Teams session to
        # have gone stale, so waking is exactly when it is worth re-checking.
        await wake.sleep(SESSION_CHECK_SECONDS)
        if not logged_in_once():
            continue
        try:
            proven = time.time() - attention.last_scrape("teams")
            if proven < SESSION_PROVEN_BY_READ:
                continue          # a real read already answered this, for free
            was_ok = store.kv_get("teams_session_ok") != "0"
            ok = await check_session()
            if was_ok and not ok:
                await notify.notify(
                    "Teams session expired — run `.venv/bin/python -m app.teams_bridge login` "
                    "to reconnect (your organisation's SSO).", "warn")
        except Exception:
            pass


async def _login() -> None:
    """Headed one-time login: user completes your organisation's SSO themselves."""
    print(f"Opening Teams — complete the your organisation's SSO login in the window.")
    print(f"Profile stored at: {PROFILE_DIR}")
    pw, ctx = await _launch(headless=False)
    try:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(TEAMS_URL, wait_until="domcontentloaded", timeout=60000)
        print("Waiting for you to finish login (up to 5 minutes)…")
        await page.wait_for_selector(APP_MARKERS, timeout=300000)
        store.kv_set("teams_session_ok", "1")
        print("Logged in. Session saved — Asta can now read/send Teams messages headlessly.")
    finally:
        await ctx.close()
        await pw.stop()


if __name__ == "__main__":
    store.init()
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "login":
        asyncio.run(_login())
    elif cmd == "check":
        print("session ok" if asyncio.run(check_session()) else "SESSION EXPIRED — rerun login")
    elif cmd == "activity":
        limit = int(sys.argv[2]) if len(sys.argv) > 2 else 25
        try:
            for line in asyncio.run(read_activity(limit)):
                print(line)
        except RuntimeError as exc:
            print(f"ERROR: {'session expired — rerun login' if 'SESSION_EXPIRED' in str(exc) else exc}")
            sys.exit(1)
    elif cmd == "read" and len(sys.argv) > 2:
        limit = int(sys.argv[3]) if len(sys.argv) > 3 else 15
        try:
            for line in asyncio.run(read_chat(sys.argv[2], limit)):
                print(line)
        except RuntimeError as exc:
            print(f"ERROR: {'session expired — rerun login' if 'SESSION_EXPIRED' in str(exc) else exc}")
            sys.exit(1)
    elif cmd == "history" and len(sys.argv) > 2:
        from . import when as when_mod
        phrase = sys.argv[3] if len(sys.argv) > 3 else "last night"
        since, until, label = when_mod.parse(phrase)
        print(f"# {sys.argv[2]} — {label} ({when_mod.describe(since, until)})")
        try:
            rows = asyncio.run(read_history(sys.argv[2], since=since))
            for r in rows:
                if r["sent_at"] and r["sent_at"] <= until:
                    print(fmt_message(r))
        except RuntimeError as exc:
            print(f"ERROR: {'session expired — rerun login' if 'SESSION_EXPIRED' in str(exc) else exc}")
            sys.exit(1)
    elif cmd == "search" and len(sys.argv) > 2:
        # Searches what has already been READ — Asta's own record, not all of
        # Teams — so it opens no browser and answers in milliseconds.
        from . import agent as _agent
        print(_agent.teams_search(" ".join(sys.argv[2:])))
    elif cmd == "resolve" and len(sys.argv) > 2:
        # Read-only counterpart to `send`: says who it WOULD reach and stops.
        try:
            r = asyncio.run(resolve_target(sys.argv[2], allow_group="--group" in sys.argv[3:]))
            print(f"would open: {r['opened']}  (nothing sent)")
        except RuntimeError as exc:
            print(f"ERROR: {'session expired — rerun login' if 'SESSION_EXPIRED' in str(exc) else exc}")
            sys.exit(1)
    elif cmd == "call" and len(sys.argv) > 2:
        # Through the running server, which holds the call and talks in it. Dialled
        # from this short-lived process the call died with it, or rang in silence.
        import httpx

        from . import mcp_server
        rest = [a for a in sys.argv[3:] if not a.startswith("--")]
        try:
            r = httpx.post(f"{mcp_server._asta_url()}/api/_invoke", timeout=120,
                           json={"tool": "teams_call",
                                 "args": {"who": sys.argv[2], "video": "--video" in sys.argv[3:],
                                          "topic": rest[0] if rest else "",
                                          "agenda": rest[1] if len(rest) > 1 else ""},
                                 "conv_id": os.environ.get("ASTA_MCP_CONV", "")},
                           headers={"Authorization": "Bearer " + os.environ.get("ASTA_TOKEN", "")})
            r.raise_for_status()
            print(r.json().get("result"))
        except Exception as exc:                               # noqa: BLE001
            print(f"ERROR: {exc}")
            sys.exit(1)
    elif cmd == "send" and len(sys.argv) > 3:
        try:
            # --group must be spelled out; a bare `send <name>` is always 1:1
            to_group = "--group" in sys.argv[4:]
            where = asyncio.run(send_message(sys.argv[2], sys.argv[3], allow_group=to_group))
            print(f"sent to: {where}")
        except RuntimeError as exc:
            print(f"ERROR: {'session expired — rerun login' if 'SESSION_EXPIRED' in str(exc) else exc}")
            sys.exit(1)
    else:
        print(__doc__)
        print("Usage: python -m app.teams_bridge login|check|activity [limit]|read <chat> [limit]"
              "|send <person> <text> [--group]|resolve <name> [--group]|call <person> [--video]")
        print("NOTE: `send` targets a PERSON's 1:1 chat. Group/channel sends require --group.")
        print("      `resolve` says who a send WOULD reach and sends nothing.")


# --- leaving a voice message --------------------------------------------------
#
# Teams records a voice message from the SYSTEM microphone. Asta already knows
# how to point that at a virtual device and play speech into it — that is how it
# talks in a call — so a voice note is the same trick pointed at the composer
# instead of at a call.
#
# Built because a call nobody answers currently leaves nothing behind. "if they
# not picked up send voice note and cut the call": the message is the point of
# having rung at all.

#: The composer's record control. Teams has reworded this more than once, so it
#: is matched several ways — and if NONE of them hit, that is a hard failure and
#: never a silent no-op. A voice note reported as sent and never recorded is
#: worse than no voice note.
_MIC_BUTTON = (
    'button[data-tid="voice-message-button"]',
    'button[aria-label*="Record a voice message" i]',
    'button[aria-label*="voice message" i]',
    'button[aria-label*="Record voice" i]',
    'button[title*="voice message" i]',
)

#: Stop-and-keep, then send. Teams shows a review step: stop first, then send.
_MIC_STOP = ('button[data-tid="voice-message-stop-button"]',
             'button[aria-label*="Stop recording" i]',
             'button[aria-label*="Stop" i]')
_MIC_SEND = ('button[data-tid="voice-message-send-button"]',
             'button[data-tid="sendMessageCommand"]',
             'button[aria-label*="Send voice" i]',
             'button[aria-label*="Send" i]')


async def _click_any(page, selectors, timeout: int = 4000) -> bool:
    for sel in selectors:
        try:
            btn = await page.wait_for_selector(sel, timeout=timeout)
            if btn:
                await btn.click()
                return True
        except Exception:
            continue
    return False


@audit.outward("teams.voice_note", target="chat", text="text")
async def send_voice_note(chat: str, text: str, allow_group: bool = False) -> str:
    """Leave `text` as a spoken voice message in someone's 1:1 chat.

    Returns the chat it landed in. Raises with the specific step that failed —
    never a partial success, because a half-recorded clip sent to a colleague is
    the failure this whole path exists to avoid.

    The microphone is borrowed exactly as `say_in_call` borrows it, and given
    back in a `finally`: recording holds the system input, and leaving it on the
    virtual device would mute Arun's own next call.
    """
    from . import call_audio, senior, voice
    check_send_target(chat)
    senior.check(chat)
    audio = await voice.speak(text)
    if not audio:
        raise RuntimeError("speech synthesis produced nothing — no voice note sent")
    seconds = voice.wav_seconds(audio) if hasattr(voice, "wav_seconds") else 0.0

    async with teams_page() as page:
        title = await _find_chat(page, chat, allow_group=allow_group)
        if not await _click_any(page, _MIC_BUTTON):
            raise RuntimeError(
                f"no voice-message button in the chat with '{title}' — either "
                f"Teams changed the composer or voice messages are off for this "
                f"account. Nothing was recorded and nothing was sent.")
        borrowed = await call_audio.set_call_mic(page, call_audio.AUDIO_DEVICE)
        if not borrowed:
            await page.keyboard.press("Escape")          # abandon the recording
            raise RuntimeError(
                f"could not point the mic at {call_audio.AUDIO_DEVICE} — the note "
                f"would have been silence, so nothing was sent.")
        try:
            await asyncio.sleep(0.6)                     # let recording actually start
            await asyncio.to_thread(voice.play_to_device, audio, call_audio.AUDIO_DEVICE)
            await asyncio.sleep(0.6)                     # don't clip the last word
            if not await _click_any(page, _MIC_STOP):
                raise RuntimeError("recorded but found no stop control — not sent")
            if not await _click_any(page, _MIC_SEND):
                raise RuntimeError("recorded and stopped but found no send control "
                                   "— not sent")
        finally:
            await call_audio._restore_mic(page)

    await asyncio.sleep(2.0)
    store.kv_set("teams_last_voice_note", f"{title}|{text[:200]}")
    return f"{title} ({seconds:.0f}s)" if seconds else title
