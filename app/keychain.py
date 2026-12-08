"""Asta's secrets in the macOS Keychain, not in .env.

.env is a plain file: any process running as him, any backup, any stray `cat`
reads every token in it. The login Keychain is encrypted at rest and locked with
his login. So the secrets live there, under service "asta", one item per name,
and .env keeps only their names with an empty value.

At import (app/__init__.py) each secret name still empty after .env is filled
from the Keychain. The real environment and a non-empty .env value still win,
so nothing changes for a name that is not in the Keychain.

He manages them himself, from a terminal:

    python -m app.keychain set JIRA_API_TOKEN     # prompts; nothing echoed
    python -m app.keychain migrate                # moves non-empty .env secrets in
    python -m app.keychain list                   # names held, never values
    python -m app.keychain delete JIRA_API_TOKEN

Nothing here prints a value. ASTA_KEYCHAIN=0 turns the lookup off (tests, Linux).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

SERVICE = "asta"

#: Every name Asta reads that is a credential. A new token goes here too.
SECRETS = (
    "ASTA_TOKEN",
    "ASTA_TEAMS_WEBHOOK_URL",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GITHUB_PERSONAL_ACCESS_TOKEN",
    "JIRA_API_TOKEN",
    "ARM_CLIENT_SECRET",
    "ASTA_SONAR_TOKEN",
    "ASTA_GRAFANA_TOKEN",
    "ASTA_GRAFANA_TOKEN_URL",
)

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def enabled() -> bool:
    return (os.environ.get("ASTA_KEYCHAIN", "1").strip() != "0"
            and sys.platform == "darwin" and shutil.which("security") is not None)


def get(name: str) -> str:
    """The stored value, or '' when there is none."""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-a", name, "-w"],
                           capture_output=True, text=True, timeout=10)
    except Exception:                                            # noqa: BLE001
        return ""
    return r.stdout.rstrip("\n") if r.returncode == 0 else ""


def has(name: str) -> bool:
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-a", name],
                           capture_output=True, text=True, timeout=10)
    except Exception:                                            # noqa: BLE001
        return False
    return r.returncode == 0


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def put(name: str, value: str) -> bool:
    """Store `value` without it ever being on a command line (`ps` shows those):
    the command goes to `security -i` on stdin."""
    if "\n" in value or "\r" in value:
        return False
    cmd = f"add-generic-password -U -s {SERVICE} -a {name} -w {_quote(value)}\n"
    try:
        r = subprocess.run(["security", "-i"], input=cmd, capture_output=True, text=True,
                           timeout=15)
    except Exception:                                            # noqa: BLE001
        return False
    return r.returncode == 0 and get(name) == value


def delete(name: str) -> bool:
    r = subprocess.run(["security", "delete-generic-password", "-s", SERVICE, "-a", name],
                       capture_output=True, text=True, timeout=10)
    return r.returncode == 0


def fill_env(environ: dict | None = None) -> list[str]:
    """Fill each empty secret name from the Keychain. Returns the names filled."""
    env = os.environ if environ is None else environ
    if not enabled():
        return []
    filled = []
    for name in SECRETS:
        if (env.get(name) or "").strip():
            continue
        value = get(name)
        if value:
            env[name] = value
            filled.append(name)
    return filled


def _blank_in_env_file(names: list[str], path: Path) -> None:
    """Rewrite `NAME=value` as `NAME=` for each name, keeping every other line."""
    lines = path.read_text().splitlines(keepends=True)
    out = []
    for line in lines:
        key = line.split("=", 1)[0].strip().removeprefix("export ").strip()
        if "=" in line and key in names:
            out.append(f"{line.split('=', 1)[0]}=\n")
        else:
            out.append(line)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.writelines(out)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def migrate(path: Path = ENV_FILE) -> tuple[list[str], list[str]]:
    """Move every non-empty secret in .env into the Keychain, then blank it there.
    Returns (moved, failed) — names only. A name is blanked only once the
    Keychain gives back exactly the same value."""
    from dotenv import dotenv_values
    values = dotenv_values(path)
    moved, failed = [], []
    for name in SECRETS:
        value = (values.get(name) or "").strip()
        if not value:
            continue
        (moved if put(name, value) else failed).append(name)
    if moved:
        _blank_in_env_file(moved, path)
    return moved, failed


def _main(argv: list[str]) -> int:
    if sys.platform != "darwin" or shutil.which("security") is None:
        print("the macOS Keychain is not available here")
        return 2
    cmd, *rest = argv or ["list"]
    if cmd == "list":
        for name in SECRETS:
            print(f"{name:32} {'in Keychain' if has(name) else '-'}")
        return 0
    if cmd == "migrate":
        moved, failed = migrate()
        print("moved to Keychain and blanked in .env:", ", ".join(moved) or "nothing")
        if failed:
            print("NOT moved (left in .env):", ", ".join(failed))
        return 1 if failed else 0
    if cmd in ("set", "delete") and len(rest) == 1:
        name = rest[0]
        if name not in SECRETS:
            print(f"{name} is not a known secret; add it to app/keychain.SECRETS first")
            return 2
        if cmd == "delete":
            print("deleted" if delete(name) else "not found")
            return 0
        # `security` prompts for the value itself (twice); nothing is echoed.
        return subprocess.run(["security", "add-generic-password", "-U", "-s", SERVICE,
                               "-a", name, "-w"]).returncode
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
