"""What Arun asked for is already consented — and is never swapped for something else.

Two rules, one module, because they failed together on 27 August and the second is
only ever reached because of the first.

**Rule one: asking for an act IS the consent for it.** `teams_call` staged every
call and waited for a yes, including a call he had just asked for in words. Its own
docstring said "Only when Arun asked for a call" — so the precondition for reaching
it was the very consent the staging then asked for again. He put it plainly:

    "if i ask to call, then im aware right still what is the issue ?"

Nothing. Staging exists for acts Asta *proposes*, where the first he hears of it is
a colleague's phone ringing. For an act he named himself it is a second gate on a
door he already opened, and the cost is not politeness — it is that the call does
not happen.

**Rule two: an act Asta cannot perform is never replaced by a different one.** Asked
to call Alex and talk through his review comments, Asta could not reach the call
tools (`tool_index` had not selected them), said so — and then dispatched a
background task to rewrite the code and push it:

    "I can't retract task #72 — no cancel/stop tool is available to me, and it's
     already running with instructions to push. It will push when done unless you
     intervene directly."

He asked for a conversation. He got seven code changes he never reviewed, heading
for a branch, plus himself named as the only way to stop it — on the same day he
said "i cant everytime come and fix".

The second rule is the one that matters. A refusal is cheap: he reads it and asks
again. A substitution spends his credibility with a colleague, or his repository,
on an act he did not choose, and he finds out afterwards. "Sometimes it can be
incorrect also" — and an incorrect act he never authorised is not recoverable by
telling him about it.

Both rules live here rather than in the tools they guard because every brain has to
agree about them. Per-brain copies of a policy are what put a 20-minute constant in
two places and made Teams and chat disagree about the same message.
"""

from __future__ import annotations

import re

from . import work_intent

#: A work verb reached through a conjunction: "call him AND fix the ETA".
#:
#: `work_intent.is_work_assignment` anchors its imperative at the start of the
#: message, which is right for its own job — deciding whether a message IS a work
#: assignment. Here the message opens with the conversation, so the code half
#: never leads, and asking for both would have had the code half refused. The verb
#: list is imported rather than retyped: two copies of it drifting apart is the
#: bug class that put a 20-minute constant in two places.
_ALSO_WORK = re.compile(
    rf"\b(?:and|then|also|plus|after\s+that|as\s+well\s+as|,)\s+"
    rf"(?:please\s+|pls\s+|can\s+you\s+)?(?:{work_intent._WORK_VERB})\b", re.I)

#: Asking someone to be rung. "call" alone is far too broad — a function call, an
#: API call, a close call — so a match must be the VERB with a person-shaped object.
#: Both sides are checked: "function call do" fails on the noun in front of it,
#: "call back later" on the particle behind it.
_CALL = re.compile(
    r"\b(?:call|ring|dial|phone)\s+(?:up\s+)?(?P<obj>[a-z][\w.'-]*)"
    r"|\b(?:give|place|make)\s+(?:him|her|them|[a-z][\w.'-]*)\s+a\s+(?P<obj2>call|ring)\b"
    r"|\b(?P<obj3>voice|phone)\s+call\b"
    r"|\bget\s+(?:him|her|them)\s+(?P<obj4>on)\s+the\s+phone\b",
    re.I)

#: Words that make "call" a noun rather than an instruction to ring somebody.
_CALL_NOUN_BEFORE = {"function", "api", "method", "service", "tool", "system", "close",
                     "conference", "sales", "wake", "http", "rpc", "the", "a", "an",
                     "this", "that", "one", "last", "first", "recursive", "async"}

#: Objects that are not a person. "call back", "call it off", "call the shots".
_CALL_NOT_A_PERSON = {"do", "does", "did", "back", "out", "off", "in", "on", "for",
                      "it", "this", "that", "they", "we", "us", "the", "a", "an",
                      "is", "are", "be", "been", "was", "were", "work", "works",
                      "happen", "happens", "fail", "fails", "return", "returns",
                      "stack", "site", "sign", "me", "myself", "again", "later",
                      "when", "if", "and", "but", "or", "to", "into", "up",
                      # "call you" is Arun addressing Asta, never a person to ring.
                      "you", "u", "ya", "yourself"}

#: Asking for a conversation with a human, by any channel. Deliberately wider than
#: _CALL: the substitution rule cares that he wanted a PERSON engaged, not which
#: wire carried it.
_TALK = re.compile(
    r"\b(?:discuss|talk|speak|chat|clarify|confirm|negotiate|sync|catch\s*up)\b"
    r"\s*(?:it|this|that|them)?\s*"
    r"(?:with|to)\b"
    r"|\b(?:ask|check|confirm|clarify|raise\s+it)\s+(?:with|to)\s+"
    r"(?:him|her|them|alex|[a-z][\w.'-]*)"
    r"|\b(?:ask|ping|message|msg|dm|reply\s+to|respond\s+to|follow\s+up\s+with)\s+"
    r"(?:him|her|them|[a-z][\w.'-]*)"
    r"|\bget\s+(?:his|her|their)\s+(?:view|opinion|take|input|thoughts|confirmation)\b"
    , re.I)

