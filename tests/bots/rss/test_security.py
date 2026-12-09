"""Tests for security guards (SSRF, output_file path safety, sanitization, env expansion)."""

from __future__ import annotations

import pytest

from bots.rss.security import (
    SecurityError,
    expand_env_vars,
    sanitize_text,
    validate_http_url,
    validate_output_file_path,
)


def test_validate_http_url_blocks_schemes_and_private_ips() -> None:
    with pytest.raises(SecurityError, match="Unsupported URL scheme"):
        validate_http_url("file:///etc/passwd")

    with pytest.raises(SecurityError, match="Unsupported URL scheme"):
        validate_http_url("javascript:alert(1)")

    for blocked in (
        "http://127.0.0.1/feed.xml",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.5/feed",
        "http://localhost:8080/feed",
        "http://[::1]/feed",
    ):
        with pytest.raises(SecurityError):
            validate_http_url(blocked, allow_private=False)

    # Explicit opt-in allows private/loopback addresses (for local servers / tests)
    assert validate_http_url("http://127.0.0.1:8080/feed", allow_private=True) == "http://127.0.0.1:8080/feed"


def test_validate_http_url_blocks_embedded_credentials() -> None:
    with pytest.raises(SecurityError, match="embedded credentials"):
        validate_http_url("https://user:pass@example.com/feed.xml", allow_private=True)


def test_validate_output_file_path_prevents_traversal_and_hidden_paths() -> None:
    assert validate_output_file_path("feeds/ai-news.json") == "feeds/ai-news.json"
    assert validate_output_file_path("nested/dir/watch.json") == "nested/dir/watch.json"

    for bad in (
        "",
        "/etc/passwd.json",
        "../secrets.json",
        "feeds/../../escape.json",
        ".github/workflows/pwn.json",
        "feeds/.hidden.json",
        "feeds/script.py",
        r"feeds\windows.json",
    ):
        with pytest.raises(SecurityError):
            validate_output_file_path(bad)


def test_sanitize_text_strips_html_and_control_chars() -> None:
    raw = "<p>Hello <b>World</b> &amp; friends!\x00\x07</p>\r\n\r\n\r\n<script>alert(1)</script>"
    cleaned = sanitize_text(raw, max_length=200)
    assert "<p>" not in cleaned
    assert "<b>" not in cleaned
    assert "\x00" not in cleaned
    assert "Hello World & friends!" in cleaned

    clamped = sanitize_text("a" * 50, max_length=10)
    assert len(clamped) == 10
    assert clamped.endswith("…")


def test_expand_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_RSS_TOKEN", "secret-123")
    assert expand_env_vars("Bearer ${TEST_RSS_TOKEN}") == "Bearer secret-123"
    with pytest.raises(ValueError, match="UNSET_RSS_VAR"):
        expand_env_vars("${UNSET_RSS_VAR}")
