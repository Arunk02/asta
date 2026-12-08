"""What Asta did outside this machine, written down where it cannot be rewritten.

Two things, both his security plan's P8:

  · An append-only log of every outward act: a Teams send or voice note, a post
    to his channel, a Jira comment or transition, a staged operation he said yes
    to, and a task's git push or GitHub write (through app/shims). One JSON line
    per act under data/audit/, a file per month, readable only by him. It says
    WHAT went WHERE and whether it landed, never the words: a length and a short
    hash, so a line can be matched to a message without the log holding it.
  · A weekly pip-audit of the environment Asta runs in. A known vulnerability
    goes to his Asta chat; a clean week stays quiet.

Writing a line never raises: a full disk must not stop a send he asked for.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import inspect
import json
import os
import sys
import time
from pathlib import Path

from . import store

#: The shims read this to find the log (app/task_fence.env sets it).
ENV_KEY = "ASTA_AUDIT_LOG"
PIP_AUDIT_KEY = "pip_audit_last"
WEEK = 7 * 86400


def directory() -> Path:
    # Beside the database, so a test's isolated DB_PATH gets an isolated log too.
    return Path(store.DB_PATH).parent / "audit"


def path(now: float | None = None) -> Path:
    return directory() / time.strftime("outward-%Y-%m.jsonl", time.localtime(now))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def record(act: str, target: str = "", *, ok: bool = True, text: str = "",
           via: str = "", detail: str = "") -> None:
    """Append one outward act. Never raises."""
    line = {"ts": round(time.time(), 3), "act": act, "target": (target or "")[:120],
            "ok": bool(ok)}
    if via:
        line["via"] = via
    if text:
        line["chars"] = len(text)
        line["sha"] = _digest(text)
    if detail:
        line["detail"] = detail[:160]
    with contextlib.suppress(Exception):
        d = directory()
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(line, ensure_ascii=False) + "\n").encode())
        finally:
            os.close(fd)


def read(limit: int = 200) -> list[dict]:
    """The newest `limit` lines across months, oldest first."""
    out: list[dict] = []
    for f in sorted(directory().glob("outward-*.jsonl"), reverse=True):
        with contextlib.suppress(OSError):
            rows = f.read_text().splitlines()
            for raw in reversed(rows):
                with contextlib.suppress(ValueError):
                    out.append(json.loads(raw))
                if len(out) >= limit:
                    return out[::-1]
    return out[::-1]


def outward(act: str, target: str = "", text: str = ""):
    """Decorate an async outward call: one line per call, landed or not.

    `target` / `text` name the call's parameters holding where it went and what
    was said (only its length and hash are kept). A call that returns False is
    recorded as not landed; one that raises is recorded with the error's type
    and the error goes on up unchanged."""
    def wrap(fn):
        sig = inspect.signature(fn)

        def _args(a, kw) -> tuple[str, str]:
            try:
                got = sig.bind_partial(*a, **kw).arguments
            except TypeError:
                return "", ""
            return (str(got.get(target, "") or "") if target else "",
                    str(got.get(text, "") or "") if text else "")

        @functools.wraps(fn)
        async def inner(*a, **kw):
            where, said = _args(a, kw)
            try:
                out = await fn(*a, **kw)
            except BaseException as e:
                record(act, where, ok=False, text=said, detail=type(e).__name__)
                raise
            record(act, where, ok=out is not False, text=said)
            return out
        return inner
    return wrap


# ── weekly pip-audit ─────────────────────────────────────────────────────────

async def pip_audit() -> list[dict] | None:
    """Known vulnerabilities in the running environment: [{name, version, id,
    fix}], [] when clean, None when pip-audit could not run."""
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "pip_audit", "-l", "--progress-spinner", "off",
            "--format", "json", stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=600)
    except Exception:                                            # noqa: BLE001
        return None
    return parse(out.decode())


def parse(raw: str) -> list[dict] | None:
    """pip-audit's JSON report as [{name, version, id, fix}]; None if unreadable."""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return None
    deps = data.get("dependencies") if isinstance(data, dict) else None
    if deps is None:
        return None
    found = []
    for d in deps:
        for v in d.get("vulns") or []:
            found.append({"name": d.get("name", "?"), "version": d.get("version", "?"),
                          "id": v.get("id", "?"),
                          "fix": ", ".join(v.get("fix_versions") or []) or "none yet"})
    return found


def render(found: list[dict]) -> str:
    lines = [f"Weekly pip-audit: {len(found)} known "
             f"{'vulnerability' if len(found) == 1 else 'vulnerabilities'} in Asta's packages."]
    lines += [f"- {f['name']} {f['version']} — {f['id']} (fixed in {f['fix']})"
              for f in found[:15]]
    if len(found) > 15:
        lines.append(f"- and {len(found) - 15} more")
    lines.append("Raise the floors in pyproject.toml and reinstall.")
    return "\n".join(lines)


async def check_once(now: float | None = None) -> list[dict] | None:
    """Run pip-audit if a week has passed since the last run, and tell him what
    it found. None when it was not due or could not run."""
    from . import notify
    now = time.time() if now is None else now
    if now - float(store.kv_get(PIP_AUDIT_KEY) or 0) < WEEK:
        return None
    store.kv_set(PIP_AUDIT_KEY, str(now))
    found = await pip_audit()
    if found is None:
        store.record_outcome("audit", "pip-audit could not run",
                             detail="install it: pip install -e '.[audit]'")
        return None
    store.record_outcome("audit", "pip-audit", detail=f"{len(found)} known vulnerabilities")
    if found:
        await notify.notify(render(found), "warning", source="pip_audit", key="pip_audit")
    return found


async def pip_audit_loop() -> None:
    from . import wake
    await wake.sleep(900)            # let startup settle
    while True:
        with contextlib.suppress(Exception):
            await check_once()
        await wake.sleep(3600)
