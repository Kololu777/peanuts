"""Module entrypoint for `python -m hooks.artifacts_hook`."""

from __future__ import annotations

import sys

from hooks.artifacts_hook.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
