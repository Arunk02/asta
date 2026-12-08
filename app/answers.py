"""The finished answer, put in front of him once: who asked, what was found, the reply — send?

His words, 29 Sep:

    only final analysis report comes to [me] before ask: this person asked this,
    this is the final analysis, can i send — irrespective of debugging or any
    code task they gave

Before this, a colleague's ask produced a red push when it arrived, a "✅ Task
#N done" with a raw result minutes later, and then he wrote the reply himself.
Three interruptions, and the last step — the one that actually answers the
colleague — was his.

Now the investigation is briefed to end with two sections: ANALYSIS, for him,
and REPLY, for them, in his voice. Unless Arun explicitly granted automatic
Teams replies to that exact 1:1, the reply is staged in his phone conversation
through the same "can I send this?" path every other outward message uses.

ONE DECISION IN FRONT OF HIM AT A TIME. A staged draft and an open offer both
read his next "yes" — so an answer that finishes while he is deciding on
something else waits in a queue, and so does a "want me to plan this code
change?". Two open questions sharing one word is how the wrong thing goes out.
The queue is drained after each sweep and after each send.

BUT A QUESTION HE DOES NOT ANSWER MUST NOT STOP THE LINE. 29 Sep: a draft for
Harika was shown at 17:40 and never answered, and behind it Vinish's booking
check (done 19:07) and Harika's own follow-up sat unseen all evening while the
colleagues waited. A decision left unanswered for PARK_SECONDS is parked — it
goes to the back of the queue and the next one is shown; one that is still
unanswered after being shown MAX_SHOWINGS times, or that is older than
STALE_SECONDS, is retired and he is told, in one line, what was dropped.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time

from . import store

_QUEUE = "answers_queue"


def _minutes(raw: str | None, default: float) -> float:
    try:
        return float(raw or default) * 60
    except ValueError:
        return default * 60


#: Unanswered this long, a decision steps aside for the next one.
PARK_SECONDS = _minutes(os.environ.get("ASTA_DECISION_PARK_MINUTES"), 15)
#: A reply to a colleague older than this is no longer worth sending.
STALE_SECONDS = _minutes(os.environ.get("ASTA_DECISION_STALE_MINUTES"), 180)
#: Shown this many times without an answer, it is retired.
MAX_SHOWINGS = 2
#: A draft he has not answered this long after he FIRST saw it leaves the line
#: without a message; the next digest names it in one line. 25 Nov, his words:
#: "if we don't ack the msg in some time, remove it from the queue — it keeps
#: notifying the same draft again and again". A lone draft never expired (the
#: retire step only ran when something else was queued behind it).
DRAFT_TTL_SECONDS = _minutes(os.environ.get("ASTA_DRAFT_TTL_MINUTES"), 120)

#: Appended to an investigation's brief when a colleague is waiting for the answer.
REPLY_FORMAT = """

When you are done, end with exactly these two sections and nothing after them:

ANALYSIS:
For Arun, at most five short lines: each of {who}'s questions answered directly
(yes/no/what, then the evidence: file:line, the log line, the workflow, the PR
state, the document and heading). At most one "Also noticed:" line, only if it
bears on their question.

REPLY:
The message to send to {who}, in Arun's voice: one or two plain lines, polite, no
greeting ceremony, no sign-off. Answer what they asked, in the order they asked
it; nothing they did not ask about. Say what our side did and where it stuck or
was slow; no timestamps, class names or reasoning unless they asked. What is not
proven is said as "exact cause not sure yet" — never as a cause. Stuck or slow
inside another team's system (TMS, IOM, SAP)? Say so and that it is with them:
"we sent it fine, the ack from TMS came late — asked TMS for the reason". If you could not find it, or a term or
reference is unclear ("topic refresh", "the prod PR"), the REPLY is the one short
question to {who} that gets you what you need — ALWAYS write a REPLY; never end
by asking Arun whether to ask them. Never promise work Arun has not agreed to.
A question is open ("which part should change on booking?"), never a choice
between your own guesses ("you mean A, or B?"). The REPLY is about their
subject only — never about your process: no "I checked twice", "so I stop
guessing", "my earlier read was wrong", "task complete". It goes out AS Arun:
never mention tools, access, "from here", "on my side" or what an assistant can
or cannot do — write what Arun would say ("I'll create the story"). If you were
corrected, answer the new information plainly. Nothing after the REPLY.

If what they asked for is Arun himself — a call, a discussion — the ANALYSIS
prepares him for it (where the topic stands, what changed, what is still open)
and the REPLY answers the request, without committing him to a time."""


def brief_rider(who: str) -> str:
    """The reply section of the brief, with how he actually writes to them."""
    from . import style
    voice = ""
    try:
        voice = style.rider(who)
    except Exception:                                          # noqa: BLE001
        pass
    return REPLY_FORMAT.format(who=who or "the colleague") + (f"\n\n{voice}" if voice else "")


_SECTION = re.compile(r"^\W*(ANALYSIS|REPLY)\W*:?\W*$", re.I | re.M)


#: A paragraph the brain wrote to itself after its report, not to anyone. A
#: run that waited on background shells is woken once per shell that finishes,
#: and each wake-up is one more turn printed after REPLY. 7 Oct: "Task already
#: complete … nothing further needed from this shell" and two more like it
#: went into Komal's draft as if they were the message.
_AFTERTHOUGHT = re.compile(
    r"\b(?:background\s+(?:shell|task|wait|job|command)s?|(?:this|these)\s+shells?|"
    r"nothing\s+(?:further|new|more)\s+(?:needed|to\s+report|pending)|"
    r"no\s+further\s+action|already\s+(?:complete|reported|staged|given)|"
    r"task\s+#\d+\s+(?:finished|completed|is\s+done)|"
    r"still\s+(?:running|in\s+progress))\b", re.I)
#: "Also noticed: none …" is a line that says nothing.
_NOTHING_NOTICED = re.compile(r"^\W*also noticed:\s*(?:none|nothing|n/?a)\b.*$\n?", re.I | re.M)


def _without_afterthoughts(reply: str) -> str:
    paragraphs = [p for p in re.split(r"\n\s*\n", reply) if p.strip()]
    while len(paragraphs) > 1 and _AFTERTHOUGHT.search(paragraphs[-1]):
        paragraphs.pop()
    return "\n\n".join(paragraphs)


def split(result: str) -> tuple[str, str]:
    """(analysis, reply) from a finished investigation. ('', '') if it did not
    use the format — the caller then falls back to the ordinary task report."""
    text = (result or "").strip()
    marks = list(_SECTION.finditer(text))
    found: dict[str, str] = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        found[m.group(1).upper()] = text[m.end():end].strip().strip("—-").strip()
    reply = _without_afterthoughts(found.get("REPLY", "").strip())
    reply = reply.strip().strip('"“”').strip()
    analysis = _NOTHING_NOTICED.sub("", found.get("ANALYSIS", "")).strip()
    return analysis, reply


def phone_conversation() -> str:
    """Where he answers from: his Teams channel conversation, else Telegram's."""
    from . import teams_channel
    return (teams_channel.conversation_id() or store.kv_get("telegram_conversation") or "").strip()


#: A need that starts with what to do.
_DO_VERB = re.compile(
    r"(?:create|update|check|review|share|fix|merge|approve|add|send|confirm|look|"
    r"investigate|provide|raise|deploy|test|run|help|call|join|verify|explain|tell|"
    r"remove|change|move|rerun|re-run|trigger|analy[sz]e|clarify|decide|assign)\b", re.I)


#: The analysis's own words for a claim it has not proved.
_UNPROVEN = re.compile(
    r"\bhypothes[ie]s\b|\bunconfirmed\b|\bnot\s+(?:yet\s+)?(?:confirmed|verified|proven)\b|"
    r"\bmost\s+likely\b|\bprobably\b|\bcould\s+not\s+(?:confirm|verify)\b", re.I)


def unconfirmed(analysis: str) -> str:
    """Why a reply resting on this analysis is not proven, or "".

    5 Nov: "dropped in AP's payload builder" went to a colleague on an analysis
    whose own reasoning said "most likely". The analysis says when it is
    guessing; the draft must say so too, and never go out on its own."""
    from . import verdict
    if verdict.confirmed(analysis):
        return ""       # the proven shape: its "Not confirmed: nothing." is not a doubt
    m = _UNPROVEN.search(analysis or "")
    if m:
        return f"the analysis calls part of this unconfirmed (“{m.group(0)}”)"
    hedge = verdict.HEDGE.search(analysis or "")
    if hedge:
        return f"the analysis guesses (“{hedge.group(0)}”)"
    # A cause stated with no proof is a guess too, however sure it sounds
    # (17 Nov: "display lag on their side" went to the colleague). See app/verdict.py.
    if verdict.states_a_cause(analysis):
        gaps = verdict.problems(analysis, why=True)
        if gaps:
            return "the cause it gives is not proven: " + "; ".join(gaps)
    return ""


#: A reply that commits him to work: "we'll fix that null case" (18 Nov) went
#: into a colleague's draft from an analysis, on work he had not agreed to.
_PROMISE = re.compile(r"\b(?:we'?ll|we\s+will|i'?ll|i\s+will|will)\s+(?:get\s+(?:it|this|that)\s+)?"
                      r"(?:fix|fixed|raise|deploy|push|patch|change|add|create|merge|release|"
                      r"hotfix|implement)\b[^.\n]{0,40}"
                      # His Tanglish: "fix pannittu ping panren" — "I'll fix it and ping you".
                      r"|\b(?:fix|deploy|push|change|raise)\s+pann?(?:it+u|ren|rom|uren|uvom|alam)\b"
                      r"[^.\n]{0,40}", re.I)


