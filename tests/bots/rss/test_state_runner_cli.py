"""End-to-end tests for SQLite state, HTTP fetching, Output Sinks, OPML, cron-snippet, and CLI."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import pytest

from bots.rss.cli import main as rss_main


def _make_rss_xml(items: list[tuple[str, str, str]]) -> bytes:
    entries = "\n".join(
        f"<item><guid>{guid}</guid><title>{title}</title><link>{url}</link>"
        f"<description>Summary for {title}</description></item>"
        for guid, title, url in items
    )
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        f"<title>Local Test Feed</title>{entries}</channel></rss>"
    ).encode()


class _TestServerState:
    def __init__(self) -> None:
        self.etag = '"v1"'
        self.body = _make_rss_xml([("id-1", "First Post", "https://example.com/1")])
        self.webhook_payloads: list[dict[str, object]] = []


def _start_test_server(state: _TestServerState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/feed.xml":
                if self.headers.get("If-None-Match") == state.etag:
                    self.send_response(304)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/rss+xml")
                self.send_header("ETag", state.etag)
                self.end_headers()
                self.wfile.write(state.body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            if self.path == "/webhook":
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                state.webhook_payloads.append(json.loads(raw.decode("utf-8")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
                return
            self.send_response(404)
            self.end_headers()

        @override
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def test_end_to_end_fetch_seed_etag_outputs_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    srv_state = _TestServerState()
    server, base_url = _start_test_server(srv_state)
    try:
        db_path = tmp_path / "rss.db"
        jsonl_path = tmp_path / "events.jsonl"
        cmd_sink_out = tmp_path / "cmd_sink.jsonl"
        cfg_path = tmp_path / "rss.toml"

        cmd_script = (
            "import sys, pathlib; "
            f"pathlib.Path({str(cmd_sink_out)!r}).open('a', encoding='utf-8').write(sys.stdin.read())"
        )
        cfg_path.write_text(
            f"""
timezone = "Asia/Tokyo"
db_path = {str(db_path)!r}
initial_mode = "seed"
allow_private_urls = true

[[outputs]]
name = "jsonl-log"
type = "jsonl"
path = {str(jsonl_path)!r}
when = "on_new"
mode = "per_item"

[[outputs]]
name = "webhook-digest"
type = "webhook"
url = "{base_url}/webhook"
when = "on_new"
mode = "digest"
[outputs.payload]
text = "{{markdown}}"

[[outputs]]
name = "cmd-sink"
type = "command"
command = [{sys.executable!r}, "-c", {cmd_script!r}]
when = "on_new"
mode = "per_item"

[[sources]]
name = "local-feed"
type = "feed"
url = "{base_url}/feed.xml"
tags = ["dev"]
""",
            encoding="utf-8",
        )

        # 1) validate
        assert rss_main(["validate", "-c", str(cfg_path)]) == 0
        assert "OK:" in capsys.readouterr().out

        # 2) First fetch seeds existing items without emitting outputs
        assert rss_main(["fetch", "-c", str(cfg_path), "--json"]) == 0
        first_res = json.loads(capsys.readouterr().out)
        assert first_res[0]["status"] == "seeded"
        assert first_res[0]["new_count"] == 0
        assert not jsonl_path.exists()
        assert srv_state.webhook_payloads == []

        # 3) Second fetch hits ETag 304 Not Modified
        assert rss_main(["fetch", "-c", str(cfg_path), "--json"]) == 0
        second_res = json.loads(capsys.readouterr().out)
        assert second_res[0]["status"] == "not_modified"

        # 4) Publish a new item on the feed server -> emits to all 3 sinks
        srv_state.etag = '"v2"'
        srv_state.body = _make_rss_xml(
            [
                ("id-1", "First Post", "https://example.com/1"),
                ("id-2", "Second Post", "https://example.com/2"),
            ]
        )
        assert rss_main(["fetch", "-c", str(cfg_path), "--json"]) == 0
        third_res = json.loads(capsys.readouterr().out)
        assert third_res[0]["status"] == "ok"
        assert third_res[0]["new_count"] == 1
        assert third_res[0]["new_items"][0]["title"] == "Second Post"

        # Verify JSONL, Webhook, and Command sinks all received the event
        jsonl_lines = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines()]
        assert len(jsonl_lines) == 1
        assert jsonl_lines[0]["event"] == "rss.item.new"
        assert jsonl_lines[0]["item"]["title"] == "Second Post"

        assert len(srv_state.webhook_payloads) == 1
        assert "Second Post" in str(srv_state.webhook_payloads[0]["text"])

        cmd_lines = [json.loads(line) for line in cmd_sink_out.read_text(encoding="utf-8").splitlines()]
        assert len(cmd_lines) == 1
        assert cmd_lines[0]["item"]["title"] == "Second Post"

        # 5) Query unread items & digest with --mark-read
        assert rss_main(["items", "-c", str(cfg_path), "--unread", "--format", "json"]) == 0
        unread = json.loads(capsys.readouterr().out)
        assert len(unread) == 1
        assert unread[0]["title"] == "Second Post"

        assert rss_main(["digest", "-c", str(cfg_path), "--unread", "--mark-read"]) == 0
        digest_md = capsys.readouterr().out
        assert "Second Post" in digest_md

        assert rss_main(["items", "-c", str(cfg_path), "--unread", "--format", "json"]) == 0
        assert json.loads(capsys.readouterr().out) == []

        # 6) list, opml export/import, cron-snippet
        assert rss_main(["list", "-c", str(cfg_path), "--json"]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert listed[0]["name"] == "local-feed"
        assert listed[0]["last_status"] == "ok"

        assert rss_main(["opml", "export", "-c", str(cfg_path)]) == 0
        opml_xml = capsys.readouterr().out
        assert "<opml" in opml_xml and f"{base_url}/feed.xml" in opml_xml

        opml_file = tmp_path / "export.opml"
        opml_file.write_text(opml_xml, encoding="utf-8")
        assert rss_main(["opml", "import", str(opml_file)]) == 0
        imported_toml = capsys.readouterr().out
        assert 'type = "feed"' in imported_toml

        assert rss_main(["cron-snippet", "-c", str(cfg_path)]) == 0
        cron_out = capsys.readouterr().out
        assert 'name = "rss-feeds"' in cron_out
        assert 'name = "rss-morning-digest"' in cron_out
    finally:
        server.shutdown()
        server.server_close()


def test_cli_init_and_cloud_prompt(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "rss.toml"
    assert rss_main(["init", str(cfg_path)]) == 0
    assert cfg_path.is_file()
    capsys.readouterr()

    # Refuses overwrite without --force
    assert rss_main(["init", str(cfg_path)]) == 1
    capsys.readouterr()

    assert rss_main(["cloud", "prompt", "-c", str(cfg_path), "--source", "favorite-sites"]) == 0
    prompt_out = capsys.readouterr().out
    assert "feeds/favorite-sites.json" in prompt_out
    assert "UNTRUSTED DATA" in prompt_out
