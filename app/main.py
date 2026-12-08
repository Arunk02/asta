"""Asta FastAPI server: WebSocket chat, REST for conversations/memory, graph hosting."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import time

import httpx
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelMessagesTypeAdapter,
    ModelRequest,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
)

from . import agent as agent_mod
from . import activity, asking, attention, briefing, capabilities, ci_watch, claude_cli, context_build, copilot_cli, daemon, delivery, diagnostics, digest, evolve, followup, frontdesk, health, instructions, jira, learn, llm_meter, logsetup, loop, mcp_loader, memory, msnotify, notify, offers, ops, outlook, policy, refresh, reminders, relevance, resume, quiet, router, quality, scorecard, selector_health, store, tasks, teams_bridge, teams_channel, telegram, tool_index, wa_bridge, wake, work_intent, workspace, workspace_tools

from .workworld import nightly as workworld_nightly

logsetup.apply()

UI_DIR = ROOT / "ui"

app = FastAPI(title="Asta")

AGENT = agent_mod.build_agent()
MCP_TOOLSETS: list = []
MCP_STATUS: list[dict] = []


# --- auth --------------------------------------------------------------------

def _token() -> str:
    return os.environ.get("ASTA_TOKEN", "")


def _token_ok(request: Request) -> bool:
    expected = _token()
    if not expected:
        return False
    auth = request.headers.get("authorization", "")
    supplied = auth.removeprefix("Bearer ").strip() if auth else (
        request.query_params.get("token") or request.cookies.get("asta_token") or ""
    )
    return secrets.compare_digest(supplied, expected)


def require_auth(request: Request) -> None:
    if not _token_ok(request):
        raise HTTPException(status_code=401, detail="Invalid or missing token")


@app.middleware("http")
async def _no_stale_ui(request: Request, call_next):
    """The UI shell must always revalidate — Chrome's heuristic caching otherwise
    serves week-old app.js after edits (no Cache-Control header = guess freshness)."""
    if request.url.path.startswith("/graph/") and not _token_ok(request):
        return JSONResponse({"detail": "Invalid or missing token"}, status_code=401)
    resp = await call_next(request)
    p = request.url.path
    if p == "/" or p.startswith("/ui"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


# --- lifecycle ---------------------------------------------------------------

@app.on_event("startup")
async def startup() -> None:
    global MCP_TOOLSETS, MCP_STATUS
    # The learners read the experience ledger; his reactions have been recorded
    # elsewhere since August. Seed it once so learning starts from that history.
    with contextlib.suppress(Exception):
        from . import ledger
        ledger.backfill_pushes()
    # This is the process that serves, so it is the one allowed to notice that
    # launchd is supervising a DIFFERENT one — see health.unsupervised.
    health.mark_serving()
    # Worker credentials a crashed leg never revoked (app/worker_auth.py).
    with contextlib.suppress(Exception):
        from . import worker_auth
        worker_auth.prune()
    store.init()
    memory.ensure_dirs()
    with contextlib.suppress(Exception):
        reset_sessions_if_tools_changed()
    # Voice mode starts OFF on every start; if it had been on, he hears so once.
    from . import voice_mode as _voice_mode
    if _voice_mode.startup():
        with contextlib.suppress(Exception):
            asyncio.create_task(notify.notify(
                "🔇 Asta restarted — voice and mic are off. ⌃⌥A for voice, ⌃⌥M for the mic.",
                "voice", urgency="direct", considered=True))
    daemon.start("voice_idle", _voice_mode.idle_loop)
    memory.reindex()
    # A question whose waiter died with the process can never be answered, and a
    # stale one would swallow Arun's next message as its answer.
    asking.expire_stale()
    MCP_TOOLSETS, MCP_STATUS = mcp_loader.load_toolsets()
    # Regenerate the Temporal playbook from the proxy's own ENV_MAP. Cheap — one
    # file read, one file write — and it means the table a brain reads can never
    # be older than the mapping the proxy actually uses. A playbook that drifts
    # sends a query to the wrong namespace, which returns nothing, which reads as
    # "no workflows" rather than as a wrong lookup.
    with quiet.swallow("startup.temporal_skill"):
        diagnostics.write_temporal_skill()
    asyncio.create_task(_probe_mcp())
    for name, ws in workspace.available_workspaces().items():
        # graph_pages() knows where this workspace keeps its context; the
        # directory name is per-workspace, so it must not be hardcoded here.
        pages = workspace.graph_pages(name)
        if pages:
            provider = workspace.provider_for(name)
            app.mount(
                f"/graph/{name}",
                StaticFiles(directory=provider.ctx / "graph"),
                name=f"graph-{name}",
            )
    # Every long-running loop goes through daemon.start, not create_task.
    #
    # `activity_watch_loop` died once with an OperationalError raised by the very
    # kv_get that guards the top of its body, and stayed dead for the rest of
    # that process — no retry, nothing in health, no way to tell from the outside
    # that Teams had stopped being watched at all. Supervision makes that
    # impossible for ALL of them rather than for the one that was caught.
    daemon.start("digest", _digest_loop)
    daemon.start("refresh", refresh.scheduler_loop)
    daemon.start("jira_watch", _jira_watch_loop)
    # Detects that the machine was suspended and pulls the watchers forward, so
    # the first scan after the lid opens happens then and not up to a poll
    # interval later. Started unconditionally — sleep is not a Teams feature.
    daemon.start("wake", wake.watch_loop)
    daemon.start("teams_watchdog", teams_bridge.watchdog_loop)
    if msnotify.enabled():
        daemon.start("msnotify", _msnotify_loop)
    if telegram.enabled():
        daemon.start("telegram", lambda: telegram.poll_loop(_telegram_turn))
    if teams_channel.enabled():
        daemon.start("teams_channel", lambda: teams_channel.poll_loop(_teams_channel_turn))
    if teams_bridge.enabled():
        # The voice model's cold start is 11.4 seconds; every later utterance is
        # 1.05. Paying it here means the first call of the day does not pay it in
        # front of whoever picked up. Fire-and-forget — a warm-up that fails must
        # never stop the server coming up, which is exactly what an unguarded
        # call did: `meetings` is not in main's import list, so this raised
        # NameError inside the startup handler and the whole server refused to
        # boot. The full suite was green throughout — nothing exercises startup.
        with contextlib.suppress(Exception):
            from . import meetings as _meetings
            _meetings.warm_the_voice()
        daemon.start("teams_session", teams_bridge.session_watch_loop)
        if teams_bridge.ACTIVITY_POLL_SECONDS > 0:
            daemon.start("teams_activity", teams_bridge.activity_watch_loop)
        # The Activity feed carries mentions, replies and invites — never an
        # ordinary message. So a 1:1, where every message is addressed to him by
        # definition, was invisible unless somebody @mentioned him inside his own
        # DM, and the second message of any conversation was invisible because
        # nobody tags twice. This reads the chat rail itself.
        from . import chat_watch as _chat_watch
        if _chat_watch.enabled():
            daemon.start("teams_chats", _chat_watch.watch_loop)
        # A ringing phone was invisible until it turned up afterwards as "Missed
        # call from …". This notices the ring and asks him whether to pick up.
        from . import incoming as _incoming
        if _incoming.enabled():
            daemon.start("teams_incoming", _incoming.watch_loop)
        # A selector that stopped matching returns nothing, which looks exactly
        # like "no new messages" — so the break hides until it fails in front of
        # somebody. Daily, supervised like every other loop.
        daemon.start("selector_health", selector_health.watch_loop)
        daemon.start("outlook", outlook.watch_loop)
        # Needs the calendar, so it only runs when the Teams/Outlook bridge is up.
        daemon.start("premeeting", briefing.premeeting_loop)
    daemon.start("reminders", reminders.loop)
    daemon.start("briefing", briefing.scheduler_loop)
    # Every brain's budget, measured every 5 minutes; one warning at 80%.
    from . import brains
    daemon.start("brains", brains.loop)
    daemon.start("health", health.loop)
    daemon.start("ci_watch", ci_watch.loop)
    daemon.start("resume_paused", tasks.resume_paused_loop)
    # Midday and evening: everything that was worth reading and not worth a buzz.
    daemon.start("notify_digest", digest.loop)
    # Nightly: look at yesterday, prove one small change against the bench, and
    # keep it only if it wins. Off unless ASTA_EVOLVE is on.
    daemon.start("evolve", evolve.loop)
    daemon.start("bench_guard", evolve.guard_loop)
    daemon.start("vitals", health.vitals_loop)
    daemon.start("redo", redo_loop)
    # Whatever was mid-flight when this process's predecessor stopped. Runs once,
    # here, because a fresh process is the only place that can tell an
    # interrupted task from a running one.
    daemon.once("recover-orphans", tasks.recover_orphans())
    daemon.once("recover-followups", _recover_followups())
    # Mutes he gave before standing rules existed, shown and enforced as rules.
    with contextlib.suppress(Exception):
        policy.adopt_legacy()
    # Notes whose words a rule kind can now hold become that rule (app/rulebook.py).
    with contextlib.suppress(Exception):
        from . import rulebook
        rulebook.adopt_notes()
    # Follows shipped work until the PR merges or closes. Without it a task
    # ended at "PR raised" and everything after — CI, review, the merge — landed
    # with nothing that knew which task it belonged to.
    daemon.start("pr_watch", tasks.pr_watch_loop)
    daemon.start("followup", followup.loop)
    # Setup workflows waiting on an approval or on his answer (app/graph/setup.py).
    from . import setup_flow
    daemon.start("setup_flows", setup_flow.loop)
    # "Delivery not confirmed" settled from the chat history, never by resending.
    from . import reconcile
    daemon.start("reconcile_delivery", reconcile.loop)
    # Task checkouts of finished work, and stale PR review copies, removed so
    # they stop piling up (29 and 1.3 GB in the workspace IntelliJ has open).
    daemon.start("checkout_sweep", tasks.checkout_sweeper)
    # Away mode's guard: low battery off the charger, or him back at the laptop,
    # puts normal sleep back (app/away.py).
    from . import away
    daemon.start("away_guard", away.guard_loop)
    # Every evening: what went wrong today, from Asta's own records (selfaudit.py).
    from . import selfaudit
    daemon.start("self_audit", selfaudit.daily_loop)
    # Quiet: snapshots yesterday's card after midnight, pushes nothing.
    daemon.start("scorecard", scorecard.loop)
    from . import journal
    daemon.start("journal", journal.loop)
    # The live test bench, at night, on quota that would otherwise expire. Off
    # until ASTA_BENCH_NIGHTLY=1; the loop itself decides whether tonight
    # qualifies (window, budget, and whether he was working).
    daemon.start("bench", workworld_nightly.loop)
    daemon.start("held_notify", notify.held_watch_loop)
    daemon.start("attention_sweep", attention.sweep_loop)
    daemon.start("delivery_chase", delivery.chase_loop)
    daemon.start("delivery_flush", delivery.flush_loop)
    daemon.start("learning", _learning_loop)
    # The WhatsApp bridge runs as its own launchd job when installed (so it, and
    # its "server down" alert, outlive a server crash); otherwise it is our child:
    # started with the server and restarted on crash.
    if wa_bridge.enabled():
        asyncio.create_task(wa_bridge.supervise())


@app.on_event("shutdown")
async def _shutdown() -> None:
    # Stop only the bridge WE started; a hand-started or launchd bridge is left
    # running. Without this, a restart would orphan the Node child and the next
    # start would find the port taken.
    await wa_bridge.stop()
    # The Teams browser is now kept alive between operations rather than launched
    # per call — which means it is Asta's to close. A restart would otherwise
    # leave an orphaned Chromium holding the profile, and the next start would
    # find it locked by a process nobody is watching.
    with contextlib.suppress(Exception):
        await teams_bridge.close_pool()


def _mcp_for_turn(conv_id: str, user_text: str) -> list:
    """The MCP servers this turn plausibly needs.

    Every server used to be attached to every turn — measured at 32 tools and
    ~6,205 tokens before Grafana could even be counted, which is more than the
    entire native tool surface after narrowing. A question about last night's
    Teams messages does not need twenty-six GitHub tools in its prompt.
    """
    wanted = tool_index.mcp_for(conv_id, user_text)
    if wanted is None:
        return MCP_TOOLSETS
    return [ts for ts in MCP_TOOLSETS
            if getattr(ts, "prefix", "") in wanted] if wanted else []


async def _probe_mcp() -> None:
    """Drop MCP servers that fail their handshake so one dead server can't stall chat."""
    global MCP_TOOLSETS
    healthy = []
    failed: dict[str, str] = {}
    for prefixed in MCP_TOOLSETS:
        toolset = prefixed
        while not hasattr(toolset, "list_tools") and hasattr(toolset, "wrapped"):
            toolset = toolset.wrapped
        deferred = toolset is not prefixed.wrapped
        entry = next((s for s in MCP_STATUS if s["name"] == toolset.id), None)
        try:
            async with asyncio.timeout(20):
                async with toolset:
                    tools = await toolset.list_tools()
            healthy.append(prefixed)
            if entry:
                entry["reason"] = f"{len(tools)} tools" + (" (deferred)" if deferred else "")
        except Exception as exc:
            why = _handshake_reason(exc)
            failed[toolset.id] = why
            if entry:
                entry["enabled"] = False
                entry["reason"] = f"handshake failed: {why}"
    MCP_TOOLSETS = healthy
    # Where health can see it. The reason used to live only in MCP_STATUS, in
    # this process's memory, and read "handshake failed: " — a TimeoutError has
    # no message — so a dead Atlassian login was invisible from every surface.
    store.kv_set("mcp_handshake_failed", json.dumps(failed))


def _handshake_reason(exc: BaseException) -> str:
    """The most specific non-empty reason an MCP handshake failed.

    An ExceptionGroup (anyio's task groups raise them) hides the real error one
    level down, and a TimeoutError stringifies to "" — the two ways this used to
    report nothing at all.
    """
    inner = exc
    while isinstance(inner, BaseExceptionGroup) and inner.exceptions:
        inner = inner.exceptions[0]
    text = str(inner).strip()
    if isinstance(inner, TimeoutError) and not text:
        text = "no answer within 20s"
    return f"{type(inner).__name__}: {text}"[:160] if text else type(inner).__name__


async def _digest_loop() -> None:
    """Every 10 min, turn idle conversations into episode digests (local model, free),
    then retire the CLI session that produced them."""
    while True:
        await asyncio.sleep(600)
        try:
            for conv in store.stale_undigested_conversations(idle_seconds=1800):
                await asyncio.to_thread(memory.write_episode, conv)
                rotate_sessions(conv["id"])
        except Exception:
            pass


async def _learning_loop() -> None:
    """Once a day, actually learn something — evolve recurring waste into skills
    and drop the ones the evidence says are not helping.

    Both halves already existed but only ever ran at the end of a background task,
    so a week of chat, CI investigations and corrections moved nothing. Hanging it
    off the clock instead means the archive improves on the days he never
    delegates anything, which is most of them.

    Quiet by design: it reports through the same ambient path as everything else
    that is not addressed to him, and says nothing at all on a day it changed
    nothing.
    """
    await asyncio.sleep(300)          # let startup settle before doing housekeeping
    while True:
        try:
            line = await learn.daily_pass()
            if line:
                await notify.notify(line, "learning", urgency="ambient")
        except Exception:
            pass
        await asyncio.sleep(86400)


def tool_schema_hash() -> str:
    """One hash of every tool's name, signature and description."""
    import hashlib
    import inspect
    from . import capabilities, mcp_server
    parts = []
    for cap in sorted(capabilities.registry().values(), key=lambda c: c.name):
        with contextlib.suppress(Exception):
            parts.append(f"{cap.name}{inspect.signature(cap.fn)}{mcp_server._describe(cap)}")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def reset_sessions_if_tools_changed() -> list[str]:
    """A deploy that changes a tool starts every chat session fresh, with a recap.

    A resumed CLI session keeps the tool schemas and descriptions it loaded
    earlier. 13 Nov: after `files` was added to prepare_to_send, the running
    session insisted the parameter did not exist. Returns the conversations reset."""
    now = tool_schema_hash()
    before = store.kv_get("tool_schema_hash") or ""
    store.kv_set("tool_schema_hash", now)
    if not before or before == now:
        return []
    reset = []
    live = {key.split(":", 1)[1] for pat in ("claude_session:%", "copilot_session:%")
            for key, sid in store.kv_like(pat).items() if (sid or "").strip()}
    for cid in sorted(live):
        if cid:
            rotate_sessions(cid)
            store.kv_set(f"session_recap:{cid}", "1")
            reset.append(cid)
    store.record_outcome("session", "tools changed", detail=f"reset {len(reset)} chat session(s)")
    return reset


def rotate_sessions(conv_id: str) -> list[str]:
    """Drop the CLI sessions behind a conversation so the next message starts clean.

    Safe precisely here: the digest has just extracted the durable knowledge into
    memory/episodes, and recall_block() resurfaces it on any later turn — so the
    raw session holds nothing worth its context cost. Without this, WhatsApp and
    Telegram (one permanent conversation each) accumulated every message ever
    sent into a single, ever-growing session.
    """
    tool_index.forget(conv_id)
    forget_cases_told(conv_id)
    dropped = []
    for key in (f"copilot_session:{conv_id}", f"claude_session:{conv_id}"):
        if (store.kv_get(key) or "").strip():
            store.kv_set(key, "")
            dropped.append(key.split(":")[0])
    return dropped


def session_max_tokens(channel: str = "") -> int:
    """Context, in tokens of ONE model call, past which a chat session is retired.
    0 disables. Voice shares the long-running phone conversation but needs a
    shorter session so its first spoken answer does not wait on old context."""
    try:
        cap = int(os.environ.get("ASTA_SESSION_MAX_TOKENS", "70000") or 0)
    except ValueError:
        cap = 70000
    return min(cap, 24000) if cap and channel == "voice" else cap


#: How far a session may grow past its own first call before it is retired.
#: The cap alone assumed every fresh session starts well under it. 12 Nov: the
#: full tool set (asta PR 250) put a FRESH chat at ~85k, over the 70k cap, so
#: every turn retired its session — a recap instead of the conversation, and
#: ~20k of prompt rewritten to the cache each turn.
SESSION_GROWTH_TOKENS = 30_000


def has_session(conv_id: str) -> bool:
    """Whether the next call resumes a CLI session, or starts a new one."""
    return any((store.kv_get(f"{k}:{conv_id}") or "").strip()
               for k in ("copilot_session", "claude_session"))


def session_limit(conv_id: str, context: int, cap: int, fresh: bool) -> int:
    """The context past which THIS session is retired.

    Measured from where the session started: a fresh session's first call is
    its floor, and it is retired once it has grown SESSION_GROWTH_TOKENS past
    that or past the cap, whichever is later — never for being its own size.
    Twice the cap is the hard ceiling, so one ballooned first call is still
    retired."""
    if fresh:
        store.kv_set(f"session_floor:{conv_id}", str(int(context)))
    try:
        floor = int(store.kv_get(f"session_floor:{conv_id}") or 0)
    except ValueError:
        floor = 0
    return min(max(cap, floor + SESSION_GROWTH_TOKENS), 2 * cap)


def retire_session_for_size(conv: dict, context: int) -> list[str]:
    """Drop this conversation's CLI sessions because ONE call grew past the cap.

    The idle digest (`_digest_loop`) only ever retires a thread that has been
    quiet for thirty minutes, and the WhatsApp conversation is never quiet for
    thirty minutes — so it was digested once, in August, and its session then
    grew unchecked: 232k tokens per call by 11 September, a 48-second wait for
    the first word, and most of the "session limit" failures, since every call
    re-read the lot against the five-hour window.

    Two things, in this order. Synchronously: the session keys go, so the very
    next message starts fresh, and a flag asks `_switch_recap` to hand that
    fresh session the last few messages — the thread continues, it does not
    restart. In the background: the digest, so what mattered lands in memory
    the same way the idle path has always done it.
    """
    cid = conv["id"]
    dropped = rotate_sessions(cid)
    store.kv_set(f"session_recap:{cid}", "1")
    store.record_outcome("session", "rotated", subject=cid,
                         detail=f"context={context} dropped={','.join(dropped) or 'none'}")
    daemon.once(f"digest:{cid}", asyncio.to_thread(memory.write_episode, conv))
    return dropped


_HOLD_ON = re.compile(
    r"^\s*(?:pls\s+|please\s+)?(?:don'?t|do\s+not|stop|never)\s+(?:send(?:ing)?|reply(?:ing)?|messag(?:e|ing))"
    r"\s+(?:any\s+)?(?:message|messages|msgs?|replies|anything|any\s*thing)?\s*"
    r"(?:to\s+(?:any\s*one|anybody|everyone|people|others|colleagues))?\s*"
    r"(?:for\s+now|until\s+i\s+say)?\s*[.!]*\s*$", re.I)
_HOLD_OFF = re.compile(
    r"^\s*(?:ok\s+|okay\s+)?(?:you\s+can\s+(?:start\s+)?send(?:ing)?\s+(?:again|messages\s+again|now)|"
    r"resume\s+send(?:ing)?|start\s+send(?:ing)?\s+again|unpause\s+(?:messages|sending))\s*[.!]*\s*$",
    re.I)


def _hold_command(text: str) -> bool | None:
    """True = hold all of Asta's own sends, False = lift the hold, None = neither."""
    if _HOLD_ON.match(text or ""):
        return True
    if _HOLD_OFF.match(text or ""):
        return False
    return None


# Phone channels have no "new chat" button, so this is the way to get a clean slate.
_FRESH_START = re.compile(
    r"^\s*(new chat|fresh start|start over|reset( chat| context)?|clear context|forget (all|everything))\s*[.!]*\s*$",
    re.I)


async def _jira_watch_loop() -> None:
    """Every 5 min, poll Jira for changes on the watch JQL and notify."""
    while True:
        await asyncio.sleep(300)
        try:
            for line in await jira.check_for_changes():
                await notify.notify(line, "jira")
        except Exception:
            pass


async def _msnotify_loop() -> None:
    """Poll macOS Notification Center for Teams/Outlook mentions (TEAMS_WATCHER=1)."""
    while True:
        await asyncio.sleep(msnotify.POLL_SECONDS)
        try:
            for line in await asyncio.to_thread(msnotify.check):
                await notify.notify(f"You were mentioned: {line}", "mention")
        except Exception:
            pass


# --- REST API ----------------------------------------------------------------

@app.get("/api/status", dependencies=[Depends(require_auth)])
def api_status():
    return {
        "name": agent_mod.assistant_name(),
        "models": agent_mod.model_registry(),
        "preferred_model": _preferred_model() or agent_mod.default_chat_model(),
        "mcp": MCP_STATUS,
        "workspaces": workspace_tools.available_workspaces(),
        "usage": store.usage_summary(),
        "memories": len(memory.list_memories()),
        "teams_watcher": msnotify.status(),
        "telegram": telegram.status(),
        "teams_channel": teams_channel.status(),
        "teams_bridge": teams_bridge.status(),
        "wa_bridge": wa_bridge.status(),
        "ci_watch": ci_watch.status(),
        "daemons": daemon.status(),
        "wake": wake.status(),
        "reminders_pending": len(store.list_reminders()),
        "health_problems": json.loads(store.kv_get("health_problems") or "[]"),
    }


@app.get("/api/conversations", dependencies=[Depends(require_auth)])
def api_conversations():
    return store.list_conversations()


@app.get("/api/conversations/{conv_id}/messages", dependencies=[Depends(require_auth)])
def api_messages(conv_id: str):
    if not store.get_conversation(conv_id):
        raise HTTPException(404)
    return store.list_ui_messages(conv_id)


@app.delete("/api/conversations/{conv_id}", dependencies=[Depends(require_auth)])
def api_delete_conversation(conv_id: str):
    store.delete_conversation(conv_id)
    return {"ok": True}


@app.get("/api/memory", dependencies=[Depends(require_auth)])
def api_memory():
    return {"index": memory.index_text(), "items": memory.list_memories()}


@app.get("/api/memory/file", dependencies=[Depends(require_auth)])
def api_memory_file(path: str):
    text = memory.read_memory_file(path)
    if text is None:
        raise HTTPException(404)
    return {"path": path, "content": text}


# These four capabilities had no endpoint, so a CLI brain (copilot/claude) could
# not reach them — "remember this" silently did nothing there while the API/local
# brains could. Giving them HTTP closes that parity gap: every brain now has the
# same reachable capability set. Each delegates to the SAME agent function the
# in-process tool calls, so there is one behaviour, not two.

@app.post("/api/memory", dependencies=[Depends(require_auth)])
def api_remember(body: dict):
    title = (body or {}).get("title", "").strip()
    fact = (body or {}).get("fact", "").strip()
    if not title or not fact:
        raise HTTPException(400, "title and fact are required")
    return {"result": agent_mod.remember(title, fact, (body or {}).get("kind", "fact"),
                                         workspace=str(body.get('workspace') or ''),
                                         source=str(body.get('source') or ''),
                                         distinct=bool(body.get('distinct')))}


@app.post("/api/memory/correct", dependencies=[Depends(require_auth)])
def api_correct_memory(body: dict):
    body = body or {}
    return {"result": agent_mod.correct_memory(
        str(body.get("path") or ""), str(body.get("title") or ""), str(body.get("fact") or ""),
        why=str(body.get("why") or ""), workspace=str(body.get("workspace") or ""),
        source=str(body.get("source") or ""))}


@app.post("/api/memory/forget", dependencies=[Depends(require_auth)])
def api_forget_memory(body: dict):
    body = body or {}
    return {"result": agent_mod.forget_memory(str(body.get("path") or ""),
                                               purge=bool(body.get("purge")))}


@app.get("/api/memory/search", dependencies=[Depends(require_auth)])
def api_search_memory(q: str, workspace: str = ""):
    if not q.strip():
        raise HTTPException(400, "q is required")
    return {"result": agent_mod.search_memory(q, workspace=workspace)}


@app.get("/api/skills/{name}", dependencies=[Depends(require_auth)])
def api_load_skill(name: str):
    return {"result": agent_mod.load_skill(name)}


@app.get("/api/workspaces/{name}/services", dependencies=[Depends(require_auth)])
def api_list_services(name: str):
    return {"result": agent_mod.list_services(name)}


@app.post("/api/_invoke")
async def api_invoke(body: dict, request: Request):
    """Run one capability BY NAME, in this (the live server) process.

    This is the seam that lets a CLI brain use native MCP tool calls instead of
    curling the API: Asta's MCP server forwards each tool call here, so the
    function runs where the server's in-process state lives. That is the whole
    point — `delegate_task` spawns its worker on THIS event loop, and `ask_user`
    waits on a future THIS process will resolve. Run the same functions in the MCP
    subprocess and both silently break (the worker dies with the subprocess, the
    answer never reaches the orphaned future).

    Owner credentials keep the normal capability path. Worker credentials are
    accepted only here, with server-bound identity and an explicit read-tool
    allowlist; they cannot use the owner's other API routes.
    """
    import inspect
    from . import worker_auth
    if not _token_ok(request):
        supplied = request.headers.get('authorization', '').removeprefix('Bearer ').strip()
        try:
            scope = worker_auth.authenticate(supplied)
        except worker_auth.Refused as exc:
            raise HTTPException(401, str(exc)) from None
        try:
            body = worker_auth.authorize(scope, body)
        except worker_auth.Refused as exc:
            raise HTTPException(403, str(exc)) from None
    name = (body or {}).get("tool", "")
    args = (body or {}).get("args") or {}
    cap = capabilities.get(name)
    if cap is None or cap.fn is None:
        raise HTTPException(404, f"no capability '{name}'")
    if not isinstance(args, dict):
        raise HTTPException(400, "args must be an object")
    # The turn's conversation, carried across the MCP hop. Without it every
    # capability that reads `tasks.current_conversation()` — prepare_to_send,
    # continue_working — fails here and only here, because a fresh HTTP request
    # has none of the chat path's ContextVars. Bound rather than defaulted: a
    # guessed conversation would stage a draft into the wrong chat, which is
    # worse than refusing.
    #
    # Bound for THIS call only. Letting it persist is worse than not binding at
    # all: the next invocation that arrives without a conv_id would inherit a
    # stale conversation and stage a draft into the wrong chat — silently, and
    # looking exactly like success. The suite caught it as an unrelated call test
    # failing only in a full run, which is what a leaked ContextVar looks like.
    conv_id = (body or {}).get("conv_id") or ""
    token = tasks.bind_conversation(conv_id) if conv_id else None
    from_task = capabilities.FROM_TASK.set(str((body or {}).get("task_id") or ""))
    read_only = capabilities.READ_ONLY_TURN.set(bool((body or {}).get("read_only")))
    origin_id = (body or {}).get("message_id")
    origin = store.user_message_by_id(conv_id, origin_id) if conv_id and isinstance(origin_id, int) else None
    if origin_id is not None and origin is None:
        if token is not None:
            tasks.unbind_conversation(token)
        capabilities.FROM_TASK.reset(from_task)
        capabilities.READ_ONLY_TURN.reset(read_only)
        raise HTTPException(400, "message_id does not belong to this conversation")
    turn_text = capabilities.TURN_TEXT.set(origin or "")
    mcp_turn = capabilities.MCP_TURN.set(True)
    try:
        if capabilities.READ_ONLY_TURN.get() and name not in capabilities.SIDE_READS | {'load_skill'}:
            raise HTTPException(403, f"{name} is unavailable in a read-only turn")
        result = cap.fn(**args)
        if inspect.isawaitable(result):
            result = await result
    except TypeError as exc:
        raise HTTPException(400, f"bad arguments for {name}: {exc}")
    except ValueError as exc:
        # A capability refusing its arguments is not a server fault — it is an
        # answer, and the brain on the other end can act on it. Unhandled, it
        # became a 500 and an ASGI traceback, and the model saw a dead tool
        # rather than "Unknown workspace 'email'. Registered: booking".
        #
        # Newly reachable because task runs now carry Asta's MCP server: before
        # that, a task had no capabilities to mis-call. The first one fired
        # eleven minutes after the restart that shipped it.
        raise HTTPException(400, f"{name}: {exc}")
    except HTTPException:
        raise
    except Exception as exc:                                    # noqa: BLE001
        # Anything else a capability throws — a Playwright element gone from the
        # DOM, an HTTP error from Jira — is a tool that failed, and the brain on
        # the other end needs to hear WHICH tool and WHY in one line. Unhandled it
        # was a bare 500 with an ASGI traceback in the log (43 of them in the last
        # 20k lines) and "failed (500): Internal Server Error" in the model's
        # context. Recorded, so the scorecard counts failing tools.
        why = f"{type(exc).__name__}: {exc}".strip()[:300]
        store.record_outcome("capability", "failed", subject=name, detail=why)
        logging.getLogger("asta.invoke").warning("capability %s failed — %s", name, why)
        raise HTTPException(502, f"{name} failed — {why}")
    finally:
        if token is not None:
            tasks.unbind_conversation(token)
        capabilities.FROM_TASK.reset(from_task)
        capabilities.READ_ONLY_TURN.reset(read_only)
        capabilities.TURN_TEXT.reset(turn_text)
        capabilities.MCP_TURN.reset(mcp_turn)
    return {"result": result}


@app.get("/api/graphs/{workspace}", dependencies=[Depends(require_auth)])
def api_graphs(workspace: str):
    return workspace_tools.graph_pages(workspace)


# --- workspaces --------------------------------------------------------------
# Registry-backed, so adding a codebase is a UI action rather than a code edit.
# The project context these produce stays on this machine, inside the user's own
# repos — Asta only records where to look.

@app.get("/api/workspaces", dependencies=[Depends(require_auth)])
def api_workspaces():
    return workspace.available_workspaces()


@app.post("/api/workspaces/detect", dependencies=[Depends(require_auth)])
async def api_workspaces_detect(request: Request):
    body = await request.json()
    info = workspace.detect((body.get("path") or "").strip())
    if not info["ok"]:
        raise HTTPException(400, info["error"])
    return info


@app.post("/api/workspaces", dependencies=[Depends(require_auth)])
async def api_workspaces_add(request: Request):
    body = await request.json()
    try:
        ws = workspace.add(
            (body.get("name") or "").strip(),
            (body.get("root") or "").strip(),
            repos=[r for r in (body.get("repos") or []) if r],
            jira_projects=[j for j in (body.get("jira_projects") or []) if j],
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"name": ws.name, "status": workspace.available_workspaces().get(ws.name, {})}


@app.delete("/api/workspaces/{name}", dependencies=[Depends(require_auth)])
def api_workspaces_remove(name: str):
    if not workspace.remove(name):
        raise HTTPException(404, f"No workspace '{name}'")
    return {"removed": name}


@app.post("/api/workspaces/{name}/provision", dependencies=[Depends(require_auth)])
async def api_workspaces_provision(name: str):
    """Regenerate the derived indexes only. Cheap and deterministic."""
    try:
        return {"report": await workspace.provision(name)}
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@app.get("/api/workspaces/{name}/context-plan", dependencies=[Depends(require_auth)])
def api_context_plan(name: str):
    """What a context build would do. The UI shows this before spending."""
    plan = context_build.plan(name)
    if not plan["ok"]:
        raise HTTPException(404, plan["error"])
    plan["in_progress"] = context_build.in_progress(name)
    return plan


