"""Shared CLI option parsing, SIGTERM handling, language normalization, and JSON deserialization helpers."""

from __future__ import annotations

import signal
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from types import FrameType
from typing import Any

DEFAULT_LANG_ALIASES: dict[str, str] = {
    "python": "py",
    "py3": "py",
    "typescript": "ts",
    "tsx": "ts",
    "javascript": "js",
    "jsx": "js",
    "rust": "rs",
    "yml": "yaml",
    "actions": "gha",
    "github-actions": "gha",
    "bash": "sh",
    "shell": "sh",
    "dockerfile": "docker",
    "markdown": "md",
}


def split_csv_args(values: Sequence[str]) -> list[str]:
    """Flatten repeatable and comma-separated CLI option values into a clean list."""
    result: list[str] = []
    for item in values:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned:
                result.append(cleaned)
    return result


def _sigterm_to_keyboard_interrupt(_signum: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt("terminated by SIGTERM")


@contextmanager
def sigterm_guard() -> Generator[None]:
    """Translate SIGTERM into KeyboardInterrupt on the main thread and restore the previous handler."""
    prev_sigterm = None
    installed_sigterm = False
    try:
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _sigterm_to_keyboard_interrupt)
        installed_sigterm = True
    except (ValueError, OSError):
        # Not on main thread or platform without SIGTERM
        pass
    try:
        yield
    finally:
        if installed_sigterm and prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, OSError):
                pass


def normalize_lang(lang: str, aliases: Mapping[str, str] = DEFAULT_LANG_ALIASES) -> str:
    """Normalize a language / tag string using lowercase + canonical aliases."""
    cleaned = lang.strip().lower()
    return aliases.get(cleaned, cleaned)


def req_int(value: Any, field_name: str, *, error_cls: type[Exception]) -> int:
    """Validate that `value` is a strict int (rejecting bool)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise error_cls(f"Field {field_name!r} must be an integer")
    return value


def opt_int(value: Any, field_name: str, *, error_cls: type[Exception]) -> int | None:
    """Validate that `value` is None or a strict int (rejecting bool)."""
    if value is None:
        return None
    return req_int(value, field_name, error_cls=error_cls)


def req_bool(value: Any, field_name: str, *, error_cls: type[Exception]) -> bool:
    """Validate that `value` is a boolean."""
    if not isinstance(value, bool):
        raise error_cls(f"Field {field_name!r} must be a boolean")
    return value


def str_tuple(value: Any, field_name: str, *, error_cls: type[Exception]) -> tuple[str, ...]:
    """Validate that `value` is a list of strings and return it as a tuple."""
    if not isinstance(value, list):
        raise error_cls(f"Field {field_name!r} must be a list of strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise error_cls(f"Field {field_name!r} must be a list of strings")
        result.append(item)
    return tuple(result)
