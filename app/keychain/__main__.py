"""`python -m app.keychain …` — see app/keychain/__init__.py."""

import sys

from . import _main

raise SystemExit(_main(sys.argv[1:]))
