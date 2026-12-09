"""Do a task INSIDE an app — not just open it.

His words, 29 Sep: "dont just open youtube and play songs, it should open any
kind of app in my task and do, open excel add a column, like that it should do
task on any apps". `open_app` puts a window in front of him; `use_app` knows
seven fixed recipes; `use_screen` clicks named things. None of them can take a
goal it has never seen and carry it out.

This can, for any app that publishes an AppleScript dictionary (Numbers, Word,
PowerPoint, Keynote, Pages, Outlook, Chrome, Notes, Reminders…):

  1. read the app's own dictionary from its bundle (the .sdef — `sdef` itself
     needs full Xcode), cut down to the parts the goal is about;
  2. a model writes the script AND a check that returns proof it worked;
  3. the script is screened: never a shell, never keystrokes into other apps,
     never another app; deleting, closing without saving or quitting needs his
     explicit yes;
  4. it runs, the check runs, and he is told what the check saw — a failure is
     sent back to the model once with the error, then reported as it is.

The script and its check are recorded, so "what did you do in Numbers?" has an
exact answer.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from . import store

#: Names he uses for apps this Mac does not have, and what to use instead.
#: Excel is not installed; Numbers reads and writes .xlsx.
STAND_INS = {"excel": ("Microsoft Excel", "Numbers"),
             "microsoft excel": ("Microsoft Excel", "Numbers")}
#: Short names he uses for apps whose real names differ.
ALIASES = {"vscode": "Visual Studio Code", "vs code": "Visual Studio Code",
           "code": "Visual Studio Code", "idea": "IntelliJ IDEA", "intellij": "IntelliJ IDEA",
           "teams": "Microsoft Teams", "word": "Microsoft Word",
           "powerpoint": "Microsoft PowerPoint", "ppt": "Microsoft PowerPoint",
           "outlook": "Microsoft Outlook", "pgadmin": "pgAdmin 4", "kafka tool": "Offset Explorer 2",
           "offset explorer": "Offset Explorer 2", "mongo": "MongoDB Compass"}

DICT_CHARS = 7000
#: Always kept from a dictionary, whatever the goal says.
_CORE = {"application", "document", "window", "make", "open", "save", "count",
         "table", "row", "column", "cell", "sheet", "slide", "paragraph", "text",
         "tab", "note", "reminder", "message", "range"}


class AppTaskError(RuntimeError):
    pass


def model() -> str:
    return os.environ.get("ASTA_APP_TASK_MODEL", "").strip() or "sonnet"


def resolve(name: str) -> tuple[Path, str]:
    """(app bundle, note) for the app he named — or a stand-in, said out loud."""
    from . import apps
    key = " ".join((name or "").lower().split())
    wanted = name
    note = ""
    if key in STAND_INS:
        real, alt = STAND_INS[key]
        if apps.find_app(real)[0] is None:
            wanted, note = alt, f"{real} isn't installed here, so I used {alt} (it reads .xlsx). "
    path, _ = apps.find_app(ALIASES.get(key, wanted) if wanted == name else wanted)
    if path is None:
        raise AppTaskError(f"no app called {name!r} on this Mac")
    return path, note


def dictionary(app: Path, goal: str = "") -> str:
    """The app's scripting dictionary, compact, biased to what the goal names."""
    files = sorted((app / "Contents" / "Resources").glob("*.sdef"))
    if not files:
        return ""
    try:
        root = ET.fromstring(files[0].read_bytes())
    except (ET.ParseError, OSError):
        return ""
    words = {w for w in re.findall(r"[a-z]+", goal.lower()) if len(w) > 2} | _CORE

    def wanted(n: str) -> bool:
        return any(w in n.lower() or n.lower() in w for w in words)

    lines: list[str] = []
    for suite in root.iter("suite"):
        cmds = [c.get("name", "") for c in suite.findall("command")]
        cmds = [c for c in cmds if wanted(c)] or cmds[:6]
        if cmds:
            lines.append(f"commands: {', '.join(cmds)}")
        for cls in suite.findall("class") + suite.findall("class-extension"):
            name = cls.get("name") or cls.get("extends") or ""
            if not wanted(name):
                continue
            props = [p.get("name", "") for p in cls.findall("property")][:18]
            elems = [e.get("type", "") for e in cls.findall("element")][:10]
            lines.append(f"class {name}: props {', '.join(props)}"
                         + (f"; elements {', '.join(elems)}" if elems else ""))
    return "\n".join(lines)[:DICT_CHARS]


