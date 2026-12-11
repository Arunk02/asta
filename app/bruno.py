"""Bruno requests run by Asta — with no secret ever seen, printed or kept.

9 Dec, his ask: "open bruno, generate the token, update it in the other curl and
trigger it". Bruno's own CLI (`bru`) runs a collection's requests in one go, and a
token request whose post-response script saves the token (bru.setEnvVar) hands it
to the next request inside that run. So Asta runs `bru` and only reads back which
request answered with which HTTP status.

What is never done, and why:

  * Env files and responses are not read for values. Asta reads env NAMES and the
    names in `vars:secret [...]`, nothing else.
  * The real env file is never run against: `bru` writes every bru.setEnvVar back
    into the env file it ran with (seen 9 Dec: the token, in plaintext). A private
    copy (0700 folder, 0600 file) is run instead and deleted after.
  * Secrets never go on the command line (other processes see argv). The values
    for `vars:secret` names come from the Keychain into that private copy only.
  * `bru` prints whatever a script console.logs — tokens included. Only lines of
    the shape "<request> (<code> <reason>) - <n> ms" are kept.
  * `bru` counts a 401 as "Passed" (no assertions). The HTTP code decides.
  * Prod runs only when he names prod.

Secrets are stored once, by him, from a terminal (prompted, nothing echoed):

    python -m app.keychain set "bruno/<collection>/<env>/<name>"
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import store

PREFS = Path.home() / "Library" / "Application Support" / "bruno" / "preferences.json"
RUN_SECONDS = 180
_PROD = re.compile(r"\b(?:prod|production|prd|live)\b", re.I)
_RESULT = re.compile(r"^(?P<name>.+?) \((?P<code>\d{3})(?: [^)]*)?\) - (?P<ms>\d+) ?ms\s*$")
_TOKEN_NAME = re.compile(r"\b(token|auth|login|oauth|access)\b", re.I)
_TOKEN_WORD = re.compile(r"\b(token|auth|authenticate|login|bearer)\b", re.I)
_ASK = re.compile(r"\bbruno\b", re.I)
_DO = re.compile(r"\b(run|trigger|fire|hit|call|send|execute|generate|token)\b", re.I)


@dataclass(frozen=True)
class Request:
    path: Path
    name: str


def bru() -> str:
    return shutil.which("bru") or "/opt/homebrew/bin/bru"


def collections() -> list[Path]:
    """The collections open in his Bruno app."""
    try:
        prefs = json.loads(PREFS.read_text())
    except (OSError, ValueError):
        return []
    out = []
    for p in prefs.get("lastOpenedCollections") or []:
        path = Path(p)
        if (path / "bruno.json").is_file():
            out.append(path)
    return out


def requests(col: Path) -> list[Request]:
    out = []
    for f in sorted(col.rglob("*.bru")):
        rel = f.relative_to(col)
        if rel.parts[0] == "environments" or f.name in ("collection.bru", "folder.bru"):
            continue
        try:
            text = f.read_text(errors="replace")
        except OSError:
            continue
        m = re.search(r"^meta\s*\{[^}]*?^\s*name:\s*(.+?)\s*$", text, re.M | re.S)
        out.append(Request(f, m.group(1) if m else f.stem))
    return out


def environments(col: Path) -> list[str]:
    d = col / "environments"
    return sorted(p.stem for p in d.glob("*.bru")) if d.is_dir() else []


def secret_names(env_text: str) -> list[str]:
    """Names in `vars:secret [ a, b ]` — names only."""
    m = re.search(r"^vars:secret\s*\[(.*?)\]", env_text, re.M | re.S)
    if not m:
        return []
    return [n.strip().lstrip("~") for n in re.split(r"[,\n]", m.group(1)) if n.strip()]


def saved_names(req_text: str) -> set[str]:
    """Variables a request's script saves — names only."""
    return set(re.findall(r"bru\.set(?:Env)?Var\(\s*[\"']([\w.-]+)[\"']", req_text))


