"""Tests for the stdlib-only local HTTP API and SPA server (`bots.rss.server`)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import pytest

from bots.rss.config import parse_config_dict
from bots.rss.server import RssUiServer


def _http_json(
    url: str, *, method: str = "GET", body: dict[str, object] | None = None
) -> tuple[int, dict[str, object]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            parsed: object = json.loads(resp.read().decode("utf-8"))
            assert isinstance(parsed, dict)
            return int(resp.status), {str(k): v for k, v in parsed.items()}
    except urllib.error.HTTPError as exc:
        parsed_err: object = json.loads(exc.read().decode("utf-8"))
        assert isinstance(parsed_err, dict)
        return int(exc.code), {str(k): v for k, v in parsed_err.items()}


def _http_text(url: str) -> tuple[int, str, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            raw_body: bytes = resp.read()
            ctype = str(resp.headers.get("Content-Type", ""))
            return int(resp.status), raw_body.decode("utf-8"), ctype
    except urllib.error.HTTPError as exc:
        raw_err: bytes = exc.read()
        ctype_err = str(exc.headers.get("Content-Type", "")) if exc.headers else ""
        return int(exc.code), raw_err.decode("utf-8"), ctype_err


def _start_mock_feed_server() -> tuple[ThreadingHTTPServer, str]:
    rss_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>UI Feed</title>'
        b"<item><guid>ui-1</guid><title>Hello UI</title><link>https://example.com/ui-1</link>"
        b"<description>Plain summary for UI test.</description></item></channel></rss>"
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml")
            self.end_headers()
            self.wfile.write(rss_xml)

        @override
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}/feed.xml"


def test_ui_server_api_and_static_serving(tmp_path: Path) -> None:
    feed_srv, feed_url = _start_mock_feed_server()
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<html><body>RSS SPA OK</body></html>", encoding="utf-8")
    (dist_dir / "app.js").write_text("console.log('ok');", encoding="utf-8")

    cfg = parse_config_dict(
        {
            "db_path": str(tmp_path / "rss.db"),
            "initial_mode": "emit",
            "allow_private_urls": True,
            "tag_rules": [{"tag": "ui-auto", "keywords": ["Hello UI"]}],
            "sources": [
                {"name": "demo-feed", "type": "feed", "url": feed_url, "tags": ["dev"]},
                {
                    "name": "demo-cloud",
                    "type": "cloud_watch",
                    "provider": "claude_cloud",
                    "github_repo": "alice/my-rss-feeds",
                    "output_file": "feeds/demo-cloud.json",
                    "targets": ["https://example.com/news"],
                    "tags": ["watch"],
                },
            ],
        }
    )

    ui_srv = RssUiServer(("127.0.0.1", 0), cfg, dist_dir=dist_dir)
    ui_port = ui_srv.server_address[1]
    base = f"http://127.0.0.1:{ui_port}"
    threading.Thread(target=ui_srv.serve_forever, daemon=True).start()

    try:
        # Health & static SPA + asset + deep link fallback
        st, health = _http_json(f"{base}/api/v1/health")
        assert st == 200 and health["ok"] is True

        st, html, ctype = _http_text(f"{base}/")
        assert st == 200 and "RSS SPA OK" in html and "text/html" in ctype

        st, js, _ = _http_text(f"{base}/app.js")
        assert st == 200 and "console.log" in js

        st, fallback, _ = _http_text(f"{base}/sources/demo-feed")
        assert st == 200 and "RSS SPA OK" in fallback

        # Path traversal blocked
        st, _body, _ = _http_text(f"{base}/../rss.db")
        assert st in {400, 404}

        # Trigger fetch via API
        st, fetch_res = _http_json(f"{base}/api/v1/fetch", method="POST", body={"kind": "feed"})
        assert st == 200
        results = fetch_res["results"]
        assert isinstance(results, list) and len(results) == 1
        assert results[0]["new_count"] == 1

        # List sources & items (verifying auto-tagged item & dynamic tag counts)
        st, sources_res = _http_json(f"{base}/api/v1/sources")
        assert st == 200 and sources_res["total_unread"] == 1
        tags_summary = sources_res["tags"]
        assert isinstance(tags_summary, list)
        assert any(isinstance(t, dict) and t.get("tag") == "ui-auto" for t in tags_summary)

        st, items_res = _http_json(f"{base}/api/v1/items?unread=true&q=Hello")
        assert st == 200 and items_res["count"] == 1
        items_list = items_res["items"]
        assert isinstance(items_list, list)
        item_key = str(items_list[0]["item_key"])

        # Star & unstar
        st, star_res = _http_json(
            f"{base}/api/v1/items/star", method="POST", body={"item_keys": [item_key], "starred": True}
        )
        assert st == 200 and star_res["total_starred"] == 1
        st, starred_items = _http_json(f"{base}/api/v1/items?starred=true")
        assert st == 200 and starred_items["count"] == 1
        st, unstar_res = _http_json(
            f"{base}/api/v1/items/star", method="POST", body={"item_keys": [item_key], "starred": False}
        )
        assert st == 200 and unstar_res["total_starred"] == 0

        # Retag endpoint
        st, retag_res = _http_json(f"{base}/api/v1/retag", method="POST", body={})
        assert st == 200 and retag_res["updated"] == 0

        # Mark read & mark unread
        st, mr_res = _http_json(f"{base}/api/v1/items/mark-read", method="POST", body={"item_keys": [item_key]})
        assert st == 200 and mr_res["updated"] == 1 and mr_res["total_unread"] == 0

        st, mu_res = _http_json(f"{base}/api/v1/items/mark-unread", method="POST", body={"item_keys": [item_key]})
        assert st == 200 and mu_res["updated"] == 1 and mu_res["total_unread"] == 1

        # Cloud prompt API
        st, prompt_res = _http_json(f"{base}/api/v1/cloud/prompt?source=demo-cloud")
        assert st == 200
        assert "feeds/demo-cloud.json" in str(prompt_res["prompt"])

        # Reject non-cloud source prompt
        st, _err = _http_json(f"{base}/api/v1/cloud/prompt?source=demo-feed")
        assert st == 400
    finally:
        ui_srv.shutdown()
        ui_srv.server_close()
        feed_srv.shutdown()
        feed_srv.server_close()


def test_ui_server_missing_dist_renders_build_instructions(tmp_path: Path) -> None:
    cfg = parse_config_dict({"db_path": str(tmp_path / "rss.db")})
    ui_srv = RssUiServer(("127.0.0.1", 0), cfg, dist_dir=tmp_path / "missing-dist")
    base = f"http://127.0.0.1:{ui_srv.server_address[1]}"
    threading.Thread(target=ui_srv.serve_forever, daemon=True).start()
    try:
        st, html, _ = _http_text(f"{base}/")
        assert st == 200
        assert "npm run build" in html
    finally:
        ui_srv.shutdown()
        ui_srv.server_close()


@pytest.mark.parametrize("bad_path", ["/api/v1/does-not-exist"])
def test_ui_server_unknown_api_404(tmp_path: Path, bad_path: str) -> None:
    cfg = parse_config_dict({"db_path": str(tmp_path / "rss.db")})
    ui_srv = RssUiServer(("127.0.0.1", 0), cfg, dist_dir=tmp_path)
    base = f"http://127.0.0.1:{ui_srv.server_address[1]}"
    threading.Thread(target=ui_srv.serve_forever, daemon=True).start()
    try:
        st, _ = _http_json(f"{base}{bad_path}")
        assert st == 404
    finally:
        ui_srv.shutdown()
        ui_srv.server_close()