def promises_work(reply: str) -> str:
    """The words in a reply that promise work he has not agreed to, or ""."""
    m = _PROMISE.search(reply or "")
    return m.group(0).strip() if m else ""


#: A question about something broken, stuck or wrong — the kind a regression answers.
_ABOUT_A_BREAK = re.compile(r"\b(?:why|where|stuck|not\s+(?:sent|working|reaching|reflect\w*|"
                            r"going|coming|received|updated)|fail\w*|break\w*|missing|reject\w*|"
                            r"block\w*|issue|error|wrong|pending)\b", re.I)


def _named(token: str, text: str) -> bool:
    token = (token or "").strip()
    if len(token) < 3:
        return False
    low = text.lower()
    return token.lower() in low or token.replace("_", " ").lower() in low


def _addressed(g: dict, text: str) -> bool:
    """The answer speaks to this regression: the event before it, or what was lost."""
    names = [g.get("after") or "", g.get("event") or ""]
    for item in g.get("items") or []:
        item = re.sub(r"^lost\s+", "", item)
        item = re.sub(r"^(?:ref|TMS)\s+", "", item)
        names.append(item.split(" ")[0].split("→")[0])
    return any(_named(n, text) for n in names)


def case_ids_of(task_id: int | None, prompt: str = "") -> list[str]:
    from . import booking_case
    ids = (booking_case.case_for(task_id) or {}).get("ids") or []
    if not ids:
        m = booking_case._CASE.search(prompt or "")
        ids = [i.strip() for i in m.group(1).split(",") if i.strip()] if m else []
    return ids[:3]


def ignores_regression(task_id: int | None, analysis: str, reply: str = "",
                       prompt: str = "") -> str:
    """The regression the booking's own events show before a failure, when the answer
    never names it — or "". Code decides what got worse; this only checks the answer
    did not walk past it. Any kind: lost references, a status gone to FAILED, TMS
    progress going backward. 19 Nov: the overwrite was first in the evidence and
    three of five answers still blamed something else."""
    import time as _t
    from . import booking_case, temporal
    question = (booking_case.case_for(task_id) or {}).get("question") or prompt[:2000]
    if not _ABOUT_A_BREAK.search(question or ""):
        return ""
    text = f"{analysis}\n{reply}"
    for booking in case_ids_of(task_id, prompt):
        stored = booking_case.regressions_for(booking)
        if not stored or _t.time() - float(stored.get("at") or 0) > 86400:
            continue
        missed = [g for g in stored.get("items") or [] if not _addressed(g, text)]
        if missed and not any(_addressed(g, text) for g in stored["items"]):
            return temporal.regression_line(missed[-1])
    return ""


def off_case_note(task_id: int | None, analysis: str, reply: str = "") -> str:
    """A warning when the answer is about other bookings than the one asked about."""
    from . import booking_case, verdict
    case = booking_case.case_for(task_id)
    others = verdict.off_case(f"{analysis}\n{reply}", case.get("ids") or [])
    if not others:
        return ""
    return (f"⚠️ Wrong booking? This is about {', '.join(others)}, but they asked about "
            f"{', '.join(case['ids'][:2])} — check it before this goes.")


async def _with_its_pair(task_id: int | None, analysis: str, reply: str) -> str:
    """off_case_note, after pairing the asked id with its bookingNumber: an answer
    naming only JBX… for an asked MJBX… is the same case, not another one."""
    from . import booking_case
    note = off_case_note(task_id, analysis, reply)
    case = booking_case.case_for(task_id)
    if not note or not case.get("ids"):
        return note
    try:
        pair, _where = await booking_case.booking_for(case["ids"][0], case.get("env") or "", 8)
    except Exception:                                          # noqa: BLE001
        pair = ""
    if pair and pair.upper() not in case["ids"]:
        booking_case.remember_case(task_id, case["ids"] + [pair.upper()], case.get("env") or "",
                                   case.get("question") or "")
        note = off_case_note(task_id, analysis, reply)
    return note


def answered_since(chat: str, since: float | None, asked_text: str, who: str) -> str:
    """Who else in the chat answered after the ask, in their words, or "".

    18 Nov: the answer was made, then shown to him 24 minutes later — after the
    colleague the ask was addressed to had already told the chat it was fixed. Read when it is
    SHOWN, from what the sweep has already read — no extra look at Teams."""
    if not chat or not since:
        return ""
    from . import chat_watch
    try:
        rows = store.teams_messages(chat=chat, since=float(since), limit=200)
    except Exception:                                          # noqa: BLE001
        return ""
    asked = (asked_text or "").lower()
    asker = (who or "").strip().lower()
    said = []
    for r in rows:
        sender = (r.get("sender") or "").strip()
        first = sender.split()[0].lower() if sender else ""
        if (not first or sender.lower() == asker or chat_watch.is_from_him(sender)
                or first not in asked or float(r.get("sent_at") or 0) <= float(since)):
            continue
        line = " ".join((r.get("text") or "").split())[:160]
        if line and line not in said:
            said.append(f"{sender.split()[0]}: “{line}”")
    return ("💬 Since they asked — " + "; ".join(said[-2:]) + ". Check this is still needed."
            if said else "")


def render(who: str, need: str, analysis: str, reply: str, note: str = "",
           lead: str = "", chat: str = "", group: bool = False) -> str:
    """Exactly what he needs to decide, said the way a colleague would say it.

    Was a form — "🧑‍💻 X asked: … 🔎 … ✉️ Reply to X: ——— … ——— Send it?" — the
    same five boxes for every ask. His words, 29 Sep: talk to me, don't make
    the format constant. So: what they wanted, what was found, the reply as a
    quote, one question."""
    first = (who or "Someone").split()[0]
    need = (need or "").strip().rstrip(".")
    # `need` is what they want ("the PR approved"). A few callers pass what
    # happened instead ("wrote to you"); "Komal asked about wrote to you" went to
    # his phone on 13 Oct. Those read as a sentence of their own.
    # "wants to know Arun's weekend plans" is a sentence too: "asked about wants
    # to know…" reached his phone on 15 Oct.
    if re.match(r"(?:wrote|sent|asked|messaged|pinged|replied|called|wants?|needs?|"
                r"would\s+like|is\s+asking|requests?)\b", need, re.I):
        head = f"*{who}* {need}."
    elif _DO_VERB.match(need):
        # "Create a story for the schema updates" is a thing to do, not a topic:
        # "asked about create a story…" reached his phone on 16 Oct.
        head = f"*{who}* wants you to {need[0].lower() + need[1:]}."
    else:
        head = (f"*{who}* asked about {need[0].lower() + need[1:]}." if need
                else f"*{who}* asked me something.")
    # The reader's own sentence, when it wrote one ("Yogesh wants a quick call
    # about the event-history defect…"), says it better than the template.
    parts = [(lead or head) + (f" {note}" if note else "")]
    if analysis:
        parts.append(analysis)
    basis = unconfirmed(analysis)
    if basis:
        parts.append(f"⚠️ Basis: {basis} — check it before this goes.")
    quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in reply.splitlines())
    # Where it goes, said plainly. 19 Nov: a reply for the group a colleague asked in
    # read "Here's what I'd send <colleague>" — he took it for a 1:1 draft.
    where = (f"in *{chat}* (the group {first} asked in)" if group and chat
             else f"to {first} (1:1)" if chat else first)
    parts.append(f"Here's what I'd send {where}:\n{quoted}")
    parts.append("Shall I send it? Or tell me what to change.")
    return "\n\n".join(parts)