@app.post("/api/workspaces/{name}/build-context", dependencies=[Depends(require_auth)])
async def api_build_context(name: str, request: Request):
    """Run the expensive pass that CREATES project context. Explicit by design:
    it reads whole repositories on a code executor and costs real tokens, so it
    is never a side effect of registering a workspace."""
    body = {}
    with contextlib.suppress(Exception):
        body = await request.json()
    if context_build.in_progress(name):
        raise HTTPException(409, "A context build is already running for this workspace.")
    plan = context_build.plan(name)
    if not plan["ok"]:
        raise HTTPException(404, plan["error"])
    repos = [r for r in (body.get("repos") or []) if r] or None
    # Long job: run detached and notify, so the HTTP call does not hang.
    asyncio.create_task(context_build.build(name, repos, body.get("executor", "")))
    return {"started": True, "workspace": name,
            "repos": repos or plan["repos_to_build"],
            "note": "Running in the background; you will be notified when it finishes."}


@app.get("/api/workspaces/{name}/resolve", dependencies=[Depends(require_auth)])
async def api_workspace_resolve(name: str, q: str):
    """The resolver, over HTTP — the CLI brains reach the same capability the
    chat agent has, instead of being told to grep a repo."""
    try:
        return {"workspace": name, "question": q,
                "context": await workspace.resolve_context(name, q)}
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@app.get("/api/workspaces/{name}/file", dependencies=[Depends(require_auth)])
def api_workspace_file(name: str, path: str, start_line: int = 1, end_line: int = 0):
    try:
        return {"workspace": name, "path": path,
                "content": workspace.read_workspace_file(name, path, start_line, end_line)}
    except ValueError as exc:
        raise HTTPException(404, str(exc))


# --- ask_user ----------------------------------------------------------------

@app.get("/api/ask", dependencies=[Depends(require_auth)])
def api_open_questions():
    return asking.open_questions()


@app.post("/api/ask", dependencies=[Depends(require_auth)])
async def api_ask(request: Request):
    """Put one question to Arun and BLOCK until he answers.

    Long-poll on purpose: the caller is a worker that needs the answer to carry
    on, and the alternative — stopping the pipeline and restarting it later —
    is what this exists to avoid.
    """
    b = await request.json()
    question = (b.get("question") or "").strip()
    if not question:
        raise HTTPException(400, "question is required")
    timeout = float(b.get("timeout") or asking.DEFAULT_TIMEOUT)
    answer = await asking.ask(question, b.get("source", "cli"),
                              min(timeout, asking.DEFAULT_TIMEOUT))
    return {"answer": answer, "answered": answer != asking.NO_ANSWER}


@app.post("/api/ask/{qid}/answer", dependencies=[Depends(require_auth)])
async def api_answer(qid: int, request: Request):
    b = await request.json()
    if not asking.answer(qid, (b.get("text") or "").strip()):
        raise HTTPException(404, f"no open question #{qid}")
    return {"ok": True}


# The loop signals, reachable by a CLI brain over HTTP as well as by the
# in-process tools. A CLI brain runs in its own subprocess with no turn context,
# so it passes conv_id explicitly; the in-process tool reads it from the turn.
@app.post("/api/loop/continue", dependencies=[Depends(require_auth)])
async def api_loop_continue(request: Request):
    b = await request.json()
    cid = b.get("conv_id") or tasks.current_conversation()
    if not cid:
        raise HTTPException(400, "no conversation to continue")
    loop.set_continue(cid, (b.get("next_step") or "").strip())
    return {"ok": True}


@app.post("/api/loop/prepare-send", dependencies=[Depends(require_auth)])
async def api_loop_prepare_send(request: Request):
    b = await request.json()
    cid = b.get("conv_id") or tasks.current_conversation()
    if not cid:
        raise HTTPException(400, "no conversation")
    if (b.get("channel") or "").strip().lower() == "jira":
        raise HTTPException(400, "Jira is not a send channel; use the recorded "
                            "jira_comment or jira_transition operation instead")
    loop.set_pending_send(cid, b.get("what") or "", b.get("to") or "",
                          b.get("channel") or "chat", to_group=bool(b.get("to_group")))
    return {"ok": True}


@app.get("/api/missions", dependencies=[Depends(require_auth)])
def api_missions():
    """Legacy mission history, read-only.

    Missions were the first of two engines that both did plan → approve →
    implement → verify → ship. Background tasks are now the only engine; these
    rows are kept so old work stays visible, but nothing new is created here.
    """
    return store.list_missions()


@app.get("/api/missions/{mission_id}", dependencies=[Depends(require_auth)])
def api_mission(mission_id: int):
    m = store.get_mission(mission_id)
    if not m:
        raise HTTPException(404)
    return m


@app.get("/api/activity", dependencies=[Depends(require_auth)])
def api_activity():
    """Live picture of what Asta is doing. Plain HTTP, so it answers even while
    the WebSocket is busy with a long turn."""
    return {**activity.snapshot(), "summary": activity.summary()}


@app.get("/api/presence", dependencies=[Depends(require_auth)])
async def api_presence():
    from . import presence
    return await presence.state()


@app.get("/api/voice/status", dependencies=[Depends(require_auth)])
async def api_voice_status():
    from . import voice
    return await voice.status()


@app.post("/api/voice/tts", dependencies=[Depends(require_auth)])
async def api_voice_tts(body: dict):
    """Text → speech via the local Voicebox. 503 tells the UI to use browser voice."""
    from . import voice
    text = (body or {}).get("text", "").strip()
    if not text:
        raise HTTPException(400, "text is required")
    try:
        audio = await voice.speak(text, profile=(body or {}).get("profile", ""),
                                  engine=(body or {}).get("engine", ""))
    except Exception as e:
        raise HTTPException(503, str(e))
    return Response(content=audio, media_type="audio/wav")


@app.post("/api/voice/stt", dependencies=[Depends(require_auth)])
async def api_voice_stt(file: UploadFile = File(...)):
    """Recorded clip → text via local Whisper."""
    from . import voice
    try:
        return {"text": await voice.transcribe(await file.read(),
                                               filename=file.filename or "speech.webm")}
    except Exception as e:
        raise HTTPException(503, str(e))


@app.get("/api/jira/search", dependencies=[Depends(require_auth)])
async def api_jira_search(jql: str, limit: int = 15):
    try:
        return await jira.search(jql, limit=limit)
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPStatusError as e:
        raise HTTPException(e.response.status_code, f"Jira: {e.response.status_code} for {e.request.url.path}")


@app.get("/api/jira/issue/{key}", dependencies=[Depends(require_auth)])
async def api_jira_issue(key: str, comments: int = jira.COMMENT_LIMIT):
    try:
        return await jira.get_issue(key, comment_limit=max(1, comments))
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPStatusError as e:
        raise HTTPException(e.response.status_code, f"Jira: {e.response.status_code} for {e.request.url.path}")


@app.post("/api/jira/issue/{key}/comment", dependencies=[Depends(require_auth)])
async def api_jira_comment(key: str, request: Request):
    """Stage a comment for Arun's yes. Deliberately the SAME function the chat tool
    calls: a CLI brain reaching this by curl must not get a write path that the
    in-process brain doesn't have. One policy, or the rule only holds where
    someone remembered to write it."""
    b = await request.json()
    if not b.get("text"):
        raise HTTPException(400, "text is required")
    before = offers.pending()
    return _staged(await agent_mod.jira_comment(key, b["text"]), before)


@app.get("/api/jira/issue/{key}/transitions", dependencies=[Depends(require_auth)])
async def api_jira_transitions(key: str):
    try:
        return {"key": key, "transitions": await jira.list_transitions(key)}
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPStatusError as e:
        raise HTTPException(e.response.status_code, f"Jira: {e.response.status_code} for {e.request.url.path}")


@app.post("/api/jira/issue/{key}/transition", dependencies=[Depends(require_auth)])
async def api_jira_transition(key: str, request: Request):
    """Stage a status change for Arun's yes — same function as the chat tool."""
    b = await request.json()
    if not b.get("status"):
        raise HTTPException(400, "status is required")
    before = offers.pending()
    return _staged(await agent_mod.jira_transition(key, b["status"]), before)


@app.get("/api/jira/sprint", dependencies=[Depends(require_auth)])
async def api_jira_sprint(limit: int = 30):
    try:
        return {"issues": await jira.current_sprint(limit)}
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPStatusError as e:
        raise HTTPException(e.response.status_code, f"Jira: {e.response.status_code} for {e.request.url.path}")


@app.post("/api/pr-review", dependencies=[Depends(require_auth)])
async def api_pr_review(request: Request):
    """Stage a review on a PR for Arun's yes. Never posts."""
    b = await request.json()
    if not b.get("pr") or not b.get("action"):
        raise HTTPException(400, "pr and action are required")
    before = offers.pending()
    return _staged(await agent_mod.pr_review_post(
        str(b["pr"]), b["action"], b.get("body", ""),
        b.get("workspace", ""), b.get("repo", "")), before)


@app.post("/api/pr-merge", dependencies=[Depends(require_auth)])
async def api_pr_merge(request: Request):
    """Stage a merge for Arun's yes. Never merges.

    This endpoint is named in the `merge_pr` capability, which is how every CLI
    brain is taught to reach it — and it did not exist, so the instruction was a
    404 the brain would have had to work around. A capability that names an
    endpoint must have one.
    """
    b = await request.json()
    if not b.get("pr"):
        raise HTTPException(400, "pr is required")
    before = offers.pending()
    return _staged(await agent_mod.merge_pr(
        str(b["pr"]), b.get("workspace", ""), b.get("repo", ""),
        b.get("method", "squash")), before)


@app.get("/api/teams/search", dependencies=[Depends(require_auth)])
async def api_teams_search(q: str = "", limit: int = 12):
    """Search what Asta has ALREADY read of Teams — its own record, not all of Teams."""
    if not q.strip():
        raise HTTPException(400, "q is required")
    return {"result": agent_mod.teams_search(q, limit)}


@app.post("/api/debug-stack", dependencies=[Depends(require_auth)])
async def api_debug_stack():
    """Are the debugging tools usable — certs, reachability. Read-only."""
    from . import diagnostics
    out = await diagnostics.run()
    return {"report": diagnostics.report(out), "unusable": out["unusable"]}


@app.post("/api/teams/selector-check", dependencies=[Depends(require_auth)])
async def api_selector_check():
    """Check the critical Teams selectors against the live DOM. Read-only."""
    return {"report": await selector_health.check_and_report()}


@app.post("/api/model-tier", dependencies=[Depends(require_auth)])
async def api_model_tier(request: Request):
    """Pick which model of a brain answers — the UI half of "use opus".

    Refuses a tier the brain does not declare rather than passing it through: an
    unknown --model reaches the CLI as an argument error mid-turn, which reads to
    him as the brain being broken.
    """
    b = await request.json() if await request.body() else {}
    brain = agent_mod.normalize_model(str(b.get("brain") or ""))
    tier = str(b.get("tier") or "").strip()
    offered = agent_mod.tier_options(brain)
    if not offered:
        raise HTTPException(400, f"{brain or 'that brain'} has no model choice")
    if tier and tier not in offered:
        raise HTTPException(400, f"{brain} offers {', '.join(offered)}")
    agent_mod.set_tier(brain, tier)
    return {"brain": brain, "tier": agent_mod.tier_of(brain)}


@app.post("/api/model-preference", dependencies=[Depends(require_auth)])
async def api_model_preference(request: Request):
    """The web picker changes the same brain used by chat and voice."""
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Expected a model selection")
    model = str(body.get("model") or "")
    info = agent_mod.model_registry().get(model)
    if not info or not info["available"]:
        raise HTTPException(400, "Select an available model")
    store.kv_set(_MODEL_PREFERENCE_KEY, model)
    moved_to = {"copilot": "copilot", "claude_cli": "claude"}.get(model)
    if moved_to:
        await tasks.use_brain(moved_to)
    return {"model": model}


@app.post("/api/evals", dependencies=[Depends(require_auth)])
async def api_evals(request: Request):
    """Score answers about a workspace against grounded cases. Costs brain calls."""
    from . import evals
    b = await request.json() if await request.body() else {}
    out = await evals.run(b.get("workspace") or "booking")
    return {"report": evals.report(out), "rate": out["rate"],
            "passed": out["passed"], "total": out["total"]}


def _staged(message: str, before) -> dict:
    """Report whether something is REALLY waiting on Arun, not that we tried.

    These endpoints used to hardcode staged:true and put the outcome in the
    message — so a refusal ("time must be YYYY-MM-DD HH:MM, got 'thursday'") came
    back flagged as staged. A brain resolves that contradiction by believing the
    flag, tells Arun an invite is waiting for his yes, and there is nothing there.
    The flag is derived from the offer actually changing.
    """
    now = offers.pending()
    return {"staged": now is not None and (before is None or now.id != before.id),
            "message": message}


@app.post("/api/propose-next", dependencies=[Depends(require_auth)])
async def api_propose_next(request: Request):
    """A CLI brain offering Arun its next step — the same offer the chat tool makes."""
    b = await request.json()
    if not (b.get("next_step") or "").strip():
        raise HTTPException(400, "next_step is required")
    before = offers.pending()
    message = agent_mod.propose_next(b["next_step"], b.get("why", ""))
    return {"offered": _staged(message, before)["staged"], "message": message}


@app.get("/api/teams/unread", dependencies=[Depends(require_auth)])
async def api_teams_unread(debug: bool = False):
    return {"message": await agent_mod.teams_unread(debug=debug)}


@app.get("/api/teams/presence", dependencies=[Depends(require_auth)])
async def api_teams_presence():
    return {"message": await agent_mod.teams_status()}


@app.post("/api/teams/presence", dependencies=[Depends(require_auth)])
async def api_set_teams_presence(request: Request):
    b = await request.json()
    if not b.get("status"):
        raise HTTPException(400, "status is required")
    return {"message": await agent_mod.teams_status(b["status"])}


@app.post("/api/meetings", dependencies=[Depends(require_auth)])
async def api_create_meeting(request: Request):
    """Stage a meeting invite for Arun's yes. Never sends."""
    b = await request.json()
    if not b.get("subject") or not b.get("when"):
        raise HTTPException(400, "subject and when are required")
    before = offers.pending()
    return _staged(await agent_mod.create_meeting(
        b["subject"], b["when"], int(b.get("minutes", 30)),
        b.get("attendees", ""), b.get("agenda", "")), before)


@app.post("/api/leave", dependencies=[Depends(require_auth)])
async def api_request_leave(request: Request):
    """Stage an all-day leave invite for Arun's yes. Never sends."""
    b = await request.json()
    if not b.get("start_date"):
        raise HTTPException(400, "start_date is required")
    before = offers.pending()
    return _staged(await agent_mod.request_leave(
        b["start_date"], b.get("end_date", ""), b.get("reason", ""), b.get("to", "")), before)


@app.post("/api/meetings/join", dependencies=[Depends(require_auth)])
async def api_join_meeting(request: Request):
    b = await request.json()
    # Either a link he pasted or a meeting he named. The named form is the one
    # that was missing: `join()` always needed a URL and nothing produced one.
    if b.get("which"):
        return {"message": await agent_mod.join_meeting_by_name(b["which"])}
    if not b.get("join_url"):
        raise HTTPException(400, "join_url or which is required")
    return {"message": await agent_mod.join_meeting(b["join_url"], b.get("title", ""))}


@app.post("/api/meetings/leave", dependencies=[Depends(require_auth)])
async def api_leave_meeting():
    return {"message": await agent_mod.leave_meeting()}


@app.get("/api/meetings/notes", dependencies=[Depends(require_auth)])
async def api_meeting_notes():
    """Captions captured from the call Asta sat in on — same function the chat tool
    calls, so a CLI brain gets the identical transcript and the identical caveats."""
    return {"notes": await agent_mod.meeting_notes()}


@app.post("/api/meetings/say", dependencies=[Depends(require_auth)])
async def api_say_in_call(request: Request):
    b = await request.json()
    if not b.get("text"):
        raise HTTPException(400, "text is required")
    return {"message": await agent_mod.say_in_call(b["text"])}


@app.post("/api/voice/check", dependencies=[Depends(require_auth)])
async def api_voice_check():
    return {"message": await agent_mod.voice_check()}


@app.post("/api/calls/answer", dependencies=[Depends(require_auth)])
async def api_answer_call(request: Request):
    """Pick up the ringing call. Only ever called after Arun said yes."""
    b = {}
    with contextlib.suppress(Exception):
        b = await request.json()
    return {"message": await agent_mod.answer_call(speak=bool((b or {}).get("speak")))}


@app.post("/api/meetings/discuss", dependencies=[Depends(require_auth)])
async def api_discuss_in_call(request: Request):
    """Ring someone and actually talk with them.

    Exposed over HTTP for the same reason every other capability is: a CLI brain
    reaches Asta this way, and a capability only chat can use is a capability most
    of his traffic cannot.
    """
    b = await request.json()
    if not b.get("who") or not b.get("topic"):
        raise HTTPException(400, "who and topic are required")
    return {"message": await agent_mod.discuss_in_call(
        b["who"], b["topic"], b.get("workspace", ""),
        minutes=float(b.get("minutes") or 0), agenda=b.get("agenda", ""),
        languages=b.get("languages", ""), voice_name=b.get("voice", ""))}


@app.post("/api/ci/watch", dependencies=[Depends(require_auth)])
async def api_ci_watch(request: Request):
    b = await request.json()
    if not b.get("what"):
        raise HTTPException(400, "what is required")
    return {"message": agent_mod.watch_ci(b["what"], b.get("repo", ""))}


@app.get("/api/tasks", dependencies=[Depends(require_auth)])
def api_tasks():
    return store.list_tasks()


@app.get("/api/token-audit", dependencies=[Depends(require_auth)])
def api_token_audit(hours: float = 24, task: int = 0):
    from . import token_audit
    if task:
        rep = token_audit.audit_task(task)
        if not rep:
            raise HTTPException(404, f"no worker session found for task #{task}")
        return rep
    return {**token_audit.audit_recent(hours), "trend": token_audit.trend_series()}


@app.get("/api/usage/week", dependencies=[Depends(require_auth)])
def api_usage_week():
    from . import usage_week
    return {"text": usage_week.table()}


@app.get("/api/meeting-prep", dependencies=[Depends(require_auth)])
async def api_meeting_prep(title: str = ""):
    from . import agent as agent_mod
    return {"prep": await agent_mod.meeting_prep(title)}


@app.post("/api/meeting-recap", dependencies=[Depends(require_auth)])
async def api_meeting_recap(body: dict):
    from . import agent as agent_mod
    return {"recap": await agent_mod.meeting_recap(
        (body or {}).get("transcript", ""), (body or {}).get("title", ""))}


@app.get("/api/meeting-actions", dependencies=[Depends(require_auth)])
def api_meeting_actions(owner: str = ""):
    from . import meeting_actions
    return {"open": meeting_actions.list_open(owner)}


@app.post("/api/meeting-actions/{item_id}/done", dependencies=[Depends(require_auth)])
def api_meeting_action_done(item_id: int):
    from . import agent as agent_mod
    return {"ok": True, "detail": agent_mod.meeting_action_done(item_id)}


@app.get("/api/teams-draft", dependencies=[Depends(require_auth)])
async def api_teams_draft(chat: str, question: str = ""):
    from . import agent as agent_mod
    return {"draft": await agent_mod.draft_teams_reply(chat, question)}


@app.post("/api/tasks", dependencies=[Depends(require_auth)])
async def api_create_task(request: Request):
    b = await request.json()
    if not b.get("title") or not b.get("prompt"):
        raise HTTPException(400, "title and prompt are required")
    try:
        return tasks.spawn(b["title"], b["prompt"], b.get("kind", "analysis"),
                           b.get("workspace") or None, b.get("teams_chat", ""),
                           b.get("executor", ""), b.get("context_from"),
                           b.get("pipeline", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))


# Declared BEFORE /api/tasks/{task_id} — FastAPI matches in declaration order,
# and the parameterised route would otherwise claim "prs" and fail to parse it
# as an int.
@app.get("/api/voice", dependencies=[Depends(require_auth)])
def api_voice(person: str = ""):
    """How Arun writes to this person — for any brain about to draft a message.

    Terms of address are per-relationship, so this is answered per person and
    says plainly when there is no evidence rather than offering the word he uses
    with somebody else.
    """
    from . import writing
    return {"person": person,
            "address_terms": writing.address_terms(person),
            "guidance": writing.guidance(person)}


@app.get("/api/tasks/prs", dependencies=[Depends(require_auth)])
def api_task_prs():
    """Shipped tasks and where their PRs stand."""
    return {"open": [dict(store.get_task(i) or {}) for i in tasks.open_prs()]}


@app.get("/api/tasks/{task_id}", dependencies=[Depends(require_auth)])
def api_task(task_id: int):
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404)
    return t


@app.get("/api/tasks/{task_id}/ci", dependencies=[Depends(require_auth)])
async def api_task_ci(task_id: int, historical: bool = False):
    if not store.get_task(task_id):
        raise HTTPException(404)
    return {"report": await tasks.ci_report(task_id, historical=historical)}


@app.post("/api/tasks/{task_id}/approve", dependencies=[Depends(require_auth)])
async def api_approve_task(task_id: int):
    try:
        return {"ok": True, "detail": await tasks.approve(task_id)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/responder/mute", dependencies=[Depends(require_auth)])
async def api_responder_mute(request: Request):
    b = await request.json()
    return {"ok": True, "detail": agent_mod.stop_investigating(b.get("kind", ""))}


@app.post("/api/responder/unmute", dependencies=[Depends(require_auth)])
async def api_responder_unmute(request: Request):
    b = await request.json()
    return {"ok": True, "detail": agent_mod.resume_investigating(b.get("kind", ""))}


@app.get("/api/study", dependencies=[Depends(require_auth)])
def api_study_sessions():
    from . import study
    return {"sessions": study.sessions()}


@app.post("/api/study", dependencies=[Depends(require_auth)])
async def api_study_start(request: Request):
    from . import study
    b = await request.json()
    try:
        return {"ok": True, "session": study.start(b.get("topic", ""), b.get("objectives") or [])}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/study/{session_id}", dependencies=[Depends(require_auth)])
def api_study_progress(session_id: int):
    from . import study
    try:
        return study.progress(session_id)
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.post("/api/study/{session_id}/exercises", dependencies=[Depends(require_auth)])
async def api_study_exercise(session_id: int, request: Request):
    from . import study
    b = await request.json()
    try:
        return {"ok": True, "exercise": study.add_exercise(
            session_id, int(b.get("objective") or 0), b.get("question", ""),
            b.get("answer_terms") or [], b.get("workspace", ""), b.get("source_path", ""))}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/study/{session_id}/exercises/{exercise_id}/answer",
          dependencies=[Depends(require_auth)])
async def api_study_answer(session_id: int, exercise_id: int, request: Request):
    from . import study
    b = await request.json()
    try:
        return {"ok": True, "attempt": study.answer(session_id, exercise_id, b.get("answer", ""))}
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.get("/api/followups", dependencies=[Depends(require_auth)])
def api_followups():
    return {"open": followup.list_open()}


@app.post("/api/followups", dependencies=[Depends(require_auth)])
async def api_followup_create(request: Request):
    b = await request.json()
    try:
        return {"ok": True, "detail": agent_mod.track_until_done(
            b.get("goal", ""), b.get("urls") or [],
            b.get("person", ""), b.get("when", ""))}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/followups/{followup_id}/stop", dependencies=[Depends(require_auth)])
async def api_followup_stop(followup_id: int, request: Request):
    b = await request.json() if await request.body() else {}
    return {"ok": True, "detail": followup.stop(followup_id, (b or {}).get("why", ""))}


@app.post("/api/tasks/{task_id}/reproduce", dependencies=[Depends(require_auth)])
async def api_reproduce_task(task_id: int, request: Request):
    b = await request.json()
    if not isinstance(b.get('text'), str) or not b['text'].strip():
        raise HTTPException(400, 'text is required')
    try:
        return {'ok': True, 'detail': await tasks.reproduce_first(task_id, b['text'])}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/tasks/{task_id}/reply", dependencies=[Depends(require_auth)])
async def api_reply_task(task_id: int, request: Request):
    b = await request.json()
    if not b.get("text"):
        raise HTTPException(400, "text is required")
    try:
        return {"ok": True, "detail": tasks.reply(task_id, b["text"])}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/files", dependencies=[Depends(require_auth)])
async def api_make_file(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.make_file(
        b.get("kind", "xlsx"), b.get("name", "asta"), b.get("rows"),
        b.get("title", ""), b.get("text", ""), bool(b.get("send", True)))}


@app.post("/api/apps", dependencies=[Depends(require_auth)])
async def api_use_app(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.use_app(b.get("recipe", ""),
                                                          b.get("args") or {})}


@app.post("/api/voice-note", dependencies=[Depends(require_auth)])
async def api_voice_note(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.leave_voice_note(b.get("text", ""))}


@app.post("/api/app-task", dependencies=[Depends(require_auth)])
async def api_app_task(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.do_in_app(
        b.get("app", ""), b.get("goal", ""), b.get("context", ""),
        bool(b.get("confirmed")))}


@app.post("/api/screen", dependencies=[Depends(require_auth)])
async def api_use_screen(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.use_screen(
        b.get("process", ""), b.get("steps") or [], b.get("why", ""),
        b.get("remember_as", ""))}


@app.post("/api/review/propose", dependencies=[Depends(require_auth)])
async def api_propose_review(request: Request):
    b = await request.json()
    return _staged(await agent_mod.propose_pr_review(
        str(b.get("pr", "")), b.get("notes", ""), b.get("workspace", ""),
        b.get("repo", "")))


@app.get("/api/sites", dependencies=[Depends(require_auth)])
async def api_sites(site: str = ""):
    """Which systems Asta can reach, what it may change, and where it is signed
    in. Environment NAMES only — the URLs stay in data/sites.json."""
    from app import sites
    return {"ok": True, **sites.health(site)}


@app.post("/api/sites/look", dependencies=[Depends(require_auth)])
async def api_sites_look(request: Request):
    """Read a page of any configured system. Clicks nothing, so it is safe on
    every environment including production.

    Inside the server process on purpose: a Chromium profile is single-writer,
    and a second process opening it closed the page mid-read.
    """
    from app import sites
    b = await request.json()
    return {"ok": True, **await sites.look(
        b.get("site", ""), b.get("env", ""), b.get("path", ""),
        int(b.get("settle_ms", 12000) or 12000))}


@app.post("/api/sites/filter", dependencies=[Depends(require_auth)])
async def api_sites_filter(request: Request):
    """Narrow a list by one of its own filters and report what it then shows."""
    from app import sites
    b = await request.json()
    if not (b.get("field") or "").strip():
        raise HTTPException(400, "field is required")
    return {"ok": True, **await sites.choose(
        b.get("site", ""), b.get("env", ""), b["field"], b.get("value", ""),
        b.get("path", ""), int(b.get("settle_ms", 12000) or 12000))}


@app.post("/api/sites/plan", dependencies=[Depends(require_auth)])
async def api_sites_plan(request: Request):
    """What filling a form WOULD do, each value checked against his documents.
    Types nothing and submits nothing."""
    from app import sites
    b = await request.json()
    return {"ok": True, **await sites.plan_fill(
        b.get("site", ""), b.get("env", ""), b.get("values") or {}, b.get("path", ""))}


@app.post("/api/knowledge/search", dependencies=[Depends(require_auth)])
async def api_knowledge_search(request: Request):
    """His own documents, searched with citations — over HTTP like everything
    else, so the CLI brains and the MCP server can reach it too."""
    b = await request.json()
    if not (b.get("question") or "").strip():
        raise HTTPException(400, "question is required")
    return {"ok": True, "detail": await agent_mod.search_knowledge(
        b["question"], int(b.get("limit", 3) or 3))}


@app.post("/api/conversations/status", dependencies=[Depends(require_auth)])
async def api_conversation_status(request: Request):
    """Where a conversation with a colleague stands — for the CLI brains and MCP."""
    b = await request.json()
    if not (b.get("person") or "").strip():
        raise HTTPException(400, "person is required")
    return {"ok": True, "detail": await agent_mod.conversation_status(b["person"])}


@app.post("/api/knowledge/reindex", dependencies=[Depends(require_auth)])
async def api_knowledge_reindex(request: Request):
    from app import knowledge
    b = {}
    with contextlib.suppress(Exception):
        b = await request.json()
    return {"ok": True, **knowledge.reindex((b or {}).get("workspace", ""))}


@app.post("/api/grafana/logs", dependencies=[Depends(require_auth)])
async def api_grafana_logs(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.grafana_logs(
        b.get("service", ""), b.get("terms", ()), int(b.get("minutes", 0) or 0),
        b.get("namespace", ""), bool(b.get("errors_only", True)), b.get("at", ""))}


@app.get("/api/self-audit", dependencies=[Depends(require_auth)])
def api_self_audit(hours: float = 24):
    return {"ok": True, "detail": agent_mod.self_audit(hours)}


@app.post("/api/debug/counts", dependencies=[Depends(require_auth)])
async def api_debug_counts(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.log_counts(
        b.get("term", ""), b.get("env", ""), b.get("by", "app"), float(b.get("hours", 24) or 24),
        b.get("service", ""), b.get("at", ""))}


@app.post("/api/debug/lines", dependencies=[Depends(require_auth)])
async def api_debug_lines(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.log_lines(
        b.get("env", ""), b.get("service", ""), b.get("contains", ()), b.get("logger", ""),
        b.get("at", ""), int(b.get("minutes", 10) or 10), b.get("start", ""), b.get("end", ""),
        int(b.get("limit", 40) or 40), bool(b.get("newest_first")), b.get("pod", ""))}


@app.post("/api/debug/find-id", dependencies=[Depends(require_auth)])
async def api_debug_find_id(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.find_id(
        b.get("id", ""), b.get("env", ""), float(b.get("hours", 24) or 24),
        b.get("service", "booking|activityplan"))}


@app.post("/api/debug/gaps", dependencies=[Depends(require_auth)])
async def api_debug_gaps(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.log_gaps(
        b.get("env", ""), b.get("service", ""), b.get("at", ""), int(b.get("minutes", 10) or 10),
        b.get("start", ""), b.get("end", ""))}


@app.post("/api/temporal/workflows", dependencies=[Depends(require_auth)])
async def api_temporal_workflows(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.temporal_workflows(
        b.get("env", ""), b.get("query", ""), int(b.get("limit", 10) or 10))}


@app.post("/api/temporal/workflow", dependencies=[Depends(require_auth)])
async def api_temporal_workflow(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.temporal_workflow(
        b.get("env", ""), b.get("workflow_id", ""), b.get("run_id", ""),
        bool(b.get("history", False)))}


@app.post("/api/away", dependencies=[Depends(require_auth)])
async def api_away(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.away_mode(bool(b.get("on")))}


@app.post("/api/open", dependencies=[Depends(require_auth)])
async def api_open_app(request: Request):
    b = await request.json()
    return {"ok": True, "detail": await agent_mod.open_app(b.get("what", ""),
                                                           b.get("browser", ""))}


@app.get("/api/apps", dependencies=[Depends(require_auth)])
def api_app_recipes():
    return {"detail": agent_mod.app_recipes()}


@app.get("/api/files", dependencies=[Depends(require_auth)])
def api_read_file(path: str):
    return {"detail": agent_mod.read_data_file(path)}


@app.post("/api/facts", dependencies=[Depends(require_auth)])
async def api_note_fact(request: Request):
    b = await request.json()
    try:
        return {"ok": True, "detail": agent_mod.note_fact(b.get("subject", ""), b.get("fact", ""),
                                                          b.get("kind", "fact"), b.get("source", ""))}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/facts", dependencies=[Depends(require_auth)])
def api_facts(subject: str = ""):
    from . import people
    return {"facts": people.facts(subject)}


@app.get("/api/rules", dependencies=[Depends(require_auth)])
def api_rules():
    return {"rules": [r.__dict__ for r in policy.rules()], "summary": policy.summary()}


@app.get("/api/tasks/{task_id}/events", dependencies=[Depends(require_auth)])
def api_task_events(task_id: int):
    """One task's timeline: status changes, route decisions, gate answers, in order."""
    if not store.get_task(task_id):
        raise HTTPException(404, f"no task #{task_id}")
    return {"task_id": task_id, "events": store.task_events(task_id, 200)}


@app.post("/api/tasks/{task_id}/outcome", dependencies=[Depends(require_auth)])
async def api_task_outcome(task_id: int, request: Request):
    """A task run saying what state it left the work in (see app/graph/outcome.py)."""
    from .graph import outcome
    b = await request.json()
    try:
        return {"ok": True, "detail": outcome.record(
            task_id, b.get("kind", ""), b.get("summary", ""), b.get("repos"),
            b.get("questions"), b.get("notes"))}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/tasks/{task_id}/refine", dependencies=[Depends(require_auth)])
async def api_refine_task(task_id: int, request: Request):
    """Continue a finished task with feedback, in the session it already has."""
    b = await request.json()
    if not b.get("text"):
        raise HTTPException(400, "text is required")
    try:
        return {"ok": True, "detail": await tasks.refine(task_id, b["text"])}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/tasks/{task_id}/ship", dependencies=[Depends(require_auth)])
async def api_ship_task(task_id: int):
    try:
        return {"ok": True, "detail": await tasks.ship(task_id)}
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))


@app.post("/api/tasks/{task_id}/pr-note", dependencies=[Depends(require_auth)])
async def api_task_pr_note(task_id: int, request: Request):
    b = await request.json()
    try:
        return {"ok": True, "detail": await tasks.pr_note(
            task_id, b.get("text", ""), b.get("where", "description"), pr_url=b.get("pr_url", ""))}
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))


