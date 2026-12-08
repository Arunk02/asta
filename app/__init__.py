"""Asta.

.env is loaded here, at package import, rather than in the server entry point.
Every entry point needs it — the server, `python -m app.workspace`,
`python -m app.memory consolidate`, `python -m app.token_audit` — and when only
main.py loaded it, a CLI silently ran with different configuration than the
server. That surfaced as a workspace resolving to a weaker provider from the
command line than it did in the UI.
"""

import os
from pathlib import Path

from dotenv import dotenv_values

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def load_env(path: Path = ENV_FILE, environ=None) -> None:
    """Fill the environment from .env. The real environment wins.

    An empty value (`NAME=`) means "use the default", as .env.example says of
    every blank line. Loaded as an empty string it beat the default instead:
    `ASTA_LMS_CLI=` made the lms path "", so the local model was never once
    reloaded with a context Asta's prompt fits in (12 Sep to 9 Dec)."""
    env = os.environ if environ is None else environ
    for name, value in dotenv_values(path).items():
        if name in env or value is None or not value.strip():
            continue
        env[name] = value


load_env()

# Secrets live in the macOS Keychain; a name still empty is filled from there
# (app/keychain/).
from . import keychain as _keychain  # noqa: E402

_keychain.fill_env()