async def present(*, who: str, need: str, chat: str, group: bool, analysis: str,
                  reply: str, task_id: int | None = None, thread: str = "",
                  note: str = "", lead: str = "", source_text: str = "",
                  ask_kind: str = "") -> bool:
    """Stage the reply and put the decision in front of him. False if it cannot."""
    from . import loop, notify, threads
    source = {"to_group": group, "to": chat, "who": who,
              "source_text": source_text, "ask_kind": ask_kind}
    if not origin_allowed(source):
        _record_rejected_origin(source, task_id)
        return True  # Handled: the task worker must not send a fallback notification.
    cid = phone_conversation()
    if not cid or not (reply or "").strip() or not chat:
        return False
    origin = _review_origin(task_id)
    if origin and not await review_is_current(origin):
        store.record_outcome("answer", "stale review", subject=str(task_id or ""),
                             detail=f"{origin['ref']} changed before staging")
        return False
    rechecked = store.kv_get(_RECHECK + str(task_id)) if task_id else None
    if rechecked:
        store.kv_del(_RECHECK + str(task_id))
        note = ((note + "\n") if note else "") + f"🔁 Re-checked now — the first look was at {rechecked}."
    if not rechecked and (already_shown(task_id, chat) or _already_put(chat, need, reply)):
        # The same ask for the same person, already in front of him (or already
        # answered) today. One task's answer is shown once per chat: 5 Nov, the
        # same finding came back as "Vinish wants you to confirm the call" twice
        # because the chat window around it had moved on by one message. "These we already discussed — why again?" (30 Sep,
        # Vinish's "can we connect", re-read from an old message.)
        store.record_outcome("answer", "duplicate", subject=str(task_id or ""),
                             detail=f"{who}: {need}"[:200])
        return False
    if task_id:
        # Every path below puts it in front of him in some form.
        store.kv_set(_shown_key(task_id, chat), str(time.time()))
    later = _taken_over_by(task_id, who)
    if later:
        # 16 Oct: Vinish's ask was clarified ("update the schema in booking
        # service, for cams"), he said yes to code task #347 — and #346's answer
        # to the first, vaguer reading arrived two minutes later with a draft.
        # What it found still reaches him; a reply to the old reading does not.
        first = (who or "them").split()[0]
        await notify.notify(
            f"🔎 What I found on {first}'s earlier ask — #{later} has taken it over, so "
            f"no reply drafted:\n\n{(analysis or reply).strip()[:1500]}",
            "answer", urgency="fyi", considered=True)
        store.record_outcome("answer", "taken over", subject=str(task_id or ""),
                             detail=f"by #{later}: {who}: {need}"[:200])
        return True
    if talks_about_itself(reply):
        # Not rewritten behind his back — shown, so he edits before "send".
        note = ((note + "\n") if note else "") + (
            "⚠️ This draft talks about my own tools/access — it would go out as you. "
            "Edit it before you say send.")
    more = followups(task_id)
    if more:
        first = (who or "They").split()[0]
        said = "; ".join(f"“{m[:200]}”" for m in more[-3:])
        note = ((note + "\n") if note else "") + (
            f"⚠️ {first} added while I was on it: {said} — check the reply covers it.")
    from . import chat_watch, writing
    # He answered them himself while this was being worked out — Shabda's
    # "please review the email service issue" got his "will check and update
    # and approve" at 14:51, and a reply for him to send arrived at 14:53
    # anyway (1 Oct). The finding still reaches him; a second reply does not.
    if await chat_watch.he_replied_since(chat, chat_watch.their_last(chat)):
        first = (who or "them").split()[0]
        await notify.notify(
            f"💬 You've already answered {first} yourself — what I found, in case "
            f"it helps:\n\n{(analysis or reply).strip()[:1500]}",
            "answer", urgency="fyi", considered=True)
        # The case is over — he closed it. Left as "awaiting_arun", the next
        # chat turn was told "answer waiting for Arun's approval" with this
        # finding attached, and "share the module to <colleague>" was read as
        # "send the finding" — a second answer on top of his own (13 Nov).
        if thread:
            threads.update(thread, status="answered")
        from . import attention
        attention.settle_with(who or chat)
        store.record_outcome("answer", "he answered", subject=str(task_id or ""),
                             detail=f"{who}: {need}"[:200])
        return True
    wrong = await _with_its_pair(task_id, analysis, reply)
    if wrong:
        note = ((note + "\n") if note else "") + wrong
    ignored = ignores_regression(task_id, analysis, reply,
                                 (store.get_task(task_id) or {}).get("prompt", "") if task_id else "")
    if ignored:
        note = ((note + "\n") if note else "") + (
            f"⚠️ The booking's own events show {ignored} — this answer doesn't address it. "
            "Check it before this goes.")
    promised = promises_work(reply)
    if promised:
        note = ((note + "\n") if note else "") + (
            f"⚠️ It promises “{promised}” — work you haven't agreed to. Edit it before you send.")
    reply = writing.as_him(reply)
    intent = {"kind": "send", "what": reply.strip(), "to": chat, "channel": "teams",
              "to_group": bool(group), "task_id": task_id, "thread": thread,
              "who": who, "need": need, "analysis": analysis, "note": note,
              "lead": lead, "source_text": source_text, "ask_kind": ask_kind,
              "_at": time.time()}
    if origin:
        intent["review_origin"] = origin
        intent["review_auto_ok"] = not more
    if thread:
        threads.update(thread, status="awaiting_arun")
    if await _deliver_approved_review(intent):
        return True
    if not more and await _deliver_automatic_reply(intent):
        return True
    if _blocked(cid):
        _enqueue({"type": "answer", **intent})
        return True
    await _show(cid, intent)
    return True                     # handled: shown, or expired quietly


async def _deliver_automatic_reply(intent: dict) -> bool:
    from . import authority, chat_watch, notify
    import asyncio
    target = intent.get("to", "")
    # Persist the delivery boundary, including uncertain results. A retry must
    # not turn a possibly delivered automatic reply into a new sendable draft.
    identity = {k: intent.get(k) for k in ('task_id', 'thread', 'to', 'to_group', 'what', 'need', 'source_text')}
    if not intent.get('task_id'):
        identity['incoming_at'] = chat_watch.their_last(target)
    receipt = 'answer_delivery:' + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    if store.kv_get(receipt):
        return True
    if not authority.auto_reply_to(target, group=bool(intent.get("to_group"))):
        return False
    if held_after_correction(intent.get("thread", "")):
        store.record_outcome("answer", "auto reply held", subject=target[:80],
                             detail="they corrected an earlier answer in this thread")
        return False
    why = unfit_to_send(intent.get("what", "")) or unconfirmed(intent.get("analysis", "")) \
        or ("it corrects what was said earlier — that is his to send"
            if "corrects:" in (intent.get("analysis") or "").lower() else "")
    if why:
        store.record_outcome("answer", "auto reply held", subject=target[:80],
                             detail=why)
        return False
    if await chat_watch.he_replied_since(target, chat_watch.their_last(target)):
        return False
    with store._connect() as conn:
        claimed = conn.execute('INSERT OR IGNORE INTO kv(key,value) VALUES (?,?)',
                               (receipt, json.dumps({'state': 'sending', 'intent': intent, 'at': time.time()})))
        if claimed.rowcount != 1:
            return True
    try:
        line = await authority.send_reply(target, intent["what"])
    except authority.ReplyNotAuthorized:
        store.kv_del(receipt)  # preflight refused; no transport was called
        return False
    except (Exception, asyncio.CancelledError) as exc:
        store.kv_set(receipt, json.dumps({'state': 'uncertain', 'intent': intent, 'at': time.time()}))
        store.record_outcome("answer", "auto reply failed",
                             subject=str(intent.get("task_id") or ""),
                             detail=f"{target}: {type(exc).__name__}: {exc}"[:200])
        if isinstance(exc, asyncio.CancelledError):
            raise
        await notify.notify(f"Automatic reply to {target}: delivery was not confirmed. "
                            "Check the Teams conversation before retrying; no new send is queued.",
                            "answer", urgency="direct", considered=True)
        return True
    store.kv_set(receipt, json.dumps({'state': 'sent', 'intent': intent, 'at': time.time()}))
    sent({**intent, "review_origin": None}, by_arun=False)
    analysis = (intent.get("analysis") or "").strip()[:1200]
    await notify.notify(f"{line}" + (f"\n\n{analysis}" if analysis else "")
                        + "\n\n> " + intent["what"].replace("\n", "\n> "),
                        "answer", urgency="ambient", considered=True)
    return True


#: Needs that say nothing about WHAT was asked: chat_watch uses them for every
#: held line, so the draft text has to tell two of them apart.
_GENERIC_NEEDS = {"wrote to you", "replied to you", "pinged you", "messaged you"}
_SEEN = "draft_seen:"


def ask_key(item: dict) -> str:
    """One identity per ask, whichever path stages it.

    A task's answer is that task's, per chat. Without a task: the person and
    what they asked; when the need is generic ("wrote to you"), the draft text.
    25 Nov: the same untasked draft was queued at 13:37 and again at 13:40 and
    shown both times — the only dedupe needed a task id."""
    to = (item.get("to") or item.get("chat") or "").strip().lower()[:60]
    if item.get("task_id"):
        return f"t{item['task_id']}:{to}"
    need = _gist(item.get("need") or "")
    basis = need if need and need not in _GENERIC_NEEDS else _gist(item.get("what") or "")
    return "a" + hashlib.sha256(f"{to}\n{(item.get('who') or '').lower()}\n{basis}"
                                .encode()).hexdigest()[:16]


def _seen(key: str, now: float) -> dict:
    """{n, first}: how often this ask was put in front of him, and when first.
    A day later the same words are a new ask."""
    try:
        s = json.loads(store.kv_get(_SEEN + key) or "{}")
    except ValueError:
        s = {}
    if not isinstance(s, dict) or now - float(s.get("first") or 0) > SHELF_SECONDS:
        return {"n": 0, "first": 0.0}
    return {"n": int(s.get("n") or 0), "first": float(s.get("first") or 0)}


def spent(item: dict, now: float | None = None) -> str:
    """Why this draft may not be shown again ("shown twice", "unanswered 2h"), or ""."""
    now = time.time() if now is None else now
    s = _seen(ask_key(item), now)
    if s["n"] >= MAX_SHOWINGS:
        return f"shown {s['n']} times"
    if s["first"] and now - s["first"] > DRAFT_TTL_SECONDS:
        return f"unanswered {int((now - s['first']) // 60)} min"
    return ""


def _expire(item: dict, why: str) -> None:
    """Off the line, without a push: shelved (so "send it to X" still finds it)
    and one line in the next digest."""
    from . import digest
    shelve(item, "expired", why)
    who = item.get("who") or item.get("to") or "?"
    need = (item.get("need") or "").strip()
    digest.add(f"Draft for {who}{f' ({need[:60]})' if need else ''} expired unanswered "
               f"— say \"send it to {who.split()[0]}\" if it should still go.",
               source="answers", why=why)
    store.record_outcome("answer", "expired", subject=str(item.get("task_id") or ""),
                         detail=f"{who}: {why}"[:200])