@app.post("/api/tasks/{task_id}/rerun-ci", dependencies=[Depends(require_auth)])
async def api_task_rerun_ci(task_id: int):
    try:
        return {"ok": True, "detail": await tasks.rerun_ci(task_id)}
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))


@app.post("/api/tasks/{task_id}/reject", dependencies=[Depends(require_auth)])
async def api_reject_task(task_id: int):
    try:
        return {"ok": True, "detail": await tasks.reject(task_id)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/tasks/{task_id}/resume", dependencies=[Depends(require_auth)])
async def api_resume_task(task_id: int, request: Request):
    b = await request.json() if request.headers.get("content-length") else {}
    try:
        return {"ok": True, "detail": await tasks.resume_task(task_id, b.get("switch_to", ""))}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/reminders", dependencies=[Depends(require_auth)])
def api_reminders(all: bool = False):
    return store.list_reminders(pending_only=not all)


@app.post("/api/reminders", dependencies=[Depends(require_auth)])
async def api_create_reminder(request: Request):
    b = await request.json()
    try:
        return reminders.create(b.get("text", ""), b.get("due", ""), b.get("repeat", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/reminders/message", dependencies=[Depends(require_auth)])
async def api_send_later(request: Request):
    """A Teams message sent later by itself — the same tool the chat brain has."""
    b = await request.json()
    return {"result": await agent_mod.send_later(
        b.get("to", ""), b.get("text", ""), b.get("due", ""), bool(b.get("to_group")))}


@app.post("/api/reminders/{reminder_id}/cancel", dependencies=[Depends(require_auth)])
def api_cancel_reminder(reminder_id: int):
    try:
        reminders.cancel(reminder_id)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/brief/now", dependencies=[Depends(require_auth)])
async def api_brief_now():
    text = await briefing.morning_brief()
    await notify.notify(text, "brief")
    return {"text": text}


@app.post("/api/standup/now", dependencies=[Depends(require_auth)])
async def api_standup_now():
    text = await briefing.standup_draft()
    await notify.notify("🧍 Standup draft:\n\n" + text, "standup")
    return {"text": text}


@app.get("/api/health", dependencies=[Depends(require_auth)])
async def api_health():
    problems = await health.run_check(notify_transitions=False)
    return {"ok": not problems, "problems": problems, "report": health.report_text(problems)}


@app.get("/api/ci", dependencies=[Depends(require_auth)])
async def api_ci():
    return {"status": ci_watch.status(), "recent": await ci_watch.recent_runs()}


@app.get("/api/notifications", dependencies=[Depends(require_auth)])
def api_notifications():
    return {"items": store.list_notifications(), "unseen": len(store.list_notifications(unseen_only=True))}


@app.post("/api/notifications/seen", dependencies=[Depends(require_auth)])
def api_notifications_seen():
    store.mark_notifications_seen()
    return {"ok": True}


@app.post("/api/refresh/{workspace}", dependencies=[Depends(require_auth)])
async def api_refresh(workspace: str):
    if workspace not in workspace_tools.WORKSPACES:
        raise HTTPException(404)
    return {"summary": await refresh.refresh_workspace(workspace, reason="manual (UI)")}


@app.post("/api/review", dependencies=[Depends(require_auth)])
async def api_review(request: Request):
    """Review a PR — the same capability the chat agent has, for the CLI brains."""
    b = await request.json()
    if not b.get("pr") or not b.get("workspace"):
        raise HTTPException(400, "pr and workspace are required")
    return {"result": await agent_mod.review_pr(str(b["pr"]), b["workspace"],
                                                b.get("repo", ""))}


@app.get("/api/journal/review", dependencies=[Depends(require_auth)])
def api_journal_review(days: int = 14):
    """Where Asta went wrong over the last `days`, from the local journal."""
    from . import journal
    return {"days": days, "review": journal.review(max(1, min(days, journal.keep_days())))}


@app.get("/api/scorecard", dependencies=[Depends(require_auth)])
def api_scorecard(days: int = scorecard.WINDOW_DAYS, history: int = 30):
    """Is Asta getting better — the plan's scorecard, with targets and a daily trend."""
    card = scorecard.compute(days=max(1, min(days, 60)))
    card["history"] = scorecard.history(max(0, min(history, 90)))
    return card


@app.get("/scorecard")
def scorecard_page():
    """The page shell. It reads /api/scorecard with the UI's own saved token, so
    the numbers sit behind the same auth as everything else."""
    return FileResponse(UI_DIR / "scorecard.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/quality", dependencies=[Depends(require_auth)])
def api_quality(days: int = 7):
    return quality.summary(days)


@app.get("/api/traces", dependencies=[Depends(require_auth)])
def api_traces(limit: int = 30):
    return {"summary": store.trace_summary(), "recent": store.list_traces(limit)}


@app.get("/api/wa/status", dependencies=[Depends(require_auth)])
async def api_wa_status():
    return await notify.wa_status()


@app.post("/api/wa/create-group", dependencies=[Depends(require_auth)])
async def api_wa_create_group():
    """Create the dedicated assistant group chat on WhatsApp and lock the bridge to it."""
    result = await notify.wa_create_group(agent_mod.assistant_name())
    if result is None:
        raise HTTPException(503, "WhatsApp bridge is not running")
    return result


@app.post("/api/wa/config", dependencies=[Depends(require_auth)])
async def api_wa_config(request: Request):
    """Forward enable/disable + allowed-JID changes to the bridge (persisted there)."""
    body = await request.json()
    result = await notify.wa_config(
        {k: body[k] for k in ("enabled", "allowed_jid") if k in body}
    )
    if result is None:
        raise HTTPException(503, "WhatsApp bridge is not running")
    return result


_MODEL_PREFERENCE_KEY = "chat_model_preference"


def _preferred_model() -> str:
    """One explicit choice across chat and voice, persisted through restarts."""
    return store.kv_get(_MODEL_PREFERENCE_KEY) or ""


def _channel_model(conv: dict) -> str:
    """The shared choice wins; a broken choice falls back for this turn only."""
    picked = _preferred_model() or (conv.get("model") or "").strip()
    if picked and agent_mod.available(picked) and not agent_mod.quota_down(picked):
        return picked
    return agent_mod.default_chat_model()


async def run_on_phone(text: str) -> None:
    """Do something on his phone conversation as if he had just asked it — the
    answer is pushed to WhatsApp. For work he asked to be done LATER."""
    conv_id = store.kv_get("wa_conversation")
    conv = store.get_conversation(conv_id) if conv_id else None
    if conv is None:
        return
    conv["model"] = _channel_model(conv)
    store.add_ui_message(conv["id"], "user", text, {"channel": "whatsapp", "via": "scheduled"})
    await _dispatch(conv, text, PushSink(notify.wa_send, conv["id"]), "whatsapp")


@app.post("/api/wa/incoming", dependencies=[Depends(require_auth)])
async def api_wa_incoming(request: Request):
    """The WhatsApp bridge posts user messages here; reply goes back to the same chat."""
    text = (await request.json()).get("text", "").strip()
    if not text:
        return {"reply": ""}
    conv_id = store.kv_get("wa_conversation")
    conv = store.get_conversation(conv_id) if conv_id else None
    if conv is None:
        conv = store.create_conversation(model=agent_mod.default_chat_model(), workspace=None)
        store.update_conversation(conv["id"], title="WhatsApp")
        store.kv_set("wa_conversation", conv["id"])
    conv["model"] = _channel_model(conv)
    # The bridge uses this HTTP reply as the answer, so a quick turn comes back
    # in-band. A long one would hold the request past the bridge's timeout and
    # look like a dead channel — so past the deadline we ack and push the answer.
    # Mid-turn steering still works: a follow-up arrives as its own request.
    sink = HybridSink(notify.wa_send, conv["id"])
    job = await _dispatch(conv, text, sink, "whatsapp")
    if job is not None:
        done, _pending = await asyncio.wait({job}, timeout=WA_INBAND_TIMEOUT)
        if not done:
            sink.handoff()
            return {"reply": _working_note(conv["id"], text), "working": True}
    reply = (sink.text() or "")[:3500]
    notify.note_reply(reply)          # on his phone now: never pushed again as news
    return {"reply": reply}


def _working_note(cid: str, text: str) -> str:
    """What it is DOING, not merely that it is doing something.

    Every turn that outran the WhatsApp deadline answered with the same sentence
    — "⏳ on it — I'll send the answer here in a moment" — whatever he had asked
    for. Ten identical acks in a row say nothing about whether it understood him,
    and that ack is the one moment he could cheaply correct it if it had not:
    "when ever i ask to work on someting, on it will update it samething same
    diagloue and it is not proactive here".

    Everything here is already known at this instant — the task it just spawned,
    or the shape of the ask — so this costs nothing and can be checked against
    what actually happens next.
    """
    live = tasks.live_tasks_for(cid)
    if live:
        row = store.get_task(live[-1]) or {}
        title = (row.get("title") or "").strip()
        # Only a task THIS message started. "H69LMCN6KZY check do we received
        # this booking" was answered "⏳ #201 — Fix Contract Test failure…"
        # because #201 was waiting on a plan from an hour before (1 Oct).
        if title and float(row.get("created_at") or 0) >= time.time() - WA_INBAND_TIMEOUT - 5:
            return f"⏳ #{live[-1]} — {title[:100]}. I'll report back here."
    # Nothing to say beyond "working" — and that is said without a message: the
    # bridge reacts 👀 to his message and shows "typing…" until the answer
    # lands (1 Oct: "whenever I send something I get this quick reply").
    return ""


async def _telegram_turn(text: str) -> str:
    """Telegram poll loop hands user text here; reply goes back to the bound chat."""
    conv_id = store.kv_get("telegram_conversation")
    conv = store.get_conversation(conv_id) if conv_id else None
    if conv is None:
        conv = store.create_conversation(model=agent_mod.default_chat_model(), workspace=None)
        store.update_conversation(conv["id"], title="Telegram")
        store.kv_set("telegram_conversation", conv["id"])
    conv["model"] = _channel_model(conv)
    # Fire through the shared conductor; the reply (and any augment/redirect ack)
    # is pushed to the Telegram chat by the sink, so we return "" here and let the
    # poll loop keep reading — that's what lets a follow-up land mid-turn.
    sink = PushSink(telegram.send, conv["id"])
    await _dispatch(conv, text, sink, "telegram")
    return ""


async def _teams_channel_turn(text: str) -> str:
    """His message in the Teams channel chat; the reply goes back the same way."""
    conv_id = store.kv_get("teams_channel_conversation")
    conv = store.get_conversation(conv_id) if conv_id else None
    if conv is None:
        conv = store.create_conversation(model=agent_mod.default_chat_model(), workspace=None)
        store.update_conversation(conv["id"], title="Teams")
        store.kv_set("teams_channel_conversation", conv["id"])
    conv["model"] = _channel_model(conv)
    sink = PushSink(teams_channel.send, conv["id"])
    await _dispatch(conv, text, sink, "teams")
    return ""


@app.post("/api/login")
async def api_login(request: Request):
    body = await request.json()
    supplied = body.get("token", "")
    if not _token() or not isinstance(supplied, str) or not secrets.compare_digest(supplied, _token()):
        raise HTTPException(401, "Wrong token")
    resp = JSONResponse({"ok": True})
    resp.set_cookie("asta_token", supplied, max_age=90 * 86400, samesite="lax",
                    httponly=True, secure=request.url.scheme == "https")
    return resp


# --- chat over WebSocket -----------------------------------------------------

def _load_history(conv: dict) -> list:
    return list(ModelMessagesTypeAdapter.validate_json(conv["history"] or "[]"))


def _with_recall(user_text: str, workspace: str = "") -> str:
    recall = memory.recall_block(user_text, workspace=workspace) if workspace else memory.recall_block(user_text)
    if not recall:
        return user_text
    return f"{user_text}\n\n<memory-recall>\n{recall}\n</memory-recall>"


def _trim_history(messages: list) -> list:
    """Keep the recent tail, starting on a ModelRequest so the transcript stays valid."""
    tail = messages[-memory.KEEP_RECENT_MSGS:]
    while tail and not isinstance(tail[0], ModelRequest):
        tail.pop(0)
    return tail or messages[-2:]


def _is_quota_error(exc: Exception) -> bool:
    """Claude/OpenAI ran dry (or key invalid) — the signal to hand the turn to Copilot."""
    status = getattr(exc, "status_code", None)
    if status in (401, 402, 403, 429, 529):
        return True
    text = str(exc).lower()
    return any(s in text for s in ("credit balance", "quota", "rate limit", "billing",
                                   "overloaded", "api key", "api_key",
                                   # Claude Code CLI wording for subscription caps
                                   "usage limit", "session limit", "too many requests",
                                   "limit reached", "limit exceeded"))


class Emitter:
    """Streams turn events to the browser without letting a dead socket kill the turn.

    Before this, every send was awaited directly on the WebSocket, so a reload or
    a dropped connection raised mid-turn and the reply was never persisted — the
    model had already done (and billed) the work. Now the socket is best-effort:
    if it goes away we keep computing and still write the answer to the
    conversation, so it's waiting when you come back.

    Every event carries its conversation_id so the UI can tell concurrent
    conversations apart.
    """

    def __init__(self, ws: WebSocket, conv_id: str) -> None:
        self.ws, self.conv_id, self.alive = ws, conv_id, True

    async def send(self, payload: dict) -> None:
        if not self.alive:
            return
        try:
            await self.ws.send_json({**payload, "conversation_id": self.conv_id})
        except Exception:
            self.alive = False

    async def close(self) -> None:
        """Nothing buffered — the socket got every event as it happened."""
        return


# How long the WhatsApp bridge's request may wait for an in-band answer before we
# ack and switch to pushing. Below any sane bridge/proxy timeout.
WA_INBAND_TIMEOUT = float(os.environ.get("ASTA_WA_INBAND_TIMEOUT", "20"))


class HybridSink:
    """Sink for the WhatsApp bridge, which POSTs a message and uses our HTTP reply
    as the answer.

    Quick turns answer in-band — that's the contract the bridge depends on, and
    pushing instead leaves the chat silent. But a long agentic turn would hold
    that request open past the bridge's timeout, which looks exactly like the
    channel being broken. So past a deadline we hand off: ack immediately, then
    deliver the real answer through the bridge's /send.
    """

    def __init__(self, send, conv_id: str) -> None:
        self._send = send                # async (text: str) -> bool
        self.conv_id = conv_id
        self.alive = True
        self._parts: list[str] = []
        self._pushing = False

    async def send(self, payload: dict) -> None:
        typ = payload.get("type")
        if typ == "done":
            if self._pushing:
                await self._finish()
            return
        if typ == "delta":
            self._parts.append(payload.get("text", ""))
        elif typ == "note":
            self._parts.append("\n" + payload.get("text", "") + "\n")
        elif typ == "error":
            self._parts.append(f"\n⚠️ {payload.get('message', 'error')}\n")

    def text(self) -> str:
        out = "".join(self._parts).strip()
        self._parts.clear()
        return out

    def handoff(self) -> None:
        """Turn ran long — everything from here goes out via push instead."""
        self._pushing = True

    async def close(self) -> None:
        """Flush whatever is buffered, even though no "done" ever arrived.

        This is the fix for three hours of silence. A turn that FAILS never sends
        "done" — it sends {"type": "error"} and returns — and a turn that pauses,
        or stages a send on a phone channel, returns without one too. All three
        buffered their text here and then dropped it on the floor, so the answer
        to "⏳ on it" was nothing, forever, with no way to tell a dead brain from
        a slow one.

        Delivery cannot depend on the happy path being taken. Whatever is left
        when the turn ends goes out.
        """
        if not self._pushing:
            return          # still in-band: the HTTP reply carries it
        await self._finish()

    async def _finish(self) -> None:
        """The last push of a handed-off turn — marked as the answer, so the
        bridge stops "typing…" and ticks his message. Once."""
        if getattr(self, "_finished", False):
            out = self.text()
            if out:
                with contextlib.suppress(Exception):
                    await self._send(out[:4000])
            return
        self._finished = True
        out = self.text()
        failed = out.lstrip().startswith("⚠️")
        if out:
            with contextlib.suppress(Exception):
                try:
                    await self._send(out[:4000], done=True)
                except TypeError:
                    await self._send(out[:4000])
            return
        with contextlib.suppress(Exception):
            await notify.wa_done(ok=not failed)


class PushSink:
    """Sink for headless channels (Telegram/WhatsApp). Same interface as Emitter,
    so ONE turn-runner drives every channel — but instead of streaming to a
    socket it buffers the reply and delivers it in a single push per turn via the
    channel's own send function. Notes (the '✚ adding…' / '⏹ stopped…' acks) and
    errors are pushed as they happen.
    """

    def __init__(self, send, conv_id: str) -> None:
        self._send = send            # async (text: str) -> bool
        self.conv_id = conv_id
        self.alive = True
        self._buf: list[str] = []
        self._narration: str = ""

    async def send(self, payload: dict) -> None:
        typ = payload.get("type")
        if typ == "delta":
            self._buf.append(payload.get("text", ""))
        elif typ == "tool" and payload.get("status") == "start":
            # Text said BEFORE a tool call is the model thinking out loud — "let
            # me check what's really there", "fixing it now", "now retrying
            # ship". The socket channel wants that: it is a live transcript. A
            # phone does not. Buffering every block and pushing the lot is how a
            # one-line answer arrived as four hundred words of debugging diary.
            #
            # Kept as a fallback rather than discarded: a turn whose last act is
            # a tool call has nothing after it, and silence is worse than
            # narration.
            said = "".join(self._buf).strip()
            if said:
                self._narration = said
            self._buf.clear()
        elif typ == "note":
            with contextlib.suppress(Exception):
                await self._send(payload.get("text", ""))
        elif typ == "error":
            with contextlib.suppress(Exception):
                await self._send(f"⚠️ {payload.get('message', 'error')}")
        elif typ == "done":
            text = "".join(self._buf).strip() or self._narration
            self._buf.clear()
            self._narration = ""
            if text:
                with contextlib.suppress(Exception):
                    await self._send(text[:4000])

    async def close(self) -> None:
        """Same guarantee as HybridSink: a turn that ends without "done" still
        delivers what it produced. Notes and errors already went out as they
        happened here, so this only catches half-streamed deltas."""
        await self.send({"type": "done"})


# One turn at a time per conversation (a Copilot session can't be resumed twice
# at once), but different conversations run in parallel.
_turn_locks: dict[str, asyncio.Lock] = {}


def _turn_lock(conv_id: str) -> asyncio.Lock:
    if conv_id not in _turn_locks:
        _turn_locks[conv_id] = asyncio.Lock()
    return _turn_locks[conv_id]


async def _learn_correction(conv_id: str, user_text: str) -> None:
    """Write the lesson off the reply path — the local model call takes seconds
    and a correction must never make the answer to it slower."""
    with contextlib.suppress(Exception):
        slug = await asyncio.to_thread(memory.learn_from_correction, conv_id, user_text)
        if slug:
            store.kv_set("last_lesson", slug)


async def _run_turn_cli(out, conv: dict, user_text: str, cli, via: str,
                        note: str | None = None, channel: str = "web") -> None:
    """Stream a chat turn through any CLI brain (Copilot, Claude Code, …).

    They all bill a subscription Arun already has rather than a metered API key,
    and expose the same run_turn(conv, text, on_delta) contract — so one path
    serves every one of them; only the module and the trace label differ.
    """
    tool_name = via if via.endswith("_cli") else f"{via}_cli"
    # A phone chat after a long silence is a new sitting: fresh session, a short
    # recap, and the last sitting written to memory where a later "that PR from
    # Tuesday" can find it. Without this his WhatsApp was one thread of 490
    # messages, re-read at 107k-300k tokens a turn. See app/episodes.py.
    from . import episodes
    if episodes.applies_to(channel) and episodes.gap_elapsed(conv["id"]):
        dropped = rotate_sessions(conv["id"])
        store.kv_set(f"session_recap:{conv['id']}", "1")
        store.record_outcome("session", "rotated", subject=conv["id"],
                             detail=f"new sitting after {episodes.gap_seconds() / 60:.0f} min "
                                    f"quiet; dropped={','.join(dropped) or 'none'}")
        daemon.once(f"digest:{conv['id']}", asyncio.to_thread(memory.write_episode, conv))
    if episodes.applies_to(channel):
        episodes.touch(conv["id"])
    if note:
        await out.send({"type": "note", "text": note})
    await out.send({"type": "tool", "status": "start", "name": tool_name, "args": ""})
    parts: list[str] = []
    t0 = time.monotonic()
    started_at = time.time()
    first_token_ms: int | None = None

    async def on_delta(text: str) -> None:
        nonlocal first_token_ms
        if first_token_ms is None:
            first_token_ms = int((time.monotonic() - t0) * 1000)
        parts.append(text)
        await out.send({"type": "delta", "text": text})

    async def on_tool(name: str) -> None:
        await out.send({"type": "tool", "status": "start", "name": name, "args": ""})

    # Some CLIs emit structured per-tool events (Claude Code's stream-json),
    # others just stream stdout. Ask the function itself rather than the name,
    # so a CLI added later gets tool activity for free if it supports it.
    import inspect
    accepts = inspect.signature(cli.run_turn).parameters
    kwargs = {}
    if "on_tool" in accepts:
        kwargs["on_tool"] = on_tool

    # Same contract for usage. A turn is a whole agent loop, and a CLI may
    # report more than once (a dead session retried, for instance), so these
    # accumulate rather than overwrite.
    spent = llm_meter.Usage()

    def on_usage(u) -> None:
        nonlocal spent
        spent = spent + u

    if "on_usage" in accepts:
        kwargs["on_usage"] = on_usage

    fresh = not has_session(conv["id"])
    try:
        reply = await cli.run_turn(
            conv, _with_debug_hints(conv["id"], user_text, _with_open_reply(
                conv["id"], _with_open_case(conv["id"], _with_side_answers(conv["id"], user_text)))),
            on_delta, **kwargs)
    except Exception as exc:
        # Whatever it managed to stream before dying is the only record of how far
        # it got — the CLI session itself is gone. Save it here, where `parts`
        # still exists, so a handoff can continue instead of starting over.
        if _is_quota_error(exc):
            resume.save(conv["id"], user_text, via, "".join(parts), channel)
        # He read what it streamed before the stop, so the history must hold it
        # too: 5 Nov, a question asked in a turn cut at the ceiling was in
        # neither the history nor any later turn, and his answer to it read as
        # out of nowhere.
        from . import turn_budget
        stopped = getattr(exc, "partial", "") if isinstance(exc, turn_budget.TurnStopped) else ""
        if stopped.strip():
            store.add_ui_message(conv["id"], "assistant", stopped,
                                 {"tools": [tool_name], "via": via, "channel": channel,
                                  "stopped": exc.stop.reason})
        raise
    # It answered, so whatever limit was recorded for it is over — say so, or
    # health goes on reporting a ceiling that lifted hours ago.
    agent_mod.mark_quota_ok(via)
    await out.send({"type": "tool", "status": "done", "name": tool_name})
    # A CLI that reports usage only after the turn (Copilot's session snapshot,
    # vs Claude's live on_usage stream) exposes last_turn_usage. Same
    # attribute-not-name contract as on_tool/on_usage: a brain added later gets
    # real numbers for free the day it grows this.
    if not spent.measured and hasattr(cli, "last_turn_usage"):
        with contextlib.suppress(Exception):
            spent = spent + cli.last_turn_usage(conv, len(reply))
    # A brain that reports nothing still must not read as free — estimate it and
    # flag it, so it stays visible without polluting measured comparisons.
    if not spent.measured:
        spent = spent + llm_meter.estimated(len(user_text), len(reply))
    store.add_trace(conv["id"], via, channel, first_token_ms,
                    int((time.monotonic() - t0) * 1000),
                    spent.input, spent.output, spent.cache_read,
                    0, len(user_text), [tool_name],
                    cache_write_tokens=spent.cache_write, cost_usd=spent.cost_usd,
                    measured=spent.measured, context_tokens=spent.context)
    store.add_usage(conv["id"], via, spent.input, spent.output,
                    spent.cache_read, spent.cache_write)
    store.add_ui_message(conv["id"], "assistant", reply,
                         {"tools": [tool_name], "via": via, "channel": channel})
    await _correct_claims(out, conv, reply, started_at)
    # Retire a session that has grown past the cap NOW, before the next message
    # can resume it — the idle digest never fires on a thread that never idles.
    cap = session_max_tokens(channel)
    if cap and spent.context > session_limit(conv["id"], spent.context, cap, fresh):
        retire_session_for_size(conv, spent.context)
    await out.send({"type": "done", "tools": [tool_name]})


async def _after_stall(out, conv: dict, user_text: str, failed: str, channel: str,
                       exc: Exception) -> bool:
    """A brain that went silent and said NOTHING hands the message on, once.

    "Why u not reading any teams message ..?" (1 Oct, 14:58) went to Copilot,
    which sat 138 s without a word and was stopped; the message was never
    answered, and his next one was. A stall is not a quota: the brain is fine,
    this turn is not. The next brain up takes the same message — and if there
    is none, the error goes out as before, so he hears either way."""
    from . import turn_budget
    if not isinstance(exc, turn_budget.TurnStopped) or (exc.partial or "").strip():
        return False
    chain = _fallback_chain(failed)
    if not chain:
        return False
    brain = chain[0]
    store.record_outcome("turn", "stall_handoff", subject=failed, detail=brain)
    note = f"↻ {failed} stalled without answering — {brain} is taking this one."
    if agent_mod.is_cli(brain):
        await _run_turn_cli(out, conv, user_text, agent_mod.runner(brain), brain,
                            note=note, channel=channel)
    else:
        await out.send({"type": "note", "text": note})
        await _run_turn_streaming(out, conv, user_text, brain, channel)
    return True


#: A reply saying something went out. Checked against what actually did.
_SENT_CLAIM = re.compile(
    r"\b(?:is|was|been|got|already|now|just)\s+(?:sent|posted|delivered)\b|"
    r"✅\s*(?:sent|posted)\b|\bsent\s+(?:it\s+)?(?:to|now|with\s+your)\b|"
    r"\bposted\s+(?:it\s+)?(?:to|on|in)\b", re.I)
_NEGATED = re.compile(r"(?:\b(?:not|never|nothing|no)\b|n't)[^.!?\n]*$", re.I)
_MAIL = re.compile(r"\b(?:the|an?|your|that)\s+(?:mail|email|e-mail|invite)\b|"
                   r"\b(?:mail|email|e-mail|invite)\s+(?:is|was|has\s+been|got)\b|\boutlook\b", re.I)


#: A question to Asta about what happened, not a change to a draft's wording.
_ASKS_WHAT_HAPPENED = re.compile(
    r"^\s*(?:what|why|did|have|has|was|were|where|when|who|is|are)\b[^?\n]*\?", re.I)
_EDITS_A_DRAFT = re.compile(
    r"\b(?:shorter|longer|short|add|remove|drop|change|rephrase|reword|tone|mention|"
    r"include|instead|say\s+(?:it|that)|tell\s+him|tell\s+her|ask\s+him|ask\s+her)\b", re.I)


#: "add PR 1475 too", "mention booking H7SL7T6CZLP": a new subject, put INTO the draft.
_STARTS_AS_EDIT = re.compile(
    r"^\s*(?:pls\s+|please\s+|also\s+|and\s+)?(?:add|mention|include|put|say|tell\s+(?:him|her|them)|"
    r"ask\s+(?:him|her|them)|change|replace|use|attach|link|share|write)\b", re.I)

#: A PR or task number named in so many words.
_NUMBERED = re.compile(r"\b(?:pr|pull\s+request|task)\s*#?\s*(\d{2,6})\b", re.I)


def _subjects(text: str) -> set[str]:
    """The bookings, PRs and tasks a message names."""
    from . import booking_case
    return set(booking_case.ids(text or "")) | {m.group(1) for m in _NUMBERED.finditer(text or "")}


def _moves_on_from_draft(text: str, draft: str = "") -> bool:
    """His reply to a waiting draft is a new ask, not an edit: a call, a
    question about what happened, or a booking/PR/task the draft never named.
    9 Oct: "HYNBFDPWY7R … status remains in progress instead of closed", typed
    under a draft to Komal about PR 1469, went to the brain as feedback on it."""
    from . import consent
    text = text or ""
    if consent.asked_to_call(text):
        return True
    named = _subjects(text)
    if named and not _STARTS_AS_EDIT.match(text) \
            and not named & (_subjects(draft) | set(re.findall(r"\d{2,6}", draft or ""))):
        return True
    # A link or a ticket the draft never mentions is something else he wants
    # done. 12 Nov: "open https://github.com/…/actions … tell me if develop
    # passed", typed under a colleague's draft, went to the brain as feedback on it.
    elsewhere = set(_URL.findall(text)) | set(_TICKET.findall(text))
    if elsewhere and not _STARTS_AS_EDIT.match(text) and not _EDITS_A_DRAFT.search(text) \
            and not any(e in (draft or "") for e in elsewhere):
        return True
    return bool(_ASKS_WHAT_HAPPENED.search(text)) and not _EDITS_A_DRAFT.search(text)


_URL = re.compile(r"https?://\S+")
_TICKET = re.compile(r"\b[A-Z][A-Z0-9]{1,14}-\d{1,7}\b")


#: Words that put Asta in front of a bare "sent to …".
_SENDER_WORDS = {"i", "i've", "ive", "we", "just", "already", "and", "then", "also", "✅", "have", "has"}


def unproven_send(reply: str, since: float) -> str:
    """The sentence claiming a send that nothing performed since `since`, or ""."""
    claim = ""
    # Quoted words are the message, not the claim about it: "(… so this isn't
    # why email CT is failing) is sent now" negates nothing and mails nobody.
    text = re.sub(r"[\"“][^\"”\n]*[\"”]|\([^)\n]*\)|>[^\n]*", " ", reply or "")
    for m in _SENT_CLAIM.finditer(text):
        # Negation right before the claim ("nothing was sent", "hasn't been
        # posted"), or the line is about mail/an invite, which go another way.
        before = text[max(0, m.start() - 30):m.start()]
        near = text[max(0, m.start() - 40):m.end() + 40]
        line_start = text.rfind("\n", 0, m.start()) + 1
        line_end = text.find("\n", m.end())
        line = text[line_start:line_end if line_end != -1 else len(text)]
        if _NEGATED.search(before) or _MAIL.search(near):
            continue
        # A question claims nothing: "do you want that message sent to Swamy
        # now?" was "corrected" as a false send on 8 Oct.
        stop = re.search(r"[.!?\n]", text[m.end():])
        if stop and stop.group() == "?":
            continue
        # "sent to" describing a thing is not Asta saying it sent something:
        # "…derived only as the downstream reference sent to AP" (9 Oct). The
        # bare form counts only where Asta is the one sending — at the start of
        # a sentence, or after I / just / already / and.
        if m.group(0).lower().startswith("sent"):
            lead = re.findall(r"[\w'✅]+", text[max(0, m.start() - 20):m.start()])
            starts = not text[:m.start()].strip() or re.search(r"[.!?:\n—-]\s*$", text[:m.start()])
            if not starts and not (lead and lead[-1].lower() in _SENDER_WORDS):
                continue
        claim = line.strip()[-200:]
        break
    if not claim:
        return ""
    if any(t >= since for t, _ in teams_bridge.SENT) or any(t >= since for t, _ in ops.DONE) \
            or any(t >= since for t in teams_bridge.STARTED):
        return ""
    # "Already sent Vinish: …" about a send that really happened earlier.
    low, window = claim.lower(), since - 7200
    # By ANY of their names: the chat is "Nakka Harika", he and Asta say "Harika"
    # (6 Nov: a real send at 12:48 was "corrected" as false at 12:49).
    from . import answers
    words = set(re.findall(r"[a-z]+", low))

    def named(title: str) -> bool:
        return any(len(t) >= 3 and t in words for t in answers.name_tokens(title))
    for t, title in teams_bridge.SENT:
        if t >= window and named(title or ""):
            return ""
    with contextlib.suppress(Exception):
        from . import chat_watch
        for r in store.teams_messages(since=window, limit=2000):
            if chat_watch.is_from_him(r.get("sender", "")) and named(r.get("chat") or ""):
                return ""
    if re.search(r"\b(?:review|comment|pr)\b", low) and any(
            t >= window and name.startswith(("pr_", "jira_")) for t, name in ops.DONE):
        return ""
    return claim


#: A reply saying something was scheduled or a reminder set.
_SCHEDULE_CLAIM = re.compile(
    r"\b(?:scheduled|reminder\s+(?:is\s+)?(?:set|updated|created|added)|set\s+(?:a|the)\s+reminder|"
    r"(?:it\s+)?goes\s+out\s+(?:at|on)|"
    r"\b(?:monday|tuesday|wednesday|thursday|friday|tomorrow|tonight|\d{1,2}[:.]\d{2})\b[^.\n]{0,25}"
    r"\bi'?ll\s+(?:send|ping|remind|message|notify)|"
    r"i'?ll\s+(?:send|ping|remind|message|notify)\s+\w+\b[^.\n]{0,40}"
    r"\b(?:at\s+\d|on\s+\w+day|monday|tuesday|wednesday|thursday|friday|tomorrow|morning))", re.I)


def unproven_schedule(reply: str, since: float) -> str:
    """The line claiming something was scheduled when no reminder was created, or ""."""
    text = re.sub(r"[\"“][^\"”\n]*[\"”]|>[^\n]*", " ", reply or "")
    for m in _SCHEDULE_CLAIM.finditer(text):
        if _NEGATED.search(text[max(0, m.start() - 30):m.start()]):
            continue
        with contextlib.suppress(Exception):
            if store.reminders_since(since - 5):
                return ""
        line_start = text.rfind("\n", 0, m.start()) + 1
        line_end = text.find("\n", m.end())
        return text[line_start:line_end if line_end != -1 else len(text)].strip()[-200:]
    return ""


_INTERNAL_RELAY = re.compile(
    r"\b(?:sent|passed|handed|forwarded|relayed|added|given)\s+(?:it\s+|that\s+|your\s+\w+\s+)?"
    r"(?:to|on)\s+(?:the\s+)?task\s*#?\s*\d+", re.I)


#: "Nothing's been sent to Deepa", "I haven't sent anything", "that was your own message".
_DENIES_SENDING = re.compile(
    r"\b(?:nothing(?:'s| has| was)?\s+(?:been\s+)?sent|(?:haven'?t|have not|didn'?t|did not|"
    r"never)\s+(?:drafted\s+or\s+)?(?:sent|messaged|replied|written)|not\s+sent\s+anything|"
    r"was\s+your\s+own|typed\s+by\s+you)\b", re.I)


def asta_sends(hours: float = 24.0) -> list[dict]:
    """What Asta itself said to people lately, from its own record — the lines it
    sends in his name (chat_watch._say) and the automatic replies."""
    since = time.time() - hours * 3600
    out: list[dict] = []
    with contextlib.suppress(Exception):
        with store._connect() as conn:
            for r in conn.execute(
                    "SELECT subject, detail, created_at FROM outcomes WHERE kind='thread' "
                    "AND outcome='said' AND created_at > ? ORDER BY created_at", (since,)):
                out.append({"to": r["subject"], "text": r["detail"], "at": r["created_at"]})
            for r in conn.execute(
                    "SELECT chat, recorded_at FROM teams_automatic_messages WHERE recorded_at > ?",
                    (since,)):
                if not any(x["to"] == r["chat"] and abs(x["at"] - r["recorded_at"]) < 120 for x in out):
                    out.append({"to": r["chat"], "text": "", "at": r["recorded_at"]})
    return out


def denied_send(reply: str, hours: float = 24.0) -> dict | None:
    """The send this reply denies, when Asta's own record says it happened.
    12 Oct: "Nothing's been sent to Deepa — the last message … was your own,
    typed by you." Asta had sent it at 15:43."""
    if not _DENIES_SENDING.search(reply or ""):
        return None
    low = (reply or "").lower()
    for sent in reversed(asta_sends(hours)):
        first = (sent["to"] or "").split()[0].lower() if (sent["to"] or "").split() else ""
        if len(first) > 2 and re.search(rf"\b{re.escape(first)}\b", low):
            return sent
    return None


async def _correct_claims(out, conv: dict, reply: str, since: float) -> None:
    """"Already staged and ready — … is sent now with your confirm" (1 Oct, 14:40):
    nothing had been sent. Whatever the brain, a claim that something went out
    is checked against the record of what did, and corrected in the same breath.
    So is an answer that ends CONFIRMED while saying itself what it did not check."""
    from . import verdict
    gap = verdict.overclaims(reply)
    if gap:
        line = ("⚠️ Confidence check: the answer above says CONFIRMED, but it lists what it "
                f"did not check — “{gap}”. Treat the cause as a lead until that is read.")
        store.record_outcome("turn", "overclaimed_confidence", subject=conv["id"],
                             detail=gap[:200])
        store.add_ui_message(conv["id"], "assistant", line, {"via": "claim-check"})
        await out.send({"type": "note", "text": line})
    planned = unproven_schedule(reply, since)
    if planned:
        line = ("⚠️ Correction: nothing was actually scheduled — no reminder or "
                f"scheduled message exists for “{planned[:120]}”. Say it again and I'll "
                "set it properly.")
        store.record_outcome("turn", "false_schedule_claim", subject=conv["id"],
                             detail=planned[:200])
        store.add_ui_message(conv["id"], "assistant", line, {"via": "claim-check"})
        await out.send({"type": "note", "text": line})
    denied = denied_send(reply)
    if denied:
        when = time.strftime("%H:%M", time.localtime(denied["at"]))
        line = (f"⚠️ Correction: I did send to {denied['to']} at {when}"
                + (f" — “{denied['text'][:160]}”" if denied["text"] else "")
                + ". That was me, not you.")
        store.record_outcome("turn", "false_denial_of_send", subject=conv["id"],
                             detail=f"{denied['to']}: {denied['text'][:150]}")
        store.add_ui_message(conv["id"], "assistant", line, {"via": "claim-check"})
        await out.send({"type": "note", "text": line})
    claim = unproven_send(reply, since)
    if not claim or _INTERNAL_RELAY.search(claim):
        # "Sent to task #263 — it'll strip…" (7 Oct) is Asta handing his answer
        # to its own task, not a message to anyone; "corrected" as a false send.
        return
    line = ("⚠️ Correction: nothing was actually sent or posted just now — the line "
            f"above (“{claim[:120]}”) is wrong. Tell me what to send and to whom, and "
            "I'll stage it for your yes.")
    store.record_outcome("turn", "false_send_claim", subject=conv["id"], detail=claim[:200])
    store.add_ui_message(conv["id"], "assistant", line, {"via": "claim-check"})
    await out.send({"type": "note", "text": line})


async def _run_turn_copilot(out, conv: dict, user_text: str,
                            note: str | None = None, channel: str = "web") -> None:
    await _run_turn_cli(out, conv, user_text, copilot_cli, "copilot", note, channel)


# Why a model ran out differs, and the message should say which — Copilot's is a
# monthly credit pool, Claude's a rolling five-hour window. Where that fact is
# RECORDED lives in agent.py, so the picker and the fallback read one table: this
# used to write a key nothing else consulted, which is why a dead Copilot went on
# being handed every new conversation.
_QUOTA_WORDING = {"copilot": "Copilot quota exhausted",
                  "claude_cli": "Claude subscription limit hit"}


def _fallback_chain(failed: str) -> list[str]:
    """Who can take over a dried-up turn, best first — the order is the trait
    table's `rank` (subscription CLIs → free local → metered API keys), so adding
    a brain to the chain is a spec value, not a code edit here. A brain is a
    candidate only if it is installed/keyed AND not itself known to be out of
    quota — the old fallback checked availability but not quota, so a dead Copilot
    got handed the turn a Claude had just failed on, and it died too."""
    return [brain for brain in agent_mod.fallback_order()
            if brain != failed
            and agent_mod.available(brain) and not agent_mod.quota_down(brain)]


async def _cli_fallback(out, conv: dict, user_text: str, failed: str, channel: str) -> None:
    """A brain ran dry mid-turn — hand the turn on, and keep handing it on until
    one brain finishes or none is left. Claude's window closes → Copilot; Copilot
    also out → the local LM Studio model; and so on down the chain.

    What is handed over is the CHECKPOINT, not the original message, so each brain
    continues rather than re-deriving what the last one already established. If a
    fallback ALSO runs dry it is marked down and the next one is tried — a second
    dead brain used to surface as a hard error. When the chain is exhausted the
    checkpoint deliberately survives, so "resume"/a manual switch picks it up
    later from any channel.
    """
    why = _QUOTA_WORDING.get(failed, f"{failed} unavailable")
    agent_mod.mark_quota_down(failed)
    point = resume.get(conv["id"]) or resume.save(conv["id"], user_text, failed,
                                                  channel=channel, why=why)
    point["why"] = why          # the CLI saved the checkpoint; only here knows the wording
    for brain in _fallback_chain(failed):
        try:
            if agent_mod.is_cli(brain):
                await _run_turn_cli(out, conv, resume.handoff_prompt(point, brain),
                                    agent_mod.runner(brain), brain,
                                    note=resume.note(point, brain), channel=channel)
            else:
                await out.send({"type": "note", "text": resume.note(point, brain)})
                await _run_turn_streaming(out, conv, resume.handoff_prompt(point, brain),
                                          brain, channel)
            resume.clear(conv["id"])      # taken and finished — consume the checkpoint
            return
        except Exception as exc:
            if not _is_quota_error(exc):
                raise
            # This fallback ran dry too. Mark it, refresh the checkpoint (a CLI
            # re-saves its own partial), and try the next brain instead of erroring.
            agent_mod.mark_quota_down(brain)
            why = _QUOTA_WORDING.get(brain, f"{brain} unavailable")
            point = resume.get(conv["id"]) or point
            point["why"] = why
    # Nothing could take it. The checkpoint survives for a later resume/switch.
    await out.send({"type": "note", "text": resume.parked_note(point)})


async def _run_turn(out, conv: dict, user_text: str, channel: str = "web") -> None:
    model_name = conv["model"]
    # Link any task the agent spawns this turn back to this conversation, so a
    # later follow-up here can augment or redirect it.
    tasks.bind_conversation(conv["id"])
    # Remember what he actually said, so the relevance gate can catch a passive
    # question that tries to spawn work (a question is not a request to go do it).
    relevance.bind_trigger(user_text)
    # Capture BEFORE this message is stored — the learner needs the assistant's
    # previous reply, which is currently the last row.
    if memory.looks_like_correction(user_text):
        asyncio.create_task(_learn_correction(conv["id"], user_text))
    conv["_turn_message_id"] = store.add_ui_message(
        conv["id"], "user", user_text, {"channel": channel})
    if conv["title"] == "New chat":
        store.update_conversation(conv["id"], title=user_text[:60])

    # "what's the update?" is answerable from our own state. Sending it to the
    # brain resumed a session carrying hundreds of tool runs and billed a full
    # agentic turn to say "still working".
    if activity.is_status_ask(user_text):
        reply = await asyncio.to_thread(activity.summary)
        await out.send({"type": "delta", "text": reply})
        store.add_ui_message(conv["id"], "assistant", reply, {"via": "local-status", "channel": channel})
        await out.send({"type": "done", "tools": []})
        return

    # A pure pleasantry ("hi", "thanks", "great") answered on the free local brain —
    # never spawn a paid CLI (~24k tokens) to say you're welcome. Real content, and
    # anything longer than a few words, falls straight through to the picked brain.
    if router.enabled() and router.is_trivial(user_text):
        r = await router.reply(user_text)
        await out.send({"type": "delta", "text": r})
        store.add_ui_message(conv["id"], "assistant", r, {"via": "local-router", "channel": channel})
        await out.send({"type": "done", "tools": []})
        return

    # Any CLI-backed model (Copilot, Claude Code, and anything added to the
    # spec table later) runs through the same path — the table says which module
    # drives it, so no new branch is needed per model.
    if agent_mod.is_cli(model_name):
        try:
            await _run_turn_cli(out, conv, user_text, agent_mod.runner(model_name),
                                model_name, channel=channel)
        except Exception as exc:
            if _is_quota_error(exc):
                await _cli_fallback(out, conv, user_text, model_name, channel)
            elif not await _after_stall(out, conv, user_text, model_name, channel, exc):
                raise
        return

    try:
        await _run_turn_streaming(out, conv, user_text, model_name, channel)
    except Exception as exc:
        store.add_trace(conv["id"], model_name, channel, None, 0, 0, 0, 0, 0,
                        len(user_text), [], error=str(exc))
        if _is_quota_error(exc):
            # Same handoff policy as the CLI brains — one function decides who
            # takes over and what they are told, so an API model running dry
            # behaves identically to a CLI one running dry.
            await _cli_fallback(out, conv, user_text, model_name, channel)
            return
        raise


#: Brains that answer without any tool. A turn that lands on one cannot look
#: anything up — 13 Oct, 14:24: Claude limited, Copilot out for the month, and
#: "send to Komal and update the review comments to her" got a restatement from
#: the local model after 108 s. Said plainly instead, and redone properly later.
TOOLLESS_BRAINS = ("local",)
_REDO_KEY = "redo_pending"
#: A message older than this is not redone — he has moved on.
REDO_MAX_AGE = 12 * 3600


def _queue_redo(conv_id: str, text: str, channel: str) -> None:
    try:
        items = json.loads(store.kv_get(_REDO_KEY) or "[]")
    except ValueError:
        items = []
    items = [i for i in items if i.get("text") != text][-9:]
    items.append({"cid": conv_id, "text": text, "channel": channel, "at": time.time()})
    store.kv_set(_REDO_KEY, json.dumps(items))


def _tool_brain_up() -> bool:
    return any(agent_mod.available(b) and not agent_mod.quota_down(b)
               for b in ("claude_cli", "copilot"))


async def redo_loop() -> None:
    """Redo, with a brain that has tools, what a tool-less brain could only talk about."""
    while True:
        await asyncio.sleep(60)
        try:
            items = json.loads(store.kv_get(_REDO_KEY) or "[]")
        except ValueError:
            items = []
        if not items or not _tool_brain_up():
            continue
        store.kv_set(_REDO_KEY, "[]")
        for item in items:
            if time.time() - float(item.get("at") or 0) > REDO_MAX_AGE or item.get("channel") != "whatsapp":
                continue
            conv = store.get_conversation(item["cid"])
            if conv is None:
                continue
            conv["model"] = _channel_model(conv)
            when = time.strftime("%H:%M", time.localtime(float(item["at"])))
            with contextlib.suppress(Exception):
                await notify.wa_send(f"↻ A brain with tools is back — doing your {when} message "
                                     f"properly now: “{item['text'][:120]}”")
            sink = HybridSink(notify.wa_send, conv["id"])
            sink.handoff()
            store.record_outcome("turn", "redone", subject=conv["id"], detail=item["text"][:200])
            with contextlib.suppress(Exception):
                job = await _dispatch(conv, item["text"], sink, "whatsapp")
                if job is not None:
                    await job
                await sink.close()


async def _run_turn_streaming(out, conv: dict, user_text: str, model_name: str,
                              channel: str = "web") -> None:
    if model_name in TOOLLESS_BRAINS and channel in ("whatsapp", "telegram", "teams"):
        _queue_redo(conv["id"], user_text, channel)
        store.record_outcome("turn", "toolless", subject=model_name, detail=user_text[:200])
        await out.send({"type": "note", "text": (
            "⚠️ No brain with tools is up right now (Claude at its limit, Copilot out), so I "
            "can't look anything up or act. I've saved this and will do it properly as soon "
            "as one is back.")})
        # And nothing else: 14 Oct, the local model answered "dont send any message
        # to anyone" with "I've integrated those senior engineer review standards…"
        # — an answer from no evidence is worse than the honest note alone.
        await out.send({"type": "done", "tools": []})
        return
    model = agent_mod.get_model(model_name)
    history = _load_history(conv)
    # Recall rides in the user prompt (not instructions) so the instruction
    # prefix stays byte-stable and the Anthropic prompt cache actually hits.
    prompt = _with_recall(user_text, conv.get('workspace') or '')
    # The same per-turn block the Claude and Copilot CLI brains get, from the same
    # function: who he means, how to check one booking, what his documents say.
    # Without it an API-key turn answered a booking question from nothing.
    from . import copilot_cli, resume as resume_mod
    with contextlib.suppress(Exception):
        ranked = resume_mod.ranking_text(user_text)
        ctx = copilot_cli.turn_context(ranked, conv.get("id", ""))
        if ctx:
            prompt = f"{ctx}\n\n{prompt}"
        # The role brief the CLI brains carry in their system prompt. Here it rides
        # with the turn, so the cached instruction prefix stays byte-stable.
        from . import roles
        hat = roles.briefed(roles.role_for(ranked))
        if hat:
            prompt = f"{hat}\n\n{prompt}"
    # Only the tools this conversation has needed, not all 32 — see tool_index
    # for why the selection is sticky rather than per-message.
    selected = tool_index.select_sticky(conv["id"], user_text)
    turn_agent = AGENT if selected is None else agent_mod.build_agent(selected)
    # His actual words, for tools that must check what was asked rather than what
    # the model decided to do about it — see capabilities.TURN_TEXT.
    capabilities.TURN_TEXT.set(user_text or "")
    instructions = agent_mod.build_instructions(conv["summary"], "", conv["workspace"],
                                                channel, selected)
    assistant_text = ""
    tools_used: list[str] = []
    t0 = time.monotonic()
    started_at = time.time()
    first_token_ms: int | None = None
    trace_usage = {"input": 0, "output": 0, "cached": 0, "cache_write": 0}

    async with turn_agent.run_stream_events(
        prompt,
        model=model,
        message_history=history or None,
        instructions=instructions,
        model_settings=agent_mod.model_settings(model_name),
        toolsets=_mcp_for_turn(conv["id"], user_text) or None,
    ) as stream:
        async for event in stream:
            if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                if first_token_ms is None:
                    first_token_ms = int((time.monotonic() - t0) * 1000)
                assistant_text += event.part.content
                await out.send({"type": "delta", "text": event.part.content})
            elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                if first_token_ms is None:
                    first_token_ms = int((time.monotonic() - t0) * 1000)
                assistant_text += event.delta.content_delta
                await out.send({"type": "delta", "text": event.delta.content_delta})
            elif isinstance(event, FunctionToolCallEvent):
                tools_used.append(event.part.tool_name)
                await out.send({
                    "type": "tool", "status": "start",
                    "name": event.part.tool_name,
                    "args": str(event.part.args)[:300],
                })
            elif isinstance(event, FunctionToolResultEvent):
                await out.send({"type": "tool", "status": "done",
                                "name": _finished_tool_name(event)})
            elif isinstance(event, AgentRunResultEvent):
                result = event.result
                usage = result.usage
                trace_usage = {
                    "input": getattr(usage, "input_tokens", 0) or 0,
                    "output": getattr(usage, "output_tokens", 0) or 0,
                    "cached": getattr(usage, "cache_read_tokens", 0) or 0,
                    # Cache writes bill at 1.25x and were being dropped here, so
                    # the one path that DID measure still under-reported its
                    # most expensive first turn.
                    "cache_write": getattr(usage, "cache_write_tokens", 0) or 0,
                }
                store.add_usage(conv["id"], model_name, trace_usage["input"],
                                trace_usage["output"], trace_usage["cached"],
                                trace_usage["cache_write"])
                all_msgs = result.all_messages()
                summary = conv["summary"]
                if len(all_msgs) > memory.KEEP_RECENT_MSGS * 2:
                    new_summary = await asyncio.to_thread(memory.compact_summary, conv)
                    if new_summary:
                        summary = new_summary
                        all_msgs = _trim_history(all_msgs)
                fields = {
                    "history": ModelMessagesTypeAdapter.dump_json(all_msgs).decode(),
                    "summary": summary,
                    "digested": 0,
                }
                store.update_conversation(conv["id"], **fields)

    store.add_trace(conv["id"], model_name, channel, first_token_ms,
                    int((time.monotonic() - t0) * 1000),
                    trace_usage["input"], trace_usage["output"], trace_usage["cached"],
                    len(instructions), len(prompt), tools_used,
                    cache_write_tokens=trace_usage["cache_write"],
                    measured=bool(trace_usage["input"] or trace_usage["output"]))
    store.add_ui_message(conv["id"], "assistant", assistant_text, {"tools": tools_used, "channel": channel})
    await _correct_claims(out, conv, assistant_text, started_at)
    # Measure-only: did the answer address the question? Fire-and-forget so it never
    # delays delivery, and a no-op unless ASTA_RELEVANCE is on.
    if relevance.enabled():
        asyncio.create_task(relevance.judge_answer(user_text, assistant_text))
    await out.send({"type": "done", "tools": tools_used})


@app.websocket("/ws/voice-mode")
async def ws_voice_mode(ws: WebSocket) -> None:
    """The Asta Voice menu-bar helper: hotkeys and mic in, speech out."""
    expected = _token()
    supplied = ws.query_params.get("token", "")
    if not expected or not secrets.compare_digest(supplied, expected):
        await ws.close(code=4401)
        return
    await ws.accept()
    from . import voice_mode
    await voice_mode.serve(ws)


@app.get("/api/voice-mode", dependencies=[Depends(require_auth)])
def api_voice_mode():
    from . import voice_mode
    return voice_mode.state()


@app.post("/api/voice-mode", dependencies=[Depends(require_auth)])
async def api_set_voice_mode(request: Request):
    """{"speaker": bool?, "mic": bool?} or {"toggle": "speaker"|"mic"}."""
    from . import voice_mode
    b = await request.json() if await request.body() else {}
    if b.get("toggle") in ("speaker", "mic"):
        return await voice_mode.toggle(b["toggle"], why="api")
    return await voice_mode.set_mode(
        speaker=b.get("speaker") if "speaker" in b else None,
        mic=b.get("mic") if "mic" in b else None, why="api")


@app.post("/api/voice-mode/say", dependencies=[Depends(require_auth)])
async def api_voice_mode_say(request: Request):
    """Say a line through the helper — for checking the voice works."""
    from . import voice_mode
    b = await request.json()
    return {"said": await voice_mode.say(b.get("text", ""), kind=b.get("kind", "answer"))}


@app.websocket("/ws")
async def ws_chat(ws: WebSocket) -> None:
    expected = _token()
    supplied = ws.query_params.get("token", "") or ws.cookies.get("asta_token", "")
    if not expected or not secrets.compare_digest(supplied, expected):
        await ws.close(code=4401)
        return
    await ws.accept()
    try:
        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)
            if msg.get("type") != "chat":
                continue
            requested_model = msg.get("model")
            if requested_model is not None and (
                    not isinstance(requested_model, str)
                    or requested_model not in agent_mod.model_registry()):
                await ws.send_json({"type": "error", "message": "Unknown model selection"})
                continue
            conv_id = msg.get("conversation_id")
            conv = store.get_conversation(conv_id) if conv_id else None
            if conv is None:
                conv = store.create_conversation(
                    model=requested_model or _preferred_model() or agent_mod.default_chat_model(),
                    workspace=msg.get("workspace") or None,
                )
                await ws.send_json({"type": "conv", "conversation": conv})
            if requested_model and requested_model != _preferred_model():
                _switch_model(conv, requested_model)
            if msg.get("workspace") != conv.get("workspace"):
                store.update_conversation(conv["id"], workspace=msg.get("workspace") or None)
                conv["workspace"] = msg.get("workspace") or None
                # He picked it — an explicit anchor, so clear any inherited stamp.
                relevance.clear_inherited_workspace(conv["id"])
            # Fire and keep reading. Awaiting the turn here meant one socket
            # could only ever run one turn: a status question sat in a client-side
            # queue behind a five-minute analysis, and a disconnect mid-turn threw
            # the answer away. Turns now outlive both the read loop and the socket.
            asyncio.create_task(_dispatch(conv, msg.get("message", ""), Emitter(ws, conv["id"]), "web"))
    except WebSocketDisconnect:
        pass


# --- conversation conductor --------------------------------------------------
# One place, shared by every channel, that decides what a message MEANS relative
# to work already running for that conversation — a fresh turn, a free local
# status answer, an augment folded into the running work, or a redirect that
# stops it. Web streams through an Emitter; Telegram/WhatsApp push through a
# PushSink; the routing is identical.

# The turn currently answering each conversation, so a correction can stop it.
_inflight: dict[str, asyncio.Task] = {}
# Augments that arrived mid-turn, applied on top the moment the turn finishes.
_addenda: dict[str, list[str]] = {}
# Mid-turn messages have durable rows; the sink is retained only until restart.
_followups: dict[str, dict[int, object]] = {}


def _clear_inflight(job: asyncio.Task, cid: str) -> None:
    if _inflight.get(cid) is job:
        _inflight.pop(cid, None)


def _queue_followup(cid: str, text: str, sink, channel: str) -> None:
    message_id = store.enqueue_followup(cid, text, channel)
    _followups.setdefault(cid, {})[message_id] = sink


def _deferred_sink(cid: str, channel: str):
    if channel == "whatsapp":
        return PushSink(notify.wa_send, cid)
    if channel == "telegram":
        return PushSink(telegram.send, cid)
    if channel == "teams":
        return PushSink(teams_channel.send, cid)

    async def send(text: str) -> bool:
        await notify.notify(f"💬 Queued message from the web chat:\n{text}", "answer",
                            urgency="direct")
        return True

    return PushSink(send, cid)


async def _drain_followups(cid: str) -> None:
    while not _inflight.get(cid):
        item = store.claim_followup(cid)
        if item is None:
            return
        sink = _followups.get(cid, {}).pop(item["id"], None)
        sink = sink or _deferred_sink(cid, item["channel"])
        conv = store.get_conversation(cid)
        if conv is None:
            store.finish_followup(item["id"], "failed")
            await sink.send({"type": "error", "message": "Queued chat no longer exists."})
            continue
        try:
            job = await _dispatch(conv, item["content"], sink, item["channel"],
                                  skip_new_gates=True)
        except Exception as exc:
            store.finish_followup(item["id"], "failed")
            await sink.send({"type": "error", "message":
                             f"Queued message could not start: {type(exc).__name__}: {exc}"})
            continue
        if job is not None:
            side_turn = _inflight.get(cid) is not job

            def finished(done: asyncio.Task, message_id=item["id"]) -> None:
                store.finish_followup(message_id,
                                      "failed" if done.cancelled() or done.exception() else "done")
                if side_turn:
                    asyncio.create_task(_drain_followups(cid))
            job.add_done_callback(finished)
            return
        if hasattr(sink, "close"):
            await sink.close()
        store.finish_followup(item["id"])


async def _recover_followups() -> None:
    for item in store.orphaned_followups():
        store.finish_followup(item["id"], "failed")
        await notify.notify(
            f"⚠️ Asta restarted while handling a queued {item['channel']} message. "
            f"I won't repeat an action that might already have happened. Please check "
            f"and resend if needed:\n{item['content'][:500]}", "answer", urgency="direct")
    for cid in store.pending_followup_conversations():
        if not _inflight.get(cid):
            await _drain_followups(cid)


def _workspace_repos(workspace: str) -> tuple[str, ...]:
    """Repo names in this workspace, so naming one counts as code evidence.

    "fix the mapper in telikos-booking-service" is unmistakably code work; the
    generic noun list alone would not always catch it.
    """
    try:
        from pathlib import Path as _P
        from . import worktrees
        root = workspace_tools.WORKSPACES.get(workspace)
        return tuple(p.name for p in worktrees.repos_in(_P(root))) if root else ()
    except Exception:                                  # noqa: BLE001
        return ()


#: A "next step" that is only waiting on a background task.
_WAITS_ON_A_TASK = re.compile(
    r"\b(?:wait(?:ing)?\s+(?:for|on)|check(?:ing)?\s+(?:on\s+)?(?:the\s+)?(?:status\s+of\s+)?|"
    r"poll(?:ing)?|monitor(?:ing)?|re-?check)\s*(?:the\s+)?task\s*#?\d+"
    # "Check if task #268 has finished; once done, call refine_task…" (8 Oct).
    r"|\bcheck(?:ing)?\s+(?:if|whether)\s+(?:the\s+)?task\s*#?\d+"
    r"|\b(?:once|when|after)\s+(?:it\s+|task\s*#?\d+\s+|it'?s\s+)?(?:is\s+|has\s+)?"
    r"(?:done|finished|finishes|completes?|completed)\b"
    # …and waiting on anything else that reports by itself: a call's outcome,
    # a reply, a notification (1 Oct: "Wait for the discuss_in_call outcome").
    r"|^\s*(?:wait(?:ing)?|keep\s+(?:checking|waiting)|poll(?:ing)?|monitor(?:ing)?)\b"
    r"|\b(?:wait(?:ing)?\s+for|until)\s+(?:the\s+|its\s+|his\s+|their\s+)?[\w\s]{0,30}?"
    r"(?:outcome|result|notification|reply|response|completion|call\s+to\s+end)\b", re.I)


def _start_turn(conv: dict, user_text: str, sink, channel: str) -> asyncio.Task:
    frontdesk.record("brain", channel)
    job = asyncio.create_task(_conducted_turn(conv, user_text, sink, channel))
    _inflight[conv["id"]] = job
    job.add_done_callback(lambda j: _clear_inflight(j, conv["id"]))
    return job


#: How many read-only questions may be answered alongside running work, across
#: all conversations. A bound rather than none: each one is a real brain turn, and
#: an unbounded fan-out on a phone channel is how a burst of messages becomes a
#: burst of billing.
SIDE_TURNS_MAX = int(os.environ.get("ASTA_SIDE_TURNS_MAX", "2"))
_side_turns: set[asyncio.Task] = set()


#: How long a side answer is still news to the main brain.
SIDE_NOTE_SECONDS = 2 * 3600


def _note_side_answer(cid: str, asked: str, answer: str, now: float | None = None) -> None:
    """Remember a side answer for the main brain's next turn."""
    try:
        kept = json.loads(store.kv_get(f"side_said:{cid}") or "[]")
    except ValueError:
        kept = []
    kept.append({"q": asked[:600], "a": answer[:1500], "at": time.time() if now is None else now})
    store.kv_set(f"side_said:{cid}", json.dumps(kept[-3:]))


def _with_side_answers(cid: str, text: str, now: float | None = None) -> str:
    """`text`, preceded once by what side turns told him since the last turn.

    The main brain's CLI session never saw them. 5 Nov: a side turn named the
    service a field was dropped in; the main brain, not knowing, asked him to
    choose between that service and another, and he had to point out that it
    had "just now" told him. Consumed on use: after this the session has it.
    """
    raw = store.kv_get(f"side_said:{cid}") or ""
    if not raw:
        return text
    store.kv_del(f"side_said:{cid}")
    now = time.time() if now is None else now
    try:
        notes = [n for n in json.loads(raw) if now - float(n.get("at", 0)) < SIDE_NOTE_SECONDS]
    except (ValueError, TypeError, AttributeError):
        return text
    if not notes:
        return text
    said = "\n".join(f"Arun: {n['q']}\nYou answered: {n['a']}" for n in notes)
    return (f"[While you were busy, a separate read-only turn answered him. You did not "
            f"see it until now; he did. Build on it, or say plainly where it was wrong:\n"
            f"{said}]\n\n{text}")


def forget_cases_told(cid: str) -> None:
    """A new session has been told nothing: every case is told to it again.
    13 Nov: a case told at 18:04 was skipped for the session started at 18:16."""
    for key in store.kv_like(f"case_told:{cid}:%"):
        store.kv_del(key)


#: How long a case told to the chat brain stays told within its session.
CASE_TOLD_SECONDS = 30 * 60


_PRONOUN = re.compile(r"\b(?:she|her|hers|he|him|his|they|them)\b", re.I)
#: How recent a chat must be to be "the one" a bare "she" means.
PRONOUN_CASE_SECONDS = 30 * 60


def _case_he_means(cid: str, text: str, now: float | None = None) -> str:
    """The open case a name-less message is about, or "" when that is a guess.

    6 Nov 13:03: "It is not code, she asking ur option for the work she coding"
    named nobody, so the chat brain answered without her case and sent her to a
    class in another repo. Two sources, in order: the draft waiting for his yes
    (he is talking about its recipient), else the ONE open case whose chat moved
    in the last half hour. Two candidates guess nothing.
    """
    from . import answers, responder
    open_cases = responder.handed_chats(now)
    if not open_cases:
        return ""
    staged = loop.awaiting(cid)
    if staged:
        hit = [c for c in open_cases if answers.is_for(staged, c)]
        if len(hit) == 1:
            return hit[0]
    if not _PRONOUN.search(text or ""):
        return ""
    now = time.time() if now is None else now
    recent = [c for c in open_cases
              if store.teams_messages(chat=c, since=now - PRONOUN_CASE_SECONDS, limit=1)]
    return recent[0] if len(recent) == 1 else ""


def _with_open_case(cid: str, text: str, now: float | None = None) -> str:
    """`text`, preceded once by the open case of the person it names.

    5 Nov: the chat brain read logs and answered in-conversation while tasks on
    the same case reached other conclusions; nothing put them side by side, and
    it told him two different services in six minutes. Once per case per half
    hour: the CLI session holds it after that.
    """
    from . import responder
    chat, held = responder.case_for_text(text, now)
    if not held:
        chat = _case_he_means(cid, text, now)
        held = responder.case_so_far(chat, chat, now) if chat else ""
    if not held:
        return text
    now = time.time() if now is None else now
    key = f"case_told:{cid}:{chat.lower()[:60]}"
    if now - float(store.kv_get(key) or 0) < CASE_TOLD_SECONDS:
        return text
    store.kv_set(key, str(now))
    return (f"[This message is about {chat}'s open case. What it holds — build on it, "
            f"and name anything you overturn:{held}]\n\n{text}")


def _with_debug_hints(cid: str, user_text: str, text: str) -> str:
    """`text`, preceded by where a debugging turn must look (app/debug_hints.py)."""
    try:
        from . import debug_hints
        block = debug_hints.hints(cid, user_text, text)
    except Exception:                                          # noqa: BLE001
        return text
    return f"{block}\n\n{text}" if block else text


def _with_open_reply(cid: str, text: str) -> str:
    """`text`, preceded by where the reply he is working on goes, when that is a
    group: told up front, the brain stages it there the first time instead of
    to the person 1:1 (agent._route_recipient still holds either way)."""
    from . import loop
    ctx = loop.reply_context(cid)
    if not ctx.get("group"):
        return text
    who = ctx.get("who") or "someone"
    return (f"[Open reply: {who} asked in the group {ctx['to']}. A reply to them goes to "
            f"that group (to_group=true) unless Arun names someone else or says 1:1.]\n\n{text}")


def _keep_side_answer(cid: str, side_id: str, asked: str, channel: str) -> None:
    """Copy a side turn's answer into the main conversation before it is deleted."""
    with contextlib.suppress(Exception):
        replies = [m["content"] for m in store.list_ui_messages(side_id)
                   if m["role"] == "assistant" and (m["content"] or "").strip()]
        if not replies:
            return
        answer = "\n\n".join(replies)
        store.add_ui_message(cid, "user", asked, {"channel": channel, "side": True})
        store.add_ui_message(cid, "assistant", answer, {"channel": channel, "side": True})
        _note_side_answer(cid, asked, answer)


def _start_side_turn(conv: dict, user_text: str, sink, channel: str) -> asyncio.Task | None:
    """Answer a read-only question WITHOUT waiting for the running turn.

    Arun asked for a PR's CI status while an implementation was running and was
    told "still finishing the previous one". Reading a PR does not conflict with
    writing code — the serialisation was protecting the conversation, not the repo.

    Two things keep this safe rather than clever:

    * The turn is READ-ONLY, enforced by the toolset and not by the classifier
      being right. `capabilities.READ_ONLY_TURN` is set before the task is
      created, and asyncio copies the context at that moment — so it holds for
      this turn and everything it awaits, and not for the turn already running.
    * It does not touch `_inflight`, so the primary turn still owns redirect,
      augment and cancellation. A side turn is an answer, never the work.
    """
    # Without native MCP reads a CLI would need an unrestricted shell to inspect
    # PRs or Teams. Do not call that read-only just because a prompt says so.
    if agent_mod.is_cli(conv["model"]) and not copilot_cli.mcp_cli_enabled():
        return None
    live = {t for t in _side_turns if not t.done()}
    _side_turns.clear()
    _side_turns.update(live)
    if len(live) >= SIDE_TURNS_MAX:
        return None
    # A CLI session cannot be resumed concurrently. Give this read-only question
    # a short-lived session with a snapshot of the chat context, not the writing
    # turn's session or its lock.
    side = store.create_conversation(conv["model"], conv.get("workspace"))
    recent = store.list_ui_messages(conv["id"])[-6:]
    context = "\n".join(
        f"{m['role']}: {m['content'][:500]}" for m in recent
        if m["role"] in ("user", "assistant"))
    store.update_conversation(side["id"], title="Read-only side answer",
                              summary=(conv.get("summary") or "")[-2000:])
    side = store.get_conversation(side["id"])
    query = (f"{user_text}\n\nRecent conversation context (for reference only):\n"
             f"{context}") if context else user_text

    async def run_side():
        try:
            await _conducted_turn(side, query, sink, channel)
        finally:
            _keep_side_answer(conv["id"], side["id"], user_text, channel)
            store.delete_conversation(side["id"])

    token = capabilities.READ_ONLY_TURN.set(True)
    try:
        frontdesk.record("brain", f"{channel} side")
        job = asyncio.create_task(run_side())
    finally:
        # The task kept the read-only context; this turn's caller must not.
        capabilities.READ_ONLY_TURN.reset(token)
    _side_turns.add(job)
    job.add_done_callback(_side_turns.discard)
    return job


async def _conducted_turn(conv0: dict, first_text: str, sink, channel: str) -> None:
    """Wrapper that guarantees delivery. See _conduct for the actual loop.

    Whatever happens in there — a raise, a pause, a staged send, a backstop
    firing — the sink is closed on the way out, so anything it buffered reaches
    the channel. Nothing about "did the turn succeed" may decide "did he hear
    back", because the case where he most needs to hear back is the failure."""
    try:
        await _conduct(conv0, first_text, sink, channel)
    finally:
        if hasattr(sink, "close"):
            with contextlib.suppress(Exception):
                await sink.close()
        cid = conv0["id"]
        if _inflight.get(cid) is asyncio.current_task():
            _inflight.pop(cid, None)
            if not asyncio.current_task().cancelling():
                await _drain_followups(cid)


# A single turn may not exceed this, whatever it is doing. The CLI brains have
# their own 300s ceiling, but it covers only the part where output is being
# pumped — the Teams/Outlook pre-fetch before the process spawns, and the wait
# for it to exit afterwards, both sat outside every timeout. That is how one
# message went unanswered for three hours. This is the backstop: deliberately
# above the CLI's own limit, so the brain's clearer error normally wins and this
# only catches a hang nobody anticipated.
TURN_CEILING = float(os.environ.get("ASTA_TURN_CEILING", "420"))


async def _conduct(conv0: dict, first_text: str, sink, channel: str) -> None:
    """Run a turn, then fold in anything buffered while it ran — and, when nothing
    is buffered, drive the model's own next step instead of idling. The just-finished
    work is already in the persisted history, so each continuation builds on top with
    nothing re-sent and the cache prefix byte-stable.

    Order of precedence after every turn: a staged outward send interrupts to ask
    Arun first; then his own interjections (augments, follow-ups) always win; and only
    if he left nothing does the loop auto-continue, bounded by ASTA_LOOP_MAX_STEPS."""
    cid = conv0["id"]
    text = first_text
    # "What are you doing?" must never queue behind the doing. The local status
    # answer already existed, but it lived INSIDE the turn, which is inside the
    # per-conversation lock — so the one question that is only ever asked while
    # something is running was the one question that could not be answered until
    # it stopped. He asked at 22:45, four minutes into a live turn, and got the
    # reply at 22:48 when the work finished: by then it answered itself.
    #
    # It costs no brain and no session, so it does not need the lock at all.
    if activity.is_status_ask(text):
        store.add_ui_message(cid, "user", text, {"channel": channel})
        reply = await asyncio.to_thread(activity.summary)
        await sink.send({"type": "delta", "text": reply})
        store.add_ui_message(cid, "assistant", reply,
                             {"via": "local-status", "channel": channel})
        await sink.send({"type": "done", "tools": []})
        return
    loop.reset_steps(cid)                        # the step budget is per user message
    while True:
        conv = store.get_conversation(cid) or conv0
        conv["model"] = conv0["model"]          # honour the model picked for THIS message
        conv["workspace"] = conv0.get("workspace")
        async with _turn_lock(cid):
            try:
                await asyncio.wait_for(_run_turn(sink, conv, text, channel),
                                       timeout=TURN_CEILING)
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, TimeoutError):
                loop.clear(cid)
                # Say it in the words the failure actually has for him: the brain
                # stopped answering, here is how to get moving again. A checkpoint
                # is saved so switching picks up rather than starting over.
                resume.save(cid, text, conv.get("model", "brain"), "", channel,
                            why=f"{conv.get('model', 'the brain')} stopped responding")
                with contextlib.suppress(Exception):
                    await sink.send({"type": "error", "message":
                                     f"{conv.get('model', 'That brain')} stopped responding after "
                                     f"{int(TURN_CEILING // 60)} min, so I gave up on it rather "
                                     f"than leave you waiting. Say “use claude cli” (or another "
                                     f"brain) and I'll carry on from here."})
            except Exception as exc:            # a tool/model failure must not kill the socket
                loop.clear(cid)                 # a failed turn ends the loop, doesn't spin
                with contextlib.suppress(Exception):
                    await sink.send({"type": "error", "message": f"{type(exc).__name__}: {exc}"})

        intent = loop.take(cid) if loop.enabled() else None
        _settle_feedback(cid, intent)

        # A drafted outward send is the one thing that interrupts everything: show it
        # and wait for his yes/no — nothing leaves the machine unconfirmed.
        if intent and intent["kind"] == "send":
            loop.stage(cid, intent)
            _revision_staged(cid, intent)
            await _present_staged_send(sink, cid, intent, channel)
            # What he typed WHILE this turn ran was typed before the draft was
            # shown, so it is not an answer to it — and it must not vanish.
            # "post that, send the PR to Vinish for review…" was acknowledged
            # with "I'll answer this right after" and never answered (30 Sep).
            return

        pending = _addenda.pop(cid, None)
        if pending:
            text = ("While you were working, add / adjust the following on top of what "
                    "you just did:\n" + "\n".join(f"- {p}" for p in pending))
            continue
        # Arun left nothing to do — so if the model said it wasn't finished, run its
        # next step itself rather than stopping and waiting for a message.
        if intent and intent["kind"] == "continue" and _WAITS_ON_A_TASK.search(
                intent.get("next_step") or ""):
            # Waiting is not a step. "Check task #185 status again…" ran three
            # turns of "still running" onto his phone (30 Sep); the task tells
            # him itself when it reaches a gate or finishes.
            intent = None
        if intent and intent["kind"] == "continue":
            if loop.budget_left(cid):
                loop.bump_steps(cid)
                step = intent["next_step"] or "continue the task"
                await sink.send({"type": "note", "text": f"🔁 {step}"})
                text = (f"Continue now — do not wait for me. The next step you named: {step}\n"
                        "Keep going until the whole task is done. If you draft anything to send "
                        "outside this chat, stage it with prepare_to_send instead of sending it.")
                continue
            # Say WHICH budget ran out. "Paused" with no reason reads like a bug;
            # "I've been at this 10 minutes" tells him whether to push or rethink.
            reason = (f"been at this {int(loop.elapsed(cid) // 60)} min"
                      if not loop.time_left(cid) else
                      f"auto-continued {loop.max_steps()} steps")
            await sink.send({"type": "note", "text":
                             f"⏸ Paused — {reason}, so it can't run away with your time. "
                             "Say “continue” to keep going."})
        return


def _known_threads() -> list[str]:
    """Distinct chat names Asta has actually read messages in."""
    # Every chat ever read, not the first 800 rows: those are the OLDEST, so
    # everyone he started talking to recently was "no messages on record" (6 Nov).
    try:
        with store._connect() as conn:
            rows = conn.execute("SELECT DISTINCT chat FROM teams_messages WHERE chat <> ''").fetchall()
    except Exception:                                          # noqa: BLE001
        return []
    return sorted({(r[0] or "").strip() for r in rows if (r[0] or "").strip()})


def _recipient_warning(intent: dict) -> str:
    """Say when the name he is approving is not the thread he actually talks in.

    What he approves is the NAME the model typed, and Teams opens whatever that
    name resolves to. "Blake" resolves to a real, EMPTY 1:1 — while the person he
    actually talks to is "Stone Blake Rivers". The message would have gone
    to the wrong person and the approval would have looked completely normal.

    Answered from threads Asta has already read, so it costs nothing and cannot
    fail. His rule from the first week: verify sends, never assume.
    """
    to = (intent.get("to") or "").strip()
    if not to or intent.get("channel") not in ("teams", "chat"):
        return ""
    known = _known_threads()
    if not known:
        return ""
    low = to.lower()
    if any(low == k.lower() for k in known):
        return ""                                   # exactly the thread he uses
    near = [k for k in known if low in k.lower()]
    if len(near) == 1:
        return (f"⚠️ You talk to **{near[0]}** — “{to}” may open a different "
                f"chat with a similar name.\n\n")
    if len(near) > 1:
        return (f"⚠️ “{to}” matches {len(near)} of your threads "
                f"({', '.join(near[:3])}) — name the person in full.\n\n")
    return (f"⚠️ No messages on record with **{to}** — check this is the right "
            f"person before it goes out.\n\n")


def _senior(intent: dict) -> bool:
    from . import senior
    return (intent.get("channel") or "teams") in ("teams", "chat") \
        and not intent.get("to_group") and senior.is_senior(intent.get("to") or "")


async def _present_staged_send(sink, cid: str, intent: dict, channel: str) -> None:
    """Show Arun a drafted outward message and ask before it is sent. The draft is
    persisted as an assistant turn so it survives in history, and the loop waits:
    his next message is routed as the yes/no (see _dispatch)."""
    # A group is named as a group. The difference between a 1:1 and a fourteen-person
    # thread is the whole risk of the question being asked, and "to *Alex*" and
    # "to *prod issue - triaging*" look identical when skimmed on a phone.
    where = "👥 GROUP " if intent.get("to_group") else ""
    to = f" to {where}*{intent['to']}*" if intent.get("to") else ""
    body = (f"📤 Ready to send{to} on **{intent.get('channel', 'chat')}** — can I send this?\n\n"
            f"———\n{intent.get('what', '')}\n———\n\n"
            + (f"📎 Attached: {', '.join(Path(f).name for f in intent['files'])}\n\n"
               if intent.get("files") else "")
            + _recipient_warning(intent)
            + ("🔒 *Manager and above* — this goes only on your “send”. Check every word.\n\n"
               if _senior(intent) else "") +
            "Reply “send” to confirm, or tell me what to change.")
    store.add_ui_message(cid, "assistant", body, {"via": "loop-confirm-send", "channel": channel})
    await sink.send({"type": "delta", "text": body})
    if channel == "web":
        await sink.send({"type": "done", "tools": []})


_ANSWER_CMD = re.compile(r"^\s*answer\s+#?(\d+)\s+(.+)$", re.I | re.S)
# A clear no to an offer — so "not now" closes it instead of being mistaken for
# the destination in the share-the-build step.
_DECLINE = re.compile(r"^\s*(no|nope|nah|not now|later|skip|ignore|drop it|leave it|"
                      r"don'?t|stop|👎|❌)\s*[.!]*\s*$", re.I)


#: "no ignore rajendra request, dont need to do anything" — a refusal that names
#: what it refuses. _DECLINE only knew the bare word.
_DECLINE_LEAD = re.compile(r"^\s*(?:no|nope|nah|ignore|skip|drop|leave|don'?t|dont)\b", re.I)
_NOT_A_NAME = {"request", "requests", "asks", "change", "code", "task", "please", "need",
               "anything", "nothing", "this", "that", "them", "him", "her", "it"}


def _subject_names(o) -> set[str]:
    """The person (or thing) an offer is about, as words he would type."""
    return {w for w in re.findall(r"[a-z]{4,}", (getattr(o, "subject", "") or "").lower())
            if w not in _NOT_A_NAME and w not in {"asks", "wants", "code", "change"}}


def _about_offer(text: str, o) -> bool:
    """His words name who the open offer is about."""
    words = set(re.findall(r"[a-z]{4,}", (text or "").lower()))
    return bool(o is not None and words & _subject_names(o))


def _declines_offer(text: str, o) -> bool:
    """A plain no, or a no that names the offer's subject (8 Oct: his "no ignore
    rajendra request" stopped task #268 instead of dropping Rajendra's ask)."""
    return bool(_DECLINE.match(text or "")) or bool(
        _DECLINE_LEAD.match(text or "") and _about_offer(text, o))


def _offer_prompt(o, where: str = "") -> str:
    """Turn an accepted offer into the instruction that does the work.

    Each step ends by staging the NEXT offer, which is what makes the chain run:
    analyse → fix → share, with his yes between every pair.

    An offer that brought its own `action` uses it. That is what lets the loop
    cover work nobody wrote a branch for — implement this ticket, chase that
    review, update the status — instead of only the three CI steps below.
    """
    ctx = f"Context:\n{o.context}\n\n"
    if o.action:
        extra = f"\n\nHis answer: {where}" if where else ""
        return (f"{ctx}Arun approved this next step:\n{o.action}{extra}\n\n"
                f"Carry it out now — do not wait for further confirmation on the step "
                f"itself. If anything you produce needs to leave this chat, stage it with "
                f"prepare_to_send. When you are done, report in a few lines and, if there "
                f"is an obvious next step, offer it with propose_next rather than doing it.")
    if o.kind == "analyse":
        return (f"{ctx}Arun approved analysing this failure. Work it as a senior engineer on THIS "
                f"codebase, not a log reader:\n"
                f"1. Pull the failing job's log (gh run view) and find the exact failing "
                f"step / test / assertion — the real error, not the summary line.\n"
                f"2. Open the actual code and this project's context/conventions, and trace the "
                f"failure to its ROOT CAUSE in the code — the thing that, if changed, stops it. "
                f"Not the symptom in the log.\n"
                f"3. If you cannot be sure without reproducing it, SAY SO and write the smallest "
                f"failing test (or mock) that reproduces it — a confirmed repro is how we know "
                f"it's the real bug and not a guess. Tell Arun that's what you're doing.\n"
                f"4. Report in a few lines: what broke, the root cause (file:line), how it "
                f"reproduces, and the smallest correct fix that fits how this codebase already "
                f"does things.\n"
                f"Do NOT change production code yet. End by asking whether to fix it and raise the PR.")
    if o.kind == "raise_pr":
        return (f"{ctx}Arun approved the fix. Do it the way a careful engineer would:\n"
                f"1. On a branch, first make sure a test reproduces the bug and FAILS for the "
                f"right reason (write it if the analysis didn't already).\n"
                f"2. Make the smallest fix that follows this codebase's existing patterns.\n"
                f"3. Confirm that test now passes AND the wider suite is still green — if it "
                f"isn't, stop and report, don't paper over it.\n"
                f"4. Raise the PR from his personal account; title and body state the root cause "
                f"and the fix in plain terms.\n"
                f"Report the PR link in one line, then ask where he wants the build shared for approval.")
    if o.kind == "share_build":
        dest = where or "wherever he just named"
        return (f"{ctx}Arun wants the build shared with: {dest}. Draft the message announcing it "
                f"(include the PR link and what changed), then stage it with prepare_to_send — "
                f"do NOT send it yourself.")
    return f"{ctx}Arun approved: {o.prompt}. Carry it out, then report back in one line."
# A bare yes to "can I send this?" — anything else is treated as change-requests.
#: A yes, as he types it. Bare words used to be all that counted: "yes post it"
#: (14 Oct, the Request-changes review on booking PR 1483) read as a NEW ask, the
#: brain staged a second copy and asked again. Now a yes may carry the verb it
#: approves — post, send, submit, approve, proceed — and a "now" or "please"; a
#: yes that carries an instruction ("yes but shorter", "yes we don't want …")
#: still is not one.
_AFFIRM = re.compile(
    r"^\s*(?:(?:yes|yep|yeah|y|ok(?:ay)?|sure|pls|please)[,\s]+)*"
    r"(?:send(?:\s+it)?|yes|yep|yeah|y|ok(?:ay)?(?:\s+(?:send|do\s+it))?|"
    r"go(?:\s+ahead)?(?:\s+and\s+send(?:\s+it)?)?|"
    r"confirm|do\s+it|proceed|approved?|submit(?:\s+it)?|ship\s+it|"
    r"post(?:\s+(?:it|this|that|the\s+(?:review(?:\s+comments?)?|comments?)))?|👍|✅)"
    # "yes send it as is" (27 Oct, a dictated note to a colleague) was read as an edit
    # and the same draft came back for a third yes.
    r"(?:[,\s]+(?:now|please|pls|go\s+ahead|do\s+it|post\s+it|send\s+it|"
    r"as\s+(?:it\s+)?is|as\s+written|exactly(?:\s+as\s+(?:it\s+is|written))?|"
    r"like\s+that|the\s+same))*\s*[.!]*\s*$",
    re.I)
#: "send to Sameer", "send Sameer's one", "send to Sameer as well", "ok send Vinish".
_SEND_TO = re.compile(
    r"^\s*(?:(?:no|ok(?:ay)?|yes|pls|please)[,\s]+)*send(?:\s+it)?\s+(?:to\s+)?"
    r"([a-z][\w.' -]*?)(?:'s)?(?:\s+(?:the\s+)?(?:one|draft|reply|msg|message|answer|update|"
    r"notes|findings|analysis|comments?|review(?:\s+(?:comments?|notes|findings))?))?"
    r"(?:\s+(?:as\s+well|also|too|now|bro|pls|please))*\s*[.!]*$", re.I)
#: "send the previous msg", "no send the earlier draft message", "send the original one".
_SEND_PREVIOUS = re.compile(
    r"^\s*(?:(?:no|ok(?:ay)?|yes|pls|please)[,\s]+)*send\s+(?:the\s+)?"
    r"(?:previous|earlier|original|first|old(?:er)?)\s*(?:one|draft|reply|msg|message|version)?"
    r"(?:\s+(?:one|draft|reply|msg|message|version))?\s*[.!]*$", re.I)


def _send_to_staged(text: str, staged: dict) -> bool:
    """An explicit send to the person on this draft is its approval — by any of
    their names: Teams has "Brundavanam Subha Prabhakara Sameer", he says
    "send to Sameer as well" (15 Oct; it was read as feedback and never sent)."""
    m = _SEND_TO.match(text or "")
    if not m or staged.get("channel") != "teams" or staged.get("to_group"):
        return False
    from . import answers as _answers
    return _answers.is_for(staged, m.group(1))

#: The same words spelled out, for the near-miss check below. Kept beside the
#: regex and pinned to it by a test, because two lists of "what yes looks like"
#: that drift apart is how a confirmation stops being recognised.
_AFFIRM_WORDS = ("send", "send it", "yes", "yep", "yeah", "ok", "okay",
                 "ok send", "ok do it", "go", "go ahead", "confirm", "do it")


def _slip_of(word: str, target: str) -> bool:
    """Is `word` an obvious mistype of `target` — a doubled key, or a swap?

    Narrow on purpose. Only two shapes count: a character duplicated next to
    itself ("sendd", "yess", "okk") and two neighbours swapped ("sedn"). Neither
    can land on a different real word.

    Substitution and deletion are excluded, and that exclusion is the whole
    safety of this. They are exactly the edits that collide: "sent" is one
    substitution from "send" and means the opposite; "n" is one from "y"; "no"
    is one from "go". A confirmation releases an irreversible outward act, so
    the tolerance has to be narrower than the mistake it forgives.
    """
    if len(target) < 2 or not word or word == target:
        return False
    if len(word) == len(target) + 1:
        for i in range(len(word)):
            if word[:i] + word[i + 1:] != target:
                continue
            if (i and word[i] == word[i - 1]) or (i + 1 < len(word) and word[i] == word[i + 1]):
                return True
    if len(word) == len(target):
        diff = [i for i in range(len(word)) if word[i] != target[i]]
        if len(diff) == 2 and diff[1] == diff[0] + 1:
            a, b = diff
            return word[a] == target[b] and word[b] == target[a]
    return False


def _judge_staged(cid: str, staged: dict, user_text: str) -> None:
    """His answer to a draft he did NOT approve, where the learners read it.

    A clear no is "rejected". Anything else is feedback — "amended" — recorded
    now, and completed with the edit's shape when the revision is staged (see
    `_revision_staged`). Approvals are recorded by the send itself (ops.run).
    """
    import json as _json

    from . import ledger
    target = (staged.get("to") or staged.get("channel") or "").strip()
    with contextlib.suppress(Exception):
        if _DECLINE.match((user_text or "").strip()):
            ledger.record("send", target, "rejected", channel=staged.get("channel"))
            return
        row = ledger.record("send", target, "amended", channel=staged.get("channel"))
        store.kv_set(f"amending:{cid}", _json.dumps(
            {"id": row, "before": staged.get("what") or "", "to": target}))


def _case_anchor(staged: dict) -> str:
    """The case a corrected draft is about, restated for the revision.

    18 Nov: "check whether we sent to TMS and got the ack" was applied to the
    booking the rejected answer had wandered to, not the one the colleague asked
    about — a second wrong answer on the same wrong booking."""
    from . import booking_case
    case = booking_case.case_for(staged.get("task_id"))
    if not case.get("ids"):
        return ""
    where = f" in {case['env']}" if case.get("env") else ""
    asked = f" Their question: «{case['question']}»." if case.get("question") else ""
    out = (f"\n\nThe draft answers {staged.get('who') or 'them'} about "
           f"{', '.join(case['ids'][:3])}{where}.{asked} Check his point against THAT "
           f"booking's own logs; a booking the earlier answer found is not this case.")
    # The same evidence the draft stood on, so his correction is weighed against
    # what was read, not against a fresh fetch that may see other data.
    from . import temporal
    snap = booking_case.snapshot_for(case["ids"][0])
    regs = (booking_case.regressions_for(case["ids"][0]) or {}).get("items") or []
    if regs:
        out += "\nWhat got worse before the failure: " + "; ".join(
            temporal.regression_line(g) for g in regs[-2:])
    if snap:
        out += ("\nEvidence read for this case (reuse it; fetch again only for what it "
                "lacks or a later time):\n" + snap["text"][:6000])
    return out


def _set_aside(cid: str, staged: dict, said: str, outcome: str) -> bool:
    """Put a waiting draft back in the queue, to come up again. False when it is
    not one that is owed (no words, or neither an answer nor addressed)."""
    if not (staged.get("what") and (staged.get("type") == "answer" or staged.get("to"))):
        return False
    from . import answers as _answers
    back = {k: v for k, v in staged.items() if k != "_shown"}
    if back.get("type") != "answer":
        back.update(type="answer", his_draft=True, who=back.get("to") or "them",
                    need=back.get("need") or "the message you asked me to draft")
    back["_at"] = time.time()      # undated or old reads as stale and is retired
    _answers._enqueue(back)
    store.record_outcome("turn", outcome, subject=cid, detail=(said or "")[:200])
    return True


#: The draft his message was read as feedback on, until the turn shows whether it
#: was: a revision staged means it was; nothing staged and no "no" means it was
#: something else, and the draft is kept. 13 Nov: "how many Teams chats …? just
#: the number" under a colleague's reply was answered "1" — and the reply, read as
#: feedback before the brain ran, was gone.
_under_feedback: dict[str, tuple[dict, str, float]] = {}

_SAYS_NO = re.compile(r"^\s*(?:no|nope|nah|ignore|skip|drop|leave|cancel|stop|scrap|"
                      r"don'?t|dont|not\s+now)\b|\b(?:don'?t|do\s+not|never)\s+send\b", re.I)


def _plain_quotes(text: str) -> str:
    """Phone keyboards type ’ and “ — "Don’t send" missed every \bdon'?t\b (18 Nov)."""
    return (text or "").translate(str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'",
                                                 "\u201c": '"', "\u201d": '"'}))