#: Negations that turn "call him" into "don't call him". Checked against the words
#: immediately before the match, not the whole message — "don't push, discuss with
#: them" negates the push and asks for the discussion.
#: A negation reaches across a short list of verbs: "do not push or message
#: anyone" (14 Oct) read as a request to message someone, and blocked the code
#: task he had just asked for as "you asked me to talk to them".
_NOT = re.compile(r"\b(?:don'?t|do\s+not|never|no\s+need\s+to|without|instead\s+of)\s*"
                  r"(?:[a-z]+(?:\s*,\s*|\s+(?:or|nor|and)\s+)){0,3}$", re.I)


def _negated(text: str, at: int) -> bool:
    return bool(_NOT.search(text[max(0, at - 48):at]))


def _is_person_call(text: str, m: re.Match) -> bool:
    """Is this "call" the verb, aimed at somebody?"""
    if m.group("obj") is None:
        return True                     # the other alternatives are already explicit
    before = re.findall(r"[\w'-]+", text[max(0, m.start() - 30):m.start()])
    if before and before[-1].lower() in _CALL_NOUN_BEFORE:
        return False
    return m.group("obj").lower() not in _CALL_NOT_A_PERSON


def _asked(pattern: re.Pattern, text: str, person: bool = False) -> bool:
    for m in pattern.finditer(text or ""):
        if _negated(text, m.start()):
            continue
        if person and not _is_person_call(text, m):
            continue
        return True
    return False


#: "Connect" is how he says call. 8 Oct: "Connect with swamy if he wants to connect
#: now and … clarify" was drafted as a text, and "Go ahead and connect" staged the
#: call back to him — the call he had asked for twice. Only a person, or no object
#: at all after an imperative ("go ahead and connect"), counts: "connect to the DB"
#: is not a phone call.
_NOT_CONNECTABLE = (r"the|a|an|it|this|that|db|database|vpn|server|api|kafka|redis|mongo\w*|"
                    r"cosmos\w*|postgres\w*|cluster|prod|dev|staging|vault|network|wifi|"
                    r"internet|host|port|jira|github|grafana|temporal|teams|outlook|repo")
_CONNECT = re.compile(
    rf"\bconnect\s+(?:with|to)\s+(?!(?:{_NOT_CONNECTABLE})\b)[a-z][\w.'-]*"
    rf"|(?:^|\b(?:and|please|pls|plz|just|then|so|now|ok|okay|yes|yeah|confirm)\s+)"
    rf"connect\b(?!\s+(?:with|to)\b)(?!\s+(?:{_NOT_CONNECTABLE})\b)"
    rf"|\b(?:get|hop|jump)\s+on\s+(?:a\s+)?call\b",
    re.I | re.M)


def asked_to_call(text: str) -> bool:
    """Did Arun, in these words, ask for someone to be rung?

    This is the whole of rule one. When it is true a call needs no confirmation,
    because the confirmation already happened — he typed it.
    """
    return _asked(_CALL, text or "", person=True) or _asked(_CONNECT, text or "")


def asked_to_talk(text: str) -> bool:
    """Did he ask for a PERSON to be engaged — called, asked, messaged, discussed with?"""
    return _asked(_TALK, text or "") or asked_to_call(text)


#: A file he wants in his hands: a sheet, a deck, a document, a PDF.
#:
#: Found live on 16 Sep. Asked for "a short deck of my open tasks — and send it",
#: the chat brain read the repository for five minutes and then spawned a CODE
#: TASK to write the deck with a script. Every one of those minutes was spent
#: rebuilding a tool it already had, and the thing he asked for never arrived.
#: Same shape as 27 August: the act he named does not happen, a heavier and
#: repo-touching one does, and he learns about it afterwards.
_FILE_NOUN = re.compile(
    r"\b(excel|spread\s?sheet|xlsx|csv|deck|slides?|power\s?point|pptx|"
    r"pdf|word\s+doc\w*|docx|sheet)\b", re.I)
#: "make me…", "send it as…", "turn that into…" — he is asking to be GIVEN a file,
#: not for the code that makes files to be changed.
_FILE_VERB = re.compile(
    r"\b(make|create|give|send|share|put|turn|export|generate|produce|prepare|"
    r"draft|write\s+(?:me|up)?)\b", re.I)


