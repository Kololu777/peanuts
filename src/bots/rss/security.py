"""Security utilities: SSRF protection, safe HTTP fetching, path guards, and text sanitization (stdlib only)."""

from __future__ import annotations

import ipaddress
import os
import posixpath
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html import unescape
from http.client import HTTPMessage
from typing import IO, Protocol, override

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

MAX_REDIRECTS = 5
DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024


class SecurityError(ValueError):
    """Raised when an untrusted URL, path, or payload violates a security boundary."""


@dataclass(frozen=True)
class HttpResponse:
    """Result of an SSRF-checked HTTP GET/POST request."""

    status: int
    body: bytes
    headers: dict[str, str]
    final_url: str
    not_modified: bool = False


def expand_env_vars(text: str) -> str:
    """Expand `${VAR_NAME}` placeholders from `os.environ`, raising ValueError if unset."""
    missing: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        val = os.environ.get(var_name)
        if val is None:
            missing.append(var_name)
            return match.group(0)
        return val

    rendered = _ENV_VAR_RE.sub(_replace, text)
    if missing:
        raise ValueError(f"Unset environment variable(s): {', '.join(sorted(set(missing)))}")
    return rendered


def validate_output_file_path(path: str) -> str:
    """Validate that a cloud watch output file is a safe relative POSIX `.json` path."""
    cleaned = path.strip()
    if not cleaned:
        raise SecurityError("output_file cannot be empty")
    if "\\" in cleaned:
        raise SecurityError(f"output_file must use POSIX '/' separators: {path!r}")
    if cleaned.startswith("/") or cleaned.startswith("~"):
        raise SecurityError(f"output_file must be a relative path: {path!r}")
    normalized = posixpath.normpath(cleaned)
    if normalized in {".", ".."} or normalized.startswith("../") or "/../" in normalized:
        raise SecurityError(f"output_file cannot traverse parent directories: {path!r}")
    parts = normalized.split("/")
    if any(part.startswith(".") for part in parts):
        raise SecurityError(f"output_file cannot target hidden files or directories: {path!r}")
    if not normalized.lower().endswith(".json"):
        raise SecurityError(f"output_file must end with '.json': {path!r}")
    return normalized


def is_safe_http_url_syntax(url: str) -> bool:
    """Return True if `url` is a syntactically valid http(s) URL with a non-empty hostname."""
    parsed = urllib.parse.urlsplit(url.strip())
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname)


def _is_disallowed_ip(ip_str: str) -> bool:
    addr = ipaddress.ip_address(ip_str)
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_http_url(url: str, *, allow_private: bool = False) -> str:
    """Validate scheme, hostname, and resolved IP addresses to prevent SSRF."""
    cleaned = url.strip()
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise SecurityError(f"Unsupported URL scheme {parsed.scheme!r}: only http/https allowed")
    host = parsed.hostname
    if not host:
        raise SecurityError(f"URL is missing a hostname: {url!r}")
    if parsed.username or parsed.password:
        raise SecurityError("URLs with embedded credentials are not allowed")

    if allow_private:
        return cleaned

    # Check literal IP first
    try:
        if _is_disallowed_ip(host):
            raise SecurityError(f"Blocked access to private/non-global IP address: {host}")
        return cleaned
    except ValueError:
        pass

    lower_host = host.lower().rstrip(".")
    if lower_host in {"localhost", "localhost.localdomain"} or lower_host.endswith(".localhost"):
        raise SecurityError(f"Blocked access to localhost host: {host!r}")

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SecurityError(f"Could not resolve hostname {host!r}: {exc}") from exc

    if not infos:
        raise SecurityError(f"Hostname {host!r} resolved to no addresses")

    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0])
        if _is_disallowed_ip(ip_str):
            raise SecurityError(f"Blocked access to private/non-global IP {ip_str} for host {host!r}")

    return cleaned


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable urllib automatic redirects so every redirect hop is SSRF-validated manually."""

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


class _Readable(Protocol):
    def read(self, amt: int = ..., /) -> bytes: ...


def _read_limited(resp: _Readable, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise SecurityError(f"Response exceeded maximum allowed size of {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def safe_http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 20.0,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    allow_private: bool = False,
    user_agent: str = "peanuts-bot-rss/0.1",
) -> HttpResponse:
    """Perform an SSRF-checked HTTP request with manual redirect validation and response size cap."""
    current_url = validate_http_url(url, allow_private=allow_private)
    req_headers: dict[str, str] = {"User-Agent": user_agent}
    if headers:
        req_headers.update(headers)

    opener = urllib.request.build_opener(_NoRedirectHandler())
    current_method = method.upper()
    current_data = data

    for _hop in range(MAX_REDIRECTS + 1):
        req = urllib.request.Request(current_url, data=current_data, headers=req_headers, method=current_method)
        try:
            with opener.open(req, timeout=timeout) as resp:
                status = int(resp.status)
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                body = _read_limited(resp, max_bytes)
                return HttpResponse(
                    status=status,
                    body=body,
                    headers=resp_headers,
                    final_url=current_url,
                    not_modified=False,
                )
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            if status == 304:
                return HttpResponse(
                    status=304,
                    body=b"",
                    headers=resp_headers,
                    final_url=current_url,
                    not_modified=True,
                )
            if status in {301, 302, 303, 307, 308}:
                location = resp_headers.get("location")
                if not location:
                    raise
                next_url = urllib.parse.urljoin(current_url, location)
                current_url = validate_http_url(next_url, allow_private=allow_private)
                if status == 303 or (status in {301, 302} and current_method == "POST"):
                    current_method = "GET"
                    current_data = None
                continue
            raise

    raise SecurityError(f"Exceeded maximum redirects ({MAX_REDIRECTS}) for URL {url!r}")


def sanitize_text(text: str | None, *, strip_html: bool = True, max_length: int = 2000) -> str:
    """Strip HTML tags, remove control characters, collapse whitespace, and clamp length."""
    if not text:
        return ""
    cleaned = text
    if strip_html:
        cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = unescape(cleaned)
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    lines = [_WHITESPACE_RE.sub(" ", line).strip() for line in cleaned.split("\n")]
    cleaned = "\n".join(lines).strip()
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned)
    if len(cleaned) > max_length:
        cleaned = cleaned[: max_length - 1].rstrip() + "…"
    return cleaned