#: Keep it, don't send it, don't ask again: "hold on it", "put on hold", "park it".
_HOLD_WORDS = re.compile(r"\b(?:on\s+hold|hold\s+(?:on\s+)?(?:it|this|that|off|them)|hold\b(?!\s+on\s*,)"
                         r"|park\s+(?:it|this|that)|keep\s+(?:it|this|that)\s+(?:aside|for\s+later|on\s+hold)"
                         r"|not\s+now|later)\b", re.I)
#: Throw it away: "ignore this", "drop the Ravi msg", "already merged and shared".
_DROP_WORDS = re.compile(r"^\s*(?:no|nope|nah)\b|\b(?:ignore|drop|skip|cancel|scrap|discard"
                         r"|forget\s+(?:it|this|that|about\s+it)|leave\s+(?:it|this|that)"
                         r"|no\s+need|not\s+(?:needed|required)"
                         r"|(?:don'?t|dont|do\s+not|never)\s+send"
                         r"|already\s+(?:merged|shared|sent|done|answered|replied|told|fixed|handled|closed))\b",
                         re.I)
#: Words that change or redirect the draft — then it is feedback, not a verdict.
_REVISES = re.compile(r"\b(?:shorter|longer|rephrase|reword|tone|change|replace|mention|include|"
                      r"instead|rather|add|say|write|attach|link|use|tell\s+(?:him|her|them)|"
                      r"ask\s+(?:him|her|them))\b", re.I)
_SENDS = re.compile(r"\bsend\b", re.I)
_NEGATION_BEFORE = re.compile(r"(?:don'?t|dont|do\s+not|never|not)\s*$", re.I)


#: "Send", "send it", "ok send now" — a send that names no one.
_BARE_SEND = re.compile(r"^\s*(?:(?:ok(?:ay)?|yes|yeah|pls|please)[,\s]+)*send"
                        r"(?:\s+(?:it|this|that|the\s+(?:draft|msg|message|reply)|now|pls|please|bro))*\s*[.!]*$",
                        re.I)
#: How recently a draft must have left the line for a bare "send" to mean it.
SHELF_BARE_SECONDS = 15 * 60


def _send_from_shelf(text: str) -> tuple[dict | None, str]:
    """Nothing staged, and he says send: the draft he was shown, or why not.

    18 Nov: a draft reached his phone two minutes after it was shown — six
    seconds after it had been dropped because he had replied in Teams himself.
    His "Send" got "nothing is staged, both were put on hold" (not why), and his
    "Send to Ravi" went to a brain that wrote and sent NEW words as him.
    Returns (draft to stage and send as shown, "") — or (None, line to tell
    him) — or (None, "") when this is not about a shelved draft at all."""
    from . import answers as _answers
    raw = _plain_quotes(text).strip()
    m = _SEND_TO.match(raw)
    name = m.group(1) if m and not _SEND_PREVIOUS.match(raw) else ""
    if name and _answers.name_tokens(name):
        queued = _answers.pick(name)
        if queued:
            return {**queued, "type": queued.get("type") or "answer"}, ""
        found = _answers.shelved(name)
        if not found:
            return None, ""
        entry = found[0]
        # He named the person: that is his word to send it, whatever it was
        # shelved for — dropped, held, retired, or answered by him already.
        loop.unreject(entry)
        return _answers.unshelve(entry), ""
    if not _BARE_SEND.match(raw):
        return None, ""
    from . import offers
    open_offer = offers.pending()
    if open_offer is not None and open_offer.op:
        # An offer that posts something (a recorded review…) reads his bare
        # "send". One that only asks "want me to plan it?" does not: on the
        # live data an old plan offer was re-asked in answer to "Send".
        return None, ""
    since = time.time() - SHELF_BARE_SECONDS
    # One he dropped is not what a bare "send" means; naming the person still is.
    recent = [r for r in _answers.shelved(since=since) if r.get("_reason") != "dropped"]
    shown = _answers.recently_shown_queued(since)
    if not recent and not shown:
        return None, ""
    if len(recent) + len(shown) > 1:
        names = [r.get("to") or r.get("who") or "?" for r in recent + shown]
        return None, ("Nothing is in front of you right now, and more than one draft "
                      "left recently — " + ", ".join(dict.fromkeys(names))
                      + ". Say “send to <name>” for the one you mean.")
    if shown:
        item = _answers.take_queued(shown[0])
        return ({**item, "type": item.get("type") or "answer"}, "") if item else (None, "")
    entry = recent[0]
    who = entry.get("to") or entry.get("who") or "them"
    first = who.split()[0]
    at = time.strftime("%H:%M", time.localtime(float(entry.get("_shelved") or 0)))
    why = {
        "answered_by_him": f"you replied to {who} yourself in Teams, so I dropped it at {at}",
        "dropped": f"you said to drop it at {at}",
        "held": f"you put it on hold at {at}",
        "retired": f"it was retired unanswered at {at}",
    }.get(entry.get("_reason"), f"it left the queue at {at}")
    if entry.get("_reason") == "retired":
        loop.unreject(entry)
        return _answers.unshelve(entry), ""
    return None, (f"Nothing was sent. The draft to {who} isn't waiting — {why}. "
                  f"Say “send to {first}” to send it exactly as shown.")


def _draft_verdict(text: str) -> str:
    """"drop", "hold", or "" — his reply to a waiting draft, decided in code.

    18 Nov: "Already merged and shared. Ignore this" and "Don’t send any msg,
    hold on it now" went to a brain as revision feedback. The brain said "not
    sending"; then `_SAYS_NO`, anchored to the first word and blind to ’, read
    "not about it" and queued both drafts to be asked again. One reading, here,
    before any brain runs. A message that also edits or redirects the draft
    ("no, ask him to use develop") is not a verdict — it stays feedback."""
    raw = _plain_quotes(text).strip()
    if not raw or raw.endswith("?") or _ASKS_WHAT_HAPPENED.search(raw):
        return ""
    if _REVISES.search(raw):
        return ""
    for m in _SENDS.finditer(raw):
        # "No send the previous msg" is a send, not a no; "don't send" is a no.
        if not _NEGATION_BEFORE.search(raw[:m.start()].rstrip()):
            return ""
    if _HOLD_WORDS.search(raw):
        return "hold"
    if _DROP_WORDS.search(raw):
        return "drop"
    return ""


def _same_chat(a: str, b: str) -> bool:
    """One recipient under the names a send and a draft give it ("Alex" / "Alex
    Kumar (You)", a group's member list with "+2" or "+3"). 13 Nov: a test send
    to his own chat was taken as acting on a group draft, and the draft was lost."""
    from . import responder
    ka, kb = responder._chat_key(a), responder._chat_key(b)
    ka, kb = re.sub(r"\s*\(you\)$", "", ka), re.sub(r"\s*\(you\)$", "", kb)
    return bool(ka and kb) and (ka == kb or ka.startswith(kb + " ") or kb.startswith(ka + " "))


