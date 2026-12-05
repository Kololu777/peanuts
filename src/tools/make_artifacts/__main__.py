"""Allow running the make-artifacts tool via `python -m tools.make_artifacts`."""

from __future__ import annotations

import sys

from tools.make_artifacts.cli import main

if __name__ == "__main__":
    sys.exit(main())
