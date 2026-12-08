"""python -m app.workworld run|baseline|twin|day|replays|benchmark — see runner.main."""

from __future__ import annotations

import sys

# .env is already loaded by the package (app/__init__.load_env).
from .runner import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
