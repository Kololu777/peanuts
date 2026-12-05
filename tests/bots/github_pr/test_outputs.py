"""Tests for `bots.github_pr.outputs` (webhook, command stdin JSON, JSONL)."""

from __future__ import annotations

import json
import sys
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import override

import pytest

from bots.github_pr.config import GitHubPRBotConfig, RuleConfig, ServerConfig
from bots.github_pr.events import PullRequestEvent
from bots.github_pr.outputs import OutputConfig, dispatch_outputs
from bots.github_pr.runner import GitHubPRBot, RuleResult


def _sample_result(*, has_command: bool = True, returncode: int | None = 0) -> RuleResult:
    now = datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC)
    ev = PullRequestEvent(
        delivery_id="deliv-100",
        github_event="pull_request",
        action="opened",
        received_at=now,
        source="webhook",
        repository="Kololu777/peanuts",
        pr_number=99,
        pr_title="Ship PR watcher",
        pr_url="https://github.com/Kololu777/peanuts/pull/99",
        pr_state="open",
        pr_draft=False,
        pr_merged=False,
        pr_author="alice",
        sender="alice",
        base_branch="main",
        head_branch="feat/watcher",
        head_sha="cafebabe",
        labels=("bot", "feature"),
    )
    return RuleResult(
        rule_name="watch-prs",
        event=ev,
        has_command=has_command,
        started_at=now,
        finished_at=now,
        returncode=returncode if has_command else None,
        stdout="reviewed ok\n" if has_command else "",
        stderr="",
    )


async def test_webhook_output_with_custom_payload_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[tuple[dict[str, str], dict[str, object]]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received.append((dict(self.headers.items()), json.loads(raw.decode("utf-8"))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        @override
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        monkeypatch.setenv("TEST_PR_HOOK_URL", f"http://127.0.0.1:{port}/notify")
        monkeypatch.setenv("TEST_PR_TOKEN", "secret-tok")

        outputs = (
            OutputConfig(
                name="slack-sim",
                type="webhook",
                url="${TEST_PR_HOOK_URL}",
                headers={"Authorization": "Bearer ${TEST_PR_TOKEN}"},
                payload={
                    "text": "[{status}] {repo}#{pr_number} {pr_title} ({labels})",
                    "url": "{pr_url}",
                },
            ),
        )
        deliveries = await dispatch_outputs(outputs, _sample_result())
        assert len(deliveries) == 1
        assert deliveries[0].succeeded is True
        assert len(received) == 1
        hdrs, body = received[0]
        assert hdrs.get("Authorization") == "Bearer secret-tok"
        assert body == {
            "text": "[ok] Kololu777/peanuts#99 Ship PR watcher (bot, feature)",
            "url": "https://github.com/Kololu777/peanuts/pull/99",
        }
    finally:
        httpd.shutdown()
        httpd.server_close()


async def test_command_and_jsonl_outputs_and_when_filter(tmp_path: Path) -> None:
    cmd_out_file = tmp_path / "stdin_captured.json"
    jsonl_file = tmp_path / "events.jsonl"

    outputs = (
        OutputConfig(
            name="pipe-cmd",
            type="command",
            when="on_success",
            command=(
                sys.executable,
                "-c",
                f"import sys, pathlib; pathlib.Path({str(cmd_out_file)!r}).write_text(sys.stdin.read(), encoding='utf-8')",
            ),
        ),
        OutputConfig(
            name="fail-only",
            type="jsonl",
            when="on_failure",
            path=tmp_path / "never.jsonl",
        ),
        OutputConfig(
            name="audit",
            type="jsonl",
            when="always",
            path=jsonl_file,
        ),
    )

    deliveries = await dispatch_outputs(outputs, _sample_result(has_command=False))
    assert [d.succeeded for d in deliveries] == [True, True, True]
    assert deliveries[1].skipped is True
    assert not (tmp_path / "never.jsonl").exists()

    captured = json.loads(cmd_out_file.read_text(encoding="utf-8"))
    assert captured["event"] == "github.pr.handled"
    assert captured["status"] == "matched"
    assert captured["pr_number"] == 99

    lines = jsonl_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["delivery_id"] == "deliv-100"


async def test_inherit_outputs_false_skips_global_outputs(tmp_path: Path) -> None:
    global_jsonl = tmp_path / "global.jsonl"
    local_jsonl = tmp_path / "local.jsonl"

    cfg = GitHubPRBotConfig(
        server=ServerConfig(enabled=True),
        outputs=(OutputConfig(name="g", type="jsonl", path=global_jsonl),),
        rules=(
            RuleConfig(
                name="isolated",
                repos=("Kololu777/peanuts",),
                inherit_outputs=False,
                outputs=(OutputConfig(name="l", type="jsonl", path=local_jsonl),),
            ),
        ),
    )
    bot = GitHubPRBot(cfg)
    payload: dict[str, object] = {
        "action": "opened",
        "repository": {"full_name": "Kololu777/peanuts"},
        "sender": {"login": "alice"},
        "pull_request": {
            "number": 1,
            "title": "Test",
            "html_url": "https://github.com/Kololu777/peanuts/pull/1",
            "state": "open",
            "user": {"login": "alice"},
            "base": {"ref": "main"},
            "head": {"ref": "feat", "sha": "123"},
        },
    }
    outcome = await bot.ingest_webhook("pull_request", payload, delivery_id="d-iso", wait=True)
    assert outcome.status == "accepted"
    assert not global_jsonl.exists()
    assert local_jsonl.is_file()
