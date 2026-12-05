"""Allow running the report-skill tool via `python -m tools.report_skill`."""

from __future__ import annotations

import sys

from tools.report_skill.cli import main

if __name__ == "__main__":
    sys.exit(main())
