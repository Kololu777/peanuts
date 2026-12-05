"""Tests for the zero-dependency local HTTP artifacts viewer server."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from tools.make_artifacts.config import ArtifactsConfig
from tools.make_artifacts.server import create_server


def _http_request(url: str, *, method: str = "GET", payload: dict[str, object] | None = None) -> tuple[int, str, bytes]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return int(resp.status), str(resp.headers.get("Content-Type", "")), bytes(resp.read())
    except urllib.error.HTTPError as exc:
        return int(exc.code), str(exc.headers.get("Content-Type", "")), bytes(exc.read())


def test_server_lifecycle_crud_and_live_dropped_file_detection(tmp_path: Path) -> None:
    cfg = ArtifactsConfig(
        artifacts_dir=(tmp_path / "hub").resolve(),
        host="127.0.0.1",
        port=0,
        site_title="Test Hub",
    )
    server = create_server(cfg)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. Index viewer HTML
        status, ctype, body = _http_request(f"{base}/")
        assert status == 200
        assert "text/html" in ctype
        assert b"Test Hub" in body

        # 2. Health & version
        status, _, body = _http_request(f"{base}/api/health")
        assert status == 200
        health = json.loads(body)
        assert health["ok"] is True
        assert health["mode"] == "server"

        status, _, body = _http_request(f"{base}/api/version")
        assert status == 200
        rev1 = json.loads(body)["revision"]

        # 3. POST /api/artifacts
        status, _, body = _http_request(
            f"{base}/api/artifacts",
            method="POST",
            payload={
                "html": "<!DOCTYPE html><html><head><title>API Report</title></head><body><h1>Hello Scope</h1></body></html>",
                "kind": "report",
                "project": "peanuts",
                "tags": ["scope", "demo"],
                "slug": "api-report",
            },
        )
        assert status == 201
        created = json.loads(body)
        assert created["artifact"]["id"] == "api-report"

        # 4. Direct HTML endpoint (Scope target URL)
        status, ctype, body = _http_request(f"{base}/artifacts/api-report.html")
        assert status == 200
        assert "text/html" in ctype
        assert b"Hello Scope" in body

        # 5. Version changes on update & manual file drop
        status, _, body = _http_request(f"{base}/api/version")
        rev2 = json.loads(body)["revision"]
        assert rev2 != rev1

        (cfg.artifacts_dir / "artifacts" / "dropped-note.html").write_text(
            "<html><head><title>Dropped</title></head><body>Dropped Body</body></html>",
            encoding="utf-8",
        )
        status, _, body = _http_request(f"{base}/manifest.json")
        assert status == 200
        manifest = json.loads(body)
        ids = {item["id"] for item in manifest["artifacts"]}
        assert ids == {"api-report", "dropped-note"}

        # 6. PATCH pin toggle
        status, _, body = _http_request(
            f"{base}/api/artifacts/api-report",
            method="PATCH",
            payload={"pinned": True},
        )
        assert status == 200
        assert json.loads(body)["artifact"]["pinned"] is True

        # 7. Path traversal rejected
        status, _, _ = _http_request(f"{base}/artifacts/..%2Fsecret.html")
        assert status == 400

        # 8. DELETE artifact
        status, _, body = _http_request(f"{base}/api/artifacts/api-report", method="DELETE")
        assert status == 200
        assert json.loads(body)["deleted"]["id"] == "api-report"

        status, _, _ = _http_request(f"{base}/artifacts/api-report.html")
        assert status == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()