def _blocked(cid: str, now: float | None = None) -> bool:
    """Is he already being asked something his next "yes" would answer?

    Something he has left unanswered for PARK_SECONDS no longer counts: a draft
    of ours is parked at the back of the queue, and an old offer simply stops
    holding the line (it stays open — a staged draft is read before an offer, so
    his next "yes" still goes to what he was shown last)."""
    from . import loop, offers
    now = time.time() if now is None else now
    staged = loop.awaiting(cid)
    if staged and staged.get("type") == "answer":
        why = spent(staged, now) if now - float(staged.get("_shown") or 0) >= PARK_SECONDS else ""
        if why and not why.startswith("shown"):
            loop.clear_awaiting(cid)
            _expire(staged, why)
            staged = None
    elif staged:
        at = float(staged.get("_at") or 0) or loop.staged_at(cid)
        if now - at > DRAFT_TTL_SECONDS:
            _set_aside(cid, staged)
            staged = None
    if staged and staged.get("type") != "answer":
        # A draft of HIS (a send he asked for) holds the line while it is fresh.
        # 13 Nov: one he never answered held every colleague answer for 3 days —
        # the check looked for "type" while his drafts carry "kind" only.
        at = float(staged.get("_at") or 0) or loop.staged_at(cid)
        if now - at < PARK_SECONDS or not _load_queue():
            return True
        _set_aside(cid, staged)
        staged = None
    if staged:
        if now - float(staged.get("_shown") or 0) < PARK_SECONDS:
            return True
        if not _load_queue():
            # Nothing else is waiting: parking would only re-show the SAME
            # question 15 minutes later ("Asking again…", 30 Sep) — a nag, not
            # a way through. It stays where he left it.
            return True
        loop.clear_awaiting(cid)
        _park(staged, now)
    o = offers.pending()
    return o is not None and now - float(o.created or 0) < PARK_SECONDS


def _set_aside(cid: str, draft: dict) -> None:
    """His own unanswered draft makes room for a waiting answer. Nothing is
    sent; the wording goes into his conversation so "send it to X" finds it."""
    from . import loop
    loop.clear_awaiting(cid)
    to = draft.get("to") or "?"
    what = (draft.get("what") or "").strip()
    store.add_ui_message(cid, "assistant",
                         f"Set aside, NOT sent — your draft to {to}:\n\n{what}\n\n"
                         "Say \"send it to them\" if you still want it to go.",
                         {"via": "answer", "channel": "teams"})
    store.record_outcome("answer", "draft set aside", subject=to[:80],
                         detail=what[:200])


#: The queue made no progress for this long while something waited: delivery is stuck.
STUCK_SECONDS = 30 * 60
_LAST_SHOWN = "answers_last_shown"


def _note_shown() -> None:
    store.kv_set(_LAST_SHOWN, str(time.time()))


def stuck(now: float | None = None) -> str:
    """Why waiting answers are not reaching him, or "" when the queue moves.

    A staged draft held 13 answers from 13 to 17 Nov and nothing said so."""
    q = _load_queue()
    if not q:
        return ""
    now = time.time() if now is None else now
    queued = min(float(it.get("_queued") or it.get("_at") or now) for it in q)
    try:
        shown = float(store.kv_get(_LAST_SHOWN) or 0)
    except ValueError:
        shown = 0.0
    idle = now - max(queued, shown)
    if idle < STUCK_SECONDS:
        return ""
    return (f"{len(q)} colleague answer(s) waiting, nothing shown for {int(idle // 60)} min "
            "— the answer queue is not draining")


def _park(item: dict, now: float) -> None:
    if decided(item):
        return
    item = {**item, "_queued": now}
    q = _load_queue()
    q.append(item)
    store.kv_set(_QUEUE, json.dumps(q))
    store.record_outcome("answer", "parked", subject=str(item.get("task_id") or ""),
                         detail=f"{item.get('who')}: {item.get('need', '')}"[:200])


#: Drafts that left the front of the line, and why: he dropped it, put it on
#: hold, answered the person himself, or it was retired. 18 Nov: "Ignore this"
#: and "Don’t send, hold on it" were each shown again minutes later, and his
#: "Send" to a draft that had just been dropped got "nothing is staged — both
#: were put on hold", which was not why. The shelf is what "send to X" and a
#: bare "send" read when nothing is in front of him, and what keeps a draft he
#: decided on from being queued again.
_SHELF = "answers_shelf"
SHELF_SECONDS = 24 * 3600
SHELF_MAX = 30
#: Decided by him: never shown again unless he names it.
HIS_DECISIONS = ("dropped", "held")


def _draft_key(item: dict) -> str:
    what = " ".join((item.get("what") or "").lower().split())
    return hashlib.sha256(f"{(item.get('to') or '').lower()}\n{what}".encode()).hexdigest()[:16]