def _settle_feedback(cid: str, intent: dict | None) -> None:
    """After the turn: a staged revision means it WAS feedback (the old draft
    stays refused). No revision and no "no" means it was something else: the
    draft's words are un-refused and it is set aside to come up again."""
    held = _under_feedback.pop(cid, None)
    if not held or (intent and intent.get("kind") == "send"):
        return
    staged, said, at = held
    verdict = _draft_verdict(said) or ("drop" if _SAYS_NO.search(_plain_quotes(said)) else "")
    if verdict:
        from . import answers as _answers
        _answers.shelve(staged, "held" if verdict == "hold" else "dropped", said)
        loop.end_reply(cid)
        return
    # A send the turn started (or tried) acted on the draft just as a staged
    # revision does. 13 Nov: the brain sent its revision straight out, and the
    # draft was "kept — not about it" and offered again.
    # Its chat or its person: 13 Nov a group draft's revision was sent to the
    # colleague 1:1 — still acting on the draft. A send to anyone else is not.
    mine = [x for x in (staged.get("to"), staged.get("who")) if x]
    if any(t >= at and any(_same_chat(c, m) for m in mine) for t, c in teams_bridge.STARTED_TO) \
            or any(t >= at and any(_same_chat(c, m) for m in mine) for t, c in teams_bridge.SENT):
        return
    if _acted_on_instead(staged, said, at):
        # He answered the colleague's ask with an act ("Just approve all the PR"):
        # the turn staged or posted reviews of those PRs. 19 Nov: the reply draft
        # was "kept — not about it" and came back as "Asking again".
        from . import answers as _answers
        _answers.shelve(staged, "answered_by_him", said)
        loop.end_reply(cid)
        return
    loop.unreject(staged)
    store.kv_set(f"amending:{cid}", "")
    _set_aside(cid, staged, said, "draft kept — his message was not about it")


def _acted_on_instead(staged: dict, said: str, at: float) -> bool:
    """The turn acted on the PRs this draft is about, at his word: a review of one
    of them was staged during the turn, or his words were an approval of them."""
    from . import pr_authority
    reviewed = [o for o in offers.waiting_reviews() if o.created >= at]
    if reviewed and _about_these_prs(staged, reviewed):
        return True
    text = " ".join(str(staged.get(k) or "") for k in ("what", "need", "analysis", "source_text"))
    return pr_authority.wants_approve(said or "") and bool(
        re.search(r"\bPRs?\b|/pull/\d+|#\d{2,}", text, re.I))


def _revision_staged(cid: str, intent: dict) -> None:
    """The revised draft is ready: finish the "amended" row with how it changed."""
    import json as _json

    from . import ledger
    raw = store.kv_get(f"amending:{cid}")
    if not raw:
        return
    store.kv_set(f"amending:{cid}", "")
    with contextlib.suppress(Exception):
        pending = _json.loads(raw)
        if (intent.get("to") or intent.get("channel") or "").strip() == pending.get("to"):
            ledger.set_edit(int(pending["id"]), pending.get("before", ""), intent.get("what") or "")


def _judge_offer(kind: str, accepted: bool) -> None:
    """Which of Asta's offers he takes — "want me to plan it?", "look into it?"."""
    from . import ledger
    with contextlib.suppress(Exception):
        ledger.record("offer", kind or "next", "as_is" if accepted else "rejected")


def _affirmation(text: str) -> tuple[bool, str]:
    """(approved, what it was read as) — "" when it matched exactly.

    He replied “sendd” to a staged draft on 2026-09-07. It missed the regex by
    one key, so it was handed to the brain as revision feedback; the brain could
    make nothing of it and re-staged the identical draft. The confirmation he
    had already given cost him two more messages, a turn, and the time.

    A slip is reported rather than absorbed: the note names what it was read as,
    so a wrong reading is visible in the same breath as the send.
    """
    raw = (text or "").strip()
    if _AFFIRM.match(raw):
        return True, ""
    word = raw.rstrip(".!").strip().lower()
    if not word or _DECLINE.match(word):
        return False, ""
    for target in _AFFIRM_WORDS:
        if _slip_of(word, target):
            return True, target
    return False, ""


def _recorded_review_for(staged: dict):
    """A "pr" draft for a PR whose review is already recorded: post THAT review.

    11 Nov, booking PR 1535: the brain re-drafted a recorded review as a "pr"
    message; "send" had no call to run for it and handed it back to a brain that
    cannot post, which staged it again — twice. His own task PRs keep the
    description-note path."""
    if (staged.get("channel") or "").strip().lower() != "pr":
        return None
    target = f"{staged.get('to') or ''}"
    if tasks.resolve_task_pr(target or staged.get("what") or ""):
        return None
    pr = _pr_numbers(target)
    if len(pr) != 1 or offers.review_for_pr(pr[0]) is None:
        return None
    return offers.take_review(pr[0])


#: "PR 1535", "#1535", ".../pull/1535" — the PR numbers a line names.
_PR_NUMBER = re.compile(r"(?:\bPR\s*#?\s*|/pull/|#)(\d{2,6})\b", re.I)


def _pr_numbers(text: str) -> list[str]:
    return list(dict.fromkeys(_PR_NUMBER.findall(text or "")))


#: "task 564 send it", "post the review on PR 1535", "yes post 1535".
_POST_YES = re.compile(r"\b(?:send|post|submit|publish|go\s+ahead|yes|ok(?:ay)?|do\s+it)\b", re.I)
_POST_NO = re.compile(r"\b(?:don'?t|do\s+not|not\s+yet|hold|wait|cancel|drop|no)\b", re.I)


#: "review PR 1535", "pls review booking PR 1535", "re-review https://…/pull/1535".
_REVIEW_ASK = re.compile(r"^\W*(?:(?:hey\s+)?asta\W+)?(?:please\s+|pls\s+|kindly\s+|can\s+you\s+|"
                         r"could\s+you\s+|now\s+|again\s+)*(?:re-?)?review\b", re.I)
_REVIEW_NOT = re.compile(r"\b(?:post|send|submit|publish|result|status|findings|"
                         r"what\s+(?:did|does)|did\s+you|reply|answer)\b", re.I)
_PR_URL_ANY = re.compile(r"https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+", re.I)
_ALIAS_PR = re.compile(r"\b([A-Za-z][\w-]{1,30})\s+PR\s*#?\s*(\d{2,7})\b", re.I)


def _review_ask(text: str) -> tuple[str, str] | None:
    """(pr, repo) when his message is an order to review ONE pull request.

    12 Nov: "review PR <n>" went to a brain, which answered from memory that
    the review was "already staged" — it had been dropped; and naming the task
    it came from continued that task instead of reviewing. A review is one
    deterministic call, so it is made here, every time."""
    t = (text or "").strip()
    # "task 12 review PR 34 fresh": the task is where the PR came from, not
    # what to do — the review still runs (it continued the task, 12 Nov).
    t = re.sub(r"^\W*task\s*#?\s*\d{1,5}\b\W*", "", t, flags=re.I)
    if len(t) > 300 or not _REVIEW_ASK.search(t) or _REVIEW_NOT.search(t) or t.endswith("?"):
        return None
    urls = list(dict.fromkeys(u.rstrip("/") for u in _PR_URL_ANY.findall(t)))
    if len(urls) == 1:
        return urls[0], ""
    if urls:
        return None
    bare = _EXPLICIT_TASK_REF.sub(" ", t)
    numbers = _pr_numbers(bare)
    if len(numbers) != 1 or set(re.findall(r"\b\d{3,7}\b", bare)) - set(numbers):
        return None                        # "review PR 1535 and 1481": two of them
    from . import prname
    m = _ALIAS_PR.search(t)
    repo = prname.repo_for(m.group(1)) if m and m.group(2) == numbers[0] else ""
    return numbers[0], repo


def _review_no_longer_waiting(text: str) -> str | None:
    """"post PR N" / "PR N post it" when nothing is recorded for N: the PR number.

    Only an order to POST a review counts — "post" with a PR number, short, no
    negation — and only when no review for it waits; then nothing may improvise one."""
    t = text or ""
    if len(t) > 80 or not re.search(r"\b(?:post|send|submit|publish)\b", t, re.I) or _POST_NO.search(t):
        return None
    if re.search(r"\b(?:raise|create|open|description|desc|title|link|to\s+\w+)\b", t, re.I):
        return None          # "send the PR to Priya", "raise PR", "post the PR link" — not a review
    prs = _pr_numbers(_EXPLICIT_TASK_REF.sub(" ", t))
    if len(prs) != 1 or offers.review_for_pr(prs[0]) is not None:
        return None
    return prs[0]


def _named_review(text: str) -> str | None:
    """The PR whose recorded review he just said to post, by naming it or its task."""
    t = text or ""
    if len(t) > 160 or not _POST_YES.search(t) or _POST_NO.search(t):
        return None
    named = _explicit_task(t)
    prs = _pr_numbers(_EXPLICIT_TASK_REF.sub(" ", t))     # "task #564" is a task, not a PR
    if named is not None and not prs:
        task = store.get_task(named) or {}
        prs = _pr_numbers(f"{task.get('title') or ''}\n{task.get('prompt') or ''}")
    prs = [p for p in prs if offers.review_for_pr(p) is not None]
    return prs[0] if len(prs) == 1 else None


def _mechanical_send(staged: dict) -> dict | None:
    """The recorded call for an approved draft, or None if it needs a brain.

    Only Teams today. Email and PR bodies still go back through the model because
    nothing here composes them; chat has nowhere to send to. Returning None keeps
    those on exactly the path they were already on.
    """
    if (staged.get("channel") or "").strip().lower() == "pr":
        # A note for one of his own PRs is a recorded call too. Handed back to
        # a brain it was approved with "send" and never landed: the chat brain
        # cannot run `gh pr edit` (30 Sep, PR #1252).
        resolved = tasks.resolve_task_pr(staged.get('to') or staged.get('what') or '')
        what = (staged.get("what") or "").strip()
        if not resolved or not what:
            return None
        task, pr_url = resolved
        # Drop the brain's own lead-in ("Add to PR #1252 description (repo):").
        what = re.sub(r"^\s*add\s+(?:this\s+)?to\s+(?:the\s+)?pr\b[^\n]*:\s*\n+", "", what,
                      flags=re.I).strip()
        where = "comment" if re.search(r"\bcomment\b", staged.get("to") or "", re.I) else "description"
        return {"name": "pr_note", "args": {"task_id": task['id'], "text": what,
                                             "where": where, "pr_url": pr_url}}
    if (staged.get("channel") or "").strip().lower() != "teams":
        return None
    to, what = (staged.get("to") or "").strip(), (staged.get("what") or "").strip()
    if not to or not what:
        return None            # nothing to address it to — let the model sort it out
    args = {"to": to, "text": what, "to_group": bool(staged.get("to_group"))}
    if staged.get("files"):
        args["files"] = list(staged["files"])
    return {"name": "teams_send", "args": args}


async def _run_op(op: dict, cid: str, sink, channel: str,
                  staged: dict | None = None) -> bool:
    """Run one recorded outward call and report the outcome, success or failure.

    A send that fails leaves its draft where it was: "send" again retries the
    same words to the same chat. It used to vanish with the failure, and the
    brain then re-made it from memory — into Shabda's 1:1 instead of the group,
    and "already sent" when nothing had gone (1 Oct)."""
    if staged and op.get("name") == "teams_send":
        why = await loop.stale_draft(staged, cid)
        if why:
            # His yes is to what is in front of him now. 5 Nov: a reply drafted
            # for Vinish at 12:06 went out at 14:54 on a "go ahead" meant for a
            # task, after he had written to Vinish himself five times. Shown
            # again, re-dated, so "send" next sends it.
            loop.stage(cid, {k: v for k, v in staged.items() if k != "_at"})
            store.record_outcome("send", "held stale draft",
                                 subject=(staged.get("to") or "")[:80], detail=why)
            line = (f"⏸ Not sent to *{staged.get('to') or 'them'}* — {why}. The draft:\n"
                    f"> {(staged.get('what') or '').strip()[:600]}\n"
                    "Say *send* if it still stands, or tell me what to change.")
            store.add_ui_message(cid, "assistant", line, {"via": "staged-send", "channel": channel})
            await sink.send({"type": "note", "text": line})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return False
    if staged and staged.get("type") == "answer":
        from . import answers
        if not answers.origin_allowed(staged):
            answers._record_rejected_origin(staged)
            line = "The group answer is no longer allowed. Nothing sent."
            store.add_ui_message(cid, "assistant", line, {"via": "staged-send", "channel": channel})
            await sink.send({"type": "note", "text": line})
            await answers.next_after(cid)
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return False
    if staged and staged.get("review_origin"):
        from . import answers
        if not await answers.review_is_current(staged["review_origin"]):
            line = f"🔄 {staged['review_origin']['ref']} changed or could not be verified. " \
                   "Nothing sent; the review needs to be checked again."
            store.add_ui_message(cid, "assistant", line, {"via": "staged-send", "channel": channel})
            await sink.send({"type": "note", "text": line})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return False
    deferred = op.get("name") == "teams_send" and teams_bridge.in_a_call()
    success = False
    if deferred:
        # Asta's own call holds the Teams browser. The message goes out the
        # moment it ends — he does not have to remember to ask again.
        line = ("📞 I'm on a Teams call right now — this goes out the moment the call "
                "ends, and I'll confirm here.")
        daemon.once(f"after_call:{cid}", _send_after_call(op, cid, staged))
    else:
        try:
            line = await ops.run(op)
            success = not line.startswith("⛔ Not done")
        except Exception as exc:
            line = f"⚠️ Not sent — {type(exc).__name__}: {exc}"
            if staged:
                loop.stage(cid, staged)
                line += ("\nThe draft is still waiting — say “send” to try again, or "
                         "tell me what to change.")
    store.add_ui_message(cid, "assistant", line, {"via": "staged-send", "channel": channel})
    await sink.send({"type": "note", "text": line})
    if channel == "web":
        await sink.send({"type": "done", "tools": []})
    return success


#: How long a send waits for Asta's own call to end before giving up on it.
AFTER_CALL_SECONDS = 1800.0


async def _send_after_call(op: dict, cid: str, staged: dict | None) -> None:
    waited = 0.0
    while teams_bridge.in_a_call() and waited < AFTER_CALL_SECONDS:
        await asyncio.sleep(3)
        waited += 3
    if staged and staged.get("type") == "answer":
        from . import answers
        if not answers.origin_allowed(staged):
            answers._record_rejected_origin(staged)
            line = "The group answer is no longer allowed. Nothing was sent after the call."
            store.add_ui_message(cid, "assistant", line, {"via": "after-call", "channel": "whatsapp"})
            await notify.notify(line, "send", urgency="direct", considered=True)
            await answers.next_after(cid)
            return
    if staged and staged.get("review_origin"):
        from . import answers
        if not await answers.review_is_current(staged["review_origin"]):
            line = f"🔄 {staged['review_origin']['ref']} changed or could not be verified. " \
                   "Nothing sent; the review needs to be checked again."
            store.add_ui_message(cid, "assistant", line, {"via": "after-call", "channel": "whatsapp"})
            await notify.notify(line, "send", urgency="direct", considered=True)
            return
    try:
        line = await ops.run(op)
        if staged and not line.startswith("⛔ Not done"):
            from . import answers
            answers.sent(staged)
            await answers.next_after(cid)
    except Exception as exc:                                    # noqa: BLE001
        line = f"⚠️ Not sent after the call — {type(exc).__name__}: {exc}"
        if staged:
            loop.stage(cid, staged)
            line += "\nThe draft is still waiting — say “send” to try again."
    store.add_ui_message(cid, "assistant", line, {"via": "after-call", "channel": "whatsapp"})
    await notify.notify(line, "send", urgency="direct", considered=True)


#: "change the teams status into away", "set my status to busy", "teams status dnd".
_PRESENCE_CMD = re.compile(
    r"^\s*(?:pls\s+|please\s+)?(?:change|set|make|put|update|mark)?\s*(?:my\s+|the\s+)?"
    r"(?:teams\s+)?status\s+(?:in\s*to|into|to|as|=)?\s*"
    r"(available|online|free|busy|dnd|do not disturb|focus|brb|be right back|away|appear away|"
    r"offline|appear offline)\s*[.!]*\s*$", re.I)


#: A yes that says "send" — and nothing that could be a post on someone's work.
_SEND_WORD = re.compile(r"^\s*(?:pls\s+|please\s+)?send\b", re.I)
#: Offers that post under his name on a PR or ticket.
_POST_KINDS = ("pr_write", "jira_write")


def _draft_hash(staged: dict) -> str:
    import hashlib
    return hashlib.sha1(f"{staged.get('to')}|{staged.get('what')}".encode()).hexdigest()[:12]


def _named_words() -> set[str]:
    """First names and chat words from his chat list — what "someone" looks like."""
    try:
        rail = json.loads(store.kv_get("chatwatch_rail") or "[]")
    except (ValueError, TypeError):
        rail = []
    words: set[str] = set()
    for name in rail:
        for w in re.findall(r"[a-z]{4,}", str(name).lower()):
            words.add(w)
    return words - _GENERIC_WORDS


_GENERIC_WORDS = {"team", "group", "chat", "internal", "daily", "meeting", "slot", "time",
                  "evening", "morning", "deployment", "telikos", "booking", "sprint",
                  "demo", "support", "prod", "changes", "related", "discuss", "with",
                  "issue", "review", "scrum", "fake", "working", "requirement", "send",
                  "email", "service", "this", "that", "message", "update", "topic"}


def _asked_about_someone_else(cid: str, staged: dict) -> str:
    """Who his previous message asked to send something to, when the draft
    waiting is NOT for them — else "". A second "send" to the same draft goes."""
    if store.kv_get(f"draft_confirm:{cid}") == _draft_hash(staged):
        store.kv_del(f"draft_confirm:{cid}")
        return ""
    try:
        rows = [r for r in store.list_ui_messages(cid)[-12:] if r["role"] == "user"]
    except Exception:                                           # noqa: BLE001
        return ""
    if not rows or time.time() - float(rows[-1].get("created_at") or 0) > 600:
        return ""
    said = (rows[-1].get("content") or "").lower()
    if not re.search(r"\b(?:send|inform|tell|ping|message|reply|post|share|update)\b", said):
        return ""
    target = f"{staged.get('to') or ''} {staged.get('who') or ''}".lower()
    mine = set(re.findall(r"[a-z]{4,}", target))
    words = set(re.findall(r"[a-z]{4,}", said))
    if words & mine:
        return ""
    named = sorted((words & _named_words()) - mine)
    return ", ".join(w.capitalize() for w in named[:3])


async def _run_staged_op(o, cid: str, sink, channel: str) -> None:
    """Execute an approved outward write and say what happened, either way.

    A failure here is reported in full rather than swallowed. He said yes to a
    comment going onto a ticket; if it never landed, silence would leave him
    believing it had — and he would find out from the colleague who never got it.
    """
    try:
        line = await ops.run(o.op)
    except Exception as exc:
        line = f"⚠️ Couldn't do it — {type(exc).__name__}: {exc}"
    store.add_ui_message(cid, "assistant", line, {"via": "offer-op", "channel": channel})
    await sink.send({"type": "note", "text": line})
    if channel == "web":
        await sink.send({"type": "done", "tools": []})


# "use copilot", "switch to claude", "which model" — the model picker the web UI
# has as a dropdown. Phone channels had no equivalent, which meant the one place
# he actually reads a quota warning was the one place he could not act on it.
# Unambiguous phrasing: this IS a request to change brains, whatever it names —
# so an unknown name gets the list of real ones rather than being run as a
# message.
_MODEL_CMD = re.compile(r"^\s*(?:use|switch to|swap to|change to|model)\s+([\w.\- ]{2,40})\s*[.!]*\s*$", re.I)

# "Change the LLM model to Claude cli" matched none of the above — the verb had
# to be followed immediately by "to", and his was followed by "the LLM model". So
# the one message that could have rescued a dead brain was queued behind the dead
# brain. This absorbs whatever he calls it ("the model", "llm", "brain").
#
# It is deliberately only half a rule: it is loose enough to also match "change
# the ticket status to done", so a hit here counts ONLY when the name resolves to
# a brain that exists. Loose about how he says it, strict about what he names.
_MODEL_CMD_LOOSE = re.compile(
    r"^\s*(?:use|switch|swap|change|set)\s+"
    r"(?:the|my)?\s*(?:llm|ai|chat)?\s*(?:model|brain)\s*(?:to|=)?\s+"
    r"([\w.\- ]{2,40})\s*[.!]*\s*$", re.I)
#: "brain status", "quota", "how much claude is left" — every brain, exactly.
_BRAIN_STATUS = re.compile(
    r"^\s*(?:brains?\s+status|model\s+status|quota|usage|limits?|token\s+(?:status|usage|left)|"
    r"how\s+much\s+(?:claude|copilot|quota|token\w*)\s*(?:is\s+)?(?:left|remaining|used)?)"
    r"\s*\??\s*[.!]*\s*$", re.I)
_MODEL_ASK = re.compile(r"^\s*(which model|what model|models|list models|brains?)\s*\??\s*$", re.I)

# "ignore claude-key", "stop telling me about context_booking" — the other half of
# the health report. It could say a thing was broken and he had no way to say "I
# know, and I am not fixing it", so a fault he had ruled out came back on every
# set change and was then chased.
#
# Same shape as _MODEL_CMD_LOOSE and for the same reason: loose about how he says
# it, strict about what it names. A hit counts ONLY when the name resolves to a
# health key that actually exists, so "ignore that message" stays an ordinary
# message instead of silencing something at random.
_MUTE_CMD = re.compile(
    r"^\s*(?:ignore|mute|silence|stop (?:telling|reporting|flagging|showing)"
    r"(?:\s+me)?(?:\s+about)?)\s+(?:the\s+|that\s+)?([\w .:\-]{2,60}?)"
    r"(?:\s+(?:issue|problem|warning|error|flag|for now|please))?\s*[.!]*\s*$", re.I)
_UNMUTE_CMD = re.compile(
    r"^\s*(?:unmute|un-?mute|stop ignoring|start reporting)\s+(?:the\s+)?"
    r"([\w .:\-]{2,60})\s*[.!]*\s*$", re.I)
_MUTED_ASK = re.compile(
    r"^\s*(muted|what'?s muted|show mutes?|mute list|what am i ignoring)\s*\??\s*[.!]*\s*$", re.I)


def _known_health_keys() -> list[str]:
    """Health keys a mute command may name: the last known faults, plus the
    already-muted ones so "unmute X" still resolves after the fault stops being
    reported."""
    try:
        last = json.loads(store.kv_get("health_problems") or "[]")
    except ValueError:
        last = []
    return sorted({*(k for k in last if isinstance(k, str)), *health.muted()})

# Deliberately NOT a bare "continue": that word already belongs to the conductor
# loop's pause, and stealing it would break the more common of the two.
_RESUME_CMD = re.compile(
    r"^\s*(resume|carry on|pick (it )?up|(continue|carry on|pick up) (from )?where you "
    r"(left off|stopped)|continue where you left off)\s*[.!]*\s*$", re.I)

# "resume task 53", "retry task 7", "continue task 12" — pick a paused delegated
# task back up. Handled here (not via a brain tool) so it works even when the
# chat brain is itself limited or has lost the task from its context.
_RESUME_TASK = re.compile(
    r"^\s*(?:resume|retry|restart|continue|carry on|pick (?:it )?up)\s+"
    r"(?:task\s*)?#?(\d{1,5})\b", re.I)
# "task 53 use copilot", "53 switch to claude" — resume, but on a different brain.
_TASK_SWITCH = re.compile(
    r"^\s*(?:task\s*)?#?(\d{1,5})\b.*?\b(?:use|switch to|run on)\s+([\w.\-]{2,30})\s*[.!]*\s*$",
    re.I)


# "what's pending", "anything waiting on me" — the missing half of a yes/no
# interface. Four separate mechanisms can own his next message (a staged send, an
# offer, an open question, a live task) and until now nothing could tell him
# which. A one-word answer to an invisible question is a coin flip.
_PENDING_ASK = re.compile(
    r"^\s*(what'?s? pending|pending|anything (waiting|pending)( on me)?|"
    r"what (are you |you )?waiting (on|for)|open (questions?|items?))\s*\??\s*[.!]*\s*$", re.I)


def _pending_summary(cid: str) -> str:
    """Everything currently waiting on him, in the order a reply would be routed.

    The order is not cosmetic — it IS the dispatch precedence below. Showing them
    in any other order would be a plausible-looking lie about what "yes" does.
    """
    lines: list[str] = []
    staged = loop.awaiting(cid)
    if staged:
        to = f" to {staged['to']}" if staged.get("to") else ""
        lines.append(f"1. 📤 A message{to} on {staged.get('channel', 'chat')} is drafted "
                     f"and waiting — “send” posts it.")
    o = offers.pending()
    if o:
        # What will RUN, not what was asked. The question was phrased for the
        # moment it was sent ("Implement it?"); hours later on a different channel
        # that sentence no longer says what "it" is.
        what = ops.describe(o.op) if o.mechanical() else (o.action or o.prompt)
        lines.append(f"{len(lines) + 1}. ▶ {o.subject} — “yes” means: {what}")
    q = asking.pending_for_reply()
    if q:
        lines.append(f"{len(lines) + 1}. ❓ {q['text'][:100]}")
    live = tasks.live_tasks_for(cid)
    for tid in live:
        row = store.get_task(tid) or {}
        state = ("waiting for you" if row.get("status") == "awaiting_approval"
                 else (row.get("status") or "running").replace("_", " "))
        lines.append(f"{len(lines) + 1}. ⚙️ task #{tid} {state} — {row.get('title', '')[:45]}")
    # Gates from anywhere else — a plan raised from the web UI waits on him just
    # the same, and this list is the only place he asks where things stand.
    for t in store.list_tasks(limit=100):
        if t["status"] != "awaiting_approval" or t["id"] in live:
            continue
        gate = store.kv_get(f"task_gate:{t['id']}") or (
            "draft" if t["kind"] == "teams_draft" else "plan")
        lines.append(f"{len(lines) + 1}. 📋 #{t['id']} {t['title'][:45]} — {gate}")
    if not lines:
        return "Nothing is waiting on you."
    return ("Waiting on you (a bare “yes” answers the first one):\n"
            + "\n".join(lines))


def _model_listing(current: str) -> str:
    """Every brain, whether it is up, and which one is answering right now."""
    lines = []
    for name, info in agent_mod.model_registry().items():
        mark = "→" if name == current else ("·" if info.get("available") else "×")
        state = "" if info.get("available") else f"  — {info.get('detail') or 'not configured'}"
        lines.append(f" {mark} {name}: {info.get('label') or name}{state}")
    tiers = sorted({t for info in agent_mod.model_registry().values()
                    for t in info.get("tiers") or ()})
    pick = (f"\n\nModels: {', '.join(tiers)} — say “use opus” or “use sonnet” "
            f"to change which one answers." if tiers else "")
    return ("Brains:\n" + "\n".join(lines) +
            "\n\nSay “use <name>” to switch chat and voice together." + pick)


def _resolve_brain(wanted: str) -> str:
    """The registry name `wanted` refers to, or "" if it names no brain.

    Shares its resolution with _switch_model so "does this name a brain?" and
    "which brain is it?" can never disagree.
    """
    registry = agent_mod.model_registry()
    want = agent_mod.normalize_model((wanted or "").strip().lower().replace(" ", "_"))
    if want in registry:
        return want
    hit = [n for n in registry if want and (want in n or n in want)]
    return hit[0] if len(hit) == 1 else ""


def _model_request(text: str) -> str:
    """The brain name this message asks for, or "" if it isn't asking.

    Unambiguous phrasing counts even when the name is unknown — "use frobnicator"
    is still a request to change brains, and answering it with the list of real
    ones is more use than running it as a message. Loose phrasing has to name a
    brain that exists, or "change the ticket status to done" becomes a model
    switch. Both roads lead to _switch_model, which does the resolving.
    """
    m = _MODEL_CMD.match(text or "")
    if m:
        name = m.group(1).strip()
        # "use X" is only a brain request when X could BE a brain name. This
        # pattern predates the bug and quietly ate "use it for the standup notes"
        # — answered with "I don't have a brain called 'it for the standup
        # notes'" instead of doing the thing. A name nobody has is still worth
        # the list; a sentence is not a name.
        if _resolve_brain(name) or len(name.split()) <= 2:
            return name
        return ""
    m = _MODEL_CMD_LOOSE.match(text or "")
    if m and _resolve_brain(m.group(1)):
        return m.group(1).strip()
    return ""


def _switch_tier(conv: dict, brain: str, tier: str) -> str:
    """Point Asta at a different model of the same brain — "use opus".

    Deliberately global rather than per-chat: the tier is a statement about how
    hard the work is, and a code task delegated from this chat runs in its own
    lane. A preference that stopped at the chat boundary would be exactly wrong
    for the case he asks for it in.
    """
    agent_mod.set_tier(brain, tier)
    store.kv_set(_MODEL_PREFERENCE_KEY, brain)
    label = agent_mod.model_registry().get(brain, {}).get("label") or brain
    moved = ""
    if agent_mod.normalize_model(conv.get("model", "")) != brain:
        store.update_conversation(conv["id"], model=brain)
        conv["model"] = brain
        moved = f" This chat is now on {brain}, which is the brain that runs it."
    return (f"✅ Now using {tier}. ({label}){moved}\n\n"
            f"Applies to chat and voice until you say otherwise.")


def _switch_model(conv: dict, wanted: str) -> str:
    """Point chat and voice at one brain. Returns what to tell him.

    Resolved through the shared registry rather than a hardcoded list, so a brain
    added to the spec table is switchable from his phone the same day — the whole
    point of not special-casing per model.
    """
    registry = agent_mod.model_registry()
    want = agent_mod.normalize_model(wanted.strip().lower().replace(" ", "_"))
    if want == "claude":
        want = "claude_cli"
    if want not in registry:
        # He may be naming the MODEL rather than the brain — "use opus". That is
        # how he thinks about the choice, and exactly one brain offers each tier,
        # so it is unambiguous. Ambiguity would resolve to nothing and fall through.
        tier_brain = agent_mod.brain_for_tier(wanted)
        if tier_brain:
            return _switch_tier(conv, tier_brain, wanted.strip().lower())
        hit = [n for n in registry if want in n or n in want]
        if len(hit) != 1:
            return (f"I don't have a brain called “{wanted.strip()}”.\n\n"
                    + _model_listing(conv.get("model", "")))
        want = hit[0]
    info = registry[want]
    store.update_conversation(conv["id"], model=want)
    conv["model"] = want
    store.kv_set(_MODEL_PREFERENCE_KEY, want)
    if not info.get("available"):
        # Switched anyway: he may be about to add the key, and refusing a choice
        # he stated is more annoying than a warning he can ignore.
        return (f"Switched to {want}, but it isn't configured yet — "
                f"{info.get('label', want)} needs its key or CLI before it can answer.")
    return f"✅ Now using {info.get('label') or want} for chat and voice."


def _health_mute_reply(text: str) -> str:
    """Answer a mute/unmute/list command, or "" when this isn't one.

    Returns the whole reply so the caller stays a router. Nothing here runs a
    health pass: the keys come from the last recorded result, which is what he
    was just shown, so silencing something is instant and costs nothing.
    """
    if _MUTED_ASK.match(text):
        quiet_keys = health.muted()
        if not quiet_keys:
            return ("🔊 Nothing muted — every health issue is being reported.\n\n"
                    "Say “ignore <name>” to silence one until it actually clears.")
        return ("🔇 Muted (each returns on its own if the fault clears and comes "
                "back):\n" + "\n".join(f"• {k}" for k in sorted(quiet_keys))
                + "\n\nSay “unmute <name>” to hear about one again.")
    m = _UNMUTE_CMD.match(text)
    if m:
        key = health.resolve_key(m.group(1), health.muted())
        if key and health.unmute(key):
            return f"🔊 Reporting {key} again."
        return ""            # names nothing muted — an ordinary message
    m = _MUTE_CMD.match(text)
    if m:
        keys = _known_health_keys()
        key = health.resolve_key(m.group(1), keys)
        if not key:
            return ""        # names no known fault — an ordinary message
        if key in health.muted():
            return f"🔇 {key} was already muted."
        try:
            last = json.loads(store.kv_get("health_problems_detail") or "{}")
        except ValueError:
            last = {}
        health.mute(key, str(last.get(key, "")))
        return (f"🔇 Muted {key} — I won't raise it again.\n\n"
                f"If it ever clears, the mute is forgotten, so the same thing "
                f"breaking later is news again. “unmute {key}” to reverse this.")
    return ""