_BRIEF = """You write AppleScript that does ONE task in the macOS app "{app}" for Arun.

His ask: {goal}
{context}
The app's scripting dictionary (trimmed):
{dictionary}

Rules:
- Only `tell application "{app}"`. Never `do shell script`, never "System Events",
  never keystrokes, never another application.
- If he names no document, use the front document; if none is open, make a new
  one. Leave the result open in front of him (`activate`).
- Never delete anything, close without saving, or quit unless the ask says so;
  if the script must, set "destructive" to true.
- "check" is a second AppleScript that changes nothing and RETURNS a short
  string proving the task is done (e.g. the new column's header, the row count).
- If something essential is missing and cannot be defaulted sensibly, leave
  "script" empty and put ONE short question in "question".

Reply with ONLY this JSON:
{{"script":"...","check":"...","changes":"one line: what this changes","destructive":false,"question":""}}"""

#: What a script writer cannot learn from an app's dictionary, per app (lower-case
#: app name). Added to the brief for that app only.
_APP_HINTS = {
    "microsoft outlook": """Outlook notes:
- "Important mail" means the mail listed in Context, when there is a list: find
  each in the inbox by subject and `open` it. Never open all high-priority mail.
- The check returns the subjects it opened, or "not found: <what was missing>"
  when none matched or the list is empty.""",
    "spotify": """Spotify notes:
- Spotify's scripting cannot search. When he describes music without a link
  ("tamil songs", "some jazz", "latest songs"), choose a well-known PUBLIC
  Spotify playlist, album or artist that fits — Spotify's own editorial
  playlists (ids starting 37i9dQZF1D) are best — and play it with
  play track "spotify:playlist:<22-character id>". Never ask him for a link:
  every link is checked before it plays, and one that does not exist comes back
  to you to replace.
- "check" must wait for playback: `delay 2`, then return "playing: " & name of
  current track & " — " & artist of current track when player state is playing,
  else "not playing".""",
}

_IMPORTANT = re.compile(r"\b(important|imp|urgent|priority|top|needs?\s+me)\b", re.I)


def ranked_mail(limit: int = 5) -> str:
    """Asta's own ranking of his open mail, most important first — one line each.
    9 Dec: "open the important mail" opened Outlook's high-priority flag, found
    none, and still said Done; what matters is what Asta already ranked."""
    try:
        with store._connect() as conn:
            rows = conn.execute(
                "SELECT who, what FROM attention WHERE source='outlook' AND "
                "state NOT IN ('done','dropped','acted') AND priority <= 1 "
                "AND last_seen > strftime('%s','now','-3 days') "
                "ORDER BY priority ASC, last_seen DESC LIMIT ?", (limit,)).fetchall()
    except Exception:                                          # noqa: BLE001
        return ""
    return "\n".join(f"- {r['what']} (from {r['who']})" for r in rows if r["what"])


