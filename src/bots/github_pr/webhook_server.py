"""Async stdlib HTTP/1.1 webhook receiver server for the GitHub PR subscriber bot."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import urllib.parse
from http import HTTPStatus

from bots.github_pr.config import ServerConfig
from bots.github_pr.events import verify_github_signature
from bots.github_pr.outputs import expand_env_vars
from bots.github_pr.runner import GitHubPRBot

_HEADER_READ_TIMEOUT = 15.0
_BODY_READ_TIMEOUT = 30.0
_TOTAL_REQUEST_TIMEOUT = 45.0
_RESPONSE_WRITE_TIMEOUT = 2.0
_MAX_HEADER_BYTES = 65_536
_MAX_CHUNKS = 4_096
_MAX_TRAILER_BYTES = 16_384
_MAX_DELIVERY_ID_LEN = 128
_STRICT_UINT_RE = re.compile(r"^[0-9]+$")
_STRICT_HEX_CHUNK_RE = re.compile(r"^[0-9a-fA-F]{1,8}$")
_SYNTACTIC_SIG_RE = re.compile(r"^sha256=[0-9a-fA-F]{64}$")
_VALID_DELIVERY_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_NO_DUP_HEADERS = frozenset(
    {"content-length", "transfer-encoding", "x-github-event", "x-github-delivery", "x-hub-signature-256"}
)
_REQUIRED_EVENT_KEYS: dict[str, tuple[str, ...]] = {
    "pull_request": ("pull_request",),
    "pull_request_review": ("pull_request", "review"),
    "pull_request_review_comment": ("pull_request", "comment"),
    "issue_comment": ("issue", "comment"),
    "check_run": ("check_run",),
    "check_suite": ("check_suite",),
    "status": ("sha", "context"),
}
# F-13: Disallow top-level keys belonging to narrower sub-events so an attacker/proxy cannot
# swap `X-GitHub-Event: pull_request_review_comment` -> `pull_request` on a signed body to
# launder `comment.author_association=NONE` into `pull_request.author_association=OWNER`!
_FORBIDDEN_EVENT_KEYS: dict[str, tuple[str, ...]] = {
    "pull_request": ("review", "comment"),
    "pull_request_review": ("comment",),
    "pull_request_review_comment": ("review",),
    "issue_comment": ("pull_request", "review"),
}


class _HTTPParseError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


async def _read_chunked_body(reader: asyncio.StreamReader, *, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    chunk_count = 0
    while True:
        try:
            size_line = await asyncio.wait_for(reader.readline(), timeout=_BODY_READ_TIMEOUT)
        except ValueError as exc:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Chunk header line too long") from exc
        if not size_line:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Unexpected EOF in chunked body")
        if len(size_line) > 256:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Chunk header line too long")
        try:
            size_str = size_line.decode("ascii", errors="strict").split(";", 1)[0].strip()
            if not _STRICT_HEX_CHUNK_RE.match(size_str):
                raise ValueError("non-hex chunk size")
            chunk_size = int(size_str, 16)
        except (UnicodeDecodeError, ValueError) as exc:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Invalid chunk size") from exc
        if chunk_size < 0:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Negative chunk size")
        if chunk_size == 0:
            # Consume trailing headers/CRLF after final 0-size chunk with a strict byte bound
            trailer_bytes = 0
            while True:
                try:
                    trailer = await asyncio.wait_for(reader.readline(), timeout=_BODY_READ_TIMEOUT)
                except ValueError as exc:
                    raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Trailer line too long") from exc
                if trailer in (b"\r\n", b"\n", b""):
                    break
                trailer_bytes += len(trailer)
                if trailer_bytes > _MAX_TRAILER_BYTES:
                    raise _HTTPParseError(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, "Chunk trailers too large")
            break
        chunk_count += 1
        if chunk_count > _MAX_CHUNKS:
            raise _HTTPParseError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Too many chunks in request body")
        total += chunk_size
        if total > max_bytes:
            raise _HTTPParseError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Payload exceeds max_body_bytes")
        try:
            data = await asyncio.wait_for(reader.readexactly(chunk_size), timeout=_BODY_READ_TIMEOUT)
            crlf = await asyncio.wait_for(reader.readexactly(2), timeout=_BODY_READ_TIMEOUT)
        except asyncio.IncompleteReadError as exc:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Incomplete chunked body") from exc
        if crlf != b"\r\n":
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Invalid chunk terminator")
        chunks.append(data)
    return b"".join(chunks)


async def _read_http_request(
    reader: asyncio.StreamReader,
    *,
    max_body_bytes: int,
    require_sig_for_post_path: str | None = None,
    allowed_post_path: str | None = None,
    allowed_health_path: str | None = None,
) -> tuple[str, str, dict[str, str], bytes]:
    raw_headers = bytearray()
    while True:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=_HEADER_READ_TIMEOUT)
        except ValueError as exc:
            raise _HTTPParseError(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, "Header line too long") from exc
        if not line:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Empty request")
        raw_headers.extend(line)
        if len(raw_headers) > _MAX_HEADER_BYTES:
            raise _HTTPParseError(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, "Headers too large")
        if line in (b"\r\n", b"\n"):
            break

    # Split strictly on LF (after removing trailing CR) instead of `str.splitlines()`,
    # which treats `\x85`, `\x0b`, `\x0c` as line breaks and can enable header smuggling.
    raw_text = raw_headers.decode("iso-8859-1")
    header_lines = [ln[:-1] if ln.endswith("\r") else ln for ln in raw_text.split("\n")]
    if not header_lines or not header_lines[0].strip():
        raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Missing request line")

    parts = header_lines[0].split(" ")
    if len(parts) < 2:
        raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Malformed request line")
    method = parts[0].upper()
    target = parts[1]

    headers: dict[str, str] = {}
    for raw_line in header_lines[1:]:
        if not raw_line:
            continue
        if ":" not in raw_line:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Malformed header line")
        key, value = raw_line.split(":", 1)
        lower_key = key.strip().lower()
        val_clean = value.strip()
        if lower_key in _NO_DUP_HEADERS and lower_key in headers:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, f"Duplicate {lower_key} header")
        headers[lower_key] = val_clean

    try:
        req_path = urllib.parse.urlsplit(target).path
    except ValueError as exc:
        raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Malformed request target") from exc

    # LOW-01: Reject unknown paths / unsupported HTTP methods BEFORE reading request body bytes!
    if allowed_health_path is not None and req_path == allowed_health_path:
        if method != "GET":
            raise _HTTPParseError(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed")
        return method, target, headers, b""
    if allowed_post_path is not None:
        if req_path != allowed_post_path:
            raise _HTTPParseError(HTTPStatus.NOT_FOUND, "Not found")
        if method != "POST":
            raise _HTTPParseError(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed")

    has_te = "transfer-encoding" in headers
    has_cl = "content-length" in headers
    if has_te and has_cl:
        raise _HTTPParseError(
            HTTPStatus.BAD_REQUEST,
            "Request must not include both Transfer-Encoding and Content-Length",
        )

    content_length = 0
    if has_cl:
        raw_length = headers["content-length"]
        if len(raw_length) > 10 or not _STRICT_UINT_RE.match(raw_length):
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length")
        content_length = int(raw_length)
        if content_length > max_body_bytes:
            raise _HTTPParseError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Payload exceeds max_body_bytes")

    # F-12: When `[server].secret` is active, reject unauthenticated `POST /webhook` requests
    # BEFORE reading/buffering up to 5 MiB of request body over 30s!
    if require_sig_for_post_path is not None and method == "POST" and req_path == require_sig_for_post_path:
        sig_hdr = headers.get("x-hub-signature-256", "")
        if not _SYNTACTIC_SIG_RE.match(sig_hdr):
            raise _HTTPParseError(HTTPStatus.UNAUTHORIZED, "Missing or invalid X-Hub-Signature-256")

    if has_te:
        te_tokens = [tok.strip().lower() for tok in headers["transfer-encoding"].split(",") if tok.strip()]
        if te_tokens != ["chunked"]:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Unsupported Transfer-Encoding")
        body = await _read_chunked_body(reader, max_bytes=max_body_bytes)
        return method, target, headers, body

    if not has_cl or content_length == 0:
        return method, target, headers, b""

    try:
        body = await asyncio.wait_for(reader.readexactly(content_length), timeout=_BODY_READ_TIMEOUT)
    except asyncio.IncompleteReadError as exc:
        raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Incomplete request body") from exc
    return method, target, headers, body


def _parse_webhook_payload(raw_body: bytes, content_type: str) -> dict[str, object]:
    media_type = content_type.split(";", 1)[0].strip().lower()
    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Request body must be valid UTF-8") from exc

    if media_type == "application/x-www-form-urlencoded":
        form = urllib.parse.parse_qs(text, keep_blank_values=True)
        payload_list = form.get("payload")
        if not payload_list or not payload_list[0]:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Missing 'payload' form field")
        json_text = payload_list[0]
    else:
        json_text = text

    try:
        parsed = json.loads(json_text)
    except (json.JSONDecodeError, RecursionError) as exc:
        msg = exc.msg if isinstance(exc, json.JSONDecodeError) else "deeply nested JSON"
        raise _HTTPParseError(HTTPStatus.BAD_REQUEST, f"Invalid JSON payload: {msg}") from exc
    if not isinstance(parsed, dict):
        raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "JSON payload must be an object")
    return {str(k): v for k, v in parsed.items()}


async def _write_json_response(
    writer: asyncio.StreamWriter,
    status: HTTPStatus,
    payload: dict[str, object],
) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8", errors="replace")
    head = (
        f"HTTP/1.1 {status.value} {status.phrase}\r\n"
        f"Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii")
    writer.write(head + body)
    await writer.drain()


class WebhookServer:
    """Built-in asyncio HTTP/1.1 server receiving GitHub webhook deliveries."""

    def __init__(
        self,
        config: ServerConfig,
        bot: GitHubPRBot,
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.bot = bot
        self._logger = logger or logging.getLogger("bots.github_pr.server")
        self._server: asyncio.Server | None = None
        self._conn_sem = asyncio.Semaphore(config.max_concurrent_connections)
        self.bound_port: int = config.port

    def _resolve_secret(self) -> str | None:
        if self.config.secret is None:
            return None
        resolved = expand_env_vars(self.config.secret)
        if not resolved.strip():
            raise ValueError("Expanded [server].secret must not be empty or whitespace")
        return resolved

    async def start(self) -> None:
        """Validate secret upfront and start listening for incoming GitHub webhook HTTP requests."""
        # Fail fast on startup if [server].secret references an unset or empty environment variable.
        self._resolve_secret()

        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.config.host,
            port=self.config.port,
        )
        sockets = self._server.sockets
        if sockets:
            sockname = sockets[0].getsockname()
            if isinstance(sockname, tuple) and len(sockname) >= 2 and isinstance(sockname[1], int):
                self.bound_port = sockname[1]
        self._logger.info(
            "Webhook HTTP server listening on http://%s:%d%s (health=%s, signature=%s)",
            self.config.host,
            self.bound_port,
            self.config.path,
            self.config.health_path,
            "enabled" if self.config.secret else "disabled",
        )

    async def stop(self) -> None:
        """Stop accepting new connections and close the listening socket."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            self._logger.info("Webhook HTTP server stopped.")

    async def _safe_write(self, writer: asyncio.StreamWriter, status: HTTPStatus, payload: dict[str, object]) -> None:
        try:
            await asyncio.wait_for(_write_json_response(writer, status, payload), timeout=_RESPONSE_WRITE_TIMEOUT)
        except (TimeoutError, ConnectionResetError, BrokenPipeError, OSError):
            return

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._conn_sem.locked():
            await self._safe_write(writer, HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Too many concurrent connections"})
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            return

        async with self._conn_sem:
            try:
                try:
                    secret = self._resolve_secret()
                except ValueError as exc:
                    self._logger.error("Webhook secret configuration error: %s", exc)
                    secret = ""

                try:
                    method, target, headers, raw_body = await asyncio.wait_for(
                        _read_http_request(
                            reader,
                            max_body_bytes=self.config.max_body_bytes,
                            require_sig_for_post_path=self.config.path
                            if self.config.secret is not None and secret
                            else None,
                            allowed_post_path=self.config.path,
                            allowed_health_path=self.config.health_path,
                        ),
                        timeout=_TOTAL_REQUEST_TIMEOUT,
                    )
                except TimeoutError:
                    await self._safe_write(writer, HTTPStatus.REQUEST_TIMEOUT, {"error": "Request timed out"})
                    return
                except (ConnectionResetError, BrokenPipeError, OSError):
                    return
                except _HTTPParseError as exc:
                    await self._safe_write(writer, exc.status, {"error": exc.message})
                    return

                try:
                    path = urllib.parse.urlsplit(target).path
                except ValueError:
                    await self._safe_write(writer, HTTPStatus.BAD_REQUEST, {"error": "Malformed request target"})
                    return

                if path == self.config.health_path:
                    if method != "GET":
                        await self._safe_write(writer, HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"})
                        return
                    await self._safe_write(writer, HTTPStatus.OK, {"status": "ok"})
                    return

                if path != self.config.path:
                    await self._safe_write(writer, HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return

                if method != "POST":
                    await self._safe_write(writer, HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"})
                    return

                if self.config.secret is not None and not secret:
                    await self._safe_write(
                        writer,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "Webhook secret environment variable is not set or empty"},
                    )
                    return

                if secret is not None:
                    sig = headers.get("x-hub-signature-256")
                    if not verify_github_signature(secret, raw_body, sig):
                        self._logger.warning("Rejected webhook with missing/invalid X-Hub-Signature-256")
                        await self._safe_write(writer, HTTPStatus.UNAUTHORIZED, {"error": "Invalid signature"})
                        return

                github_event = headers.get("x-github-event", "").strip().lower()
                if not github_event:
                    await self._safe_write(writer, HTTPStatus.BAD_REQUEST, {"error": "Missing X-GitHub-Event header"})
                    return

                delivery_id = headers.get("x-github-delivery")
                if delivery_id is not None:
                    delivery_id = delivery_id.strip()
                    if not delivery_id or not _VALID_DELIVERY_ID_RE.match(delivery_id):
                        await self._safe_write(
                            writer,
                            HTTPStatus.BAD_REQUEST,
                            {"error": "Invalid X-GitHub-Delivery header (expected 1-128 safe ASCII chars)"},
                        )
                        return
                elif secret is not None and github_event != "ping":
                    await self._safe_write(
                        writer,
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Missing X-GitHub-Delivery header"},
                    )
                    return

                try:
                    payload = _parse_webhook_payload(raw_body, headers.get("content-type", "application/json"))
                except _HTTPParseError as exc:
                    await self._safe_write(writer, exc.status, {"error": exc.message})
                    return

                # GITHUB_PR-03 + F-13: Verify X-GitHub-Event matches BOTH required and forbidden top-level keys!
                req_keys = _REQUIRED_EVENT_KEYS.get(github_event)
                forb_keys = _FORBIDDEN_EVENT_KEYS.get(github_event, ())
                if (req_keys and not all(k in payload for k in req_keys)) or any(k in payload for k in forb_keys):
                    await self._safe_write(
                        writer,
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"Payload does not match X-GitHub-Event={github_event!r}"},
                    )
                    return

                # Bind deduplication to the signed body digest too so swapping/stripping unsigned
                # X-GitHub-Delivery cannot replay the same signed webhook payload.
                body_digest = f"body:{hashlib.sha256(raw_body).hexdigest()}" if secret is not None else None

                # NOTE: Do NOT swallow OSError from ingest_webhook (e.g., state_file disk full):
                # let it be logged and return 500 so GitHub knows delivery failed.
                outcome = await self.bot.ingest_webhook(
                    github_event,
                    payload,
                    delivery_id=delivery_id,
                    body_digest=body_digest,
                    source="webhook",
                    wait=False,
                )

                if outcome.status == "accepted":
                    await self._safe_write(
                        writer,
                        HTTPStatus.ACCEPTED,
                        {
                            "status": outcome.status,
                            "delivery_id": outcome.delivery_id,
                            "github_event": outcome.github_event,
                            "matched_rules": list(outcome.matched_rules),
                        },
                    )
                else:
                    await self._safe_write(
                        writer,
                        HTTPStatus.OK,
                        {
                            "status": outcome.status,
                            "delivery_id": outcome.delivery_id,
                            "github_event": outcome.github_event,
                            "detail": outcome.detail,
                        },
                    )
            except Exception:
                self._logger.exception("Unhandled error while processing webhook HTTP request")
                await self._safe_write(writer, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal server error"})
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass
