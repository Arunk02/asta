"""Self-health check — ping Arun ONLY when something breaks (or recovers).

Many moving parts (WhatsApp bridge, Telegram, Teams session, LM Studio, Copilot,
disk) fail silently; without this you'd discover a dead channel days later.
Runs every 6h + on demand. Transition-based: a problem notifies once when it
appears and once when everything is healthy again — no repeat nagging.

Deliberately cheap: the Teams check reads the kv the session watcher maintains
instead of launching a browser.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

from . import (quiet, attention, copilot_cli, daemon, diagnostics, guardrails, memory,
               msnotify, store, teams_bridge, telegram)

CHECK_SECONDS = 6 * 3600
MIN_FREE_GB = 5

#: The LaunchAgent that is meant to own the server. See `unsupervised`.
SERVER_JOB = "com.asta.server"

#: True only in the process that is actually serving requests, set once by the
#: startup hook. Everything else — the suite, a CLI, a one-off script — has a PID
#: of its own and is not a second Asta.
_SERVING = False


def mark_serving() -> None:
    """Called once, by the server's startup hook, in the process that serves."""
    global _SERVING
    _SERVING = True


def supervising_pid() -> int:
    """The PID launchd believes is Asta's server; 0 when it is managing none."""
    if sys.platform != "darwin":
        return 0
    try:
        out = subprocess.run(["launchctl", "list", SERVER_JOB],
                             capture_output=True, text=True, timeout=5)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0
    if out.returncode != 0:
        return 0
    found = re.search(r'"PID"\s*=\s*(\d+)', out.stdout or "")
    return int(found.group(1)) if found else 0


def unsupervised() -> str:
    """'' unless the process answering is not the one launchd supervises.

    Two servers, one port: whichever binds first wins, and the other is restarted
    by launchd forever. Nothing about that is visible — the UI answers, Teams is
    read, the log says only "address already in use" — and `launchctl kickstart`
    then restarts the process that has never served a request. It ran that way for
    two days, which also meant nothing held in memory here could be cleared by
    restarting the service.
    """
    if not _SERVING:
        return ""
    theirs, mine = supervising_pid(), os.getpid()
    if not theirs or theirs == mine:
        return ""
    return (f"TWO servers: the one answering you is pid {mine}, but launchd supervises "
            f"pid {theirs}, which keeps failing to bind port 8321 and restarting. "
            f"Restarting the service restarts the wrong one, and nothing held in "
            f"memory here can be cleared that way. Fix: kill {mine}, then "
            f"launchctl kickstart -k gui/$(id -u)/{SERVER_JOB}")


#: Days of neglect before stale context is worth naming in a health check. Below
#: this a workspace is simply being worked in — code moves faster than the notes
#: about it, and saying so daily would be the noise this exists to replace.
CONTEXT_STALE_DAYS = 14


def stale_contexts(now: float | None = None) -> dict[str, float]:
    """workspace -> days since its context was last enriched (-1 = never)."""
    from . import refresh, workspace as ws_mod
    out: dict[str, float] = {}
    try:
        names = ws_mod.available_workspaces()
    except Exception:
        return out
    from . import rehearsal
    for name in names:
        if rehearsal.workspace_is(name):
            continue        # a live test's scratch workspace has no context to keep
        days = refresh.stale_days(name, now)
        # "Never" is reported only once a workspace HAS context to be stale —
        # an unbootstrapped one is not broken, it is simply not set up yet.
        if days < 0:
            try:
                if not ws_mod.get(name) or not ws_mod.get(name).exists():
                    continue
            except Exception:
                continue
            out[name] = -1.0
        elif days >= CONTEXT_STALE_DAYS:
            out[name] = days
    return out


