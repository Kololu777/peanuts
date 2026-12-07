"""Standalone GitHub PR CI status & failure-log inspector skill (`peanuts-skill-gh-ci`).

Zero external dependencies: relies only on Python 3.11+ standard library, the `gh` CLI,
and (optionally) the Buildkite REST API when `BUILDKITE_API_TOKEN` is configured.
"""

from __future__ import annotations

__version__ = "0.1.0"