def _load_shelf(now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    try:
        rows = json.loads(store.kv_get(_SHELF) or "[]")
    except ValueError:
        return []
    return [r for r in rows if isinstance(r, dict)
            and now - float(r.get("_shelved") or 0) < SHELF_SECONDS]


def shelve(item: dict, reason: str, said: str = "") -> None:
    """Keep a draft that left the line, with why. Never sent from here."""
    if not item.get("what"):
        return
    now = time.time()
    key = _draft_key(item)
    rows = [r for r in _load_shelf(now) if r.get("_key") != key]
    entry = {k: v for k, v in item.items() if k not in ("_shown", "_queued")}
    entry.update(_key=key, _shelved=now, _reason=reason, _said=(said or "")[:200])
    rows.append(entry)
    store.kv_set(_SHELF, json.dumps(rows[-SHELF_MAX:]))
    store.record_outcome("answer", f"shelved: {reason}", subject=str(item.get("task_id") or ""),
                         detail=f"{item.get('who') or item.get('to')}: {(said or '')[:120]}"[:200])


def decided(item: dict) -> str:
    """"dropped"/"held" when he already decided on this draft, else ""."""
    key = _draft_key(item)
    for r in reversed(_load_shelf()):
        if r.get("_key") == key and r.get("_reason") in HIS_DECISIONS:
            return r["_reason"]
    return ""


def shelved(name: str = "", since: float = 0.0) -> list[dict]:
    """Newest first: shelved drafts for the person he named (any of their names),
    or all of them, shelved at or after `since`."""
    rows = [r for r in _load_shelf() if float(r.get("_shelved") or 0) >= since]
    if name:
        rows = [r for r in rows if is_for(r, name)]
    return list(reversed(rows))


def unshelve(entry: dict) -> dict:
    """Take a shelved draft back to stage it. Returns it without shelf fields."""
    key = entry.get("_key")
    store.kv_set(_SHELF, json.dumps([r for r in _load_shelf() if r.get("_key") != key]))
    return {k: v for k, v in entry.items() if not k.startswith("_") or k in ("_at",)}


def _enqueue(item: dict) -> None:
    gone = decided(item)
    if gone:
        # He said drop / hold on this exact draft: queuing it again is the
        # "asking again" he complained about (18 Nov).
        store.record_outcome("answer", f"not queued — he {gone} it",
                             subject=str(item.get("task_id") or ""),
                             detail=f"{item.get('who')}: {item.get('need', '')}"[:200])
        return
    item.setdefault("_at", time.time())
    item["_queued"] = time.time()
    q = _load_queue()
    if item.get("type") == "answer":
        key = ask_key(item)
        from . import loop
        cid = phone_conversation()
        front = loop.awaiting(cid) if cid else None
        if front and front.get("type") == "answer" and ask_key(front) == key:
            store.record_outcome("answer", "already in front of him",
                                 subject=str(item.get("task_id") or ""),
                                 detail=f"{item.get('who')}: {item.get('need', '')}"[:200])
            return
        same = [i for i, it in enumerate(q) if it.get("type") == "answer" and ask_key(it) == key]
        if same:
            # The newer wording replaces the waiting one, in its place in line.
            old = q[same[0]]
            q[same[0]] = {**item, "_at": old.get("_at", item["_at"]),
                          "_queued": old.get("_queued", item["_queued"])}
            store.kv_set(_QUEUE, json.dumps(q))
            store.record_outcome("answer", "replaced in queue",
                                 subject=str(item.get("task_id") or ""),
                                 detail=f"{item.get('who')}: {item.get('need', '')}"[:200])
            return
    q.append(item)
    store.kv_set(_QUEUE, json.dumps(q))
    store.record_outcome("answer", "queued", subject=str(item.get("task_id") or ""),
                         detail=f"{item.get('type')}: {item.get('who')}: {item.get('need', '')}"[:200])


async def offer_plan(*, who: str, chat: str, need: str, summary: str, thread: str,
                     words: str = "", group: bool = False, source_text: str = "",
                     reference: str = "") -> bool:
    """A colleague wants code changed: ask him whether to plan it — now, or
    after whatever he is already deciding. True if shown now.

    `words` is what they actually wrote, quotes included. The plan is briefed
    from it, not from a one-line summary: "add the field Sonal sent, to whatever
    he's replying on" named neither the field nor the PR (1 Oct)."""
    from . import threads
    item = {"type": "plan", "who": who, "chat": chat, "need": need,
            "summary": summary, "thread": thread, "words": (words or "")[:2500],
            "group": group, "source_text": source_text, "reference": reference}
    if not origin_allowed({"to_group": group, "to": chat, "who": who,
                           "source_text": source_text}):
        _record_rejected_origin(item)
        return False
    from . import tasks
    covered = tasks.covering_task(f"{need}\n{summary}\n{words}", who=who, ask=need)
    if covered:
        # Already being built: offering it again is the nag he complained of,
        # and a "yes" would start a second task on the same change.
        store.record_outcome("answer", "covered by task", subject=str(covered["id"]),
                             detail=f"{who}: {need}"[:200])
        if thread:
            threads.update(thread, status="awaiting_arun")
        if not store.kv_get(f"covered_told:{covered['id']}:{who}"):
            store.kv_set(f"covered_told:{covered['id']}:{who}", "1")
            from . import notify
            await notify.notify(f"🛠 {who}'s ask is the same work as task #{covered['id']} "
                                f"({covered.get('title', '')}) — not offering it again.",
                                "answer", urgency="ambient", considered=True)
        return False
    if thread:
        threads.update(thread, status="awaiting_arun")
    cid = phone_conversation()
    if cid and _blocked(cid):
        _enqueue(item)
        return False
    await _show_plan(item)
    return True


def _counterpart_method() -> str:
    from . import responder
    return responder.COUNTERPART_METHOD


async def _show_plan(item: dict) -> None:
    from . import notify, offers
    if not origin_allowed({"to_group": item.get("group"), "to": item.get("chat"),
                           "who": item.get("who"), "source_text": item.get("source_text")}):
        _record_rejected_origin(item)
        return
    _note_shown()
    who, need = item["who"], item["need"]
    offers.propose(
        subject=f"🛠 {who} asks for a code change",
        context=f"{who}: {need}\n{item.get('summary', '')}",
        question="Want me to plan it? The plan comes to you before any code.",
        action=(f"Delegate a CODE task for: {need} — asked by {who} on Teams "
                f"({item.get('summary', '')})."
                + (f"\n\nWhat {who} actually wrote — quotes included; the field, the PR "
                   f"and the repo are in here, so brief the task from THIS and do not ask "
                   f"Arun for what it already says:\n{item['words']}" if item.get("words") else "")
                + (f"\n\nThe reference is {item['reference']} — the same change, on "
                   f"the other side of the contract.\n\n{_counterpart_method()}"
                   if item.get("reference") else "")
                + "\n\nIts plan gate brings the plan back to Arun; nothing big is "
                  "written before he approves it, and nothing ships before he says ship."),
        kind="plan_code", payload={"who": who, "chat": item.get("chat"),
                                   "thread": item.get("thread"),
                                   "words": (item.get("words") or "")[:1500]})
    await notify.notify(f"🛠 *{who}* asks for a code change: {need}\n\n"
                        f"Reply *yes* and I'll plan it — the plan comes to you before any code.",
                        "answer", urgency="direct", considered=True, asks=True)


async def _show(cid: str, intent: dict) -> bool:
    """Put one draft in front of him. False when it was not shown: refused by
    origin, or spent (shown MAX_SHOWINGS times, or past DRAFT_TTL) — then it is
    expired quietly instead of asked again."""
    from . import loop, notify
    if not origin_allowed(intent):
        _record_rejected_origin(intent)
        return False
    now = time.time()
    why = spent(intent, now)
    if why:
        _expire(intent, why)
        return False
    key = ask_key(intent)
    seen = _seen(key, now)
    store.kv_set(_SEEN + key, json.dumps({"n": seen["n"] + 1, "first": seen["first"] or now}))
    intent = {**intent, "type": "answer", "_shown": now,
              "_showings": seen["n"] + 1}
    loop.stage(cid, intent)
    _note_shown()
    waiting = len(_load_queue())
    note = intent.get("note", "")
    task = store.get_task(intent["task_id"]) if intent.get("task_id") else None
    fresh = answered_since(intent.get("to") or "", (task or {}).get("created_at"),
                           intent.get("source_text") or "", intent.get("who") or "")
    if fresh:
        note = (note + "\n" if note else "") + fresh
    if intent["_showings"] > 1:
        note = (note + "\n" if note else "") + "(Asking again — this one is still unanswered.)"
    from . import senior
    if not intent.get("to_group") and senior.is_senior(intent.get("to") or ""):
        note = (note + "\n" if note else "") + \
            "🔒 Manager and above — this goes only on your *send*. Check every word."
    text = render(intent["who"], intent.get("need", ""), intent.get("analysis", ""),
                  intent["what"], note, lead=intent.get("lead", ""),
                  chat=intent.get("to") or "", group=bool(intent.get("to_group")))
    if waiting:
        text += f"\n\n({waiting} more waiting after this one.)"
    # In the conversation too, so "change the second line" has something to refer to.
    store.add_ui_message(cid, "assistant", text, {"via": "answer", "channel": "teams"})
    store.record_outcome("answer", "presented", subject=str(intent.get("task_id") or ""),
                         detail=f"{intent['who']}: {intent.get('need', '')}"[:200])
    await notify.notify(text, "answer", urgency="direct", considered=True, asks=True)
    return True


#: Words that are not a person: "send it", "send the previous one".
_NOT_A_NAME = {"it", "this", "that", "the", "a", "previous", "earlier", "original", "first",
               "old", "older", "last", "all", "both", "them", "one", "draft", "reply", "msg",
               "message", "version", "now", "pls", "please", "bro", "also", "too", "as", "well"}


def name_tokens(name: str) -> list[str]:
    return [t for t in re.findall(r"[a-z]+", (name or "").lower()) if t not in _NOT_A_NAME]


def is_for(item: dict, name: str) -> bool:
    """This draft goes to the person he named — any of their names: Teams has
    'Brundavanam Subha Prabhakara Sameer', he says 'Sameer'."""
    named = name_tokens(name)
    if not named:
        return False
    theirs = set(re.findall(r"[a-z]+", f"{item.get('to') or ''} {item.get('who') or ''}".lower()))
    return all(t in theirs for t in named)


def pick(name: str, current: dict | None = None) -> dict | None:
    """Take the waiting draft for the person he named out of the queue. The one
    in front of him, if any, goes back to the head of the queue — he chose the
    order, nothing is dropped."""
    q = _load_queue()
    for i, item in enumerate(q):
        if item.get("type") in ("answer", None) and item.get("what") and is_for(item, name):
            q.pop(i)
            if current:
                back = {k: v for k, v in current.items() if k not in ("_shown",)}
                back.setdefault("type", "answer")
                back.setdefault("_at", time.time())     # undated reads as too old and is retired
                q.insert(0, back)
            store.kv_set(_QUEUE, json.dumps(q))
            store.record_outcome("answer", "picked", subject=str(item.get("task_id") or ""),
                                 detail=f"{item.get('who')}: by name '{name}'"[:200])
            return item
    return None


def recently_shown_queued(since: float) -> list[dict]:
    """Queued drafts he has already been shown, put back at or after `since`
    (set aside for his next ask, or parked unanswered) — newest first."""
    rows = [it for it in _load_queue()
            if it.get("type") in ("answer", None) and it.get("what")
            and int(it.get("_showings") or 0) >= 1
            and max(float(it.get("_shown") or 0), float(it.get("_queued") or 0)) >= since]
    return sorted(rows, key=lambda it: -max(float(it.get("_shown") or 0), float(it.get("_queued") or 0)))


def take_queued(item: dict) -> dict | None:
    """Take this exact item out of the queue."""
    q = _load_queue()
    for i, it in enumerate(q):
        if it == item:
            q.pop(i)
            store.kv_set(_QUEUE, json.dumps(q))
            store.record_outcome("answer", "picked", subject=str(it.get("task_id") or ""),
                                 detail=f"{it.get('who')}: bare send"[:200])
            return it
    return None


def _load_queue() -> list[dict]:
    try:
        q = json.loads(store.kv_get(_QUEUE) or "[]")
    except ValueError:
        return []
    return [x for x in q if isinstance(x, dict)]


_CORRECTED = "thread_corrected:"


def mark_corrected(thread: str) -> None:
    """They rejected an answer in this thread: from now until Arun approves a
    reply there himself, nothing goes to them on Asta's own say-so. 7 Oct:
    Vinish said "Incorrect" and still got two more automatic answers."""
    if thread:
        store.kv_set(_CORRECTED + thread, str(time.time()))


def held_after_correction(thread: str) -> bool:
    return bool(thread and store.kv_get(_CORRECTED + thread))


#: Words about Asta's own process. A colleague reading them learns that a
#: machine is guessing, in Arun's name ("so I stop guessing", 7 Oct).
_META_TALK = re.compile(
    r"\b(?:stop\s+guessing|(?:checked|rechecked|looked)\s+(?:it\s+)?(?:both|twice|again)|"
    r"(?:my|the)\s+(?:earlier|previous|last)\s+(?:read|reading|answer|reply)\s+was|"
    r"both\s+readings|third\s+option|task\s+(?:is\s+)?(?:already\s+)?complete|"
    r"background\s+(?:shell|task)s?)\b", re.I)
#: A reply that says Arun wrote it himself, or that Asta is not involved. Never
#: sent by Asta, under any rule. 7 Oct, task #261, to "you are talking or
#: Asta?": "Yeah bro, it's me, Arun — not Asta." — sent automatically.
_DENIES_ASTA = re.compile(
    r"\bnot\s+(?:asta|aasta|a\s+bot|an?\s+(?:ai|assistant|bot))\b"
    r"|\b(?:it'?s|its|this\s+is)\s+(?:me|really\s+me|arun)\b[^.?!]{0,20}\b(?:not|no)\b"
    r"|\bno\s+(?:tool|assistant|bot|ai)\s+(?:is\s+)?involved\b", re.I)


#: Talk about the assistant's own reach, in a reply that goes out as Arun.
#: 16 Oct, to Vinish, sent with his yes: "Can't create the story from here — no
#: Jira create tool on my side, I'll raise it myself."
_SELF_TALK = re.compile(
    r"\bno\s+(?:\w+\s+){0,3}tools?\b|\bmy\s+tools?\b"
    r"|\b(?:can'?t|cannot|unable\s+to)\b[^.!?]{0,40}\bfrom\s+here\b"
    r"|\bas\s+an?\s+(?:ai|assistant|bot)\b|\b(?:asta|the\s+assistant)\s+(?:can'?t|cannot|is\s+not)\b",
    re.I)


def talks_about_itself(reply: str) -> bool:
    return bool(_SELF_TALK.search(reply or ""))


def unfit_to_send(reply: str) -> str:
    """Why these words must not go out without Arun, or ''."""
    if _DENIES_ASTA.search(reply or ""):
        return "it claims Arun wrote it himself"
    if _META_TALK.search(reply or ""):
        return "it talks about Asta's own process"
    return ""


def moved_on(chat: str, since: float) -> str:
    """'his' when Arun wrote in this 1:1 after `since`, 'theirs' when they did,
    else ''. Asta's own automatic lines do not count as his."""
    from . import chat_watch
    try:
        rows = store.teams_messages(chat=chat, since=since + 2, limit=200)
    except Exception:                                          # noqa: BLE001
        return ""
    mine = set(chat_watch.asta_said(chat))
    who = ""
    for r in rows:
        if (r.get("chat") or "").strip().lower() != (chat or "").strip().lower():
            continue
        text = " ".join((r.get("text") or "").split())
        if chat_watch.is_from_him(r.get("sender", "")):
            if store.is_automatic_teams_message(r.get("key", ""), chat) or text in mine:
                continue
            return "his"
        who = "theirs"
    return who


def origin_allowed(intent: dict) -> bool:
    """A bot-generated group answer must still come from an addressed message."""
    if not intent.get("to_group") or intent.get("his_draft"):
        return True                    # a draft he asked for has his ask as its origin
    from . import chat_watch, policy
    source_text = intent.get("source_text")
    if not isinstance(source_text, str) or not chat_watch.mentions_him(source_text):
        return False
    kind = intent.get("ask_kind")
    return not kind or policy.check("investigate", kind).ok


def _record_rejected_origin(intent: dict, task_id: int | None = None) -> None:
    store.record_outcome("answer", "origin rejected",
                         subject=str(task_id or intent.get("task_id") or ""),
                         detail=f"{intent.get('who', '')}: {intent.get('to', intent.get('chat', ''))}"[:200])


async def announce_offer() -> bool:
    """Ask the offer that moved up the queue, once — as the queue promised.

    A queued offer says "I'll ask when that one is answered". On 29 Sep an
    offer moved up without being asked, and a finished answer for a colleague
    waited behind a question he had never seen.
    """
    from . import notify, offers
    o = offers.pending()
    if o is None or not store.kv_get(f"offer_unasked:{o.id}"):
        return False
    store.kv_set(f"offer_unasked:{o.id}", "")
    await notify.notify(o.render(), "offer", urgency="direct", considered=True, asks=True)
    return True


def _retire(now: float) -> list[dict]:
    """Take out what is too old to send, or has been ignored enough times."""
    keep, gone = [], []
    queue = _load_queue()
    for it in queue:
        if it.get("type") == "answer" and not origin_allowed(it):
            _record_rejected_origin(it)
            continue
        old = now - float(it.get("_at") or 0) > STALE_SECONDS
        ignored = int(it.get("_showings") or 0) >= MAX_SHOWINGS
        (gone if old or ignored else keep).append(it)
    if keep != queue:
        store.kv_set(_QUEUE, json.dumps(keep))
    for it in gone:
        shelve(it, "retired")
        store.record_outcome("answer", "retired", subject=str(it.get("task_id") or ""),
                             detail=f"{it.get('who')}: {it.get('need', '')}"[:200])
    return gone


async def next_after(cid: str = "") -> bool:
    """Nothing is in front of him: show the next waiting decision, if any."""
    from . import notify
    cid = cid or phone_conversation()
    if not cid or _blocked(cid):
        return False
    gone = _retire(time.time())
    if gone:
        names = "; ".join(f"{g.get('who')} ({(g.get('need') or '')[:50]})" for g in gone)
        # The drafts themselves go into his conversation, so "send Vinish's one"
        # has something to find — the note would be an empty promise otherwise.
        drafts = "\n\n".join(f"Draft for {g.get('who')} ({g.get('to')}): {g.get('what')}"
                              for g in gone if g.get("what"))
        if drafts:
            store.add_ui_message(cid, "assistant", "Unsent drafts, retired:\n\n" + drafts,
                                 {"via": "answer", "channel": "teams"})
        await notify.notify(f"🗂 Didn't send these — too old now, or left unanswered: {names}. "
                            "Tell me if you still want one to go out.",
                            "answer", urgency="ambient", considered=True)
    while q := _load_queue():
        item = q.pop(0)
        store.kv_set(_QUEUE, json.dumps(q))
        if item.get("type") == "plan":
            if not origin_allowed({"to_group": item.get("group"), "to": item.get("chat"),
                                   "who": item.get("who"),
                                   "source_text": item.get("source_text")}):
                _record_rejected_origin(item)
                continue
            await _show_plan(item)
            return True
        if not origin_allowed(item):
            _record_rejected_origin(item)
            continue
        origin = item.get("review_origin")
        if origin and not await review_is_current(origin):
            store.record_outcome("answer", "stale review", subject=str(item.get("task_id") or ""),
                                 detail=origin.get("ref", ""))
            await notify.notify(f"🔄 {origin['ref']} changed. I dropped the queued old "
                                "reply; a new review is needed.",
                                "answer", urgency="direct", considered=True)
            continue
        if await _deliver_approved_review(item):
            continue
        if await _answered_while_queued(item):
            continue
        if await _rechecking(item):
            continue
        if await _show(cid, item):
            return True
    return False


#: A queued answer about a booking older than this is looked at again, not re-shown.
RECHECK_AFTER_SECONDS = 30 * 60
_RECHECK = "answer_recheck:"


async def _rechecking(item: dict, now: float | None = None) -> bool:
    """A case answer that waited too long is checked again before he sees it.

    11 Nov: "consumed and acked clean, no errors" was checked at 10:28, before
    the booking reached Ready For Planning; at 11:35 the same words came back
    ("Asking again") and three minutes later the booking failed. The same
    investigation continues on its own task with its previous answer; the fresh
    answer comes to him instead of the stale one."""
    from . import booking_case, tasks
    task_id = item.get("task_id")
    if item.get("type") != "answer" or not task_id:
        return False
    if not booking_case.ids(f"{item.get('analysis') or ''}\n{item.get('need') or ''}"):
        return False
    t = store.get_task(int(task_id)) or {}
    now = time.time() if now is None else now
    if t.get("kind") == "code" or now - float(t.get("finished_at") or now) < RECHECK_AFTER_SECONDS:
        return False
    checked = time.strftime("%H:%M", time.localtime(float(t.get("finished_at") or now)))
    try:
        await tasks.continue_finished(int(task_id), (
            f"RE-CHECK NOW. Your answer above was checked at {checked}; the booking may have "
            "moved since. Read the logs again from that time and walk the flow to where it "
            "stands NOW; update the ANALYSIS and the REPLY. Keep what still holds."),
            record_asked=False)
    except ValueError:
        return False
    store.kv_set(_RECHECK + str(task_id), checked)
    store.kv_del(_shown_key(task_id, item.get("to") or ""))
    store.record_outcome("answer", "rechecked before showing again", subject=str(task_id),
                         detail=f"{item.get('who')}: checked at {checked}"[:200])
    return True


async def _answered_while_queued(item: dict) -> bool:
    """He wrote to them after their last message while this waited in the queue.

    `present` checks this when an answer is ready; a queued one was shown later
    without it. 8 Oct: his "sure connect now" reached Swamy at 11:37:05 and two
    seconds later the queued "let's connect at 3:30" draft was put in front of
    him — so his next words were read as edits to a reply already overtaken."""
    from . import chat_watch
    chat = item.get("to") or ""
    if item.get("type") != "answer" or item.get("to_group") or not chat:
        return False
    with contextlib.suppress(Exception):
        since = chat_watch.their_last(chat)
        if since and (chat_watch._he_had_the_last_word(chat, since)
                      or await chat_watch.he_replied_since(chat, since)):
            store.record_outcome("answer", "he answered", subject=str(item.get("task_id") or ""),
                                 detail=f"{item.get('who')}: queued draft dropped"[:200])
            shelve(item, "answered_by_him")
            if item.get("thread"):
                from . import threads
                threads.update(item["thread"], status="answered")
            return True
    return False


def sent(staged: dict, by_arun: bool = True) -> None:
    """The reply went out: the conversation now has Asta's words in it.

    `by_arun` — he approved these words. Only that lifts a thread's
    after-correction hold; an automatic send never does."""
    from . import responder, threads
    if by_arun and (staged or {}).get("thread"):
        store.kv_del(_CORRECTED + staged["thread"])
    if by_arun and not (staged or {}).get("to_group"):
        # Approving a reply on someone's case hands that case over: their
        # follow-ups are investigated, not stopped on the incident rule.
        responder.note_handed((staged or {}).get("to", ""))
    origin = (staged or {}).get("review_origin")
    if origin and staged.get("type") == "answer" and not staged.get("to_group"):
        store.kv_set(_approved_review_key(origin), json.dumps({
            "what": staged.get("what", ""), "chat": staged.get("to", ""),
            "who": staged.get("who", ""), "at": time.time()}))
    tid = (staged or {}).get("thread") or ""
    if tid and threads.get(tid):
        threads.update(tid, asta_spoke=1, status="answered")
        threads._record(tid, "answered", (staged.get("what") or "")[:160])


def _approved_review_key(origin: dict) -> str:
    return "approved_review_reply:" + hashlib.sha256(origin["revision"].encode()).hexdigest()[:24]


async def _deliver_approved_review(intent: dict) -> bool:
    """Reuse only the exact wording he previously approved for this PR revision."""
    origin = intent.get("review_origin")
    if not origin or not intent.get("review_auto_ok") or intent.get("to_group") \
            or held_after_correction(intent.get("thread", "")):
        return False
    from . import senior
    if senior.is_senior(intent.get("to", "")):
        return False
    try:
        approved = json.loads(store.kv_get(_approved_review_key(origin)) or "{}")
    except ValueError:
        return False
    reply = intent.get("what", "")
    first = (approved.get("who") or "").split()[:1]
    if (not approved or approved.get("chat") == intent.get("to")
            or approved.get("what") != reply or "?" in reply
            or (first and re.search(rf"\b{re.escape(first[0])}\b", reply, re.I))):
        return False
    if not await review_is_current(origin):
        return False
    from . import chat_watch, ops, notify
    if await chat_watch.he_replied_since(intent["to"], chat_watch.their_last(intent["to"])):
        return False
    try:
        line = await ops.run({"name": "teams_send",
                              "args": {"to": intent["to"], "text": reply, "to_group": False}})
    except Exception as exc:
        store.record_outcome("answer", "approved reuse failed",
                             subject=str(intent.get("task_id") or ""),
                             detail=f"{intent['to']}: {type(exc).__name__}: {exc}"[:200])
        return False
    if line.startswith("⛔ Not done"):
        store.record_outcome("answer", "approved reuse blocked",
                             subject=str(intent.get("task_id") or ""), detail=line[:200])
        return False
    sent({**intent, "review_origin": None}, by_arun=False)
    store.record_outcome("answer", "approved review reused",
                         subject=str(intent.get("task_id") or ""), detail=intent["to"][:200])
    await notify.notify(f"{line} (same approved review of {origin['ref']}).",
                        "answer", urgency="ambient", considered=True)
    return True


async def present_task_draft(task_id: int, t: dict, *, answered: bool = False) -> bool:
    """Show the draft a finished task staged, labelled with the task.

    `answered`: the task's REPLY already went to him as a colleague's answer —
    the staged copy would be the same message twice, so it is dropped."""
    from . import loop
    intent = loop.take_task_send(task_id)
    if not intent:
        return False
    if answered:
        store.record_outcome("answer", "task draft dropped", subject=str(task_id),
                             detail="its REPLY was presented")
        return False
    from . import task_inform
    told = task_inform.get(task_id)
    if told and told["person"].casefold() == (intent.get("to") or "").strip().casefold():
        # He already said to tell this person at the milestone; the worker's own
        # draft to them would be the same news twice, and a second ask.
        store.record_outcome("answer", "task draft dropped", subject=str(task_id),
                             detail=f"covered by his instruction to tell {told['person']}")
        return False
    from . import tasks
    cid = phone_conversation() or tasks.conversation_of(task_id)
    if not cid:
        return False
    to = intent["to"]
    from . import shared_work
    asked = shared_work.check_draft(task_id, "", intent.get("what") or "")
    if asked:
        intent = {**intent, "what": asked}
    intent = {**intent, "task_id": task_id, "who": to, "need": "", "analysis": "",
              "lead": f"From task #{task_id} ({t.get('title', '')}) — a draft for *{to}*.",
              "_at": time.time()}
    if _blocked(cid):
        _enqueue({"type": "answer", **intent})
        return True
    await _show(cid, intent)
    return True


async def offer_correction(task_id: int, t: dict, result: str) -> bool:
    """A finished task that overturns what someone was told: one correction draft.

    5 Nov: a code task proved the colleague had been told the wrong service, and
    the finding went to a task card. Nothing put a correction in front of him.
    Only a task naming a person whose case is open, and only when its analysis
    says `Corrects:` — the brief's own word for it. True when offered."""
    from . import responder
    analysis, reply = split(result or "")
    if "corrects:" not in (analysis or result or "").lower():
        return False
    named = responder.named_handed(f"{t.get('title') or ''}\n{(t.get('prompt') or '')[:1500]}")
    if not named:
        return False
    chat = named[0]
    line = next((ln.strip() for ln in (analysis or result).splitlines()
                 if ln.strip().lower().startswith("corrects:")), "")
    return await present(who=chat, need="a correction to what they were told", chat=chat,
                         group=False, analysis=analysis or line, reply=reply or line,
                         task_id=task_id,
                         lead=f"*{chat}* was told something task #{task_id} has since overturned.")


async def present_task(task_id: int, t: dict, result: str) -> bool:
    """A finished investigation that a colleague is waiting on. False: not one."""
    try:
        meta = json.loads(store.kv_get(f"answer_meta:{task_id}") or "{}")
    except ValueError:
        meta = {}
    if not meta:
        return False
    recipients = [meta, *_review_waiters(task_id)]
    eligible = []
    for recipient in recipients:
        source = {"to_group": recipient.get("group"),
                  "to": recipient.get("chat") or t.get("teams_chat", ""),
                  "who": recipient.get("who", ""),
                  "source_text": recipient.get("source_text"),
                  "ask_kind": recipient.get("ask_kind")}
        if origin_allowed(source):
            eligible.append(recipient)
        else:
            _record_rejected_origin(source, task_id)
    if not eligible:
        return True  # No generic task-complete notification for an unaddressed group.
    origin = _review_origin(task_id)
    if origin and not await review_is_current(origin):
        from . import notify
        await notify.notify(f"🔄 {origin['ref']} changed while I was reviewing it. "
                            "I won't present or send the old findings; a new review is needed.",
                            "answer", urgency="direct", considered=True)
        store.record_outcome("answer", "stale review", subject=str(task_id),
                             detail=origin["ref"])
        return True
    analysis, reply = split(result)
    if not reply:
        return False
    # "Yeah merged bro" about a PR found by searching titles for their words is
    # a guess told as a fact (12 Nov). The reply becomes the question instead.
    from . import shared_work
    reply = shared_work.check_draft(task_id, analysis, reply) or reply
    chat = meta.get("chat") or t.get("teams_chat", "")
    first = (meta.get("who") or "them").split()[0]
    from . import notify
    # The conversation may have moved on while this ran. 7 Oct: Vinish
    # explained at 17:20:05, task #258 finished at 17:20:08 with its older
    # reading, and that answer was sent to him anyway.
    started = float(t.get("created_at") or 0)
    after = moved_on(chat, started) if chat and started and not meta.get("group") else ""
    if after == "theirs":
        store.record_outcome("answer", "superseded", subject=str(task_id),
                             detail=f"{first} wrote again while it ran — not sent")
        return True
    if after == "his":
        store.record_outcome("answer", "his thread", subject=str(task_id),
                             detail="Arun wrote in the chat while it ran — not sent")
        await notify.notify(f"🔎 For your chat with {first} (you're already in it — "
                            f"nothing sent):\n\n{analysis or reply}".strip(),
                            "answer", urgency="fyi", considered=True)
        return True
    if _DENIES_ASTA.search(reply):
        store.record_outcome("answer", "identity claim dropped", subject=str(task_id),
                             detail=reply[:200])
        await notify.notify(f"🙋 {first} asked something only you can answer "
                            f"(whether it's you or Asta). I did not reply — over to you.",
                            "answer", urgency="direct", considered=True)
        return True
    if meta.get("ask_kind") == "port" and not meta.get("group"):
        from . import responder
        ref = responder.counterpart(meta.get("source_text") or "") or {}
        await offer_plan(who=meta.get("who", ""), chat=chat, need=meta.get("need", ""),
                         summary=analysis[:900], thread=meta.get("thread", ""),
                         words=meta.get("source_text") or "", group=False,
                         source_text=meta.get("source_text") or "",
                         reference=ref.get("pr", ""))
    # A question back to them goes straight to them — clarifying is his rule
    # (29 Sep: "talk to them directly, get what they want"); he hears what was
    # asked. Answers still wait for his "send". Not after a correction, and not
    # words about Asta's own process — those wait for him like any reply.
    if meta in eligible and not meta.get("group") and chat \
            and not held_after_correction(meta.get("thread", "")) \
            and not unfit_to_send(reply) and _is_clarifying(reply, meta.get("who", "")):
        from . import chat_watch
        if await chat_watch._say(chat, reply.strip(), group=False,
                                 since=chat_watch.their_last(chat)):
            await notify.notify(f"❓ Asked {first}: “{reply.strip()}”\n\n{analysis}".strip(),
                                "answer", urgency="direct", considered=True)
            return True
    shown = False
    for recipient in eligible:
        shown = await present(who=recipient.get("who", ""), need=recipient.get("need", ""),
                              chat=recipient.get("chat") or t.get("teams_chat", ""),
                              group=bool(recipient.get("group")), analysis=analysis, reply=reply,
                              task_id=task_id, thread=recipient.get("thread", ""),
                              source_text=recipient.get("source_text") or "",
                              ask_kind=recipient.get("ask_kind") or "") or shown
    return shown


#: How long after an answer is finished a further message still belongs to it.
FOLLOWUP_SECONDS = 45 * 60


_CORRECTION = re.compile(
    r"^\s*(?:no[,!.\s]+)?(?:(?:that's|that is|this is|you're|you are|your answer is|"
    r"your reply is|asta[,!.\s]+)\s+)?(?:not correct|incorrect|wrong|not right|"
    r"mistaken)\b|^\s*(?:no[,!.\s]+)?(?:not that one|you (?:checked|picked|"
    r"looked at) the wrong\b)", re.I)


def corrected_task(thread: str, text: str, now: float | None = None) -> dict | None:
    """The recent finished answer a colleague explicitly says was wrong."""
    from . import chat_watch
    if not thread or not _CORRECTION.match(chat_watch.clean_message(text)):
        return None
    now = time.time() if now is None else now
    for task in store.list_tasks(limit=40):
        if task["status"] != "done" or not task.get("result"):
            continue
        if now - float(task.get("finished_at") or 0) > FOLLOWUP_SECONDS:
            continue
        if _meta(task["id"]).get("thread") == thread:
            return task
    return None


def invalidate_answer(task_id: int) -> bool:
    """A rejected draft must not remain sendable while its answer is revisited."""
    from . import loop
    cid = phone_conversation()
    staged = loop.awaiting(cid) if cid else None
    if staged and staged.get("task_id") == task_id:
        loop.clear_awaiting(cid)
        store.record_outcome("answer", "correction withdrew draft", subject=str(task_id))
    queue = _load_queue()
    keep = [item for item in queue if item.get("task_id") != task_id]
    if len(keep) != len(queue):
        store.kv_set(_QUEUE, json.dumps(keep))
        store.record_outcome("answer", "correction withdrew queued", subject=str(task_id))
    return bool(staged and staged.get("task_id") == task_id) or len(keep) != len(queue)


def draft_waiting(thread: str, text: str) -> dict | None:
    """The finished task on this thread whose answer still waits for his "send",
    when `text` is more of the same ask (not a new subject, not the message that
    started it). None otherwise."""
    from . import loop
    flat = " ".join((text or "").split())
    if not thread or not flat:
        return None
    cid = phone_conversation()
    staged = loop.awaiting(cid) if cid else None
    queued = {item.get("task_id") for item in _load_queue()}
    for t in store.list_tasks(limit=40):
        meta = _meta(t["id"])
        if meta.get("thread") != thread or t["status"] != "done":
            continue
        if not ((staged and staged.get("task_id") == t["id"]) or t["id"] in queued):
            continue
        if _new_subject(flat, t, meta) or flat[:80] in " ".join((t.get("prompt") or "").split()):
            return None
        return t
    return None


def _new_subject(text: str, task: dict, meta: dict) -> bool:
    """`text` names a ticket, PR or booking that this task never mentioned."""
    from . import booking_case, threads
    mine = f"{task.get('prompt') or ''}\n{task.get('title') or ''}\n{meta.get('source_text') or ''}" \
           f"\n{meta.get('need') or ''}".lower()
    named = [e.lower() for e in threads.entities_in(text)] + [i.lower() for i in booking_case.ids(text)]
    return bool(named) and not any(n in mine for n in named)


def _taken_over_by(task_id: int | None, who: str) -> int | None:
    """A newer task for the same person, started after this one, or None."""
    if not task_id or not who:
        return None
    mine = store.get_task(task_id) or {}
    born = float(mine.get("created_at") or 0)
    for t in sorted(store.list_tasks(limit=40), key=lambda t: t["id"]):
        if t["id"] <= task_id or float(t.get("created_at") or 0) <= born \
                or t["status"] in ("failed", "cancelled", "rejected", "superseded"):
            continue
        meta = _meta(t["id"])
        if meta.get("who") == who or (who in (t.get("prompt") or "")[:600]):
            return t["id"]
    return None


def _meta(task_id: int) -> dict:
    try:
        d = json.loads(store.kv_get(f"answer_meta:{task_id}") or "{}")
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


#: How long the same answer for the same person is "already put to him".
REPEAT_SECONDS = 12 * 3600


def _gist(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", (text or "").lower()).split())[:200]


def _shown_key(task_id: int | None, chat: str) -> str:
    return f"answer_shown:{task_id}:{(chat or '').strip().lower()[:60]}"


def already_shown(task_id: int | None, chat: str, now: float | None = None) -> bool:
    """This task's answer was already put in front of him for this chat, recently."""
    if not task_id:
        return False
    at = float(store.kv_get(_shown_key(task_id, chat)) or 0)
    return bool(at) and (time.time() if now is None else now) - at < REPEAT_SECONDS


def _already_put(chat: str, need: str, reply: str, now: float | None = None) -> bool:
    """Was this same answer — same person, same ask AND reply — already
    shown to him recently? Records it when not."""
    import hashlib
    now = time.time() if now is None else now
    key = f"answer_put:{(chat or '').strip().lower()[:60]}"
    try:
        seen = [x for x in json.loads(store.kv_get(key) or "[]")
                if now - float(x.get("at", 0)) < REPEAT_SECONDS]
    except (ValueError, TypeError, AttributeError):
        seen = []
    mark = hashlib.sha1(f"{_gist(need)}|{_gist(reply)}".encode()).hexdigest()[:16]
    if any(mark == x.get("h") for x in seen):
        return True
    seen.append({"h": mark, "at": now})
    store.kv_set(key, json.dumps(seen[-40:]))
    return False


def followups(task_id: int | None) -> list[str]:
    if not task_id:
        return []
    try:
        d = json.loads(store.kv_get(f"answer_followups:{task_id}") or "[]")
    except ValueError:
        return []
    return [str(x) for x in d if str(x).strip()] if isinstance(d, list) else []


async def note_followup(thread: str, who: str, text: str, now: float | None = None) -> int | None:
    """They said more while their answer was being worked out, or was waiting
    for his "send". Kept with that answer, so it reaches him WITH the draft.

    30 Sep: Sankalp asked for Mexico as a one-click country, then added "enable
    in uat and pp both". The second message found nothing to check, went
    nowhere, and the draft and the code task that followed were built for prod.
    Returns the task it was kept with, or None."""
    from . import loop, notify
    text = " ".join((text or "").split())
    if not thread or not text:
        return None
    now = time.time() if now is None else now
    for t in store.list_tasks(limit=40):
        meta = _meta(t["id"])
        if meta.get("thread") != thread:
            continue
        live = t["status"] in ("running", "queued", "paused")
        recent = t["status"] == "done" and now - float(t.get("finished_at") or 0) < FOLLOWUP_SECONDS
        if not (live or recent):
            continue
        if now - float(t.get("created_at") or 0) < 20 or text[:80] in " ".join((t.get("prompt") or "").split()):
            return None                     # the message that started it, not a follow-up
        if _new_subject(text, t, meta):
            # A ticket, PR or booking that task never mentioned is a new ask,
            # not more of the old one (16 Oct: BEPTELIKOS-11443 was filed under
            # the schema analysis #346).
            continue
        kept = followups(t["id"])
        if text in kept:
            return t["id"]
        store.kv_set(f"answer_followups:{t['id']}", json.dumps((kept + [text[:400]])[-5:]))
        store.record_outcome("answer", "followup", subject=str(t["id"]),
                             detail=f"{who}: {text}"[:200])
        cid = phone_conversation()
        staged = loop.awaiting(cid) if cid else None
        if staged and staged.get("task_id") == t["id"]:
            # The draft in front of him was written before this. Say so, once.
            first = (who or "They").split()[0]
            await notify.notify(f"↪︎ {first} added, after that draft was written: “{text[:300]}”. "
                                f"It isn't covered above — tell me what to change, or say send.",
                                "answer", urgency="direct", considered=True)
        return t["id"]
    return None


def _is_clarifying(reply: str, who: str) -> bool:
    """A question that asks them for something and states nothing found. The
    whole reply is judged — 12 Oct, findings with "Want full trail?" on the end
    passed when only the part up to the last '?' was. Off with ASTA_SAY_WITHOUT_YES=0."""
    from . import steward, understand
    r = " ".join((reply or "").split())
    return bool(r) and steward.say_without_yes() and "?" in r \
        and not understand.unapproved_line_problem(r) \
        and bool(understand.safe_question(r if r.endswith("?") else r.rsplit("?", 1)[0] + "?", who))


def remember_meta(task_id: int, *, who: str, need: str, chat: str, group: bool,
                  thread: str, source_text: str = "", kind: str = "") -> None:
    store.kv_set(f"answer_meta:{task_id}", json.dumps(
        {"who": who, "need": need, "chat": chat, "group": group, "thread": thread,
         "source_text": source_text, "ask_kind": kind}))


def remember_waiter(task_id: int, *, who: str, need: str, chat: str, group: bool,
                    thread: str, source_text: str = "", kind: str = "") -> None:
    key = f"answer_waiters:{task_id}"
    waiters = _review_waiters(task_id)
    if not any(r["chat"] == chat and r["need"] == need for r in waiters):
        waiters.append({"who": who, "need": need, "chat": chat,
                        "group": group, "thread": thread, "source_text": source_text,
                        "ask_kind": kind})
        store.kv_set(key, json.dumps(waiters))


def _review_waiters(task_id: int) -> list[dict]:
    try:
        waiters = json.loads(store.kv_get(f"answer_waiters:{task_id}") or "[]")
    except (ValueError, TypeError):
        return []
    return [w for w in waiters if isinstance(w, dict)] if isinstance(waiters, list) else []


def _review_origin(task_id: int | None) -> dict:
    if not task_id:
        return {}
    try:
        origin = json.loads(store.kv_get(f"review_origin:{task_id}") or "{}")
    except (ValueError, TypeError):
        return {}
    return origin if isinstance(origin, dict) else {}


async def review_is_current(origin: dict) -> bool:
    from . import review
    try:
        current, good = await review.revision(origin["ref"])
        return good and review.same_commit(current, origin["revision"])
    except (RuntimeError, ValueError, KeyError) as exc:
        store.record_outcome("review", "verification failed",
                             subject=str(origin.get("ref", ""))[:80], detail=str(exc)[:200])
        return False