def mcp_problems() -> dict[str, str]:
    """An MCP server whose handshake failed at the last probe, with what to do.

    `_probe_mcp` drops a failing server so one dead login cannot stall chat —
    correct, and silent: the Atlassian tools were gone for weeks and the only
    trace was "Token refresh failed: 404" in a log with no timestamps.
    """
    try:
        failed = json.loads(store.kv_get("mcp_handshake_failed") or "{}")
    except ValueError:
        return {}
    out: dict[str, str] = {}
    for name, why in failed.items():
        fix = ""
        if "mcp_login" in why:
            fix = ""                       # the reason already names the command
        elif _is_oauth_server(name):
            fix = f" — if it persists, log in again: .venv/bin/python -m app.mcp_login {name}"
        out[f"mcp_{name}"] = f"MCP server '{name}' is off — {why}{fix}"
    return out


def _is_oauth_server(name: str) -> bool:
    try:
        from . import mcp_loader
        spec = json.loads(mcp_loader.CONFIG.read_text()).get("mcpServers", {}).get(name, {})
    except (OSError, ValueError):
        return False
    return spec.get("auth") == "oauth"


class _NotInstalled(Exception):
    """The WhatsApp bridge is not on this machine."""


async def checks() -> dict[str, str]:
    """key -> problem description; empty dict = all healthy."""
    from . import agent, notify
    problems: dict[str, str] = {}
    from . import teams_channel, wa_bridge
    try:
        if not wa_bridge.installed():
            # Not set up on this machine (Dec 2026: Teams replaced it on the
            # work laptop). Not a problem.
            raise _NotInstalled
        wa = await notify.wa_status()
        # The link drops 60-70 times a day and is back in 3-30 s; "not paired"
        # at 06:06 on 15 Oct was a reconnect mid-dark-wake. Look again first.
        for _ in range(WA_RECHECKS):
            if wa.get("up") and wa.get("paired"):
                break
            await asyncio.sleep(WA_RECHECK_SECONDS)
            wa = await notify.wa_status()
        if not wa.get("up"):
            problems["whatsapp"] = "bridge not running"
        elif not wa.get("paired"):
            problems["whatsapp"] = "not paired — scan the QR in Settings"
        elif not wa.get("enabled"):
            problems["whatsapp"] = "channel disabled in config"
    except _NotInstalled:
        pass
    except Exception as exc:
        problems["whatsapp"] = f"bridge unreachable: {str(exc)[:60]}"
    # Jira is the quietest failure of all: a rejected token does not error, it
    # answers every search with nothing — and "no tickets" looks exactly like a
    # clear sprint. Found live on 17 Sep after every Jira read had been empty.
    from . import jira
    if jira.configured():
        try:
            async with jira._client() as c:
                await jira._check_auth(c)
        except jira.JiraAuthError as exc:
            problems["jira"] = str(exc)
        except Exception as exc:                               # noqa: BLE001
            problems["jira"] = f"unreachable: {str(exc)[:80]}"
    tc = teams_channel.status()
    if tc["chat"] and tc["hint"] != "ok":
        problems["teams_channel"] = tc["hint"]
    tg = telegram.status()
    if tg["enabled"] and not tg["bound"]:
        problems["telegram"] = "token set but chat not bound — send /start <ASTA_TOKEN> to the bot"
    if teams_bridge.enabled() and teams_bridge.logged_in_once() \
            and store.kv_get("teams_session_ok") == "0":
        problems["teams"] = "session expired — run: python -m app.teams_bridge login"
    ms = await asyncio.to_thread(msnotify.status)
    if ms.get("enabled") and not ms.get("ok"):
        problems["teams_watcher"] = ms.get("reason", "notification DB unreadable")
    # A watcher that has stopped reading is the one failure that LOOKS like good
    # news. Both loops swallow exceptions and continue, so a permanently broken
    # selector is silent — and silence is also what a calm morning looks like.
    for source, minutes in attention.stale_sources().items():
        if attention.never_succeeded(source):
            # The worse case: running since startup and has NEVER read anything.
            # Not "it went quiet" — it has never worked, and every quiet poll
            # since looked exactly like good news.
            head = f"running for {minutes} min and has never once read successfully"
        else:
            head = f"no successful read for {minutes} min"
        why = attention.last_error(source)
        problems[f"{source}_watcher"] = (
            f"{head} — treat quiet as unknown, not as nothing happening"
            + (f" (last error: {why})" if why else ""))
    # Context that is quietly out of date is the same shape of failure as a dead
    # watcher: everything answers, nothing complains, and the answers are wrong.
    # A number here is what turns "it's probably fine" into a decision.
    for name, days in stale_contexts().items():
        problems[f"context_{name}"] = (
            "never enriched — every answer about this workspace is guesswork"
            if days < 0 else
            f"context last enriched {int(days)} days ago — say yes to the refresh offer")

    # A supervised loop cannot vanish any more, but it can still be failing on
    # every single pass — restarting, dying, restarting. That reads as "running"
    # to anything that only asks whether the task exists, which is exactly how
    # the Teams watcher managed to be dead without anything saying so.
    for line in daemon.problems():
        name, _, detail = line.partition(" ")
        problems[f"daemon_{name}"] = f"background loop {detail or 'is not running'}"

    problems.update(mcp_problems())

    # A rule of his that is not reaching a prompt — a section over the cap, a
    # file with no headings, an override pointing at nothing — is him repeating
    # himself next week without knowing why. Said here, not discovered there.
    problems.update(guardrails.problems())

    # Colleague answers that never reach him look exactly like a quiet day.
    from . import answers
    if (why := answers.stuck()):
        problems["answers"] = why

    if not copilot_cli.available():
        problems["copilot"] = "Copilot CLI missing/unauthenticated (run: copilot login)"
    if not memory.local_llm_model():
        # Understated before. The local model is not only a cheap digest writer:
        # it is the EMBEDDER that re-ranks memory recall, and the second opinion
        # that decides whether Asta may answer aloud in a call. Without it,
        # recall degrades to keyword matching — "vessel eta not updating" returns
        # a memory titled "WhatsApp" — and Asta stays silent in calls by design.
        problems["lmstudio"] = (
            "LM Studio not running — memory recall is keyword-only (no semantic "
            "re-ranking), Asta will not answer aloud in calls, and digests fall "
            "back to heuristics")
    else:
        # A model loaded with too small a context is WORSE than one not running:
        # everything reports healthy and every local call dies with
        # "n_keep: 13363 >= n_ctx: 4096". LM Studio's JIT loader re-loads an idle
        # model at the MODEL's default, so raising it by hand lasts until the
        # next auto-unload — Arun hit the same error twice in one day. Fixed
        # here rather than reported, because the fix is one reload and the
        # alternative is him doing it in the GUI every time.
        raised = memory.ensure_local_context()
        if raised and "reloaded" not in raised:
            problems["lmstudio_context"] = raised
    free_gb = shutil.disk_usage("/").free / 1e9
    if free_gb < MIN_FREE_GB:
        problems["disk"] = f"only {free_gb:.1f} GB free"
    # Errors this process handled and moved past. Ninety-two places deliberately
    # ignore a failure, and nearly all are right to — but a selector that quietly
    # stopped matching, or a store write that quietly failed, degrades Asta with
    # no record anywhere. One site failing repeatedly is a fault, not noise.
    # A credential the provider has refused. Presence of a key was being treated
    # as a working key, so this failed silently everywhere it was used.
    for brain in ("claude", "openai"):
        if agent.key_rejected(brain):
            problems[f"{brain}-key"] = (
                "the API key is set but the provider REFUSED it — every paid call "
                "fails. Replace or remove it in .env; this clears itself when the "
                "key changes.")
    # The CLI subscriptions, which are what actually runs tasks. Both were down
    # at once on 2026-09-07 and nothing said so until a task tried: copilot out
    # of monthly quota, claude's OAuth expired. Every task for the next four
    # hours would have routed to a brain that cannot authenticate and died in two
    # seconds each time. Each line names the fix, because one of these is a
    # thirty-second job and the other is not.
    for cli, label, remedy in (
            ("copilot", "copilot", "it resets with the billing period"),
            ("claude_cli", "claude CLI", "run: claude login")):
        if agent.key_rejected(cli):
            problems[f"{label}-login"] = (
                f"its login was REFUSED — every task routed here fails "
                f"immediately. {remedy}.")
        elif agent.quota_exhausted(cli):
            problems[f"{label}-quota"] = (
                f"out of quota for the billing period, not for an hour — "
                f"{remedy}.")
    if all(agent.key_rejected(c) or agent.quota_down(c)
           for c in ("copilot", "claude_cli")):
        # SAY WHICH PROBLEM IT IS. This used to end "an expired claude login is
        # one command" whatever the cause, and on 10 September that was simply
        # false: the login was fine, `claude -p "say OK"` answered, and both
        # brains were merely rate-limited — one of them until a time that had
        # already passed. He was sent to fix something that was not broken.
        import datetime as _dt
        detail = []
        for cli, label in (("copilot", "copilot"), ("claude_cli", "claude")):
            if agent.key_rejected(cli):
                detail.append(f"{label}: login refused — that one IS a re-login")
            elif agent.quota_exhausted(cli):
                detail.append(f"{label}: out of quota for the billing period")
            elif agent.quota_down(cli):
                until = store.kv_get(f"{cli}_quota_until")
                when = ""
                if until:
                    with contextlib.suppress(Exception):
                        when = (" until ~" + _dt.datetime.fromtimestamp(float(until))
                                .strftime("%-I:%M%p").lower())
                detail.append(f"{label}: rate-limited{when} — nothing to fix, it lifts on its own")
        problems["no-brain"] = ("no task can run right now. " + "; ".join(detail))
    # A Temporal cert that EXISTS and cannot be used. The proxy checks only that
    # the file is there, so an empty one passes and dies inside TLS with "failed
    # to find any PEM data" — a sentence that names PEM parsing and not the empty
    # file. Cheap and local, so it runs on every pass.
    #
    # Deliberately NOT reporting envs with no cert at all: for an env he never
    # touches that is a choice, and four permanent "problems" is how a health
    # report becomes something people scroll past.
    for cert in diagnostics.broken_certs():
        problems[f"temporal-{cert['env']}"] = (
            f"cert is present but unusable — {cert['why']}. Debugging on this env "
            f"will fail inside TLS with an error that does not mention the file. "
            f"Fix: vault login -method=oidc, then "
            f"{diagnostics.FETCH_SCRIPT} {cert['env']}")
    for bad in quiet.loud():
        problems[f"repeated:{bad['where']}"] = (
            f"failed {bad['count']}x and was ignored each time — {bad['error'][:70]}")
    # Named first among the operational ones on purpose: while it is true, every
    # other line here may be about a process he cannot restart.
    two = await asyncio.to_thread(unsupervised)
    if two:
        problems["two-servers"] = two
    # The last call rehearsal (nightly, app/call_rehearsal.py): a call path that
    # fails there will fail on a colleague next — say so before anyone is rung.
    from . import call_rehearsal
    failing = call_rehearsal.latest_failures()
    if failing:
        problems["calls"] = f"call rehearsal failing: {failing}"
    elif (since := call_rehearsal.stale()):
        from .workworld import nightly
        if nightly.enabled():
            problems["calls"] = (f"call rehearsal has not run since {since} — "
                                 "a broken call path would not be seen")
    # Production's own eyes. A token that expired or a certificate that was never
    # fetched looks, from a task's side, exactly like "there was nothing to find".
    from . import grafana, temporal
    if grafana.enabled():
        ok, why = await grafana.health()
        if not ok:
            problems["grafana"] = f"cannot read production logs — {why}"
    if temporal.envs():
        ok, why = await temporal.health()
        if not ok:
            problems["temporal"] = f"cannot read workflows — {why}"
    return problems


