"""Module entrypoint for `python3 -m bots.pgit`."""

from __future__ import annotations

from bots.pgit.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
