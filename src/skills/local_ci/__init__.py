"""Standalone hardened local / self-hosted CI runner skill (`peanuts-skill-local-ci`).

Zero external dependencies: Python 3.11+ standard library only. Supports isolated Docker
containers (default), VM/SSH runners (Lima / GCP), independent GitHub PR verification,
and optional GitHub Commit Status reporting.
"""

from __future__ import annotations

__version__ = "0.1.0"