# --- things he has told Asta to stop reporting ---------------------------------
#
# The check was transition-based, which handles "don't repeat yourself" but not
# "I know, and I am not fixing it". A key he has ruled out — an API key he has
# deliberately abandoned, a workspace he is not using this month — was reported
# again on every set change, and then chased. Saying "ignore it" had nowhere to go.
#
# A mute is scoped to the FAULT, not to the key, and that is the safety property:
# it is forgotten the moment the problem actually clears, so the same key
# breaking again next month is fresh news rather than something a stale mute
# swallows. Muting is never silent either — `report_text` still lists them, so
# "why didn't you tell me" always has an answer.

MUTED_KEY = "health_muted"


def muted() -> dict[str, str]:
    """key -> the problem text as it read when he silenced it."""
    try:
        raw = json.loads(store.kv_get(MUTED_KEY) or "{}")
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def resolve_key(name: str, keys) -> str:
    """Match what he typed to a real health key — exact, then unique substring.

    Loose about how he says it ("claude key", "the claude-key"), strict about
    what it names: an ambiguous or unknown name resolves to nothing, so a mute
    can never silence a key he did not mean.
    """
    want = (name or "").strip().lower().replace(" ", "-").strip("-.:")
    if not want:
        return ""
    keys = list(keys)
    if want in keys:
        return want
    hit = [k for k in keys if want in k.lower() or k.lower() in want]
    return hit[0] if len(hit) == 1 else ""


