"""Smoke tests for the peanuts2 package scaffold."""

from __future__ import annotations

from peanuts2 import __version__


def test_peanuts2_package_imports() -> None:
    assert __version__ == "0.1.0"
