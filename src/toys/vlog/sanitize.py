"""Secret redaction, path anonymization, and safe HTML-embedded JSON serialization (stdlib only)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]{16,}=*"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(x-access-token:)[^\s@\"']+"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (
        re.compile(r"(?i)\b([A-Z0-9_]*(?:SECRET|TOKEN|PASSWORD|API_KEY)[A-Z0-9_]*)\s*=\s*['\"]?([^\s'\"`]{8,})['\"]?"),
        r"\1=[REDACTED]",
    ),
)

_HOME_PATH_RE = re.compile(r"(/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+)")


def clean_text(text: str, *, redact: bool = True, max_chars: int = 1800) -> str:
    """Strip ANSI/control chars, optionally redact secrets and home usernames, and bound length."""
    if not text:
        return ""
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = _CONTROL_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    if redact:
        cleaned = redact_sensitive(cleaned)
    cleaned = cleaned.strip()
    if len(cleaned) > max_chars:
        half = max_chars - 32
        cleaned = f"{cleaned[:half]}\n... [truncated {len(cleaned) - half} chars]"
    return cleaned


def redact_sensitive(text: str) -> str:
    """Mask common credentials, tokens, and local home directory usernames."""
    out = text
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    home = str(Path.home())
    if home and len(home) > 1:
        out = out.replace(home, "~")
    out = _HOME_PATH_RE.sub("~", out)
    user = os.environ.get("USER") or os.environ.get("USERNAME")
    if user and len(user) >= 4:
        out = out.replace(f"/{user}/", "/~/")
    return out


def shorten_path(raw: str, *, redact: bool = True) -> str:
    """Return a concise human-readable path for HUD badges."""
    cleaned = clean_text(raw, redact=redact, max_chars=240).replace("\\", "/")
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) <= 3:
        return cleaned
    return ".../" + "/".join(parts[-3:])


def json_for_html_script(data: object) -> str:
    """Serialize JSON safely for embedding inside an inline HTML <script> tag."""
    raw = json.dumps(data, ensure_ascii=False)
    # Prevent </script>, <!--, and U+2028/U+2029 JS line-separator breakouts.
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