async def _dispatch(conv: dict, user_text: str, sink, channel: str = "web",
                    *, skip_new_gates: bool = False) -> asyncio.Task | None:
    """Route one incoming message. Called per message on every channel.

    Returns the turn it started, or None when the message was handled without
    starting one (status answer, augment folded in, task steered) — so a
    request/response channel knows whether there's anything to wait for."""
    from . import answers
    cid = conv["id"]
    preferred = _preferred_model()
    if preferred:
        conv["model"] = _channel_model(conv)
        if preferred != conv["model"] and not _model_request(user_text or ""):
            await sink.send({"type": "note", "text":
                             f"{preferred} is unavailable; using {conv['model']} for this turn."})
    # When he last spoke to Asta. Read by the nightly bench, which must never
    # compete with him for a subscription window he is in the middle of using.
    store.kv_set("last_user_message_at", str(time.time()))

    # "voice on" / "mic off" — the two switches, from any channel, no brain.
    from . import voice_mode
    said = await voice_mode.command(user_text or "")
    if said:
        await sink.send({"type": "note", "text": said})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None

    # "dont send any message to anyone" / "you can send again": his switch for
    # everything Asta would send on its own. Before any draft can swallow it.
    hold = _hold_command(user_text)
    if hold is not None:
        from . import steward
        steward.hold_sends(hold)
        await sink.send({"type": "note", "text": (
            "⏸ Holding: nothing goes to anyone on my own — no replies, check-ins or "
            "standing auto-replies — until you say “you can send again”. What you ask me "
            "to send still goes." if hold else
            "▶️ Sending again: short replies and your standing auto-replies are back on.")})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None

    # His rules, said any way: "handle Priya's chats going forward without my
    # approval", "same goes to Dev", "don't send hedwig alerts", "stop handling
    # Priya". Read and APPLIED here, before any brain — left to brains they were
    # answered "noted" and nothing was stored (6 Nov, 20 Nov). app/rulebook.py.
    from . import rulebook
    ruled = await rulebook.handle(user_text or "", cid)
    rule_heard = ruled is not None
    if ruled is not None:
        frontdesk.record("rule", f"{ruled.intent.op} {ruled.intent.effect}".strip())
        await sink.send({"type": "note", "text": ruled.line})
        staged = loop.awaiting(cid)
        if not (ruled.people and staged and any(answers.is_for(staged, p) for p in ruled.people)):
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        # A draft to them is waiting: his words are also feedback on it, and the
        # brain now sends the revised reply under the permission.

    # "new chat" on a phone channel — the clean slate the web UI gets from its
    # button. Answered here so it never reaches a brain and costs a turn.
    if _FRESH_START.match(user_text or ""):
        dropped = rotate_sessions(cid)
        _addenda.pop(cid, None)
        _followups.pop(cid, None)
        store.cancel_followups(cid)
        loop.clear(cid)
        await sink.send({"type": "note", "text":
                         "🧹 Fresh start — new session from here. "
                         + ("Previous context is digested into memory, so anything "
                            "durable is still recalled." if dropped
                            else "Nothing to clear.")})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None

    # "I'm leaving, stay awake" / "normal sleep": switched here, on every channel,
    # without a brain — the words are exact and the act is one command.
    from . import away
    said = await away.command(user_text or "")
    if said:
        await sink.send({"type": "note", "text": said})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None

    # Meta-commands, answered here on every channel. They deliberately run BEFORE
    # the yes/no routing below and leave any open question standing: picking a
    # different brain, or checking what he owes an answer to, is not an answer to
    # the question and must not be mistaken for changing the subject.
    if _BRAIN_STATUS.match(user_text or ""):
        from . import brains
        frontdesk.record("state", "brain status")
        await sink.send({"type": "note", "text": await asyncio.to_thread(brains.brain_status)})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None
    if _MODEL_ASK.match(user_text or ""):
        await sink.send({"type": "note", "text": _model_listing(conv.get("model", ""))})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None
    _muted_note = _health_mute_reply(user_text or "")
    if _muted_note:
        await sink.send({"type": "note", "text": _muted_note})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None
    # Picking a paused/failed delegated task back up. Resolved BEFORE the
    # conversation-level "use <brain>" switch, so "task 53 use copilot" steers
    # that task rather than repointing the whole chat's brain.
    _mrt = _RESUME_TASK.match(user_text or "")
    _mts = None if _mrt else _TASK_SWITCH.match(user_text or "")
    if _mrt or _mts:
        _tid = int((_mrt or _mts).group(1))
        _rt = store.get_task(_tid)
        # Any kind: a paused analysis or draft now resumes too (by running again).
        if _rt and _rt["status"] in ("paused", "failed"):
            try:
                _detail = await tasks.resume_task(_tid, _mts.group(2).strip() if _mts else "")
            except ValueError as exc:
                _detail = str(exc)
            await sink.send({"type": "note", "text": "▶️ " + _detail})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        # A number that names no paused task falls through — it may be a live task
        # to augment, or just an ordinary message.
    switch = _model_request(user_text or "")
    if switch:
        before = conv.get("model", "")
        await sink.send({"type": "note", "text": _switch_model(conv, switch)})
        if channel == "web":
            await sink.send({"type": "model", "model": conv["model"]})
        # "use copilot" means the WORK too, not only this chat: new tasks go
        # there, and anything paused on a limit carries on there now (30 Sep).
        moved_to = {"copilot": "copilot", "claude_cli": "claude"}.get(conv.get("model", ""))
        if moved_to and conv.get("model") != before:
            with contextlib.suppress(Exception):
                await sink.send({"type": "note", "text": await tasks.use_brain(moved_to)})
        # He switched because something ran dry — which is the whole reason he
        # asked for this. Carrying on is what he meant; making him then type
        # "resume" would be theatre.
        point = resume.get(cid) if conv.get("model") != before else None
        if point is not None:
            resume.clear(cid)
            await sink.send({"type": "note", "text":
                             f"↩️ Carrying on from where {point.get('brain', 'it')} stopped."})
            return _start_turn(conv, resume.handoff_prompt(point, conv["model"]),
                               sink, channel)
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None
    if _PENDING_ASK.match(user_text or ""):
        frontdesk.record("state", "pending")
        await sink.send({"type": "note", "text": _pending_summary(cid)})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None
    # "resume" only means anything when something is actually parked. With no
    # checkpoint this falls THROUGH to the ordinary path rather than answering
    # "nothing to resume" — otherwise it would eat a perfectly normal "carry on"
    # aimed at the conductor loop's pause.
    if _RESUME_CMD.match(user_text or ""):
        point = resume.get(cid)
        if point is not None:
            resume.clear(cid)
            await sink.send({"type": "note", "text":
                             f"↩️ Picking up where {point.get('brain', 'it')} stopped "
                             f"{resume.age_minutes(point)} min ago, "
                             f"on {conv.get('model', 'this brain')}."})
            return _start_turn(conv, resume.handoff_prompt(point, conv.get("model", "")),
                               sink, channel)
        # No conversation checkpoint, but a delegated task parked on a usage limit
        # is exactly what a bare "resume" means when there's just one of them.
        paused = tasks.paused_tasks_for(cid)
        if len(paused) == 1:
            try:
                detail = await tasks.resume_task(paused[0])
            except ValueError as exc:
                detail = str(exc)
            await sink.send({"type": "note", "text": "▶️ " + detail})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None

    # Explicit IDs beat open drafts, offers and questions. A "share this build"
    # offer must not interpret "approve task 219" as a recipient.
    multi = _MULTI_TASK_APPROVE.match(user_text or "")
    if multi:
        ids = [int(multi.group(1)), int(multi.group(2))]
        if ids[0] == ids[1]:
            note = f"Task #{ids[0]} was named twice; say approve task {ids[0]}."
        else:
            note = "\n".join([await _run_task_command("approve", tid, cid) for tid in ids])
            frontdesk.record("command", "approve both")
        await sink.send({"type": "note", "text": note})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None
    cmd = _TASK_CMD.match(user_text or "")
    if cmd and cmd.group(2):
        verb = _COMMAND_VERB[cmd.group(1).lower()]
        note = await _run_task_command(verb, int(cmd.group(2)), cid)
        frontdesk.record("command", verb)
        await sink.send({"type": "note", "text": note})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None
    answer_cmd = _ANSWER_CMD.match(user_text or "")
    if answer_cmd and asking.answer(int(answer_cmd.group(1)), answer_cmd.group(2).strip()):
        await sink.send({"type": "note", "text":
                         f"✅ Answer delivered to question #{answer_cmd.group(1)}."})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None
    if answer_cmd:
        # The turn that asked is gone; his answer is still an answer. It goes on
        # to the brain as his message, with the question it answers.
        late = asking.orphan_reply(int(answer_cmd.group(1)), answer_cmd.group(2).strip())
        if late:
            user_text = late

    # An explicit reproduction direction outranks plan replies and pending drafts.
    from . import reproduction
    reproduction_target = _explicit_task(user_text)
    if reproduction_target is not None and reproduction.asked(_strip_task_ref(user_text)):
        try:
            note = await tasks.reproduce_first(reproduction_target, _strip_task_ref(user_text))
        except ValueError as exc:
            note = str(exc)
        await sink.send({"type": "note", "text": note})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None

    # A task that asked him something takes the message that names it as the
    # answer. 7 Oct: "task 263 : no how it was earlier it has to be same …
    # check how it was in develop" was read as a status question (it says
    # "check") and got #263's status card; the task asked the same again.
    waiting = _task_awaiting_answer(cid, user_text)
    if waiting is not None:
        answer = _strip_task_ref(user_text)
        from . import go as _go
        if store.kv_get(f"task_gate:{waiting}") != "context" and tasks.plan_yes(answer):
            _go.his_plan_yes(waiting, answer)
        try:
            note = tasks.reply(waiting, answer)
        except ValueError as exc:
            note = str(exc)
        frontdesk.record("job", f"answer #{waiting}")
        await sink.send({"type": "note", "text": note})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None

    # A code walkthrough: "walk me through task 126", then next / back / questions
    # / notes / done — see app/walkthrough.py. Handled before the staged-draft
    # check, which would otherwise read "next" as feedback on a draft. A plain
    # yes/send/no while a colleague's draft is waiting still goes to the draft.
    from . import walkthrough
    from .voice_mode import his_words
    # The instant doors read HIS words: a voice job arrives wrapped in what was
    # said before it, and "open intellij" + that wrapper matched none of them.
    own = his_words(user_text)
    wt_target = walkthrough.wants_to_start(own)
    # A colleague's draft is waiting: it gets everything except the session's
    # own words. His "provide date as well…" (30 Sep) was feedback on the Vinish
    # draft and went to an open walkthrough as a question about a helm file.
    if walkthrough.takes(cid, own, draft_waiting=bool(loop.awaiting(cid)) and not skip_new_gates,
                         affirms=bool(_affirmation(own)[0] or _DECLINE.match(own))):
        if wt_target:
            await sink.send({"type": "note", "text": "🧭 Reading the change…"})
            reply = await walkthrough.start(cid, wt_target,
                                            voice=walkthrough.wants_voice(own))
        else:
            reply = (await walkthrough.apply_later(cid, own)
                     or await walkthrough.handle(cid, own))
        if reply:
            frontdesk.record("walkthrough", (user_text or "")[:60])
            await sink.send({"type": "delta" if channel == "web" else "note", "text": reply})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None

    # His word on the PR reviews he was shown: "yes approve", "just approve all",
    # or a yes to "send the three?". Before the go-ahead below, which read "Yes go
    # ahead and approve" as a code task — 19 Nov it answered about an old finished task,
    # and none of the three approvals was ever posted.
    picks = [] if skip_new_gates else _reviews_his_word_approves(own, cid)
    if picks:
        await _post_reviews(picks, cid, user_text, sink, channel)
        return None

    # His go-ahead on a code task — "do the change and create PR", "push and
    # raise PR", "approval" — acted on from the task table, before a waiting
    # draft can read it as feedback and before any brain is asked to find an
    # approve tool (30 Sep, #178: five messages, nothing pushed). See app/go.py.
    from . import go
    if go.enabled() and not _TASK_CMD.match(user_text or ""):
        # "commit and update in same PR and inform Vinish": the PR half is a
        # command, the "inform Vinish" half is a message for the brain to write
        # — with the outcome of the command in front of it.
        go_part, tell_part = go.split_tell(user_text or "")
        is_go, wanted_task = go.command(go_part)
        note = await go.rerun(go_part)
        if note or is_go:
            # The task his go-ahead means, read before acting moves it on.
            meant = go.target(wanted_task)[0] if tell_part and is_go else None
            note = note or await go.act(go_part, wanted_task)
            if note:
                frontdesk.record("command", "go")
                store.add_ui_message(cid, "user", user_text.strip(), {"channel": channel})
                store.add_ui_message(cid, "assistant", note, {"via": "go", "channel": channel})
                await sink.send({"type": "note", "text": note})
                # "…and inform Vinish" on a code task is part of the same
                # instruction: sent at its milestone, never staged to ask again.
                from . import task_inform
                saved = meant and task_inform.record(meant["id"], f"{go_part} {tell_part}")
                if saved:
                    now = store.get_task(meant["id"]) or meant
                    stage = ("merged" if now.get("status") == "merged"
                             else "pr" if now.get("pr_urls") else "")
                    told = await task_inform.reached(meant["id"], stage) if stage else None
                    line = told or (f"I'll tell {saved['person']} once "
                                    + ("it's merged." if saved["stage"] == "merged"
                                       else "the PR is up."))
                    store.add_ui_message(cid, "assistant", line, {"via": "go", "channel": channel})
                    await sink.send({"type": "note", "text": line})
                elif tell_part:
                    return _start_turn(conv, f"{tell_part}\n\n[Done just now, at his word: "
                                             f"{note}]", sink, channel)
                if channel == "web":
                    await sink.send({"type": "done", "tools": []})
                return None

    # "review PR 1535": one deterministic call, never a brain's memory of it, and
    # never the continuation of the task it is named alongside.
    review_ask = None if skip_new_gates else _review_ask(own)
    if review_ask is not None:
        from . import capabilities as _caps
        token = _caps.TURN_TEXT.set(user_text or "")
        try:
            note = await agent_mod.review_pr(review_ask[0], conv.get("workspace") or
                                             policy.prefer("workspace") or "", review_ask[1])
        finally:
            _caps.TURN_TEXT.reset(token)
        store.add_ui_message(cid, "user", (user_text or "").strip(), {"channel": channel})
        store.add_ui_message(cid, "assistant", note, {"via": "review-route", "channel": channel})
        frontdesk.record("job", f"review {review_ask[0]}")
        await sink.send({"type": "note", "text": note})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None

    # A drafted outward send is waiting on "can I send this?" — his next message is
    # the answer. A bare yes sends it (via the model's real send tool, so the send
    # itself still runs through that tool's own rules); anything else is revision.
    staged = loop.awaiting(cid)
    inquiry_task = _task_inquiry_target(cid, user_text)
    # An unmistakable command or a question the task table answers is NOT an
    # answer to the draft — "drop rule 2" was once read as feedback on one. It
    # goes to its own handler below, and the draft keeps waiting for its yes.
    if staged and (_TASK_CMD.match(user_text or "")
                   or _MULTI_TASK_APPROVE.match(user_text or "")
                   or activity.classify_interjection(user_text) == "new_task"
                   or inquiry_task is not None
                   or (conv.get("workspace") and work_intent.is_work_assignment(
                       user_text, _workspace_repos(conv["workspace"])))
                   or (frontdesk.enabled() and frontdesk.answer_from_state(user_text))):
        staged = None
    if skip_new_gates:
        staged = None
    elif staged is None and loop.awaiting(cid) is None:
        revived, line = _send_from_shelf(user_text)
        if line:
            store.add_ui_message(cid, "user", user_text.strip(), {"channel": channel})
            store.add_ui_message(cid, "assistant", line, {"via": "answer", "channel": channel})
            await sink.send({"type": "note", "text": line})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        if revived:
            staged = revived
            loop.stage(cid, staged)
    verdict = (_draft_verdict(user_text) or ("drop" if _DECLINE.match(user_text or "") else "")) \
        if staged else ""
    if verdict:
        # A plain no drops the draft; "hold it" parks it. Decided here, never by a
        # brain: handing "no" to one as revision feedback got the draft re-staged,
        # and "Ignore this" / "hold on it" were asked again minutes later (18 Nov).
        from . import answers as _answers
        loop.clear_awaiting(cid)
        loop.end_reply(cid)
        if verdict == "drop":
            loop.note_rejected(staged)          # its words may not go out by another way
        _answers.shelve(staged, "held" if verdict == "hold" else "dropped", user_text)
        if staged.get("thread"):
            with contextlib.suppress(Exception):
                from . import threads
                threads.update(staged["thread"], status="answered")
        target = staged.get("to") or staged.get("who") or "them"
        line = (f"⏸ On hold — the draft to {target} is parked and won't come up again. "
                f"Say “send to {target.split()[0]}” when you want it to go."
                if verdict == "hold" else
                f"👍 Dropped the draft to {target} — nothing was sent, and it won't come up again.")
        store.add_ui_message(cid, "user", user_text.strip(), {"channel": channel})
        store.add_ui_message(cid, "assistant", line, {"via": "answer", "channel": channel})
        await sink.send({"type": "note", "text": line})
        await _answers.next_after(cid)
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None
    if staged and _SEND_PREVIOUS.match(user_text or ""):
        # "send the previous msg": the wording before the last change, as is.
        earlier = loop.previous_version(cid, staged.get("to") or "", staged.get("what") or "")
        if not earlier:
            await sink.send({"type": "note", "text": (
                "There's no earlier version of this draft to send — only the one shown. "
                "Say “send” for it, or tell me the words.")})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        staged = {**staged, "what": earlier}
        loop.stage(cid, staged)
    if staged and not _send_to_staged(user_text, staged):
        # "send Sameer" while another draft is in front: the one he named, from the
        # queue. The one in front goes back to the head of the queue.
        from . import answers as _answers
        m = _SEND_TO.match(user_text or "")
        named = _answers.pick(m.group(1), current=staged) if m else None
        if named:
            staged = {**named, "type": "answer"}
            loop.stage(cid, staged)
    if staged and (user_text or "").strip():
        approved, read_as = _affirmation(user_text)
        approved = approved or _send_to_staged(user_text, staged) \
            or bool(_SEND_PREVIOUS.match(user_text or ""))
        if approved and staged.get("type") == "answer" and not answers.origin_allowed(staged):
            loop.clear_awaiting(cid)
            answers._record_rejected_origin(staged)
            line = ("That group answer came from a message that did not address you "
                    "or is no longer allowed by your rules. I dropped the draft; nothing was sent.")
            store.add_ui_message(cid, "assistant", line, {"via": "answer", "channel": channel})
            await sink.send({"type": "note", "text": line})
            await answers.next_after(cid)
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        if (staged.get("channel") or "").strip().lower() == "jira":
            # Drafts persisted by older versions cannot be sent mechanically.
            # Never turn their approval into a fresh model-authored Jira action.
            loop.clear_awaiting(cid)
            await sink.send({"type": "note", "text": (
                "That generic Jira draft cannot post or transition the ticket. "
                "Nothing was sent; a Jira comment or transition needs its own "
                "recorded action and explicit approval.")})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        other = _asked_about_someone_else(cid, staged) if approved else ""
        if other:
            # His last message was about someone else, and the draft waiting is
            # not for them. "Send the answer for shabda issue in the group" was
            # followed by "Send" — and Komal's draft went out (1 Oct). One
            # question costs a message; the wrong send costs his name.
            store.kv_set(f"draft_confirm:{cid}", _draft_hash(staged))
            target = staged.get("to") or "them"
            await sink.send({"type": "note", "text": (
                f"⚠️ The draft waiting is for *{target}* — your last message was about "
                f"{other}, and nothing is staged for that. Say “send” again to send "
                f"the {target} one, or tell me what to send to {other}.")})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        loop.clear_awaiting(cid, answered_by=user_text)
        if not approved:
            _judge_staged(cid, staged, user_text)
        if approved:
            if read_as:
                await sink.send({"type": "note",
                                 "text": f"↩︎ Read “{user_text.strip()}” as “{read_as}”."})
            # A Teams send runs as a recorded call, not as a prompt asking a brain
            # to perform the send it just described. Handing it back to the model
            # is what made "send it" unreliable: it could reword the message,
            # resolve a different person of that name, treat the tool call as
            # optional, or simply answer ABOUT sending — and every one of those
            # ends with Arun believing a message went out that never did.
            review = _recorded_review_for(staged)
            if review is not None:
                await _run_staged_op(review, cid, sink, channel)
                return None
            op = _mechanical_send(staged)
            if op:
                sent = await _run_op(op, cid, sink, channel, staged=staged)
                # A colleague's answer went out: the conversation knows Asta spoke
                # in it, and the next finished answer, if one is waiting, comes up.
                from . import answers
                if sent is not False:
                    answers.sent(staged)
                    await answers.next_after(cid)
                return None
            with contextlib.suppress(Exception):
                from . import ledger
                ledger.record("send", (staged.get("to") or staged.get("channel") or ""),
                              "as_is", channel=staged.get("channel"))
            prompt = (f"Arun approved sending this. Send it now using the right tool for "
                      f"channel '{staged.get('channel', 'chat')}'"
                      + (f" to {staged['to']}" if staged.get("to") else "")
                      + f":\n\n{staged.get('what', '')}\n\nAfter it's sent, confirm in one line.")
        elif _moves_on_from_draft(user_text, f"{staged.get('to') or ''}\n{staged.get('what') or ''}"):
            # A call, or a question about what happened, is never an edit to the
            # draft. 8 Oct: "Connect with swamy … and clarify" arrived wrapped as
            # draft feedback and came back as a re-worded TEXT; "What swamy told?"
            # came back as "do you want that message sent?".
            # Still owed: it goes back in the queue and comes up again, rather
            # than vanishing because he asked something else first. A
            # colleague's answer, and a draft he asked for himself (12 Nov: his
            # clarifying question to a colleague was dropped by the next ask).
            if _set_aside(cid, staged, user_text, "draft set aside for new ask"):
                prompt = (f"{user_text.strip()}\n\n(The draft to {staged.get('to') or 'them'} "
                          f"is set aside — it waits and comes up again. Do not stage it now.)")
            else:
                store.record_outcome("turn", "draft dropped for new ask", subject=cid,
                                     detail=user_text[:200])
                prompt = (f"{user_text.strip()}\n\n(The draft to {staged.get('to') or 'them'} "
                          f"that was waiting is dropped — he moved on to this. Do not stage it "
                          f"again unless he asks.)")
        else:
            # "Revise accordingly" is one reading. "enable MX … in develop and
            # 3.1.6" typed at a waiting draft was a new instruction, and the
            # draft was re-staged as a label of itself (30 Sep).
            loop.note_rejected(staged)
            _under_feedback[cid] = (staged, user_text, time.time())
            prompt = (f"Arun did NOT approve sending the draft as-is. His feedback:\n"
                      f"{user_text.strip()}\n\nRevise accordingly — change only what he asked "
                      f"for, in his words, and add nothing from his other conversations (15 Oct: "
                      f"a reply to Sameer was rewritten to 'going out tmr' from a chat with "
                      f"someone else). When it's ready to send "
                      f"again, stage it with prepare_to_send; otherwise just continue the work. "
                      f"If what he typed is a new instruction rather than a change to the "
                      f"draft, do that instead and do NOT stage the draft again."
                      + _case_anchor(staged))
        return _start_turn(conv, prompt, sink, channel)

    # Asta offered to go do something ("CI failed — want me to analyse?"). His yes
    # is what starts the work: nothing was investigated unasked, and nothing is
    # dropped either. Answerable from any channel, because the question went to
    # his phone and the answer usually comes back the same way.
    # "task 564 send it" / "post PR 1535": the recorded review for THAT PR, even
    # while another offer is the one being asked. Naming it is the yes to it.
    named_pr = None if skip_new_gates else _named_review(user_text)
    if named_pr is not None:
        review = offers.take_review(named_pr)
        if review is not None:
            store.add_ui_message(cid, "user", user_text.strip(), {"channel": channel})
            frontdesk.record("command", f"post review PR {named_pr}")
            await _run_staged_op(review, cid, sink, channel)
            return None
    gone = None if skip_new_gates or named_pr is not None else _review_no_longer_waiting(user_text)
    if gone:
        # 12 Nov: "PR 1532 post it" after its review had expired reached a brain,
        # which posted a summary with none of the points. Nothing recorded, nothing
        # posted — he is told, and one word gets a fresh review.
        line = (f"The review of PR {gone} isn't waiting any more (expired, posted, or the PR "
                f"changed) — nothing was posted. Say “review PR {gone}” for a fresh one.")
        store.add_ui_message(cid, "user", user_text.strip(), {"channel": channel})
        store.add_ui_message(cid, "assistant", line, {"via": "review-gone", "channel": channel})
        await sink.send({"type": "note", "text": line})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None

    open_offer = None if skip_new_gates else offers.pending()
    if open_offer and (user_text or "").strip():
        last_send = store.latest_send_prompt(cid) if _affirmation(user_text)[0] else None
        if last_send and last_send["created_at"] > open_offer.created \
                and store.latest_offer_clarification(cid, open_offer.id) \
                <= last_send["created_at"]:
            # A newer draft asked for "send" while this offer was waiting.
            # This yes is not approval of the older offer. Put its actual
            # question in front of him; only a subsequent yes can accept it.
            line = (
                "That confirmation was for a different draft. Nothing was "
                f"posted for “{open_offer.subject}”. Other queued actions were "
                "not run either. The currently open question is:\n\n"
                + open_offer.render())
            await sink.send({"type": "note", "text": line})
            store.add_ui_message(cid, "assistant", line,
                                 {"via": "offer-clarification", "offer_id": open_offer.id})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        if _affirmation(user_text)[0] and not open_offer.shown:
            # Staged by a task a moment ago and never shown to him, or set aside
            # when he moved on: this yes may have been meant for something else.
            # Show it; the NEXT yes may answer it.
            await sink.send({"type": "note", "text": (
                ("Still open from earlier — say yes again if this is what you mean:\n\n"
                 if open_offer.aside else
                 "Nothing you've seen is waiting on a yes — this just came in:\n\n")
                + open_offer.render())})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        if _affirmation(user_text)[0] and _SEND_WORD.match(user_text or "") \
                and open_offer.kind in _POST_KINDS:
            # "Send" approves a message. The open question is a post on a PR or
            # a ticket, which carries his name on someone else's work.
            await sink.send({"type": "note", "text": (
                f"The open question is “{open_offer.prompt}” — that is a post, not a "
                f"message. Say “yes” or “post” to do it; nothing is staged to send.")})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        if _affirmation(user_text)[0]:
            offers.accept()
            _judge_offer(open_offer.kind, accepted=True)
            # An outward write was staged with its exact arguments. Run THAT,
            # rather than asking a brain to perform the thing it described — the
            # words he approved are the words that go out.
            if open_offer.mechanical():
                await _run_staged_op(open_offer, cid, sink, channel)
                return None
            if (open_offer.payload or {}).get("enrich"):
                # 26 Oct: a context refresh run as a chat turn cannot write a file,
                # so "go ahead" changed nothing. It runs as its own job instead.
                ws_enrich = open_offer.payload.get("workspace", "")
                refresh.enrich_in_background(ws_enrich, open_offer.payload.get("detail", ""))
                await sink.send({"type": "note", "text":
                                 f"🗂 Refreshing the {ws_enrich} context in the background — "
                                 "I'll tell you what changed when it's done."})
                if channel == "web":
                    await sink.send({"type": "done", "tools": []})
                return None
            # A CI-failure offer carries the workspace its repo lives in. Adopt it
            # for the conversation so the analysis — and the fix and PR that follow
            # from it — run against that project's code and context, not Asta's own
            # repo. Persisted so the later steps in the chain inherit it too.
            ws_name = (open_offer.payload or {}).get("workspace")
            if ws_name and conv.get("workspace") != ws_name:
                conv["workspace"] = ws_name
                with contextlib.suppress(Exception):
                    store.update_conversation(cid, workspace=ws_name)
                # Adopted silently, not named by Arun — mark it so a later spawn
                # into this repo that the ask never mentioned reads as drift.
                relevance.mark_inherited_workspace(cid, ws_name)
            return _start_turn(conv, _offer_prompt(open_offer), sink, channel)
        if _declines_offer(user_text, open_offer):
            offers.decline()
            _judge_offer(open_offer.kind, accepted=False)
            await sink.send({"type": "note", "text": "👍 Dropped it."})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        # The share-the-build step ASKS for a destination, so his reply is the
        # answer rather than a change of subject.
        if open_offer.kind == "share_build":
            offers.accept()
            return _start_turn(conv, _offer_prompt(open_offer, where=user_text.strip()),
                               sink, channel)
        # Anything else: he moved on. Not dropped — on 8 Oct that silently lost
        # Vinish's request for PRs because Arun wrote about PR titles two minutes
        # later. It stays open, set aside: a much later bare "yes" shows it again
        # before it can count, and he is told once that it is still there. The
        # queue behind it is untouched and never promoted here.
        if open_offer.shown:
            offers.set_aside(open_offer.id)
            await sink.send({"type": "note", "text": (
                f"↪︎ Still open: {open_offer.subject} — say *yes* to it when you want, "
                f"or *no* to drop it.")})

    # Only a compatible bare reply may implicitly answer an open question.
    # …but only when the message is an ANSWER. "send this feedback to swamy",
    # said while "reply 1, 2, or both" was open, was filed as the answer: nothing
    # was sent, and he was told his own question back. An instruction swallowed
    # here is not done and not visibly not-done. The offers branch above already
    # reads "he moved on"; this one does now too.
    pending = None if skip_new_gates else asking.pending_for_reply(user_text)
    if pending and (user_text or "").strip():
        asking.answer(pending["id"], user_text.strip())
        await sink.send({"type": "note", "text": asking.delivered_line(pending)})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None

    # Approve / reject / stop, answered HERE from the task table.
    #
    # These used to go to a brain, which then called the approve tool. On the
    # evening of 11 September both brains were out of quota — so the approve
    # button on his phone did nothing at all, and the plan it was approving sat
    # waiting for a subscription window to reopen. A decision he has already
    # made must not need a model to be awake, cost a turn, or risk being
    # paraphrased into a different task.
    cmd = _TASK_CMD.match(user_text or "")
    if cmd:
        # "approved" is not "approv": normalise, do not strip.
        verb = _COMMAND_VERB[cmd.group(1).lower()]
        wanted = int(cmd.group(2)) if cmd.group(2) else None
        note = await _run_task_command(verb, wanted, cid)
        if note:
            frontdesk.record("command", verb)
            await sink.send({"type": "note", "text": note})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        # Names nothing actionable — fall through and treat it as an ordinary
        # message rather than answering "there is nothing to approve".

    # A task number identifies the subject, not permission to restart a code
    # worker. Answer read-only questions before the live/finished-task paths
    # and before a work-assignment classifier can mistake "analyse CI" for work.
    ci_subject, historical = frontdesk.ci_inquiry(user_text)
    if inquiry_task is not None:
        t = store.get_task(inquiry_task)
        if not t:
            answer = f"There's no task #{inquiry_task}."
        else:
            refs = set(re.findall(r"\bPR\s*#?\s*(\d+)\b", user_text, re.I))
            links = tasks._pr_links(t)
            actual = {u.rstrip("/").rsplit("/", 1)[-1] for u in links}
            if refs and (not actual or not refs <= actual):
                answer = (f"Task #{inquiry_task} links to "
                          + (", ".join(links) if links else "no PR yet")
                          + f", not PR {', '.join('#' + n for n in sorted(refs))}. "
                          "Which one should I check?")
            elif ci_subject or (re.search(r"\bcheck\b", user_text, re.I) and links):
                answer = await tasks.ci_report(inquiry_task, historical=historical)
            else:
                answer = frontdesk.task_card(inquiry_task)
        frontdesk.record("state", f"inquiry #{inquiry_task}")
        await sink.send({"type": "delta" if channel == "web" else "note", "text": answer})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None

    # A question the task table answers is answered from it — status, what's
    # pending, "status of 117", open PRs. No brain, no tokens, a second or less.
    if frontdesk.enabled():
        answer = frontdesk.answer_from_state(user_text)
        if answer:
            frontdesk.record("state")
            await sink.send({"type": "delta" if channel == "web" else "note", "text": answer})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None

    # "change the teams status into away" — his own presence, set now. Through a
    # brain it was "the Teams status tool is currently disconnected… will retry
    # in ~2 min" (1 Oct, 13:33), and nothing ever retried.
    m = _PRESENCE_CMD.match(user_text or "")
    if m and teams_bridge.enabled():
        try:
            line = f"🟢 Teams status is now {await teams_bridge.set_presence(m.group(1))}."
        except Exception as exc:                                # noqa: BLE001
            line = f"⚠️ Teams status not changed — {exc}"
        frontdesk.record("command", "presence")
        store.add_ui_message(cid, "user", user_text.strip(), {"channel": channel})
        store.add_ui_message(cid, "assistant", line, {"via": "presence", "channel": channel})
        await sink.send({"type": "note", "text": line})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None

    # A STANDING instruction — "don't check incidents going forward", "my
    # favourite workspace is booking" — is proposed as a rule the code enforces,
    # once, with a one-tap yes. Said on its own, that proposal IS the reply: no
    # brain, and nothing folded into whatever task happens to be live.
    # "open intellij" / "open youtube" — a window, now. No brain: a launch that
    # waits on a chat turn has already failed at the thing he asked for.
    from . import apps
    if frontdesk.enabled() and apps.enabled():
        # "open excel and add a column Status" — a task inside an app, said as
        # one instruction. Done, checked, and reported; not a window left open.
        from . import app_tasks
        inside = app_tasks.direct_ask(his_words(user_text))
        if inside:
            frontdesk.record("app_task", inside[0])
            await sink.send({"type": "delta" if channel == "web" else "note",
                             "text": await app_tasks.do(*inside)})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
        wants_open = apps.open_ask(his_words(user_text))
        if wants_open:
            frontdesk.record("open", wants_open[0])
            await sink.send({"type": "delta" if channel == "web" else "note",
                             "text": await apps.open_it(*wants_open)})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None
    if frontdesk.enabled() and frontdesk.asks_quiet_state(user_text):
        # "Are you on silent?" — from the stored rule, never a brain's recollection
        # (10 Nov: "Already on hold — told you", after it had pushed four times).
        frontdesk.record("state", "quiet")
        await sink.send({"type": "note", "text": policy.quiet_state_line()})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None
    if frontdesk.enabled() and frontdesk.rearms_quiet(user_text):
        rearmed = policy.rearm_quiet()
        if rearmed is not None:
            frontdesk.record("rule", "quiet re-armed")
            await sink.send({"type": "note", "text": f"🔕 Quiet again — {rearmed.render()}."})
            if frontdesk.rearm_only(user_text):
                if channel == "web":
                    await sink.send({"type": "done", "tools": []})
                return None
    if frontdesk.enabled() and frontdesk.ends_quiet(user_text) and notify.quiet_rule() is not None:
        # "I'm back" while his quiet time holds: lift it, and hand him what it kept.
        frontdesk.record("rule", "quiet lifted")
        policy.lift_quiet()
        await sink.send({"type": "note", "text": "🔔 Notifications are back on."})
        await notify.release_quiet()
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return None
    if frontdesk.enabled() and not rule_heard:
        proposal = frontdesk.standing_instruction(user_text)
        if proposal:
            frontdesk.record("rule", proposal.kind)
            line = (instructions.go_quiet(proposal) if instructions.is_one_off_quiet(proposal)
                    else instructions.propose(user_text, proposal))
            await sink.send({"type": "note", "text": line})
            if frontdesk.instruction_only(user_text, proposal):
                if channel == "web":
                    await sink.send({"type": "done", "tools": []})
                return None
        elif instructions.asks_quiet_without_end(user_text):
            frontdesk.record("rule", "quiet: until when?")
            await sink.send({"type": "note", "text": (
                "🔕 Until when? Say e.g. “quiet until Wed 09:00”, “silent till 11 Nov” "
                "or “quiet for 2 days” — I'll hold everything till then.")})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None

    # A live background CODE task owns the conversation's attention: augment it
    # (delivered at its next gate — no session restart) or redirect it (cancel).
    live = tasks.live_tasks_for(cid)
    named = _named_task(user_text, live)
    if named is not None:
        if await _route_to_task(named, _strip_task_ref(user_text), sink, channel,
                                conv.get("model", ""), named=True):
            return None
    elif len(live) > 1:
        # Only an unnumbered amendment needs disambiguation. Unrelated work and
        # questions do not become amendments just because two tasks are running.
        if (frontdesk.task_intent(user_text) == "edit"
                and activity.classify_interjection(user_text) == "augment" and
                not _independent_code_ask(user_text, conv.get("workspace") or
                                          policy.prefer("workspace"))):
            listing = "\n".join(
                f"  #{i} {(store.get_task(i) or {}).get('title', '')[:45]}" for i in live)
            await sink.send({"type": "note", "text":
                             f"Which task do you mean?\n{listing}\n\n"
                             "Say the number — e.g. “14 also cover the amend path”."})
            return None
    elif len(live) == 1 and not _names_another_task(user_text, live) \
            and not _about_offer(user_text, offers.pending()) \
            and (_conversation_is_on_task(cid, live[0]) or tasks.same_subject(live[0], user_text)):
        # 25 Nov, live: "add a docstring to subtract in calc.py" while the
        # subtract task waited at its gate became a NEW task — work-shaped, no
        # "also", so "independent". A message about what the task is about
        # (its classes, ticket, title words) is about the task.
        if ((not _independent_code_ask(user_text, conv.get("workspace") or
                                       policy.prefer("workspace"))
             or tasks.same_subject(live[0], user_text)) and
                await _route_to_task(live[0], user_text, sink, channel,
                                     conv.get("model", ""))):
            return None
        # Not about the task — fall through and answer it as an ordinary message.

    # Explicit changes to a shipped task belong on its existing branch even
    # when the phone conversation has another live task or the six-hour
    # implicit-follow-up window has expired.
    explicit = _explicit_task(user_text)
    named_recent = None if explicit is not None else _named_recent_task(user_text, cid)
    if explicit is None and named_recent is not None \
            and frontdesk.task_intent(user_text) == "edit":
        explicit = named_recent
    # A finished analysis he names is continued — same task, on top of its
    # answer — whatever the follow-up is, a question or more digging. 11 Nov:
    # "task 559 - … then what if in future same issue … fix it again?" got
    # "cannot be continued (status: done)". Only "task N result" is left to the
    # normal answer, which reads the result as it is.
    finished = store.get_task(explicit) if explicit is not None else None
    if finished and finished["kind"] != "code" and finished["status"] in ("done", "failed") \
            and not _JUST_THE_RESULT.match(_strip_task_ref(user_text)) \
            and not _asks_what_it_found(user_text):
        note = await tasks.continue_finished(explicit, _strip_task_ref(user_text))
        store.add_ui_message(cid, "user", user_text.strip(), {"channel": channel})
        store.add_ui_message(cid, "assistant", note, {"via": "task-continue", "channel": channel})
        frontdesk.record("job", f"continue #{explicit}")
        await sink.send({"type": "note", "text": note})
        return None
    if explicit is not None and frontdesk.task_intent(user_text) == "edit":
        existing = store.get_task(explicit)
        if existing and existing["kind"] == "code" and \
                existing["status"] in tasks.REFINABLE + tasks.LIVE_STATUSES + ("merged",):
            feedback = _strip_task_ref(user_text)
            try:
                note = await tasks.refine(explicit, feedback)
            except ValueError as exc:
                note = f"⚠️ {exc}"
            note += _remember_if_asked(feedback, existing)
            frontdesk.record("job", f"refine #{explicit}")
            await sink.send({"type": "note", "text": note})
            return None
        if existing and existing["status"] not in tasks.LIVE_STATUSES:
            await sink.send({"type": "note", "text":
                             f"Task #{explicit} cannot be continued "
                             f"(status: {existing['status']}); I did not start a new task."})
            return None

    # Handing over CODE WORK goes to the task lane, not to this chat turn.
    #
    # Asta's own instruction already says to delegate work and "never plan or
    # implement in chat yourself". The model ignored it and implemented inline,
    # and the chat turn's 300s budget killed it mid-edit with a stack trace. An
    # instruction the model may or may not follow is not a routing decision, so
    # this makes it one.
    #
    # Safe to be imperfect, in one direction: a code task runs its context gate,
    # plans, and STOPS for his approval — so a false positive costs him a plan he
    # can decline. The failure it replaces is a half-finished edit and a
    # five-minute wait ending in "timed out after 300s".
    #
    # Only when a workspace is known: `tasks.code_cwd` refuses to run code work
    # without one, and routing into a refusal would be worse than not routing.
    # His stated default ("my favourite workspace is booking") stands in for a
    # chat that never picked one — the phone chat, mostly.
    work_ws = (conv.get("workspace") or "").strip() or policy.prefer("workspace")
    if (work_ws
            and work_intent.is_work_assignment(user_text, _workspace_repos(work_ws))):
        # A work message about what the task that just finished here is about
        # continues THAT task (asta PR 318's rule). This check has to come before
        # the spawn: 25 Nov, live, "add a docstring to subtract in calc.py" right
        # after the subtract task finished became task #753 — the spawn below ran
        # first and the "recently finished" branch further down never saw it.
        if not live and activity.classify_interjection(user_text) != "new_task":
            on = [i for i in tasks.refinable_for(cid) if tasks.same_subject(i, user_text)]
            if len(on) == 1:
                try:
                    note = await tasks.refine(on[0], user_text)
                except ValueError:
                    pass           # not continuable after all — a new task, as before
                else:
                    frontdesk.record("job", f"refine #{on[0]}")
                    await sink.send({"type": "note", "text": note})
                    if channel == "web":
                        await sink.send({"type": "done", "tools": []})
                    return None
        try:
            t = tasks.spawn(work_intent.title_for(user_text), user_text,
                            "code", work_ws)
        except Exception as exc:                       # noqa: BLE001
            # Never swallow the message: if the lane will not take it, the chat
            # turn still answers, which is exactly the old behaviour.
            quiet.note("dispatch.route_code_work", exc)
        else:
            tasks.link_task(cid, t["id"])
            frontdesk.record("work", f"#{t['id']}")
            await sink.send({"type": "note", "text":
                             f"🛠 Task #{t['id']} — {t['title']}\n"
                             f"Planning it in {work_ws} now; you'll get the "
                             f"plan to approve before anything is written. "
                             f"Say “stop {t['id']}” to drop it."})
            if channel == "web":
                await sink.send({"type": "done", "tools": []})
            return None

    # Nothing live, but something finished here recently. Feedback on it belongs
    # to THAT task — continuing its session keeps everything it already worked
    # out, where spawning a new one starts from nothing and reimplements the
    # same change.
    if not live and explicit is None:
        recent = tasks.refinable_for(cid)
        target = None
        if len(recent) == 1:
            # Unnamed: only treat it as feedback if it actually reads like a
            # follow-up. A genuinely new request must not be swallowed into the
            # last thing that happened to finish.
            # Rules only when the front desk is on: a brain's guess that this is
            # "more of the same" is how a new ask gets folded into finished work.
            intent = (frontdesk.interjection(user_text, named=False) if frontdesk.enabled()
                      else await activity.resolve_interjection(user_text, conv.get("model", "")))
            if frontdesk.task_intent(user_text) == "external" and intent == "augment":
                intent = "ambiguous"
            if intent == "ambiguous" and tasks.same_subject(recent[-1], user_text):
                # 25 Nov, his words: "it's not understanding which is a reply and
                # which is the actual task". "Fix the null check in the
                # validator" right after the validator task finished has no
                # "also" in it, so it was work-shaped and unplaced — and became
                # a new task that started from nothing. Naming what the task is
                # about (its classes, its ticket, its title) places it.
                intent = "augment"
            if intent == "augment":
                target = recent[-1]
        elif len(recent) > 1:
            on = [i for i in recent if tasks.same_subject(i, user_text)]
            if len(on) == 1 and activity.classify_interjection(user_text) != "new_task":
                target = on[0]
        if target is not None and frontdesk.task_intent(user_text) == "edit":
            try:
                note = await tasks.refine(target, user_text)
            except ValueError:
                pass          # not continuable after all — answer it normally
            else:
                frontdesk.record("job", f"refine #{target}")
                await sink.send({"type": "note", "text": note})
                return None

    prev = _inflight.get(cid)
    if prev is None or prev.done():
        return _start_turn(conv, user_text, sink, channel)

    # Rules, not a brain's guess, whenever the front desk is on — the same as
    # every other path that binds a message to work. This one still asked a
    # brain, and on 17 Sep the brain decided a standing rule about standups was
    # "more of" a running PR check and stapled it on. A message a rule cannot
    # place is "ambiguous", which answers it next, on its own.
    intent = (activity.classify_interjection(user_text) if frontdesk.enabled()
              else await activity.resolve_interjection(user_text, conv.get("model", "")))
    if intent == "status":
        summary = await asyncio.to_thread(activity.summary)
        if channel == "web":
            await sink.send({"type": "delta", "text": summary})
            await sink.send({"type": "done", "tools": []})
        else:
            await sink.send({"type": "note", "text": summary})
        return None
    if intent == "augment":
        _addenda.setdefault(cid, []).append(user_text)
        await sink.send({"type": "note",
                         "text": "✚ adding that to what I'm doing — same task, no restart."})
        return None
    if intent == "independent":
        # A read-only question with no bearing on the running work. Answer it now,
        # in its own read-only turn, instead of making him wait out a forty-minute
        # implementation for a one-line answer.
        side = _start_side_turn(conv, user_text, sink, channel)
        if side is not None:
            return side
        # At the concurrency bound — fall through and queue it, which is the old
        # behaviour and still correct.
        _queue_followup(cid, user_text, sink, channel)
        await sink.send({"type": "note",
                         "text": "💬 a couple of answers already in flight — "
                                 "I'll take this one next."})
        if isinstance(sink, HybridSink):
            sink.handoff()
        return None
    if intent == "new_task":
        # A SEPARATE piece of work. Neither folded in — that is what put one
        # task's clarifying questions under another task's title and shipped a
        # PLAN for the wrong repo — nor treated as a redirect, because he never
        # said stop. The running work continues; this becomes its own turn.
        _queue_followup(cid, user_text, sink, channel)
        await sink.send({"type": "note",
                         "text": "🆕 that's a separate task — I'll start it as its own, "
                                 "and leave the running one alone."})
        if isinstance(sink, HybridSink):
            sink.handoff()
        return None
    if intent == "ambiguous":
        # Not clearly a refinement of the running work, so DON'T glue it on —
        # that both corrupts the instruction and eats the message. Answer it
        # next, as its own turn.
        _queue_followup(cid, user_text, sink, channel)
        await sink.send({"type": "note",
                         "text": "💬 still finishing the previous one — I'll answer this right after."})
        if isinstance(sink, HybridSink):
            sink.handoff()
        return None
    # redirect — the running work is wrong now; stop it and take this instead.
    prev.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await prev
    _addenda.pop(cid, None)
    if channel == "web":
        await sink.send({"type": "done", "conversation_id": cid, "tools": []})
    await sink.send({"type": "note", "text": "⏹ stopped what I was doing — taking this instead."})
    return _start_turn(conv, user_text, sink, channel)