#: A file that already exists, by name or kind: "send me the plan.md",
#: "share the report", "send the plan of task 745".
_EXISTING_FILE = re.compile(
    r"(\b[\w.-]+\.(?:md|pdf|txt|log|json|ya?ml|csv|xlsx|docx|pptx|png|jpe?g|zip|html|java|py|sql)\b"
    r"|\b(?:the|that|this|my)\s+(?:\w+\s+)?(?:file|plan|report|doc|document|attachment|log)s?\b)", re.I)
_SEND_VERB = re.compile(r"\b(send|share|give|attach|forward|drop|post)\b", re.I)


def asked_to_send_a_file(text: str) -> bool:
    """Did he ask to be handed a file that already exists? (9 Dec: "send me the
    plan.md" was answered with its path, and he is not at the Mac.)"""
    text = text or ""
    return bool(_SEND_VERB.search(text) and _EXISTING_FILE.search(text))


def asked_for_a_file(text: str) -> bool:
    """Did he ask to be handed a file? Both halves must be there, so "the pdf
    parser is broken" is not mistaken for "give me a pdf"."""
    text = text or ""
    return bool(_FILE_NOUN.search(text) and _FILE_VERB.search(text))


#: The whole of his message is a yes, and nothing else: it answers what he was offered.
_BARE_YES = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|yes|yeah|yep|sure|fine)[\s,.!]*)*"
    r"(?:go\s*a?head|go\s+head|do\s+it|proceed|please\s+do|yes|yeah|yep|ok(?:ay)?|sure)\W*$", re.I)
#: An offer that was itself to change code.
_OFFERED_CODE = re.compile(
    r"\b(?:fix\w*|chang\w*|implement\w*|patch\w*|refactor\w*|code|pr\b|pull request|"
    r"commit\w*|push\w*|add\s+(?:the\s+)?tests?|write\s+(?:the\s+)?tests?|update\s+the\s+(?:code|branch))", re.I)


def yes_to_something_else(turn_text: str, kind: str, offered: str) -> str:
    """Why a bare yes must not start this code task, or "".

    15 Oct: he was asked "want me to ask which ones you want to tackle first?" and
    said "Go head". A code task started fixing every point on his PR 1476 branch —
    the yes said to one thing spent on another. A yes does what was offered; when
    the offer was not to change code, it starts no code."""
    if kind != "code" or not offered or not _BARE_YES.match(turn_text or ""):
        return ""
    if _OFFERED_CODE.search(offered):
        return ""
    return (f"His \"{(turn_text or '').strip()}\" answered your last offer — \"want me to "
            f"{offered}?\" — which was not an offer to change code. Do not spawn a code "
            "task: do what that offer said, or ask him in one line what he wants done.")


def substitution(turn_text: str, kind: str, repos: tuple[str, ...] = ()) -> str:
    """Why this background task replaces what he actually asked for, or "".

    Only `code` tasks are judged. An `analysis` spawn reads and reports; getting it
    wrong costs a paragraph. A `code` spawn edits a repository and pushes, and it
    is the one that ran on 27 August in place of a phone call.

    The test is deliberately narrow, because the cost is asymmetric in the other
    direction too: refusing a task he DID ask for wastes a turn and annoys him,
    which is nothing like a branch he never approved. So it holds only when he
    asked for a person and asked for no code:

        "call Alex and discuss the comments"     -> blocked, he wanted a call
        "call Alex, then fix the ETA validation" -> allowed, he asked for both
        "fix the ETA validation"                   -> allowed, no person named
    """
    if kind != "code" or not (turn_text or "").strip():
        return ""
    if (asked_for_a_file(turn_text)
            and not work_intent.is_work_assignment(turn_text, repos)):
        return ("You asked me for a file, not for a change to a repository. I'm not "
                "spawning a code task to write it — `make_file` does exactly this: "
                "decide the rows and the title yourself and call it, and code writes "
                "the file, checks what it wrote and sends it to him.\n\n"
                "kind: xlsx | csv | md | docx | pptx | pdf. If the repository really "
                "does need changing as well, say so and spawn that alongside — not "
                "in place of the file.")
    if not asked_to_talk(turn_text):
        return ""
    if work_intent.is_work_assignment(turn_text, repos) or _ALSO_WORK.search(turn_text):
        return ""                       # he asked for the conversation AND the work
    wanted = "call" if asked_to_call(turn_text) else "talk to them"
    return (f"You asked me to {wanted} — not to change code. I'm not spawning a code "
            f"task instead of doing what you asked; that is how seven edits you never "
            f"reviewed ended up heading for a branch on 27 August.\n\n"
            f"If the conversation tool isn't reachable this turn, say \"use the call "
            f"tools\" and I'll get them. If you do want the code changed as well, say "
            f"so and I'll spawn it alongside — not in place of.")