def mute(key: str, problem: str = "") -> None:
    store.kv_set(MUTED_KEY, json.dumps({**muted(), key: problem}))


def unmute(key: str) -> bool:
    current = muted()
    if key not in current:
        return False
    current.pop(key)
    store.kv_set(MUTED_KEY, json.dumps(current))
    return True


def drop_spent_mutes(problems: dict[str, str]) -> list[str]:
    """Forget mutes whose fault has gone. Returns what was forgotten.

    This is what stops "ignore it" from becoming a permanent blind spot: the
    silence lasts exactly as long as the thing he silenced.
    """
    spent = [k for k in muted() if k not in problems]
    for key in spent:
        unmute(key)
    return spent


def report_text(problems: dict[str, str]) -> str:
    if not problems:
        return "All systems healthy ✓ (WhatsApp, Telegram, Teams, Copilot, LM Studio, disk)"
    quiet_keys = muted()
    return "Health check — issues found:\n" + "\n".join(
        f"• {k}: {v}" + (" (muted — say 'unmute " + k + "' to hear about it again)"
                         if k in quiet_keys else "")
        for k, v in problems.items())


async def run_check(notify_transitions: bool = True) -> dict[str, str]:
    """One health pass; notifies on newly-broken / newly-recovered when asked."""
    from . import notify
    problems = await checks()
    # A mute is spent once its fault clears, so this runs against the REAL
    # problem set every pass — before anything is filtered out of the report.
    drop_spent_mutes(problems)
    prev = set(json.loads(store.kv_get("health_problems") or "[]"))
    cur = set(problems)
    store.kv_set("health_problems", json.dumps(sorted(cur)))
    # The wording too, not only the keys: "ignore <k>" records what the fault
    # SAID when he silenced it, and a bare key is not enough to answer "why is
    # this muted?" a month later.
    store.kv_set("health_problems_detail", json.dumps(problems))
    store.kv_set("health_last_run", str(time.time()))
    if notify_transitions:
        # Muted keys are still tracked in `cur` above, deliberately: they must
        # keep counting as problems, or a run where the only fault left is a
        # muted one would announce "all systems healthy again" — which is false,
        # and the exact kind of reassuring lie this module exists to prevent.
        new = cur - prev - set(muted())
        if new:
            await notify.notify(
                "🩺 " + report_text({k: problems[k] for k in sorted(new)}), "health")
        elif prev and not cur:
            await notify.notify("🩺 All systems healthy again ✓", "health")
    return problems


