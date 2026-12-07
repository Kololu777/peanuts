"""Allow running the report-hook tool via `python -m hooks.report_hook`."""

from __future__ import annotations

import sys

from hooks.report_hook.cli import main

if __name__ == "__main__":
    sys.exit(main())
