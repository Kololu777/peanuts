"""Allow running the report-skill tool via `python -m skills.report_skill`."""

from __future__ import annotations

import sys

from skills.report_skill.cli import main

if __name__ == "__main__":
    sys.exit(main())
