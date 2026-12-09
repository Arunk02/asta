"""Teams as his phone channel — what WhatsApp did, inside his company's tenant.

Two directions, no admin rights, no app registration, nothing outside Microsoft 365:

  He -> Asta   He types in ONE Teams chat (ASTA_TEAMS_CHANNEL_CHAT): a chat he
               shares with the Workflows bot, or "Chat with yourself". Asta reads
               it through the Playwright bridge it already uses for Teams web.
  Asta -> him  Asta POSTs to a Teams Workflows webhook (ASTA_TEAMS_WEBHOOK_URL),
               set up from the "Post to a chat when a webhook request is received"
               template. The Workflows bot posts the card, so his phone buzzes.
               A post he makes himself never notifies him.

One-time setup, done by him in Teams:
  1. Workflows -> "Post to a chat when a webhook request is received". Choose
     the chat the bot should post in, then copy the URL the template gives.
  2. Put that chat's name in ASTA_TEAMS_CHANNEL_CHAT and the URL in
     ASTA_TEAMS_WEBHOOK_URL.

Why it is safe:
  * Nothing listens. Asta only reads Teams and calls the webhook, so nothing
    from outside can reach it.
  * Only HIS words are commands. Messages from anyone else in the chat, the
    Workflows bot's own posts, and lines Asta sent as him are never acted on
    (chat_watch.written_by_him).
  * The webhook URL is a secret: anyone holding it can post to him. Only
    Microsoft Power Platform / Logic Apps hosts are accepted, so a changed
    config cannot make Asta send its text anywhere else.
  * Without a webhook, a reply goes into the same chat as an automatic message
    from his account, which works but gives no phone push.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from . import audit, phone_format, store

#: Seconds between reads of the chat. Every read takes the shared Teams page
#: for a moment, so this is a trade between reply latency and the other loops.
POLL_SECONDS = float(os.environ.get("ASTA_TEAMS_CHANNEL_POLL", "20"))
#: Teams cards truncate long text, and a phone shows little more than this.
MAX_CHARS = 4000
SEEN_KEY = "teams_channel_seen"
#: While the chat is unread for him, how often it is still opened. Sending a
#: message marks a chat read, so an unread chat holds nothing new from him; this
#: is only the net under that, and each read gives the chat back unread.
UNREAD_RECHECK_SECONDS = 300.0
HANDLED_KEY = "teams_channel_handled"
HANDLED_MAX = 200
#: His phone conversation: every turn from the Teams channel, one thread.
CONV_KEY = "teams_channel_conversation"

#: Where a Workflows webhook may live. Anything else is refused.
ALLOWED_WEBHOOK_SUFFIXES = (".logic.azure.com", ".powerplatform.com",
                            ".api.powerplatform.com")


def chat_name() -> str:
    return os.environ.get("ASTA_TEAMS_CHANNEL_CHAT", "").strip()


def _webhook() -> str:
    return os.environ.get("ASTA_TEAMS_WEBHOOK_URL", "").strip()


def webhook_ok(url: str) -> bool:
    """HTTPS on a Microsoft workflow host, and nothing else."""
    try:
        u = urlparse(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host.endswith(s) for s in ALLOWED_WEBHOOK_SUFFIXES)


def enabled() -> bool:
    """On when a chat is named and the Teams bridge is on."""
    from . import teams_bridge
    return bool(chat_name()) and teams_bridge.enabled()


def status() -> dict:
    hook = _webhook()
    return {
        "enabled": enabled(),
        "chat": bool(chat_name()),
        "push": bool(hook) and webhook_ok(hook),
        "hint": (
            "set ASTA_TEAMS_CHANNEL_CHAT (see app/teams_channel.py header)" if not chat_name()
            else "set ASTA_TEAMS_WEBHOOK_URL for phone push; replies go into the chat until then"
            if not hook
            else "ASTA_TEAMS_WEBHOOK_URL is not a Microsoft workflow URL; refusing to use it"
            if not webhook_ok(hook)
            else "ok"
        ),
    }


def card(text: str) -> dict:
    """The body the Workflows webhook template expects: one Adaptive Card — and,
    beside it, the same words as plain `text` and as `html`.

    A card always shows as "sent a card" in his notifications (9 Dec; Teams
    gives a card no preview, whatever the payload says). A workflow whose last
    step is "Post message in a chat or channel" with Message =
    triggerBody()?['html'] posts plain words, which do show. The template's
    card step ignores the extra fields, so either workflow works."""
    import html as _html
    words = phone_format.for_card(text)[:MAX_CHARS]
    return {
        "type": "message",
        "text": words,
        "html": _html.escape(words).replace("\n", "<br>"),
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": {
                "type": "AdaptiveCard",
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "version": "1.4",
                "body": [{"type": "TextBlock", "text": words, "wrap": True}],
            },
        }],
    }


@audit.outward("teams.channel", text="text")
async def send(text: str) -> bool:
    """Put `text` in front of him. False if it did not land."""
    if not enabled() or not (text or "").strip():
        return False
    hook = _webhook()
    if hook:
        if not webhook_ok(hook):
            store.record_outcome("teams_channel", "webhook_refused",
                                 detail="not a Microsoft workflow host")
            return False
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                r = await c.post(hook, json=card(text))
        except Exception:                                        # noqa: BLE001
            return False
        ok = 200 <= r.status_code < 300
        if ok:
            _on_phone(text)
        return ok
    # No webhook: the same chat, from his account, marked automatic so it is
    # never read back as something he said.
    from . import teams_bridge
    try:
        # His own chat with Asta, which may be a group chat (him + the Flow bot).
        await teams_bridge.send_automatic(chat_name(), text[:MAX_CHARS], allow_group=True)
    except Exception:                                            # noqa: BLE001
        return False
    _on_phone(text)
    return True


@audit.outward("teams.channel_file", text="caption")
async def send_file(path: str, caption: str = "") -> bool:
    """A file to his phone: into the channel chat, from his account, marked
    automatic. A Workflows webhook cannot carry a file. False if it did not land."""
    if not enabled():
        return False
    from . import attachments, teams_bridge
    try:
        files = attachments.check([path])
        await teams_bridge.send_automatic(chat_name(), (caption or "")[:MAX_CHARS], files=files,
                                          allow_group=True)
    except Exception:                                            # noqa: BLE001
        return False
    _note_posted_file(Path(path).name)
    return True


def _on_phone(text: str) -> None:
    """Remembered as said, so the same words are not pushed again as news."""
    from . import notify
    notify.note_reply(text)


def conversation_id() -> str:
    """The conversation his phone turns land in, or ''."""
    return (store.kv_get(CONV_KEY) or "").strip()


def _handled() -> list[str]:
    raw = store.kv_get(HANDLED_KEY) or ""
    return [k for k in raw.split("\n") if k]


def _mark_handled(key: str) -> None:
    keys = _handled() + [key]
    store.kv_set(HANDLED_KEY, "\n".join(keys[-HANDLED_MAX:]))


_POSTED_KEY = "teams_channel_posted_files"
#: How long a file Asta posted is remembered as its own.
POSTED_SECONDS = 15 * 60


def _note_posted_file(name: str) -> None:
    import json
    now = time.time()
    try:
        got = json.loads(store.kv_get(_POSTED_KEY) or "[]")
    except ValueError:
        got = []
    got = [g for g in got if now - float(g.get("at") or 0) < POSTED_SECONDS][-20:]
    got.append({"name": name, "at": now})
    store.kv_set(_POSTED_KEY, json.dumps(got))


def _posted_files(now: float | None = None) -> list[str]:
    import json
    now = time.time() if now is None else now
    try:
        got = json.loads(store.kv_get(_POSTED_KEY) or "[]")
    except ValueError:
        return []
    return [g["name"] for g in got if g.get("name") and now - float(g.get("at") or 0) < POSTED_SECONDS]


def new_commands(rows: list[dict], chat: str, seen: float) -> list[dict]:
    """His own messages newer than `seen` and not handled yet, oldest first.

    A message carrying a file Asta itself just posted is Asta's, even when it
    could not be marked so as it was sent (9 Dec: a plan PDF's caption came
    back as a command from him)."""
    from . import chat_watch
    done = set(_handled())
    posted = _posted_files()
    out = []
    for r in rows:
        at = r.get("sent_at")
        if at is None or float(at) <= seen:
            continue
        if r.get("key") and r["key"] in done:
            continue
        if not (r.get("text") or "").strip():
            continue
        if not chat_watch.written_by_him(r, chat):
            continue
        if any(name in (r.get("text") or "") for name in posted):
            continue
        out.append(r)
    return sorted(out, key=lambda r: float(r["sent_at"]))


def unread_for_him(chat: str) -> bool | None:
    """Is the chat bold on his rail, from the rail watcher's last picture — no
    page opened. None when the watcher is not reporting."""
    from . import chat_watch
    if not chat_watch.rail_alive():
        return None
    want = (chat or "").strip().lower()
    return any((c or "").strip().lower() == want for c in chat_watch._RAIL["unread"])


def due(unread: bool | None, read_while_unread: float | None, now: float) -> bool:
    """Open the chat this pass? Asta's cards land unread for him, and opening the
    chat marks them seen — every 20 s, before he could look (9 Dec). So while it
    is unread: read once (a command he sent just before a card), then only every
    UNREAD_RECHECK_SECONDS."""
    if not unread:
        return True
    return read_while_unread is None or now - read_while_unread >= UNREAD_RECHECK_SECONDS


async def poll_loop(handle_turn) -> None:
    """Read the chat forever. Each new message of his goes to handle_turn(text)."""
    from . import teams_bridge
    chat = chat_name()
    # First start: what is already in the chat is history, not a command.
    seen = float(store.kv_get(SEEN_KEY) or 0) or time.time()
    store.kv_set(SEEN_KEY, str(seen))
    read_while_unread: float | None = None
    while True:
        try:
            now = time.time()
            unread = unread_for_him(chat)
            if not unread:
                read_while_unread = None
            if not due(unread, read_while_unread, now):
                await asyncio.sleep(POLL_SECONDS)
                continue
            if unread:
                read_while_unread = now
            rows = await teams_bridge.read_history(chat, limit=20)
            for r in new_commands(rows, chat, seen):
                seen = max(seen, float(r["sent_at"]))
                store.kv_set(SEEN_KEY, str(seen))
                if r.get("key"):
                    _mark_handled(r["key"])
                reply = await handle_turn(r["text"].strip())
                if reply:
                    await send(reply)
        except Exception as e:                                   # noqa: BLE001
            store.record_outcome("teams_channel", "read_failed", detail=str(e)[:160])
        await asyncio.sleep(POLL_SECONDS)