async def loop() -> None:
    await asyncio.sleep(120)  # let bridges/watchers settle after startup
    while True:
        try:
            await run_check()
        except Exception:
            pass
        await asyncio.sleep(CHECK_SECONDS)


# --- vitals: the fast check ---------------------------------------------------
#
# `checks()` runs every six hours, and that is right for an expired token or a
# full disk. It is wrong for "Asta has stopped working": on 14 Oct a test world
# held the live process from 01:26 to 12:10 — ten and a half hours of no Teams,
# no rings, his WhatsApp answered "(nothing scripted)" — between two six-hourly
# checks that did not look for it. These are the few things that, when broken,
# mean he is on his own; checked every couple of minutes, said once.

VITALS_SECONDS = int(os.environ.get("ASTA_VITALS_SECONDS", "120"))
#: Teams not read for this long while awake and logged in is an outage.
TEAMS_STALE_SECONDS = 15 * 60
#: Looks, 10 s apart, before WhatsApp is called down — it reconnects in seconds.
WA_RECHECKS = 4
WA_RECHECK_SECONDS = 10.0
#: The ring check runs every few seconds; this long without one is missed calls.
CALLS_STALE_SECONDS = 5 * 60


def vitals(now: float | None = None, started: float = 0.0) -> dict[str, str]:
    """What is broken right now that leaves him on his own — {} when nothing is."""
    from . import agent, incoming, teams_bridge, wake
    from .workworld import world as bench_world
    now = now or time.time()
    out: dict[str, str] = {}
    # A wake is a fresh start, like a restart. 14-15 Oct: the lid shut on
    # battery (31%, then 8%) and the Mac slept ~100 times a day between dark
    # wakes; "Teams has not been read for 121 min" was the sleep, not a fault,
    # and every one of those alerts was noise. Staleness counts from the later
    # of the last read and the last wake — a Mac awake that long and still not
    # reading is the real outage, and that is still told.
    started = max(started, wake.last_gap()[0])
    if bench_world.installed():
        out["test_world"] = ("running inside a test world — Teams is not read and "
                             "replies go nowhere")
    teams_up = (teams_bridge.enabled() and teams_bridge.logged_in_once()
                and store.kv_get("teams_session_ok") != "0" and not teams_bridge.in_a_call())
    if teams_up:
        last = max(teams_bridge._last_read() or 0, started)
        if last and now - last > TEAMS_STALE_SECONDS:
            out["teams_read"] = f"Teams has not been read for {int((now - last) / 60)} min"
        if incoming.enabled():
            try:
                checked = max(float(store.kv_get(incoming.CHECKED_KEY) or 0), started)
            except ValueError:
                checked = started
            if checked and now - checked > CALLS_STALE_SECONDS:
                out["call_check"] = (f"the incoming-call check has not run for "
                                     f"{int((now - checked) / 60)} min — calls would be missed")
    if not [b for b in ("claude_cli", "copilot") if agent.available(b) and not agent.quota_down(b)]:
        out["brains"] = ("no brain that can use tools is up (Claude limited, Copilot out) — "
                         "I can talk but not look anything up; I'll redo what you send when one is back")
    return out


