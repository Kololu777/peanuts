"""Tests for output sinks (`command`, `webhook`, `jsonl`), `when` filters, and inheritance."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import pytest

from bots.cron.cli import main
from bots.cron.config import parse_config_dict
from bots.cron.runner import CronBot


class _CapturedRequest:
    def __init__(self, path: str, headers: dict[str, str], body: bytes) -> None:
        self.path = path
        self.headers = headers
        self.body = body


def _start_test_http_server(
    captured: list[_CapturedRequest],
    *,
    status_code: int = 200,
) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            captured.append(
                _CapturedRequest(
                    path=self.path,
                    headers={k.lower(): v for k, v in self.headers.items()},
                    body=raw,
                )
            )
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        @override
        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}"


async def test_jsonl_and_command_sinks_and_when_filters(tmp_path: Path) -> None:
    events_file = tmp_path / "outbox" / "events.jsonl"
    cmd_capture = tmp_path / "captured_from_stdin.json"
    receiver_script = (
        f"import json, pathlib, sys; "
        f"data = json.loads(sys.stdin.read()); "
        f"pathlib.Path({str(cmd_capture)!r}).write_text(json.dumps(data), encoding='utf-8')"
    )

    cfg = parse_config_dict(
        {
            "timezone": "UTC",
            "memory_dir": str(tmp_path / "memory"),
            "outputs": [
                {"name": "all-jsonl", "type": "jsonl", "path": str(events_file), "when": "always"},
                {
                    "name": "fail-only-cmd",
                    "type": "command",
                    "command": [sys.executable, "-c", receiver_script],
                    "when": "on_failure",
                },
            ],
            "jobs": [
                {
                    "name": "ok-job",
                    "schedule": "* * * * *",
                    "command": [sys.executable, "-c", "print('hello output')"],
                },
                {
                    "name": "fail-job",
                    "schedule": "* * * * *",
                    "command": [sys.executable, "-c", "import sys; sys.stderr.write('kaboom\\n'); sys.exit(2)"],
                },
            ],
        }
    )

    bot = CronBot(cfg)

    # Success job: jsonl fires, on_failure command is skipped
    res_ok = await bot.run_job(cfg.jobs[0])
    assert res_ok.succeeded is True
    assert len(res_ok.output_results) == 2
    assert res_ok.output_results[0].succeeded is True and not res_ok.output_results[0].skipped
    assert res_ok.output_results[1].skipped is True
    assert not cmd_capture.exists()

    # Failure job: both jsonl and on_failure command fire
    res_fail = await bot.run_job(cfg.jobs[1])
    assert res_fail.succeeded is False
    assert all(r.succeeded and not r.skipped for r in res_fail.output_results)

    lines = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    assert lines[0]["schema_version"] == 1
    assert lines[0]["event"] == "cron.job.completed"
    assert lines[0]["job_name"] == "ok-job"
    assert lines[0]["status"] == "ok"
    assert lines[0]["run_log_path"] is not None
    assert lines[1]["job_name"] == "fail-job"
    assert lines[1]["status"] == "failed"
    assert lines[1]["returncode"] == 2

    piped = json.loads(cmd_capture.read_text(encoding="utf-8"))
    assert piped["job_name"] == "fail-job"
    assert piped["stderr"].strip() == "kaboom"


async def test_webhook_sink_custom_payload_env_expansion_and_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[_CapturedRequest] = []
    server, thread, base_url = _start_test_http_server(captured, status_code=200)
    err_captured: list[_CapturedRequest] = []
    err_server, err_thread, err_base_url = _start_test_http_server(err_captured, status_code=500)

    try:
        monkeypatch.setenv("TEST_WEBHOOK_URL", f"{base_url}/hooks/slack")
        monkeypatch.setenv("TEST_API_TOKEN", "secret-token-123")
        monkeypatch.delenv("MISSING_SECRET_URL", raising=False)

        cfg = parse_config_dict(
            {
                "timezone": "UTC",
                "jobs": [
                    {
                        "name": "notify-job",
                        "schedule": "* * * * *",
                        "command": [sys.executable, "-c", "print('line1 \"quoted\"\\nline2')"],
                        "outputs": [
                            {
                                "name": "slack-style",
                                "type": "webhook",
                                "url": "${TEST_WEBHOOK_URL}",
                                "headers": {"Authorization": "Bearer ${TEST_API_TOKEN}"},
                                "payload": {
                                    "text": "[{status}] {job_name}: {stdout}",
                                    "meta": {"rc": "{returncode}"},
                                },
                                "when": "on_success",
                            },
                            {
                                "name": "raw-event",
                                "type": "webhook",
                                "url": f"{base_url}/raw",
                                "when": "always",
                            },
                            {
                                "name": "server-500",
                                "type": "webhook",
                                "url": f"{err_base_url}/boom",
                            },
                            {
                                "name": "missing-env",
                                "type": "webhook",
                                "url": "${MISSING_SECRET_URL}",
                            },
                        ],
                    }
                ],
            }
        )

        bot = CronBot(cfg)
        result = await bot.run_job(cfg.jobs[0])
        assert result.succeeded is True
        assert len(result.output_results) == 4

        by_name = {r.output_name: r for r in result.output_results}
        assert by_name["slack-style"].succeeded is True
        assert by_name["raw-event"].succeeded is True
        assert by_name["server-500"].succeeded is False
        assert by_name["server-500"].error is not None and "500" in by_name["server-500"].error
        assert by_name["missing-env"].succeeded is False
        assert by_name["missing-env"].error is not None and "MISSING_SECRET_URL" in by_name["missing-env"].error

        assert len(captured) == 2
        slack_req = captured[0]
        assert slack_req.path == "/hooks/slack"
        assert slack_req.headers["authorization"] == "Bearer secret-token-123"
        slack_json = json.loads(slack_req.body.decode("utf-8"))
        assert slack_json["text"] == '[ok] notify-job: line1 "quoted"\nline2'
        assert slack_json["meta"] == {"rc": "0"}

        raw_json = json.loads(captured[1].body.decode("utf-8"))
        assert raw_json["event"] == "cron.job.completed"
        assert raw_json["job_name"] == "notify-job"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        err_server.shutdown()
        err_server.server_close()
        err_thread.join(timeout=2)


async def test_inherit_outputs_false_skips_global_defaults(tmp_path: Path) -> None:
    global_log = tmp_path / "global.jsonl"
    job_log = tmp_path / "job.jsonl"

    cfg = parse_config_dict(
        {
            "timezone": "UTC",
            "outputs": [{"name": "global", "type": "jsonl", "path": str(global_log)}],
            "jobs": [
                {
                    "name": "isolated",
                    "schedule": "* * * * *",
                    "command": ["echo", "quiet"],
                    "inherit_outputs": False,
                    "outputs": [{"name": "local", "type": "jsonl", "path": str(job_log)}],
                }
            ],
        }
    )

    bot = CronBot(cfg)
    result = await bot.run_job(cfg.jobs[0])
    assert result.succeeded is True
    assert not global_log.exists()
    assert job_log.is_file()


def test_cli_run_once_no_outputs_flag(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    cfg_path = tmp_path / "cron.toml"
    cfg_path.write_text(
        f"""
[[outputs]]
type = "jsonl"
path = "{events_file}"

[[jobs]]
name = "ping"
schedule = "@daily"
command = ["echo", "pong"]
""",
        encoding="utf-8",
    )

    assert main(["run-once", "-c", str(cfg_path), "ping", "--no-outputs"]) == 0
    assert not events_file.exists()

    assert main(["run-once", "-c", str(cfg_path), "ping"]) == 0
    assert events_file.is_file()