async def new_outlook() -> bool:
    """The new Outlook for Mac — whose scripting sees no mail at all (9 Dec: the
    inbox read as 0 messages, so "open the important mail" could never be
    checked). Its own seam."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "defaults", "read", "com.microsoft.Outlook", "IsRunningNewOutlook",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 10)
    except Exception:                                          # noqa: BLE001
        return False
    return (out or b"").strip() == b"1"


async def important_mail_in_new_outlook() -> str:
    """Outlook opened, and the mail Asta ranks important named — the one honest
    answer when no script can open a message."""
    from . import apps
    try:
        opened = (await apps.open_app("Microsoft Outlook"))["said"]
    except apps.AppError as exc:
        opened = f"Outlook didn't open — {exc}."
    ranked = ranked_mail()
    if not ranked:
        return f"🖥 {opened} Nothing in your mail is ranked important right now."
    return (f"🖥 {opened} The important mail right now, by my ranking:\n{ranked}\n"
            "(The new Outlook doesn't let me open a message myself — search its subject there.)")


_IDEA_OPEN_FIRST = re.compile(
    r"^\W*(?:can you\s+|could you\s+|please\s+)?open\s+(?:the\s+)?(?:(?P<kind>project|repo|file)\s+)?"
    r"(?P<name>[\w./:-]+(?:\s+(?:line|at)\s+\d+)?)\s+(?:in|on|with)\s+(?:intellij|idea)\b"
    r"(?P<rest>.*)$", re.I)


def intellij_open_first(text: str) -> str:
    """The opening half of "open [project] X in intellij and explain Y" — '' when
    the line is not that shape. A bare name is a project, or a file when it has a
    file's ending (9 Dec: "open telikos-email-service in intellij and explain…"
    was missed for want of the word "project")."""
    m = _IDEA_OPEN_FIRST.match(" ".join((text or "").split()))
    if not m or not m.group("rest").strip():
        return ""
    name = m.group("name")
    kind = (m.group("kind") or ("file" if _IDEA_FILE.search(name) else "project")).lower()
    return f"{kind} {name}"


#: A Spotify link inside a script: spotify:<kind>:<22-character id>.
_SPOTIFY_LINK = re.compile(r"spotify:(playlist|album|track|artist|show|episode):([A-Za-z0-9]{22})")


async def _spotify_title(kind: str, ident: str) -> str:
    """The item's title from Spotify's public oEmbed page; '' when it does not
    exist. Its own seam, so tests never reach Spotify."""
    import httpx
    url = f"https://open.spotify.com/{kind}/{ident}"
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get("https://open.spotify.com/oembed", params={"url": url})
        return ((r.json() or {}).get("title") or "") if r.status_code == 200 else ""
    except Exception:                                          # noqa: BLE001
        return ""


async def bad_link(app: str, script: str) -> str:
    """'' when every link the script plays is real; otherwise which one is not.
    9 Dec: "play tamil songs" came back as a question asking him for a link —
    the writer knew Spotify cannot search and would not risk a made-up id. Now
    it picks one and Asta checks it, so a guess never plays something that is
    not there."""
    if app.lower() != "spotify":
        return ""
    for kind, ident in _SPOTIFY_LINK.findall(script or ""):
        if not await _spotify_title(kind, ident):
            return (f"spotify:{kind}:{ident} does not exist on Spotify — choose a different, "
                    f"real one")
    return ""


_REPAIR = """That script failed with:
{error}

