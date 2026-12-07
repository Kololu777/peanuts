"""End-to-end tests for `WebhookServer`, signature validation, deduplication, and concurrency."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import urllib.parse
from pathlib import Path

import pytest

from bots.github_pr.config import GitHubPRBotConfig, RuleConfig, ServerConfig
from bots.github_pr.outputs import OutputConfig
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
            "base": {"ref": "main", "repo": {"full_name": repo}},
            "head": {"ref": f"feat/{number}", "sha": f"sha-{number}", "repo": {"full_name": repo}},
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
        writer.write(head.encode("latin-1") + encoded_body)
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


async def test_webhook_server_fails_fast_on_empty_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMPTY_WH_SECRET", "   ")
    cfg = GitHubPRBotConfig(
        server=ServerConfig(enabled=True, host="127.0.0.1", port=0, secret="${EMPTY_WH_SECRET}"),
        rules=(),
    )
    bot = GitHubPRBot(cfg)
    assert cfg.server is not None
    server = WebhookServer(cfg.server, bot)
    with pytest.raises(ValueError, match="must not be empty"):
        await server.start()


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
        allowed_senders=("alice",),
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

        # Invalid signature rejected (401)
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

        # Non-ASCII 64-char signature must return 401 (NOT 500 TypeError!)
        code, _ = await _raw_http_request(
            port,
            "POST",
            "/webhook",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-nonascii",
                "X-Hub-Signature-256": "sha256=" + "\u00e9" * 64,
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


async def test_per_pr_concurrency_queue_and_skip_and_status_isolation() -> None:
    sleep_cmd = (sys.executable, "-c", "import time; time.sleep(0.15)")

    # per_pr_skip skips overlapping event for same PR
    cfg_skip = GitHubPRBotConfig(
        server=ServerConfig(enabled=True, secret="s"),
        allowed_senders=("alice",),
        ignore_forks=False,
        rules=(
            RuleConfig(
                name="slow",
                repos=("Kololu777/peanuts",),
                events=("pull_request", "status"),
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

    # Two `status` events for DIFFERENT commits must NOT collide on pr_number=None!
    st1: dict[str, object] = {
        "sha": "1111111111111111111111111111111111111111",
        "context": "ci/test",
        "state": "success",
        "repository": {"full_name": "Kololu777/peanuts"},
        "sender": {"login": "alice"},
    }
    st2: dict[str, object] = {
        "sha": "2222222222222222222222222222222222222222",
        "context": "ci/test",
        "state": "success",
        "repository": {"full_name": "Kololu777/peanuts"},
        "sender": {"login": "alice"},
    }
    ts1 = asyncio.create_task(bot_skip.ingest_webhook("status", st1, delivery_id="st-a", wait=True))
    await asyncio.sleep(0.03)
    os2 = await bot_skip.ingest_webhook("status", st2, delivery_id="st-b", wait=True)
    os1 = await ts1
    assert os1.results[0].skipped is False
    assert os2.results[0].skipped is False

    # per_pr_queue serializes overlapping runs on the same PR
    cfg_queue = GitHubPRBotConfig(
        server=ServerConfig(enabled=True, secret="s"),
        allowed_senders=("alice",),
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
    first, second = (r_a, r_b) if r_a.started_at <= r_b.started_at else (r_b, r_a)
    assert second.started_at >= first.finished_at
