"""End-to-end tests for `WebhookServer`, `SSERelaySubscriber`, deduplication, and concurrency."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import urllib.parse
from pathlib import Path

from bots.github_pr.config import GitHubPRBotConfig, RelayConfig, RuleConfig, ServerConfig
from bots.github_pr.outputs import OutputConfig
from bots.github_pr.relay import SSERelaySubscriber
from bots.github_pr.runner import GitHubPRBot, RuleResult
from bots.github_pr.webhook_server import WebhookServer


def _sign(secret: str, raw_body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def _pr_payload(number: int = 12, action: str = "opened", repo: str = "Kololu777/peanuts") -> dict[str, object]:
    return {
        "action": action,
        "repository": {"full_name": repo, "html_url": f"https://github.com/{repo}"},
        "sender": {"login": "alice"},
        "pull_request": {
            "number": number,
            "title": f"PR #{number}",
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "state": "open",
            "draft": False,
            "merged": False,
            "user": {"login": "alice"},
            "base": {"ref": "main"},
            "head": {"ref": f"feat/{number}", "sha": f"sha-{number}"},
            "labels": [],
        },
    }


async def _raw_http_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    chunked: bool = False,
) -> tuple[int, dict[str, object]]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        req_headers = {"Host": f"127.0.0.1:{port}", "Connection": "close"}
        if headers:
            req_headers.update(headers)
        if chunked:
            req_headers["Transfer-Encoding"] = "chunked"
            encoded_body = f"{len(body):x}\r\n".encode("ascii") + body + b"\r\n0\r\n\r\n"
        else:
            req_headers["Content-Length"] = str(len(body))
            encoded_body = body

        head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in req_headers.items()) + "\r\n"
        writer.write(head.encode("utf-8") + encoded_body)
        await writer.drain()

        raw_resp = await reader.read()
        raw_head, _, raw_body = raw_resp.partition(b"\r\n\r\n")
        status_line = raw_head.decode("iso-8859-1").splitlines()[0]
        status_code = int(status_line.split(" ", 2)[1])
        parsed = json.loads(raw_body.decode("utf-8"))
        assert isinstance(parsed, dict)
        return status_code, {str(k): v for k, v in parsed.items()}
    finally:
        writer.close()
        await writer.wait_closed()


async def test_webhook_server_end_to_end_signature_dedup_and_handler(tmp_path: Path) -> None:
    secret = "webhook-secret-123"
    jsonl_path = tmp_path / "out.jsonl"
    results: list[RuleResult] = []
    done_event = asyncio.Event()

    def _on_res(res: RuleResult) -> None:
        results.append(res)
        done_event.set()

    cfg = GitHubPRBotConfig(
        server=ServerConfig(enabled=True, host="127.0.0.1", port=0, secret=secret, max_body_bytes=4096),
        outputs=(OutputConfig(name="audit", type="jsonl", path=jsonl_path),),
        rules=(
            RuleConfig(
                name="echo-pr",
                repos=("Kololu777/peanuts",),
                events=("pull_request",),
                actions=("opened",),
                command=(
                    sys.executable,
                    "-c",
                    "import json, os, sys; d = json.loads(sys.stdin.read()); "
                    "print(os.environ['GITHUB_PR_REPO'], d['pr_number'])",
                ),
            ),
        ),
    )
    bot = GitHubPRBot(cfg, on_result=_on_res)
    assert cfg.server is not None
    server = WebhookServer(cfg.server, bot)
    await server.start()

    try:
        port = server.bound_port

        # Healthcheck
        code, body = await _raw_http_request(port, "GET", "/healthz")
        assert code == 200 and body == {"status": "ok"}

        # Wrong path & method
        code, _ = await _raw_http_request(port, "POST", "/nope")
        assert code == 404
        code, _ = await _raw_http_request(port, "GET", "/webhook")
        assert code == 405

        # Invalid signature rejected
        raw_payload = json.dumps(_pr_payload(number=12)).encode("utf-8")
        code, _ = await _raw_http_request(
            port,
            "POST",
            "/webhook",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-bad",
                "X-Hub-Signature-256": "sha256=" + "0" * 64,
            },
            body=raw_payload,
        )
        assert code == 401

        # Oversized body rejected
        huge = b"{" + b" " * 5000 + b"}"
        code, _ = await _raw_http_request(
            port,
            "POST",
            "/webhook",
            headers={"Content-Type": "application/json", "X-GitHub-Event": "pull_request"},
            body=huge,
        )
        assert code == 413

        # Ping event
        ping_raw = b'{"zen":"Keep it logically awesome."}'
        code, body = await _raw_http_request(
            port,
            "POST",
            "/webhook",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "ping",
                "X-GitHub-Delivery": "deliv-ping",
                "X-Hub-Signature-256": _sign(secret, ping_raw),
            },
            body=ping_raw,
        )
        assert code == 200 and body["status"] == "ping"

        # Valid PR webhook
        code, body = await _raw_http_request(
            port,
            "POST",
            "/webhook",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-pr-1",
                "X-Hub-Signature-256": _sign(secret, raw_payload),
            },
            body=raw_payload,
        )
        assert code == 202
        assert body["matched_rules"] == ["echo-pr"]

        await asyncio.wait_for(done_event.wait(), timeout=5.0)
        assert len(results) == 1
        assert results[0].succeeded is True
        assert results[0].stdout.strip() == "Kololu777/peanuts 12"

        # Duplicate delivery is ignored
        code, body = await _raw_http_request(
            port,
            "POST",
            "/webhook",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-pr-1",
                "X-Hub-Signature-256": _sign(secret, raw_payload),
            },
            body=raw_payload,
        )
        assert code == 200 and body["status"] == "duplicate"

        # Form-urlencoded + chunked transfer-encoding
        done_event.clear()
        form_bytes = urllib.parse.urlencode({"payload": json.dumps(_pr_payload(number=13))}).encode("utf-8")
        code, body = await _raw_http_request(
            port,
            "POST",
            "/webhook",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-pr-2",
                "X-Hub-Signature-256": _sign(secret, form_bytes),
            },
            body=form_bytes,
            chunked=True,
        )
        assert code == 202
        await asyncio.wait_for(done_event.wait(), timeout=5.0)
        assert len(results) == 2
        assert results[1].stdout.strip() == "Kololu777/peanuts 13"

        await bot.wait_for_pending()
        lines = jsonl_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
    finally:
        await server.stop()
        await bot.wait_for_pending()


async def test_per_pr_concurrency_queue_and_skip() -> None:
    sleep_cmd = (sys.executable, "-c", "import time; time.sleep(0.15)")

    # per_pr_skip skips overlapping event for same PR
    cfg_skip = GitHubPRBotConfig(
        server=ServerConfig(enabled=True),
        rules=(
            RuleConfig(
                name="slow",
                repos=("Kololu777/peanuts",),
                concurrency="per_pr_skip",
                command=sleep_cmd,
            ),
        ),
    )
    bot_skip = GitHubPRBot(cfg_skip)
    t1 = asyncio.create_task(
        bot_skip.ingest_webhook("pull_request", _pr_payload(number=5), delivery_id="s1", wait=True)
    )
    await asyncio.sleep(0.03)
    o2 = await bot_skip.ingest_webhook("pull_request", _pr_payload(number=5), delivery_id="s2", wait=True)
    o1 = await t1
    assert o1.results[0].skipped is False
    assert o2.results[0].skipped is True

    # per_pr_queue serializes overlapping runs on the same PR
    cfg_queue = GitHubPRBotConfig(
        server=ServerConfig(enabled=True),
        rules=(
            RuleConfig(
                name="serial",
                repos=("Kololu777/peanuts",),
                concurrency="per_pr_queue",
                command=sleep_cmd,
            ),
        ),
    )
    bot_queue = GitHubPRBot(cfg_queue)
    o_a, o_b = await asyncio.gather(
        bot_queue.ingest_webhook("pull_request", _pr_payload(number=6), delivery_id="q1", wait=True),
        bot_queue.ingest_webhook("pull_request", _pr_payload(number=6), delivery_id="q2", wait=True),
    )
    r_a, r_b = o_a.results[0], o_b.results[0]
    assert r_a.succeeded and r_b.succeeded
    # Non-overlapping execution windows
    first, second = (r_a, r_b) if r_a.started_at <= r_b.started_at else (r_b, r_a)
    assert second.started_at >= first.finished_at


async def test_sse_relay_chunked_stream_and_auto_reconnect() -> None:
    """Mock smee.io SSE server pushes 1st event, drops connection, then pushes 2nd event after reconnect."""
    connections = 0
    received_prs: list[int | None] = []
    two_received = asyncio.Event()

    async def _sse_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        conn_no = connections
        # Drain HTTP request headers
        while True:
            line = await reader.readline()
            if not line or line in (b"\r\n", b"\n"):
                break

        def _chunk(text: str) -> bytes:
            b = text.encode("utf-8")
            return f"{len(b):x}\r\n".encode("ascii") + b + b"\r\n"

        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
        await writer.drain()

        if conn_no == 1:
            # Smee-style ready frame + comment heartbeat + PR #101 (parsed dict body)
            frame1 = (
                "event: ready\n"
                'data: {"message":"ready"}\n\n'
                ": heartbeat\n\n"
                "id: 1\n"
                "event: message\n"
                "data: "
                + json.dumps(
                    {
                        "x-github-event": "pull_request",
                        "x-github-delivery": "relay-deliv-1",
                        "body": _pr_payload(number=101),
                    }
                )
                + "\n\n"
            )
            writer.write(_chunk(frame1))
            writer.write(b"0\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            return

        # Reconnected stream: send PR #102 and hold open until client disconnects
        frame2 = (
            "id: 2\n"
            "data: "
            + json.dumps(
                {
                    "x-github-event": "pull_request",
                    "x-github-delivery": "relay-deliv-2",
                    "body": _pr_payload(number=102),
                }
            )
            + "\n\n"
        )
        writer.write(_chunk(frame2))
        await writer.drain()
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    sse_server = await asyncio.start_server(_sse_handler, host="127.0.0.1", port=0)
    sse_port = sse_server.sockets[0].getsockname()[1]

    def _on_res(res: RuleResult) -> None:
        received_prs.append(res.event.pr_number)
        if len(received_prs) >= 2:
            two_received.set()

    relay_cfg = RelayConfig(
        enabled=True,
        url=f"http://127.0.0.1:{sse_port}/channel",
        reconnect_initial_seconds=0.05,
        reconnect_max_seconds=0.2,
    )
    cfg = GitHubPRBotConfig(
        relay=relay_cfg,
        rules=(RuleConfig(name="relay-watch", repos=("Kololu777/peanuts",)),),
    )
    bot = GitHubPRBot(cfg, on_result=_on_res)
    subscriber = SSERelaySubscriber(relay_cfg, bot)
    stop_event = asyncio.Event()
    task = asyncio.create_task(subscriber.run_forever(stop_event))

    try:
        await asyncio.wait_for(two_received.wait(), timeout=5.0)
        assert received_prs == [101, 102]
        assert connections >= 2
    finally:
        stop_event.set()
        await asyncio.wait_for(task, timeout=3.0)
        await bot.wait_for_pending()
        sse_server.close()
        await sse_server.wait_closed()


async def test_sse_relay_signature_verification_required_and_raw() -> None:
    secret = "relay-secret"
    raw_ok = json.dumps(_pr_payload(number=201))
    raw_bad = json.dumps(_pr_payload(number=202))
    received_prs: list[int | None] = []
    got_one = asyncio.Event()

    async def _sse_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            line = await reader.readline()
            if not line or line in (b"\r\n", b"\n"):
                break

        frames = (
            # 1) Parsed dict without raw body -> rejected under verify_signature="required"
            "data: "
            + json.dumps(
                {
                    "x-github-event": "pull_request",
                    "x-github-delivery": "sig-no-raw",
                    "body": _pr_payload(number=200),
                }
            )
            + "\n\n"
            # 2) Raw string with wrong signature -> rejected
            + "data: "
            + json.dumps(
                {
                    "headers": {
                        "X-GitHub-Event": "pull_request",
                        "X-GitHub-Delivery": "sig-bad",
                        "X-Hub-Signature-256": "sha256=" + "f" * 64,
                    },
                    "body": raw_bad,
                }
            )
            + "\n\n"
            # 3) Raw string with valid signature -> accepted!
            + "data: "
            + json.dumps(
                {
                    "headers": {
                        "X-GitHub-Event": "pull_request",
                        "X-GitHub-Delivery": "sig-good",
                        "X-Hub-Signature-256": _sign(secret, raw_ok.encode("utf-8")),
                    },
                    "body": raw_ok,
                }
            )
            + "\n\n"
        )
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n" + frames.encode("utf-8"))
        await writer.drain()
        await asyncio.sleep(2.0)
        writer.close()
        await writer.wait_closed()

    sse_server = await asyncio.start_server(_sse_handler, host="127.0.0.1", port=0)
    sse_port = sse_server.sockets[0].getsockname()[1]

    def _on_res(res: RuleResult) -> None:
        received_prs.append(res.event.pr_number)
        got_one.set()

    relay_cfg = RelayConfig(
        enabled=True,
        url=f"http://127.0.0.1:{sse_port}/sig",
        secret=secret,
        verify_signature="required",
        reconnect_initial_seconds=0.05,
        reconnect_max_seconds=0.1,
    )
    cfg = GitHubPRBotConfig(
        relay=relay_cfg,
        rules=(RuleConfig(name="strict-watch", repos=("Kololu777/peanuts",)),),
    )
    bot = GitHubPRBot(cfg, on_result=_on_res)
    subscriber = SSERelaySubscriber(relay_cfg, bot)
    stop_event = asyncio.Event()
    task = asyncio.create_task(subscriber.run_forever(stop_event))

    try:
        await asyncio.wait_for(got_one.wait(), timeout=5.0)
        await asyncio.sleep(0.1)
        assert received_prs == [201]
    finally:
        stop_event.set()
        await asyncio.wait_for(task, timeout=3.0)
        await bot.wait_for_pending()
        sse_server.close()
        await sse_server.wait_closed()