Fix it. Same rules, same JSON shape, nothing else."""

_FORBIDDEN = re.compile(r"do\s+shell\s+script|system\s+events|keystroke|key\s+code|"
                        r"run\s+script|load\s+script|store\s+script", re.I)
_DESTRUCTIVE = re.compile(r"\bdelete\b|\bquit\b|\bempty\b|saving\s+no|move\s+.*\bto\s+trash|"
                          r"\berase\b|\bremove\b", re.I)
_TELL = re.compile(r'tell\s+application\s+"([^"]+)"', re.I)


def screen(script: str, app: str) -> str:
    """'' if the script may run; otherwise why not."""
    if _FORBIDDEN.search(script or ""):
        return "it reached outside the app (shell, keystrokes or System Events)"
    others = {t for t in _TELL.findall(script or "") if t.lower() != app.lower()}
    if others:
        return f"it talks to other apps too ({', '.join(sorted(others))})"
    return ""


def destructive(plan: dict) -> bool:
    return bool(plan.get("destructive")) or bool(_DESTRUCTIVE.search(plan.get("script") or ""))


async def _ask_model(text: str) -> dict:
    """The script writer. Its own seam, so tests never start a CLI."""
    from . import claude_cli
    raw = await claude_cli.one_shot(text, model=model(), tools_off=True, timeout=120)
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        raise AppTaskError("the script writer returned no plan")
    try:
        return json.loads(m.group(0))
    except ValueError as exc:
        raise AppTaskError(f"the script writer's plan was not readable: {exc}") from exc


async def osascript(script: str, timeout: float = 60) -> tuple[int, str]:
    """Run AppleScript. Its own seam, so tests never drive a real app."""
    proc = await asyncio.create_subprocess_exec(
        "osascript", "-e", script, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, "timed out"
    return proc.returncode or 0, (out or b"").decode(errors="replace").strip()


def _permission_hint(out: str, app: str) -> str:
    if "-1743" in out or "not authorized" in out.lower() or "not allowed" in out.lower():
        return (f"macOS has not let Asta control {app} yet. Allow it once: System "
                f"Settings → Privacy & Security → Automation → Python → {app}.")
    return ""


async def _answers(app: str) -> bool:
    """The running app answers. Its own seam. Any reply — even "I don't
    understand that" — is an answer; only a time-out or "not running" (-1712,
    -609, -600, -903) means it is still starting. Not `version`: AppleScript
    reads that from the app's bundle without asking the app (9 Dec: it said
    ready while Spotify hung)."""
    code, out = await osascript(_READY.format(app=app), timeout=12)
    return answered(code, out)


_READY = 'with timeout of 8 seconds\ntell application "{app}" to count windows\nend timeout'


async def _start_if_closed(app: str, path: Path | None) -> None:
    """Open a closed app the way the Dock does. Its own seam. A tell to a closed
    app also opens it, but Spotify opened that way hung for good (9 Dec, twice:
    no helper processes, 0% CPU), where `open -a` had it up in ~80 s."""
    from . import app_control
    if path is None or await app_control._running(app) is not False:
        return
    proc = await asyncio.create_subprocess_exec(
        "open", "-g", "-a", str(path), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    await asyncio.wait_for(proc.wait(), 20)


def answered(code: int, out: str) -> bool:
    if code == 0:
        return True
    return code != 124 and not re.search(r"\((?:-1712|-609|-600|-903)\)", out or "")


#: How long an app that is starting (or updating itself) gets to answer.
WAKE_SECONDS = 150


async def awake(app: str, path: Path | None = None) -> str:
    """Start the app if it is closed and wait until it answers. "" when it does;
    otherwise the line for him.

    9 Dec: Spotify, reopened right after a close, took ~100 s to answer while it
    applied an update; every script hit its 25-60 s limit and Asta gave up with
    "timed out" twice. A closed app is opened first, then asked until it
    answers."""
    deadline = time.monotonic() + WAKE_SECONDS
    try:
        await _start_if_closed(app, path)
    except Exception:                                          # noqa: BLE001
        pass
    while True:
        if await _answers(app):
            return ""
        if time.monotonic() >= deadline:
            return (f"Not done — {app} is open but not answering (it may be updating "
                    f"itself or stuck). Give it a minute and ask again.")
        await asyncio.sleep(3)


async def do(app_name: str, goal: str, *, context: str = "", confirmed: bool = False) -> str:
    """Carry out `goal` inside the app. One line for him, always honest."""
    from . import apps
    if not apps.enabled():
        return "Not done — app doors are off (ASTA_APPS=1 lets Asta use them)."
    try:
        path, note = resolve(app_name)
    except AppTaskError as exc:
        return f"Not done — {exc}."
    app = path.stem
    if app.lower().startswith("intellij"):
        return await in_intellij(goal, context=context)
    if app == "Microsoft Outlook" and _IMPORTANT.search(goal) and await new_outlook():
        return await important_mail_in_new_outlook()
    if app == "Microsoft Outlook" and _IMPORTANT.search(goal):
        ranked = ranked_mail()
        context = (context + "\n" if context else "") + (
            "The mail Asta ranks as important for him right now (open THESE, matched by "
            "subject; never all high-priority mail):\n" + ranked if ranked
            else "Asta has no mail ranked important right now — say so in the check.")
    words = dictionary(path, goal)
    if not words:
        # No scripting door (IntelliJ, VS Code, Teams, Postman…): the window's
        # own named controls, clicked by name and checked after every step.
        return await by_screen(app, goal, context=context, confirmed=confirmed, note=note)
    brief = _BRIEF.format(app=app, goal=goal.strip(),
                          context=f"Context: {context.strip()}\n" if context.strip() else "",
                          dictionary=words)
    if _APP_HINTS.get(app.lower()):
        brief += "\n\n" + _APP_HINTS[app.lower()]
    # Wake the app while the plan is written: a closed app opens in the meantime.
    waking = asyncio.create_task(awake(app, path))
    try:
        plan = await _ask_model(brief)
    except Exception as exc:                                   # noqa: BLE001
        waking.cancel()
        return f"Not done — I couldn't work out how to do that in {app}: {exc}"
    asleep = await waking
    if asleep:
        _record(app, goal, plan, "failed", asleep)
        return asleep
    if (plan.get("question") or "").strip() and not (plan.get("script") or "").strip():
        return f"Before I do it in {app}: {plan['question'].strip()}"
    for attempt in (1, 2):
        script = plan.get("script") or ""
        why = screen(script, app)
        if why:
            _record(app, goal, plan, "refused", why)
            return f"Not done — the script I got for {app} was unsafe: {why}."
        wrong = await bad_link(app, script)
        if wrong:
            if attempt == 2:
                _record(app, goal, plan, "failed", wrong)
                return f"Not done — I couldn't find a real {app} link for that: {wrong}."
            try:
                plan = await _ask_model(brief + "\n\n" + _REPAIR.format(error=wrong))
            except Exception as exc:                           # noqa: BLE001
                _record(app, goal, plan, "failed", wrong)
                return f"Not done — {wrong}, and finding another failed: {exc}"
            continue
        if destructive(plan) and not confirmed:
            _record(app, goal, plan, "needs yes", plan.get("changes", ""))
            return (f"{note}This would {plan.get('changes') or 'change or remove things'} in "
                    f"{app} — that can't be undone. Say yes and I'll go ahead.")
        code, out = await osascript(script)
        if code == 0:
            ccode, seen = await osascript(plan.get("check") or 'return ""')
            said = seen.strip().lower()
            if ccode != 0 or not said or said == "false" or said.startswith("not "):
                proof = seen.strip() or "the check returned nothing"
                _record(app, goal, plan, "unverified", proof)
                return (f"{note}The action ran in {app}, but I couldn't verify the result: "
                        f"{proof[:200]}. I haven't repeated it; it may already have taken effect.")
            proof = seen
            _record(app, goal, plan, "done", proof)
            if app.lower() == "spotify":
                from . import app_control
                app_control.note_spotify_played(goal)
            return f"{note}Done in {app}: {(plan.get('changes') or goal).rstrip('.')}. Checked: {proof[:200]}"
        hint = _permission_hint(out, app)
        if hint:
            _record(app, goal, plan, "no permission", out)
            return f"Not done — {hint}"
        if attempt == 2:
            _record(app, goal, plan, "failed", out)
            return f"Not done — {app} rejected the script twice. Last error: {out[:200]}"
        try:
            plan = await _ask_model(brief + "\n\n" + _REPAIR.format(error=out[:600]))
        except Exception as exc:                               # noqa: BLE001
            _record(app, goal, plan, "failed", out)
            return f"Not done — {app} rejected the script ({out[:120]}) and the fix failed: {exc}"
    return "Not done."


_SCREEN_BRIEF = """You drive the macOS app "{app}" by its on-screen controls, for Arun.

