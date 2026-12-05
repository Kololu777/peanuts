"""Async stdlib HTTP/1.1 webhook receiver server for the GitHub PR subscriber bot."""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.parse
from http import HTTPStatus

from bots.github_pr.config import ServerConfig
from bots.github_pr.events import verify_github_signature
from bots.github_pr.outputs import expand_env_vars
from bots.github_pr.runner import GitHubPRBot

_HEADER_READ_TIMEOUT = 15.0
_BODY_READ_TIMEOUT = 30.0
_MAX_HEADER_BYTES = 65_536


class _HTTPParseError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


async def _read_chunked_body(reader: asyncio.StreamReader, *, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        size_line = await asyncio.wait_for(reader.readline(), timeout=_BODY_READ_TIMEOUT)
        if not size_line:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Unexpected EOF in chunked body")
        size_str = size_line.decode("ascii", errors="strict").split(";", 1)[0].strip()
        try:
            chunk_size = int(size_str, 16)
        except ValueError as exc:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Invalid chunk size") from exc
        if chunk_size < 0:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Negative chunk size")
        if chunk_size == 0:
            # Consume trailing headers/CRLF after final 0-size chunk
            while True:
                trailer = await asyncio.wait_for(reader.readline(), timeout=_BODY_READ_TIMEOUT)
                if trailer in (b"\r\n", b"\n", b""):
                    break
            break
        total += chunk_size
        if total > max_bytes:
            raise _HTTPParseError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Payload exceeds max_body_bytes")
        data = await asyncio.wait_for(reader.readexactly(chunk_size), timeout=_BODY_READ_TIMEOUT)
        chunks.append(data)
        crlf = await asyncio.wait_for(reader.readexactly(2), timeout=_BODY_READ_TIMEOUT)
        if crlf != b"\r\n":
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Invalid chunk terminator")
    return b"".join(chunks)


async def _read_http_request(
    reader: asyncio.StreamReader,
    *,
    max_body_bytes: int,
) -> tuple[str, str, dict[str, str], bytes]:
    raw_headers = bytearray()
    while True:
        line = await asyncio.wait_for(reader.readline(), timeout=_HEADER_READ_TIMEOUT)
        if not line:
            raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Empty request")
        raw_headers.extend(line)
        if len(raw_headers) > _MAX_HEADER_BYTES:
            raise _HTTPParseError(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, "Headers too large")
        if line in (b"\r\n", b"\n"):
            break

    header_lines = raw_headers.decode("iso-8859-1").splitlines()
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
        headers[key.strip().lower()] = value.strip()

    transfer_encoding = headers.get("transfer-encoding", "").lower()
    if "chunked" in transfer_encoding:
        body = await _read_chunked_body(reader, max_bytes=max_body_bytes)
        return method, target, headers, body

    raw_length = headers.get("content-length")
    if raw_length is None:
        return method, target, headers, b""

    try:
        content_length = int(raw_length)
    except ValueError as exc:
        raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length") from exc
    if content_length < 0:
        raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "Negative Content-Length")
    if content_length > max_body_bytes:
        raise _HTTPParseError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Payload exceeds max_body_bytes")
    if content_length == 0:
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
    except json.JSONDecodeError as exc:
        raise _HTTPParseError(HTTPStatus.BAD_REQUEST, f"Invalid JSON payload: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise _HTTPParseError(HTTPStatus.BAD_REQUEST, "JSON payload must be an object")
    return {str(k): v for k, v in parsed.items()}


async def _write_json_response(
    writer: asyncio.StreamWriter,
    status: HTTPStatus,
    payload: dict[str, object],
) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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
        self.bound_port: int = config.port

    def _resolve_secret(self) -> str | None:
        if self.config.secret is None:
            return None
        return expand_env_vars(self.config.secret)

    async def start(self) -> None:
        """Start listening for incoming GitHub webhook HTTP requests."""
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

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                method, target, headers, raw_body = await _read_http_request(
                    reader,
                    max_body_bytes=self.config.max_body_bytes,
                )
            except TimeoutError:
                await _write_json_response(writer, HTTPStatus.REQUEST_TIMEOUT, {"error": "Request timed out"})
                return
            except _HTTPParseError as exc:
                await _write_json_response(writer, exc.status, {"error": exc.message})
                return

            path = urllib.parse.urlsplit(target).path

            if path == self.config.health_path:
                if method != "GET":
                    await _write_json_response(writer, HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"})
                    return
                await _write_json_response(writer, HTTPStatus.OK, {"status": "ok"})
                return

            if path != self.config.path:
                await _write_json_response(writer, HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return

            if method != "POST":
                await _write_json_response(writer, HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"})
                return

            try:
                secret = self._resolve_secret()
            except ValueError as exc:
                self._logger.error("Webhook secret configuration error: %s", exc)
                await _write_json_response(
                    writer,
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "Webhook secret environment variable is not set"},
                )
                return

            if secret is not None:
                sig = headers.get("x-hub-signature-256")
                if not verify_github_signature(secret, raw_body, sig):
                    self._logger.warning("Rejected webhook with missing/invalid X-Hub-Signature-256")
                    await _write_json_response(writer, HTTPStatus.UNAUTHORIZED, {"error": "Invalid signature"})
                    return

            github_event = headers.get("x-github-event", "").strip()
            if not github_event:
                await _write_json_response(writer, HTTPStatus.BAD_REQUEST, {"error": "Missing X-GitHub-Event header"})
                return

            try:
                payload = _parse_webhook_payload(raw_body, headers.get("content-type", "application/json"))
            except _HTTPParseError as exc:
                await _write_json_response(writer, exc.status, {"error": exc.message})
                return

            delivery_id = headers.get("x-github-delivery")
            outcome = await self.bot.ingest_webhook(
                github_event,
                payload,
                delivery_id=delivery_id,
                source="webhook",
                wait=False,
            )

            if outcome.status == "accepted":
                await _write_json_response(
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
                await _write_json_response(
                    writer,
                    HTTPStatus.OK,
                    {
                        "status": outcome.status,
                        "delivery_id": outcome.delivery_id,
                        "github_event": outcome.github_event,
                        "detail": outcome.detail,
                    },
                )
        except (ConnectionResetError, BrokenPipeError, OSError):
            return
        except Exception:
            self._logger.exception("Unhandled error while processing webhook HTTP request")
            try:
                await _write_json_response(writer, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal server error"})
            except OSError:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