#: "approve task 14", "approve 14", "approve", "reject 3", "stop 15",
#: "cancel task 2" — with the openers he actually types in front of them.
#: Deliberately anchored at both ends: this may only ever match a message that
#: is ENTIRELY a command, never "approve it once CI is green".
_COMMAND_VERB = {"approve": "approve", "approved": "approve",
                 "reject": "reject", "rejected": "reject",
                 "cancel": "stop", "stop": "stop", "redo": "redo"}

class _TaskCommand:
    """approve / reject / cancel / stop / redo, with the task id on either side.

    5 Nov: "521 approve", typed while a draft to a colleague was waiting, matched
    only the verb-first form's absence and became an edit to that draft. The id
    first is how he writes it as often as not; group 1 is the verb, group 2 the id.
    """
    _VERB_FIRST = re.compile(
        r"^\s*(?:ok(?:ay)?|pls|please|yes)?[\s,:—-]*"
        r"(approve[d]?|reject(?:ed)?|cancel|stop|redo)\b"
        r"(?:\s+(?:the\s+)?task)?\s*#?\s*(\d{1,5})?\s*[.!]*\s*$", re.I)
    _ID_FIRST = re.compile(
        r"^\s*(?:task\s*)?#?\s*(\d{1,5})\s*(?:task)?[\s,:—-]*"
        r"(approve[d]?|reject(?:ed)?|cancel|stop|redo)\s*[.!]*\s*$", re.I)

    class _Swapped:
        def __init__(self, m):
            self._m = m

        def group(self, n=0):
            return self._m.group({1: 2, 2: 1}.get(n, n))

    def match(self, text: str):
        m = self._VERB_FIRST.match(text)
        if m:
            return m
        m = self._ID_FIRST.match(text)
        return self._Swapped(m) if m else None


_TASK_CMD = _TaskCommand()
_MULTI_TASK_APPROVE = re.compile(
    r"^\s*(?:yes\s+|please\s+)?approve\s+(?:the\s+)?(?:both\s+)?"
    r"(?:tasks?\s*)?#?(\d{1,5})\s*(?:and|&|,)\s*"
    r"(?:tasks?\s*)?#?(\d{1,5})(?:\s+tasks?)?\s*[.!]*$", re.I)


async def _run_task_command(verb: str, wanted: int | None, cid: str) -> str:
    """Carry out approve / reject / stop, or "" when it names nothing to act on.

    "" is important: a bare "stop" with nothing running is an ordinary message,
    and answering "there is nothing to stop" would eat it.
    """
    tid, problem = _task_for_command(verb, wanted, cid)
    if problem:
        return problem
    if tid is None:
        return ""
    store.record_outcome("command", verb, subject=str(tid))
    try:
        if verb == "redo":
            new = tasks.redo(tid)
            return f"↻ Doing #{tid} again as task #{new['id']} — {new['title'][:60]}."
        if verb == "approve":
            from . import go as _go
            if (store.get_task(tid) or {}).get("kind") == "code" \
                    and store.kv_get(f"task_gate:{tid}") != "context":
                _go.his_plan_yes(tid, "approve")
            return "👍 " + await tasks.approve(tid)
        if verb == "reject":
            return "👎 " + await tasks.reject(tid)
        killed = await tasks.cancel(tid, why="he said stop")
        title = (store.get_task(tid) or {}).get("title", "")[:50]
        return (f"⏹ Stopped task #{tid} — {title}." if killed
                else f"Task #{tid} — {title} — had already finished; nothing to stop.")
    except ValueError as exc:
        return f"Task #{tid}: {exc}"


def _task_for_command(verb: str, wanted: int | None, cid: str) -> tuple[int | None, str]:
    """Which task a command means: the one he named, or the only one it can be."""
    if wanted is not None:
        row = store.get_task(wanted)
        if not row:
            return None, f"There's no task #{wanted}."
        return wanted, ""
    if verb == "redo":
        return None, "Which task? Say “redo #N”."
    want_status = ("awaiting_approval",) if verb in ("approve", "reject") else ("running",)
    here = [i for i in tasks.live_tasks_for(cid)
            if (store.get_task(i) or {}).get("status") in want_status]
    if not here:
        # The phone is one conversation, but a task started from the web UI is
        # linked to that one — so fall back to anything waiting, recently.
        cutoff = time.time() - 24 * 3600
        here = [t["id"] for t in store.list_tasks(limit=50)
                if t["status"] in want_status
                and float(t.get("created_at") or 0) > cutoff]
    if not here:
        return None, ""
    if len(here) > 1:
        listing = "\n".join(f"  #{i} {(store.get_task(i) or {}).get('title', '')[:45]}"
                            for i in here)
        return None, (f"Which one do you mean?\n{listing}\n\n"
                      f"Say “{verb} {here[0]}”.")
    return here[0], ""


# "14 also cover the amend path", "stop 15", "#14 …", "task 14 …" — the same
# shape as the `approve task 14` command Arun already uses.
#: Only an explicit "task N" or "#N" names a task in a sentence. A bare number
#: is accepted at the start by _named_task for live task amendments, not inside
#: a PR number, build number, or unrelated instruction.
#: "task 559 result", "559 status?", "task 12 output pls" — show it, don't re-run it.
_JUST_THE_RESULT = re.compile(
    r"^[\s:,.—-]*(?:(?:the|its|whats|what's|what is|show|send|give|share)\s+){0,2}"
    r"(?:result|results|output|answer|summary|status|update|findings)\b"
    r"(?:\s+(?:pls|please|plz|now|again|here))?[\s?.!]*$", re.I)


#: "what did task 559 find? give me the root cause in 3 lines" — a recap of what
#: the task already found, read from its result. 12 Nov: that question re-ran task
#: 559, whose brain answered "No task 559 exists" over its own finding.
_WHAT_IT_FOUND = re.compile(
    r"\bwhat\s+(?:did|has|was)\s+(?:it|this|that|the\s+task)?\s*(?:find|found|conclude|say|"
    r"come\s+up\s+with)\b|\b(?:the\s+)?(?:result|findings?|root\s*cause|summary|conclusion)\s+"
    r"(?:of|from)\s+(?:it|this|that|the\s+task)?\b|\b(?:summari[sz]e|recap|tl;?dr)\b|"
    r"\bin\s+(?:\d|one|two|three|a\s+few)\s+(?:lines?|points?|bullets?)\b", re.I)
#: …unless he asks for more work in the same breath.
_MORE_WORK = re.compile(
    r"\b(?:check|re-?check|dig|debug|verify|investigate|look\s+(?:again|into|at)|again|"
    r"fix|change|implement|what\s+if|how\s+(?:to|do|can|would)|compare|also|add)\b", re.I)


def _asks_what_it_found(text: str) -> bool:
    """A question that only recaps a finished task's answer — no new digging."""
    t = text or ""
    return len(t) <= 200 and bool(_WHAT_IT_FOUND.search(t)) and not _MORE_WORK.search(t)


_EXPLICIT_TASK_REF = re.compile(r"(?:\btask\s*#?\s*|(?:^|[\s(\[])#)(\d{1,5})\b", re.I)


def _explicit_task(text: str) -> int | None:
    for m in _EXPLICIT_TASK_REF.finditer(text or ""):
        if m.group(0).lstrip().startswith("#") and re.search(
                r"\bPR\s*$", (text or "")[:m.start()], re.I):
            continue
        return int(m.group(1))
    return None


#: "…remember for future use" inside feedback on a task: the rule is kept, not
#: only applied this once (7 Oct: billing feedback workProcess is FINANCE_MILESTONE).
_KEEP_FOR_LATER = re.compile(r"\brem\w*ber\b|\bfor\s+(?:the\s+)?future\b|\bgoing\s+forward\b", re.I)


def _remember_if_asked(feedback: str, task: dict) -> str:
    if not _KEEP_FOR_LATER.search(feedback or ""):
        return ""
    fact = re.sub(r"[,;]?\s*(?:and\s+)?(?:please\s+)?rem\w*ber\b[^,.;]*", "", feedback,
                  flags=re.I).strip(" ,;.")
    try:
        memory.remember(f"{(task.get('workspace') or 'project')} — {fact[:60]}",
                        f"{fact}\n\n(Arun, on task #{task['id']} “{task.get('title', '')[:80]}”, "
                        f"{time.strftime('%Y-%m-%d')})", workspace=task.get('workspace') or '',
                        source=f"task:{task['id']}")
    except Exception as exc:                                    # noqa: BLE001
        quiet.note("remember.task_feedback", exc)
        return " I could not save it for future work."
    return " Saved it for future work too."


#: A number that is something else's: "PR 676", "pull/676", "build 251".
_NOT_A_TASK_NUMBER = re.compile(
    r"(?:\b(?:pr|pull|mr|build|run|version|v|release|line|port|ticket|jira)\s*[#/:-]?\s*|/)$", re.I)


#: Words that hold a review back, or point at code work rather than a review.
_REVIEW_HOLD = re.compile(r"\b(?:don'?t|do\s+not|not\s+yet|hold|wait|ignore|cancel|drop)\b", re.I)
_CODE_WORK = re.compile(r"\b(?:plan|task|ship|push|implement|code|fix|raise|merge)\b", re.I)


def _reviews_his_word_approves(text: str, cid: str) -> list:
    """The recorded PR reviews this message answers, consumed — or [].

    "approve" (any phrasing) takes every APPROVE review he was shown; a bare yes
    takes the batch he was asked about last, when that is not the offer in front.
    A held, questioning, or code-work message takes none."""
    from . import go, pr_authority
    t = (text or "").strip()
    if not t or len(t) > 200 or "?" in t or _REVIEW_HOLD.search(t) or _DECLINE.match(t):
        return []
    if _CODE_WORK.search(t) or go.wants_pr(t) or go.wants_merge(t):
        return []
    if _explicit_task(t) is not None or _named_recent_task(t, cid) is not None:
        return []
    waiting = offers.waiting_reviews()
    if not waiting or _plan_shown_since(max(o.created for o in waiting)):
        return []
    if pr_authority.wants_approve(t):
        return offers.take_approved_reviews(approve_only=True)
    if _affirmation(t)[0] and not loop.awaiting(cid):
        return offers.take_approved_reviews(approve_only=False)
    return []


def _plan_shown_since(at: float) -> bool:
    """A code task's plan reached him after these reviews: his "go ahead and
    approve" is about the newer question, the plan, and the go-ahead takes it."""
    for t in store.list_tasks(limit=30):
        if t.get("kind") != "code" or t.get("status") != "awaiting_approval":
            continue
        events = store.task_events(t["id"])
        if events and float(events[-1].get("created_at") or 0) > at:
            return True
    return False


async def _post_reviews(picks: list, cid: str, user_text: str, sink, channel: str) -> None:
    """Post each review he just approved, and say how each one went — in one note."""
    store.add_ui_message(cid, "user", (user_text or "").strip(), {"channel": channel})
    frontdesk.record("command", f"post {len(picks)} review(s)")
    lines = []
    for o in picks:
        try:
            lines.append(await ops.run(o.op))
        except Exception as exc:                                   # noqa: BLE001
            lines.append(f"⚠️ {o.subject}: couldn't post — {type(exc).__name__}: {exc}")
    # A colleague's draft about these same PRs is answered by the reviews: it
    # must not come back as "Asking again".
    staged = loop.awaiting(cid)
    if staged and staged.get("type") == "answer" and _about_these_prs(staged, picks):
        from . import answers as _answers
        loop.clear_awaiting(cid, answered_by=user_text)
        _answers.shelve(staged, "answered_by_him", user_text)
        loop.end_reply(cid)
        lines.append(f"(The reply draft to {staged.get('to') or 'them'} is dropped — "
                     "the reviews answer it. Say so if you still want it sent.)")
    note = "\n".join(lines)
    store.add_ui_message(cid, "assistant", note, {"via": "offer-op", "channel": channel})
    await sink.send({"type": "note", "text": note})
    if channel == "web":
        await sink.send({"type": "done", "tools": []})


def _about_these_prs(staged: dict, picks: list) -> bool:
    """The draft talks about at least one of these PRs (by number)."""
    text = " ".join(str(staged.get(k) or "") for k in ("what", "need", "analysis", "source_text"))
    nums = {offers._pr_of(((o.op or {}).get("args") or {}).get("pr")) for o in picks}
    return any(n and re.search(rf"(?<!\d){re.escape(n)}(?!\d)", text) for n in nums)


def _task_awaiting_answer(cid: str, text: str) -> int | None:
    """The code task named here that is stopped at a gate waiting for him."""
    named = _explicit_task(text)
    if named is None:
        named = _named_recent_task(text, cid)
    if named is None:
        return None
    t = store.get_task(named) or {}
    if t.get("kind") != "code" or t.get("status") != "awaiting_approval":
        return None
    if store.kv_get(f"task_gate:{named}") not in ("context", "plan", "verify", "change"):
        return None
    said = _strip_task_ref(text or "").strip()
    question = re.sub(r"^task\s*[,;:—-]\s*", "", said, flags=re.I)
    if not said or (frontdesk.task_intent(question) == "read"
                    and re.match(r"^(?:what|why|when|where|how|did|does|has|have|is|are|any)\b", question, re.I)):
        return None                       # a real question about it: the card answers
    return named


def _named_recent_task(text: str, cid: str) -> int | None:
    """A bare number that IS one of this conversation's recent or live code
    tasks: "in email CT fix 251, remove that change…" (7 Oct) meant task #251
    and started task #263 instead."""
    candidates = set(tasks.refinable_for(cid)) | set(tasks.live_tasks_for(cid))
    if not candidates:
        return None
    hits = []
    for m in re.finditer(r"(?<![\w#/.-])(\d{2,5})(?![\w/.-])", text or ""):
        n = int(m.group(1))
        if n in candidates and not _NOT_A_TASK_NUMBER.search((text or "")[:m.start()].rstrip()):
            hits.append(n)
    return hits[0] if len(set(hits)) == 1 else None


def _task_inquiry_target(cid: str, text: str) -> int | None:
    if frontdesk.task_intent(text) != "read":
        return None
    # "Did the Jira transition happen?" is a question about another system,
    # not a request for the code task's card. Let its normal read path answer.
    if re.search(r"\b(?:jira|ticket|transition|comment|sent|send|message)\b",
                 text, re.I):
        return None
    named = _explicit_task(text)
    about_ci, _ = frontdesk.ci_inquiry(text)
    if named is not None:
        # 26 Oct: "task 419 : one question can't we keep that inside the existing
        # activity process?" got the task's status card — an event log — and no
        # answer. Only a question about its state or its CI is the card's to answer.
        # "Task 419 check thay" is still the PR check it always was.
        asks = about_ci or frontdesk.asks_status(text) or re.search(r"\bcheck\b", text, re.I)
        return named if asks else None
    if not about_ci or re.search(r"\bPR\s*#?\s*\d+\b", text, re.I):
        return None
    candidates = set(tasks.live_tasks_for(cid) + tasks.refinable_for(cid))
    return next(iter(candidates)) if len(candidates) == 1 else None


def _finished_tool_name(event) -> str:
    """The tool name off a FunctionToolResultEvent, whatever the library calls it.

    pydantic-ai renamed the field to `.part` in 2.13; it was `.result` before.
    The inner lookup here was already defensive and the OUTER attribute access
    was not, so the rename raised straight out of the streaming loop —
    "AttributeError: 'FunctionToolResultEvent' object has no attribute 'result'"
    — and took the WHOLE reply with it, not just the tool line it was building.
    Arun saw that instead of an answer.

    A version bump must not be able to do that again: this reads whichever field
    exists and returns "" when neither does, because a missing label on a tool
    activity line is worth nothing next to losing the turn.
    """
    part = getattr(event, "part", None)
    if part is None:
        part = getattr(event, "result", None)
    return getattr(part, "tool_name", "") or ""


def _names_another_task(text: str, live: list[int]) -> bool:
    """He named a REAL task, and it is not the one that happens to be running.

    `_named_task` only matches ids that are live, so naming a finished one read
    as "named nothing" — and the single live task then claimed the message. On
    10 September "prepare all list of topics per env and send it to Alex from
    task 121" was answered as task #117, a different task in a different repo:
    #121 had already shipped, so it was invisible to the matcher, and #117 was
    the only thing live.

    Naming a task that is not running is a perfectly ordinary thing to do — it
    is how you ask about work that has finished. It must never hand the message
    to whatever else is in flight.
    """
    n = _explicit_task(text)
    return bool(n is not None and n not in live and store.get_task(n))


def _conversation_is_on_task(cid: str, task_id: int) -> bool:
    """Is the conversation, right now, about this task?

    A plan waiting for his yes does not own every message after it. "check in
    lower env as well" followed a booking question Asta had just answered, and
    was filed under #201 — the CT fix — "when you approve its plan" (1 Oct).
    A running task still takes what comes; a waiting one only what follows
    Asta's own words about it."""
    t = store.get_task(task_id) or {}
    if t.get("status") == "running":
        return True
    try:
        said = [r for r in store.list_ui_messages(cid)[-6:] if r["role"] == "assistant"]
    except Exception:                                           # noqa: BLE001
        return True
    if not said:
        return True
    last = said[-1].get("content") or ""
    title = (t.get("title") or "").lower()
    words = [w for w in re.findall(r"[a-z]{5,}", title)][:6]
    return f"#{task_id}" in last or (bool(words) and sum(w in last.lower() for w in words) >= 2)


_EXPLICIT_ADDITION = re.compile(
    r"^\s*(?:also|and also|additionally|while you(?:'re| are) at it|"
    r"on top of that|one more thing)\b|\b(?:this|that|same|current)\s+"
    r"(?:task|change|fix|work|branch|pr)\b", re.I)


def _independent_code_ask(text: str, workspace: str) -> bool:
    """'Add a retry in AP' is work, not necessarily 'add it to booking'."""
    return bool(workspace and not _EXPLICIT_ADDITION.search(text or "") and
                work_intent.is_work_assignment(text, _workspace_repos(workspace)))


def _named_task(text: str, live: list[int]) -> int | None:
    """The live task this message explicitly names, if any."""
    named = _explicit_task(text)
    if named is not None:
        return named if named in live else None
    m = re.match(r"^\s*(\d{1,5})\b", text or "")
    if m and int(m.group(1)) in live:
        return int(m.group(1))
    return None


def _strip_task_ref(text: str) -> str:
    """Drop the id so the instruction reads naturally to the pipeline."""
    return re.sub(r"^\s*(?:task\s*#?\s*|#)?\d{1,5}\b", "", text or "",
                  count=1, flags=re.I).strip(" ,:—-") or (text or "")


async def _route_to_task(task_id: int, user_text: str, sink, channel: str,
                         model_name: str = "", named: bool = False) -> bool:
    """A follow-up arrived while a background code task is live. Fold it in at the
    task's next gate, or cancel the task if it's a redirect.

    False means "this wasn't about the task" — the caller answers it normally
    rather than burying an unrelated message in the task's instructions.
    """
    if frontdesk.task_intent(user_text) == "external":
        return False
    intent = (frontdesk.interjection(user_text, named) if frontdesk.enabled()
              else await activity.resolve_interjection(user_text, model_name))
    if intent == "ambiguous" and frontdesk.task_intent(user_text) == "edit" \
            and tasks.same_subject(task_id, user_text):
        # An edit about what this task is about is an addition to it (25 Nov).
        intent = "augment"
    if intent in ("status", "redirect", "augment"):
        frontdesk.record("job", f"{intent} #{task_id}")
    if intent == "status":
        summary = await asyncio.to_thread(activity.summary)
        await sink.send({"type": "note" if channel != "web" else "delta", "text": summary})
        if channel == "web":
            await sink.send({"type": "done", "tools": []})
        return True
    if intent == "redirect":
        with contextlib.suppress(Exception):
            # His words ARE the correction. He is interrupting a running task to
            # say it is going the wrong way, which is the clearest statement of
            # the gap between what he asked for and what Asta understood that
            # exists anywhere — and it used to be thrown away with the task.
            await tasks.cancel(task_id, why=user_text)
        store.kv_set(f"task_addenda:{task_id}", "")   # drop anything buffered for it
        await sink.send({"type": "note",
                         "text": f"⏹ stopped task #{task_id} — tell me the new direction and I'll start fresh."})
        return True
    if intent != "augment":
        return False
    # augment: buffer it for the next gate — unless it says the approved design
    # is wrong, when the build stops and it plans again (tasks.note_for_live_task).
    note = await tasks.note_for_live_task(task_id, user_text)
    await sink.send({"type": "note", "text": note})
    return True


# --- UI ----------------------------------------------------------------------

@app.get("/")
def index():
    return FileResponse(UI_DIR / "index.html")


app.mount("/ui", StaticFiles(directory=UI_DIR), name="ui")


def main() -> None:
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=os.environ.get("ASTA_HOST", "127.0.0.1"),
        port=int(os.environ.get("ASTA_PORT", "8321")),
    )


if __name__ == "__main__":
    main()