His ask: {goal}
{context}
What is on screen in {app} right now (accessibility tree, by name):
{seen}

Write the steps. Each step is one of:
  {{"do":"menu","target":"Menu > Item > Sub item","expect":"..."}}
  {{"do":"click","target":"button \"Name\"","expect":"..."}}
  {{"do":"type","target":"text to type","expect":"..."}}
  {{"do":"key","target":"return | escape | tab","expect":"..."}}
Targets are NAMES you can see above (or standard menu paths), never coordinates.
"expect" says what must be true afterwards: "exists: <name>", "gone: <name>",
"window: <title>", or "windows: <N>" — the number of open windows, for apps
(like IntelliJ) whose dialogs and popups have no readable name: the line
"windows: N" above says how many are open now. The LAST step must have an expect. Prefer menus over clicks.
Menu paths must name every level ("Edit > Find > Find in Files…"), and menu
item names are exact — many end with the single character "…", not "...".
The menu list above shows only the first two levels: items such as "Edit > Find"
open submenus that are not listed — name their items from what you know of the
app. Never ask about a menu path: try it. A wrong path fails safely (nothing is
clicked) and you get another look.
Never type passwords or secrets. If the ask would delete, discard, reset or quit
anything, set "destructive" true. If something essential is missing, leave
"steps" empty and ask ONE short question.

