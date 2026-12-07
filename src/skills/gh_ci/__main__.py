"""Module entrypoint for `python3 -m skills.gh_ci`."""

from __future__ import annotations

from skills.gh_ci.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