def used_names(req_text: str) -> set[str]:
    return set(re.findall(r"\{\{\s*([\w.-]+)\s*\}\}", req_text))


def secret_key(col: Path, env: str, name: str) -> str:
    return f"bruno/{col.name}/{env}/{name}"


def _secret(key: str) -> str:
    """One secret from the Keychain. Its own seam: tests never reach it."""
    return keychain_secret(key)


def keychain_secret(key: str) -> str:
    from . import keychain, secrets_in
    if not keychain.enabled():
        return ""
    # His own slot first; else what he posted under that name (clientSecret ->
    # posted/client_secret), so "here is the client secret" is enough.
    return keychain.get(key) or secrets_in.posted(key.rsplit("/", 1)[-1])


def private_env(env_text: str, secrets: dict[str, str], folder: Path) -> Path:
    """The env file to run with: the secrets filled in, `vars:secret` dropped (it
    blanks a value given in `vars`), in a folder only he can read."""
    text = re.sub(r"^vars:secret\s*\[.*?\]\s*\n?", "", env_text, flags=re.M | re.S)
    lines = "".join(f"  {k}: {v}\n" for k, v in secrets.items())
    if re.search(r"^vars\s*\{\s*\n", text, re.M):
        text = re.sub(r"^vars\s*\{\s*\n", lambda m: m.group(0) + lines, text, count=1, flags=re.M)
    elif lines:
        text = "vars {\n" + lines + "}\n" + text
    path = folder / "env.bru"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    return path


def results(output: str) -> list[tuple[str, int, int]]:
    """(request, HTTP code, ms) — and nothing else of what bru printed."""
    out = []
    for line in output.splitlines():
        m = _RESULT.match(re.sub(r"\x1b\[[0-9;]*m", "", line).strip())
        if m:
            out.append((m.group("name"), int(m.group("code")), int(m.group("ms"))))
    return out


async def _bru(args: list[str], cwd: Path) -> tuple[int, str]:
    """Run bru. Its own seam, so tests never reach a real service."""
    proc = await asyncio.create_subprocess_exec(
        bru(), *args, cwd=str(cwd), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "NO_COLOR": "1", "FORCE_COLOR": "0"})
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), RUN_SECONDS)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, ""
    return proc.returncode or 0, (out or b"").decode(errors="replace")


async def run(col: Path, reqs: list[Request], env: str, *, prod_named: bool = False) -> str:
    """Run the requests, in order, in one bru run. One line per request."""
    if _PROD.search(env) and not prod_named:
        return f"Not run — “{env}” looks like prod, and I only run prod when you say prod."
    env_file = col / "environments" / f"{env}.bru"
    try:
        env_text = env_file.read_text()
    except OSError:
        return f"Not run — {col.name} has no environment “{env}”."
    names = secret_names(env_text)
    secrets = {n: _secret(secret_key(col, env, n)) for n in names}
    missing = [n for n, v in secrets.items() if not v]
    if missing:
        keys = "\n".join(f'  python -m app.keychain set "{secret_key(col, env, n)}"' for n in missing)
        return (f"Not run — {col.name} / {env} needs secrets I don't have yet: "
                f"{', '.join(missing)}. Store each once from a terminal in ~/help/asta "
                f"(it prompts; nothing is shown):\n{keys}")
    folder = Path(tempfile.mkdtemp(prefix="asta-bru-"))
    try:
        os.chmod(folder, 0o700)
        private = private_env(env_text, secrets, folder)
        args = ["run", *[str(r.path.relative_to(col)) for r in reqs], "--env-file", str(private)]
        code, output = await _bru(args, col)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    got = results(output)
    store.record_outcome("bruno", "ran" if got else "failed", subject=f"{col.name}/{env}"[:80],
                         detail="; ".join(f"{n}={c}" for n, c, _ in got)[:300]
                         or f"exit {code}, no request lines")
    if code == 124:
        return f"Not done — bru did not finish within {RUN_SECONDS}s."
    if not got:
        return (f"Not done — bru ran ({col.name} / {env}) but reported no request "
                f"(exit {code}). Open it in Bruno to see why.")
    lines = [f"{'✅' if 200 <= c < 300 else '❌'} {n} — {c} ({ms} ms)" for n, c, ms in got]
    ran = {n for n, _, _ in got}
    lines += [f"⏭ {r.name} — not run (a request before it stopped the run)"
              for r in reqs if r.name not in ran]
    return f"Bruno · {col.name} / {env}:\n" + "\n".join(lines)