Reply with ONLY this JSON:
{{"steps":[],"changes":"one line: what this does","destructive":false,"question":""}}"""

_SCREEN_DESTRUCTIVE = re.compile(r"\b(delete|remove|discard|quit|force|reset|drop|erase|"
                                 r"revert|rollback|close without)\b", re.I)


async def by_screen(app: str, goal: str, *, context: str = "", confirmed: bool = False,
                    note: str = "") -> str:
    """A task in an app with no scripting door — by its named controls."""
    from . import apps, screen
    if not screen.enabled():
        return f"Not done — {app} can only be driven on screen, and ASTA_SCREEN is off."
    try:
        await apps.open_app(app)
    except Exception:                                          # noqa: BLE001
        pass                                # already open is fine; look() says if not
    error = ""
    for attempt in (1, 2):
        try:
            seen = await screen.look(app)
        except (screen.ScreenError, apps.AppError) as exc:
            return f"Not done — I couldn't read {app}'s window: {exc}."
        brief = _SCREEN_BRIEF.format(app=app, goal=goal.strip(), seen=seen[:6000],
                                     context=f"Context: {context.strip()}\n" if context.strip() else "")
        if error:
            brief += f"\n\nThe last attempt failed: {error[:500]}\nLook again and fix the steps."
        try:
            plan = await _ask_model(brief)
        except Exception as exc:                               # noqa: BLE001
            return f"Not done — I couldn't work out the steps in {app}: {exc}"
        if (plan.get("question") or "").strip() and not plan.get("steps"):
            return f"Before I do it in {app}: {plan['question'].strip()}"
        raw = [s for s in plan.get("steps") or [] if isinstance(s, dict)]
        risky = bool(plan.get("destructive")) or any(
            _SCREEN_DESTRUCTIVE.search(str(s.get("target") or "")) for s in raw)
        if risky and not confirmed:
            _record(app, goal, {**plan, "script": json.dumps(raw)}, "needs yes", "")
            return (f"{note}This would {plan.get('changes') or 'remove or discard something'} "
                    f"in {app} — that can't be undone. Say yes and I'll go ahead.")
        steps = [screen.Step(**{k: v for k, v in s.items() if k in ("do", "target", "expect", "window")})
                 for s in raw]
        try:
            out = await screen.follow(app, steps, why=goal)
        except (screen.ScreenError, apps.AppError, TypeError) as exc:
            # AppError too: a menu that is not where the model thought arrives
            # from the AppleScript runner, not as a ScreenError (30 Sep, live:
            # "Edit > Find in Files..." lives at "Edit > Find > Find in Files…").
            error = str(exc)
            if attempt == 2:
                _record(app, goal, {**plan, "script": json.dumps(raw)}, "failed", error)
                return f"Not done in {app} — {error[:300]}"
            continue
        _record(app, goal, {**plan, "script": json.dumps(raw)}, "done", " → ".join(out["steps"]))
        return (f"{note}Done in {app} on screen: {(plan.get('changes') or goal).rstrip('.')}. "
                f"Each step checked: {' → '.join(out['steps'])[:300]}")
    return "Not done."


#: IntelliJ exposes no windows to macOS accessibility (measured 30 Sep: its
#: menus read, "windows: 0"), so clicking in it can never be CHECKED. Its own
#: launcher is the door for navigation; code work is a code task.
_IDEA_CODE_WORK = re.compile(r"\b(refactor|rename|extract|fix|implement|change|edit|add|remove|"
                             r"run\s+(?:the\s+)?tests?|build|commit|push|format|optimi[sz]e)\b", re.I)
_IDEA_FILE = re.compile(r"([\w./-]+\.(?:java|kt|kts|xml|ya?ml|properties|gradle|md|json|sql|avsc))"
                        r"(?:[:#]\s*(?:line\s*)?(\d+)|\s+(?:at\s+)?line\s+(\d+))?", re.I)
_IDEA_REPO = re.compile(r"\b(?:project|repo)\s+([\w.-]+)", re.I)


async def in_intellij(goal: str, *, context: str = "") -> str:
    """IntelliJ by its own launcher: a project, a file at a line. Code work is
    offered as a code task, where it is planned, approved and checked."""
    import asyncio
    from . import review, walkthrough, workspace_tools
    idea = walkthrough.IDEA
    if _IDEA_CODE_WORK.search(goal) and not _IDEA_FILE.search(goal):
        return ("That's code work — I do it as a code task (plan first, your yes, then the "
                "change and a PR), not by clicking inside IntelliJ. Say “do it as a code "
                f"task: {goal}” and I'll plan it.")
    roots = [Path(str(v)) for v in workspace_tools.WORKSPACES.values()]
    repo_root: Path | None = None
    m = _IDEA_REPO.search(goal)
    for ws in roots:
        hit = review.resolve_repo(ws, m.group(1)) if m else ""
        if hit:
            repo_root = ws / hit
            break
    f = _IDEA_FILE.search(goal)
    target: Path | None = None
    line = 0
    if f:
        name = f.group(1)
        line = int(f.group(2) or f.group(3) or 0)
        search = [repo_root] if repo_root else [d for ws in roots for d in ws.iterdir()
                                                 if (d / ".git").is_dir()]
        for base in search:
            found = [p for p in base.rglob(Path(name).name)
                     if "/build/" not in str(p) and "/target/" not in str(p)
                     and str(p).endswith(name)]
            if found:
                target, repo_root = found[0], base
                break
        if target is None:
            return f"Not done — I couldn't find {name} in your workspaces."
    if not repo_root:
        return ("Which project or file? e.g. “open BookingController.java line 88 in intellij” "
                "or “open project telikos-booking-service in intellij”.")
    args = [idea, str(repo_root)] + (["--line", str(line)] if line else []) + \
        ([str(target)] if target else [])
    proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.DEVNULL)
    try:
        await asyncio.wait_for(proc.wait(), 20)
    except asyncio.TimeoutError:
        pass
    _record("IntelliJ IDEA", goal, {"changes": "opened", "script": " ".join(args)}, "done", "")
    what = f"{target.relative_to(repo_root)}" + (f":{line}" if line else "") if target \
        else repo_root.name
    return f"🧠 Opened {what} in IntelliJ."


def _record(app: str, goal: str, plan: dict, outcome: str, detail: str) -> None:
    store.record_outcome("app_task", outcome, subject=app[:80],
                         detail=json.dumps({"goal": goal[:200], "changes": plan.get("changes", ""),
                                            "script": (plan.get("script") or "")[:1500],
                                            "check": (plan.get("check") or "")[:400],
                                            "seen": detail[:300]})[:2000])


#: Apps he refers to by a short name. Used to spot "…in numbers", "open word and…".
_APP_WORDS = ("excel", "numbers", "word", "powerpoint", "keynote", "pages", "outlook",
              "chrome", "notes", "reminders", "calendar", "safari", "intellij", "idea",
              "vs code", "vscode", "teams", "postman", "pgadmin", "spotify", "mail",
              "offset explorer", "mongo")
_DOING = re.compile(r"\b(add|insert|create|make|write|put|fill|sort|rename|format|type|"
                    r"change|update|set|move|copy|paste|highlight|bold|new|append|draft|"
                    r"open|show|find|search|run|go\s+to|navigate|click|select|build|"
                    r"refresh|reload|play|pause|export|save|send|reply)\b", re.I)
_APP_RE = re.compile(r"\b(" + "|".join(_APP_WORDS) + r")\b", re.I)


def asks_inside_an_app(text: str) -> bool:
    """"open excel add a column", "in keynote add a slide titled X" — an app named
    AND something to do in it. Opening alone is not this."""
    t = text or ""
    m = _APP_RE.search(t)
    if not m:
        return False
    rest = t[:m.start()] + t[m.end():]
    # The verb that opens the app is not the task: "open word" is only a window.
    rest = re.sub(r"^\W*(?:(?:can|could|please|pls)\s+(?:you\s+)?)?(?:open|launch|start|go\s+to|in|on)\b",
                  "", rest.strip(), flags=re.I)
    return bool(_DOING.search(rest))


_DIRECT = re.compile(
    r"^\W*(?:hey\s+|asta[,\s]+)?(?:can you\s+|could you\s+|please\s+|pls\s+)?"
    r"(?:open|in|on|using|go to)\s+(?:the\s+|my\s+)?(?P<app>" + "|".join(_APP_WORDS) + r")"
    r"(?:\s+app)?\s*(?:,|and|&|then)?\s+(?P<goal>.{3,400}?)\W*$", re.I | re.S)


def direct_ask(text: str) -> tuple[str, str] | None:
    """(app, goal) for "open excel and add a column Status" — said as one
    instruction, so no chat turn is needed to understand it."""
    m = _DIRECT.match(" ".join((text or "").split()))
    if not m or not _DOING.search(m.group("goal")):
        return None
    return m.group("app"), m.group("goal")
