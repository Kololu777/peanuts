"""Allow running the cron bot via `python -m bots.cron`."""

from __future__ import annotations

import sys

from bots.cron.cli import main

if __name__ == "__main__":
    sys.exit(main())