async def vitals_loop() -> None:
    """Every VITALS_SECONDS: tell him once when something vital breaks, once when it is back.

    A problem must be seen on two checks in a row before he hears about it — one
    slow read is not an outage — and the first check after the laptop wakes is
    skipped, because everything is stale for a moment after a sleep."""
    from . import notify, wake
    started = time.time()
    await asyncio.sleep(180)               # bridges and watchers settle after startup
    prev: dict[str, str] = {}
    told: set[str] = set()
    while True:
        woke = await wake.sleep(VITALS_SECONDS)
        if woke:
            prev = {}
            continue
        try:
            cur = vitals(started=started)
        except Exception as exc:                               # noqa: BLE001
            from . import quiet
            quiet.note("health.vitals", exc)
            continue
        new = (set(cur) & set(prev)) - told
        if new:
            told |= new
            store.record_outcome("vitals", "broken", subject=",".join(sorted(new)),
                                 detail="; ".join(cur[k] for k in sorted(new))[:200])
            await notify.notify("⚠️ " + "\n".join(f"• {cur[k]}" for k in sorted(new)), "health")
        gone = told - set(cur)
        if gone:
            told -= gone
            store.record_outcome("vitals", "recovered", subject=",".join(sorted(gone)))
            await notify.notify("✅ Back to normal: " + ", ".join(sorted(gone)).replace("_", " "),
                                "health", urgency="ambient")
        prev = cur
