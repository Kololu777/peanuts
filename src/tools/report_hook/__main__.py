"""Allow running the report-hook tool via `python -m tools.report_hook`."""

from __future__ import annotations

import sys

from tools.report_hook.cli import main

if __name__ == "__main__":
    sys.exit(main())
