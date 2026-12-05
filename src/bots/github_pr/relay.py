"""Async outbound SSE relay subscriber (e.g. smee.io) for the GitHub PR bot (stdlib only)."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import urllib.parse
from collections.abc import AsyncIterator
from dataclasses import dataclass

from bots.github_pr.config import RelayConfig
from bots.github_pr.events import verify_github_signature
from bots.github_pr.outputs import expand_env_vars
from bots.github_pr.runner import GitHubPRBot

_STREAM_READER_LIMIT = 8 * 1024 * 1024  # 8 MiB to accommodate large GitHub webhook SSE lines
_CONNECT_TIMEOUT = 15.0
_MAX_REDIRECTS = 5


@dataclass(frozen=True)
class SSEFrame:
    """One decoded Server-Sent Events message frame."""

    event: str
    data: str
    event_id: str | None = None


@dataclass(frozen=True)
class RelayWebhookMessage:
    """Webhook headers and payload extracted from an SSE relay frame."""

    github_event: str
    delivery_id: str | None
    signature_256: str | None
    payload: dict[str, object]
    raw_body: bytes | None


def parse_relay_envelope(event_type: str, data: str) -> RelayWebhookMessage | None:
    """Parse a smee.io or generic SSE relay JSON frame into a `RelayWebhookMessage`.

    Returns `None` for non-webhook control messages (e.g. smee `ready` / `ping` frames).
    """
    ev_lower = event_type.strip().lower()
    if ev_lower in ("ready", "ping", "open"):
        return None
    stripped = data.strip()
    if not stripped:
        return None

    try:
        envelope = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(envelope, dict):
        return None

    headers: dict[str, str] = {}
    nested_headers = envelope.get("headers")
    if isinstance(nested_headers, dict):
        for k, v in nested_headers.items():
            if isinstance(v, str):
                headers[str(k).lower()] = v
    for k, v in envelope.items():
        if isinstance(v, str) and str(k).lower() not in ("body", "raw_body", "rawbody"):
            headers.setdefault(str(k).lower(), v)

    github_event = headers.get("x-github-event", "").strip()
    if not github_event:
        return None

    delivery_id = headers.get("x-github-delivery")
    signature_256 = headers.get("x-hub-signature-256")
    content_type = headers.get("content-type", "application/json").split(";", 1)[0].strip().lower()

    raw_body_field = envelope.get("raw_body")
    if not isinstance(raw_body_field, str):
        raw_body_field = envelope.get("rawBody")
    raw_bytes: bytes | None = raw_body_field.encode("utf-8") if isinstance(raw_body_field, str) else None

    body = envelope.get("body")
    payload: dict[str, object] | None = None

    if isinstance(body, dict):
        payload = {str(k): v for k, v in body.items()}
    elif isinstance(body, str):
        if raw_bytes is None:
            raw_bytes = body.encode("utf-8")
        if content_type == "application/x-www-form-urlencoded":
            form = urllib.parse.parse_qs(body, keep_blank_values=True)
            payload_list = form.get("payload")
            if payload_list and payload_list[0]:
                try:
                    parsed = json.loads(payload_list[0])
                except json.JSONDecodeError:
                    return None
                if isinstance(parsed, dict):
                    payload = {str(k): v for k, v in parsed.items()}
        else:
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                return None
            if isinstance(parsed, dict):
                payload = {str(k): v for k, v in parsed.items()}

    if payload is None:
        return None

    return RelayWebhookMessage(
        github_event=github_event,
        delivery_id=delivery_id,
        signature_256=signature_256,
        payload=payload,
        raw_body=raw_bytes,
    )


async def _read_line_with_timeout(reader: asyncio.StreamReader, timeout: float | None) -> bytes:
    if timeout is None:
        return await reader.readline()
    return await asyncio.wait_for(reader.readline(), timeout=timeout)


async def _read_exact_with_timeout(reader: asyncio.StreamReader, n: int, timeout: float | None) -> bytes:
    if timeout is None:
        return await reader.readexactly(n)
    return await asyncio.wait_for(reader.readexactly(n), timeout=timeout)


async def _iter_http_lines(
    reader: asyncio.StreamReader,
    *,
    chunked: bool,
    read_timeout: float | None,
) -> AsyncIterator[str]:
    if not chunked:
        while True:
            raw = await _read_line_with_timeout(reader, read_timeout)
            if not raw:
                return
            yield raw.decode("utf-8", errors="replace").rstrip("\r\n")

    buf = bytearray()
    while True:
        size_line = await _read_line_with_timeout(reader, read_timeout)
        if not size_line:
            break
        size_str = size_line.decode("ascii", errors="strict").split(";", 1)[0].strip()
        if not size_str:
            continue
        chunk_size = int(size_str, 16)
        if chunk_size == 0:
            break
        data = await _read_exact_with_timeout(reader, chunk_size, read_timeout)
        # Consume trailing CRLF after chunk payload
        await _read_exact_with_timeout(reader, 2, read_timeout)
        buf.extend(data)
        while True:
            nl_idx = buf.find(b"\n")
            if nl_idx == -1:
                break
            line_bytes = bytes(buf[:nl_idx])
            del buf[: nl_idx + 1]
            yield line_bytes.decode("utf-8", errors="replace").rstrip("\r")

    if buf:
        yield bytes(buf).decode("utf-8", errors="replace").rstrip("\r")


async def _iter_sse_frames(
    reader: asyncio.StreamReader,
    *,
    chunked: bool,
    read_timeout: float | None,
) -> AsyncIterator[SSEFrame]:
    event_type = "message"
    data_lines: list[str] = []
    event_id: str | None = None

    async for line in _iter_http_lines(reader, chunked=chunked, read_timeout=read_timeout):
        if line == "":
            if data_lines:
                yield SSEFrame(event=event_type, data="\n".join(data_lines), event_id=event_id)
            event_type = "message"
            data_lines = []
            continue

        if line.startswith(":"):
            # SSE comment / heartbeat line
            continue

        if ":" in line:
            field_name, field_value = line.split(":", 1)
            if field_value.startswith(" "):
                field_value = field_value[1:]
        else:
            field_name = line
            field_value = ""

        if field_name == "event":
            event_type = field_value or "message"
        elif field_name == "data":
            data_lines.append(field_value)
        elif field_name == "id":
            if "\x00" not in field_value:
                event_id = field_value

    if data_lines:
        yield SSEFrame(event=event_type, data="\n".join(data_lines), event_id=event_id)


async def _open_sse_stream(
    url: str,
    *,
    extra_headers: dict[str, str],
    last_event_id: str | None,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, bool]:
    current_url = url
    for _ in range(_MAX_REDIRECTS + 1):
        parsed = urllib.parse.urlsplit(current_url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"Unsupported SSE relay URL scheme: {scheme!r}")
        host = parsed.hostname
        if not host:
            raise ValueError(f"Missing host in SSE relay URL: {current_url!r}")
        use_tls = scheme == "https"
        port = parsed.port or (443 if use_tls else 80)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        host_header = host if parsed.port is None else f"{host}:{port}"

        if use_tls:
            ssl_ctx = ssl.create_default_context()
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, ssl=ssl_ctx, server_hostname=host, limit=_STREAM_READER_LIMIT),
                timeout=_CONNECT_TIMEOUT,
            )
        else:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, limit=_STREAM_READER_LIMIT),
                timeout=_CONNECT_TIMEOUT,
            )

        try:
            req_headers: dict[str, str] = {
                "Host": host_header,
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
                "User-Agent": "peanuts-bot-github-pr",
                "Connection": "keep-alive",
            }
            if last_event_id:
                req_headers["Last-Event-ID"] = last_event_id
            req_headers.update(extra_headers)

            lines = [f"GET {target} HTTP/1.1"]
            lines.extend(f"{k}: {v}" for k, v in req_headers.items())
            raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
            writer.write(raw_req)
            await writer.drain()

            status_line = await asyncio.wait_for(reader.readline(), timeout=_CONNECT_TIMEOUT)
            if not status_line:
                raise ConnectionError("SSE relay closed connection before sending status line")
            status_parts = status_line.decode("iso-8859-1").strip().split(" ", 2)
            if len(status_parts) < 2:
                raise ConnectionError(f"Malformed HTTP status line from SSE relay: {status_line!r}")
            status_code = int(status_parts[1])

            resp_headers: dict[str, str] = {}
            while True:
                h_line = await asyncio.wait_for(reader.readline(), timeout=_CONNECT_TIMEOUT)
                if not h_line or h_line in (b"\r\n", b"\n"):
                    break
                decoded = h_line.decode("iso-8859-1").strip()
                if ":" in decoded:
                    hk, hv = decoded.split(":", 1)
                    resp_headers[hk.strip().lower()] = hv.strip()

            if status_code in (301, 302, 303, 307, 308):
                location = resp_headers.get("location")
                writer.close()
                await writer.wait_closed()
                if not location:
                    raise ConnectionError(f"SSE relay returned HTTP {status_code} without Location header")
                current_url = urllib.parse.urljoin(current_url, location)
                continue

            if status_code != 200:
                writer.close()
                await writer.wait_closed()
                raise ConnectionError(f"SSE relay returned HTTP {status_code}")

            chunked = "chunked" in resp_headers.get("transfer-encoding", "").lower()
            return reader, writer, chunked
        except Exception:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            raise

    raise ConnectionError(f"Too many redirects (>{_MAX_REDIRECTS}) connecting to SSE relay")


class SSERelaySubscriber:
    """Persistent outbound SSE subscriber for GitHub webhook relays (such as smee.io)."""

    def __init__(
        self,
        config: RelayConfig,
        bot: GitHubPRBot,
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.bot = bot
        self._logger = logger or logging.getLogger("bots.github_pr.relay")
        self._warned_missing_raw_sig = False
        self._last_event_id: str | None = None

    def _resolve_url_and_headers(self) -> tuple[str, dict[str, str], str | None]:
        url = expand_env_vars(self.config.url)
        headers = {k: expand_env_vars(v) for k, v in self.config.headers.items()}
        secret = expand_env_vars(self.config.secret) if self.config.secret is not None else None
        return url, headers, secret

    async def _handle_frame(self, frame: SSEFrame, *, secret: str | None) -> None:
        if frame.event_id is not None:
            self._last_event_id = frame.event_id

        msg = parse_relay_envelope(frame.event, frame.data)
        if msg is None:
            self._logger.debug("Ignoring non-webhook SSE frame event=%r", frame.event)
            return

        if secret is not None and self.config.verify_signature != "disabled":
            if msg.raw_body is not None:
                if not verify_github_signature(secret, msg.raw_body, msg.signature_256):
                    self._logger.warning(
                        "Rejected relayed webhook delivery=%s with invalid X-Hub-Signature-256",
                        msg.delivery_id or "-",
                    )
                    return
            elif self.config.verify_signature == "required":
                self._logger.warning(
                    "Rejected relayed webhook delivery=%s: relay did not preserve raw body bytes for HMAC verification",
                    msg.delivery_id or "-",
                )
                return
            elif not self._warned_missing_raw_sig:
                self._warned_missing_raw_sig = True
                self._logger.warning(
                    "SSE relay delivered parsed JSON without raw body bytes (common on smee.io); "
                    "cannot verify X-Hub-Signature-256 under verify_signature='if_raw'."
                )

        await self.bot.ingest_webhook(
            msg.github_event,
            msg.payload,
            delivery_id=msg.delivery_id,
            source="relay",
            wait=False,
        )

    async def _consume_once(self) -> bool:
        """Open one SSE connection and stream frames until EOF or error.

        Returns True if the connection succeeded (HTTP 200) so backoff can reset.
        """
        url, headers, secret = self._resolve_url_and_headers()
        reader, writer, chunked = await _open_sse_stream(
            url,
            extra_headers=headers,
            last_event_id=self._last_event_id,
        )
        self._logger.info("Connected to SSE relay stream: %s (chunked=%s)", url, chunked)
        try:
            async for frame in _iter_sse_frames(
                reader,
                chunked=chunked,
                read_timeout=self.config.read_timeout_seconds,
            ):
                await self._handle_frame(frame, secret=secret)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
        return True

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Maintain a persistent SSE subscription with exponential backoff until `stop_event` is set."""
        backoff = self.config.reconnect_initial_seconds
        stop_waiter = asyncio.create_task(stop_event.wait(), name="github-pr-relay-stop")

        try:
            while not stop_event.is_set():
                consume_task = asyncio.create_task(self._consume_once(), name="github-pr-relay-stream")
                done, _pending = await asyncio.wait(
                    {consume_task, stop_waiter},
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if stop_waiter in done:
                    if not consume_task.done():
                        consume_task.cancel()
                        try:
                            await consume_task
                        except asyncio.CancelledError:
                            pass
                    break

                try:
                    connected = consume_task.result()
                    if connected:
                        backoff = self.config.reconnect_initial_seconds
                        self._logger.warning("SSE relay stream ended; reconnecting in %.1fs...", backoff)
                except (OSError, ValueError, TimeoutError, ConnectionError) as exc:
                    self._logger.warning("SSE relay connection error (%s); retrying in %.1fs...", exc, backoff)
                except Exception:
                    self._logger.exception("Unexpected SSE relay error; retrying in %.1fs...", backoff)

                if stop_event.is_set():
                    break
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except TimeoutError:
                    backoff = min(self.config.reconnect_max_seconds, backoff * 2.0)
        finally:
            if not stop_waiter.done():
                stop_waiter.cancel()
                try:
                    await stop_waiter
                except asyncio.CancelledError:
                    pass
            self._logger.info("SSE relay subscriber stopped.")