# --- his words -> what to run ------------------------------------------------------

def is_ask(text: str) -> bool:
    """A line asking Asta to run something in Bruno (not just to open it)."""
    t = text or ""
    return bool(_ASK.search(t) and _DO.search(t))


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split())


def _named(text: str, name: str) -> bool:
    n = _norm(name)
    return bool(n) and f" {n} " in f" {_norm(text)} "


def understand(text: str, cols: list[Path] | None = None):
    """(collection, [requests in order], env, prod_named) — or a question for him."""
    cols = collections() if cols is None else cols
    if not cols:
        return "I can't see any Bruno collection — open one in Bruno first."
    named_col = [c for c in cols if _named(text, c.name)]
    scored = []
    for col in (named_col or cols):
        reqs = requests(col)
        hits = [r for r in reqs if _named(text, r.name)]
        envs = [e for e in environments(col) if _named(text, e)]
        scored.append((len(hits) + len(envs) + (5 if col in named_col else 0), col, reqs, hits, envs))
    scored.sort(key=lambda s: -s[0])
    score, col, reqs, hits, envs = scored[0]
    if score == 0:
        names = ", ".join(c.name for c in cols[:12])
        return f"Which collection and request? Your Bruno collections: {names}."
    targets = [r for r in hits if not _TOKEN_NAME.search(r.name)] or hits
    token = None
    if _TOKEN_WORD.search(text):
        token = next((r for r in hits if _TOKEN_NAME.search(r.name)), None)
        if token is None:
            # Not named: only a collection with ONE token request may pick it
            # (9 Dec: his Telikos has five; the first in file order was taken).
            tokens = [r for r in reqs if _TOKEN_NAME.search(r.name)]
            if not tokens:
                return f"I found no token request in {col.name} — which request gets the token?"
            if len(tokens) > 1:
                return (f"Which token request in {col.name}? "
                        f"{', '.join(r.name for r in tokens)[:600]}.")
            token = tokens[0]
    targets = [r for r in targets if r != token]
    if not targets:
        names = ", ".join(r.name for r in reqs if r != token)[:600]
        return f"Which request in {col.name} should I trigger? {names}."
    if not envs:
        return f"Which environment of {col.name}? {', '.join(environments(col)) or 'none found'}."
    env = max(envs, key=len)
    order = ([token] if token else []) + targets
    return col, order, env, bool(_PROD.search(text))


def token_gap(order: list[Request]) -> str:
    """'' when the token request saves a variable the next request uses."""
    if len(order) < 2 or not _TOKEN_NAME.search(order[0].name):
        return ""
    try:
        saved = saved_names(order[0].path.read_text(errors="replace"))
        used = set().union(*(used_names(r.path.read_text(errors="replace")) for r in order[1:]))
    except OSError:
        return ""
    if saved & used:
        return ""
    return (f"“{order[0].name}” doesn't save the token into a variable that "
            f"{', '.join(r.name for r in order[1:])} uses — add a post-response script in "
            f"Bruno, e.g. bru.setEnvVar(\"accessToken\", res.body.access_token), and use "
            f"{{{{accessToken}}}} in the other request.")


async def ask(text: str) -> str:
    """His line, run: open Bruno (he can watch it there), then run in one go."""
    from . import apps
    got = understand(text)
    if isinstance(got, str):
        return got
    col, order, env, prod_named = got
    gap = token_gap(order)
    if gap:
        return "Not run — " + gap
    if re.search(r"\bopen\b", text, re.I):
        try:
            await apps.open_app("Bruno")
        except apps.AppError:
            pass
    return await run(col, order, env, prod_named=prod_named)
