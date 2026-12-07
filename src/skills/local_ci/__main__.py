"""Module entrypoint for `python3 -m skills.local_ci`."""

from __future__ import annotations

from skills.local_ci.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
