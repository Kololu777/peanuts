"""Terminal/Markdown sanitization, secret redaction, and bounded stderr/stdout excerpt helpers (stdlib only)."""

from __future__ import annotations

import re

# Strip ANSI CSI, OSC, and 2-byte ESC sequences.
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
# Strip C0/C1 control chars (except \r/\n/\t handled separately) and Unicode bidirectional override chars.
_CONTROL_AND_BIDI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_BACKTICK_RUN_RE = re.compile(r"`+")

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]{16,}=*"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(x-access-token:)[^\s@\"']+"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
)

_MAX_DETAIL_CHARS = 500


def sanitize_text(text: str) -> str:
    """Strip terminal escape sequences, C0/C1/bidi control chars, and collapse whitespace to a single line."""
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = _CONTROL_AND_BIDI_RE.sub("", cleaned)
    return " ".join(cleaned.replace("\r", "\n").replace("\t", " ").splitlines()).strip()


def sanitize_multiline(text: str) -> str:
    """Strip terminal escape sequences and control/bidi chars while preserving newlines for tracebacks."""
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = _CONTROL_AND_BIDI_RE.sub("", cleaned)
    return "\n".join(line.rstrip() for line in cleaned.replace("\r", "\n").splitlines()).strip()


def md_code_span(text: str) -> str:
    """Safely wrap arbitrary sanitized text in a Markdown inline code span inside a table cell."""
    sanitized = sanitize_text(text).replace("|", "\\|")
    runs = [len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(sanitized)]
    fence = "`" * (max(runs, default=0) + 1)
    if sanitized.startswith("`") or sanitized.endswith("`"):
        return f"{fence} {sanitized} {fence}"
    return f"{fence}{sanitized}{fence}"


def escape_md_cell(text: str) -> str:
    """Escape sanitized text for safe placement inside a Markdown table cell."""
    sanitized = sanitize_text(text)
    return sanitized.replace("\\", "\\\\").replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")


def redact_secrets(text: str) -> str:
    """Redact common credential tokens, API keys, JWTs, and private key headers from diagnostic output."""
    redacted = text
    for pattern, repl in _SECRET_PATTERNS:
        redacted = pattern.sub(repl, redacted)
    return redacted


def tail_detail(stderr: str, stdout: str, fallback: str, *, max_chars: int = _MAX_DETAIL_CHARS) -> str:
    """Return a secret-redacted trailing excerpt from stderr/stdout prefixed by `fallback`."""
    text = stderr.strip() or stdout.strip()
    if not text:
        return fallback
    text = redact_secrets(text)
    if len(text) > max_chars:
        return f"{fallback}: ...{text[-max_chars:]}"
    return f"{fallback}: {text}"
