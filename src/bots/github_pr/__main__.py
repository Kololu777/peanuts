"""Allow running the GitHub PR subscriber bot via `python -m bots.github_pr`."""

from __future__ import annotations

import sys

from bots.github_pr.cli import main

if __name__ == "__main__":
    sys.exit(main())
