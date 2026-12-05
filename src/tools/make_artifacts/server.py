"""Zero-dependency local HTTP server for browsing and managing HTML artifacts (stdlib only)."""

from __future__ import annotations

import json
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import override
from urllib.parse import parse_qs, unquote, urlparse

from tools.make_artifacts.config import ArtifactsConfig
from tools.make_artifacts.store import (
    VALID_KINDS,
    ArtifactExistsError,
    ArtifactNotFoundError,
    ArtifactStore,
    ArtifactStoreError,
    normalize_kind,
)

MAX_JSON_BODY_BYTES = 20 * 1024 * 1024  # 20 MiB cap for HTML uploads via local API


class ArtifactsServerState:
    """Thread-safe wrapper around ArtifactStore for concurrent HTTP requests."""

    def __init__(self, cfg: ArtifactsConfig) -> None:
        self.config = cfg
        self.store = ArtifactStore(cfg.artifacts_dir, site_title=cfg.site_title)
        self.lock = threading.Lock()
        self.store.ensure_initialized()


def _make_handler(state: ArtifactsServerState) -> type[BaseHTTPRequestHandler]:
    class ArtifactsRequestHandler(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: dict[str, object]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

        def _read_json_body(self) -> dict[str, object]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                content_length = int(raw_len)
            except ValueError as exc:
                raise ArtifactStoreError("Invalid Content-Length header") from exc
            if content_length < 0 or content_length > MAX_JSON_BODY_BYTES:
                raise ArtifactStoreError(f"Request body too large (max {MAX_JSON_BODY_BYTES} bytes)")
            raw = self.rfile.read(content_length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ArtifactStoreError(f"Invalid JSON payload: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ArtifactStoreError("JSON payload must be an object")
            return {str(k): v for k, v in parsed.items()}

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                with state.lock:
                    viewer_path = state.store.write_viewer_html()
                    body = viewer_path.read_bytes()
                self._send_bytes(HTTPStatus.OK, body, "text/html; charset=utf-8")
                return

            if path == "/manifest.json":
                with state.lock:
                    records = state.store.scan_artifacts(prune=True)
                    payload: dict[str, object] = {
                        "version": 1,
                        "site_title": state.config.site_title,
                        "count": len(records),
                        "artifacts": [r.to_dict() for r in records],
                    }
                self._send_json(HTTPStatus.OK, payload)
                return

            if path == "/api/health":
                with state.lock:
                    _, count = state.store.compute_revision()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "mode": "server",
                        "artifacts_dir": str(state.store.root_dir),
                        "site_title": state.config.site_title,
                        "count": count,
                    },
                )
                return

            if path == "/api/version":
                with state.lock:
                    revision, count = state.store.compute_revision()
                self._send_json(HTTPStatus.OK, {"revision": revision, "count": count})
                return

            if path == "/api/artifacts":
                qs = parse_qs(parsed.query)
                raw_kind = qs.get("kind", [None])[0]
                kind = normalize_kind(raw_kind) if raw_kind in VALID_KINDS else None
                project = qs.get("project", [None])[0]
                tag = qs.get("tag", [None])[0]
                query = qs.get("q", [None])[0]
                pinned_only = qs.get("pinned", ["0"])[0] in ("1", "true", "yes")
                with state.lock:
                    records = state.store.list_artifacts(
                        kind=kind,
                        project=project,
                        tag=tag,
                        query=query,
                        pinned_only=pinned_only,
                        auto_scan=True,
                    )
                self._send_json(
                    HTTPStatus.OK,
                    {"count": len(records), "artifacts": [r.to_dict() for r in records]},
                )
                return

            if path.startswith("/api/artifacts/"):
                artifact_id = unquote(path[len("/api/artifacts/") :]).strip("/")
                try:
                    with state.lock:
                        rec = state.store.get_artifact(artifact_id, auto_scan=True)
                except ArtifactNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except ArtifactStoreError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "artifact": rec.to_dict(),
                        "viewer_url": state.config.viewer_url(rec.id),
                        "direct_url": state.config.direct_url(rec.id),
                    },
                )
                return

            if path.startswith("/artifacts/"):
                filename = unquote(path[len("/artifacts/") :])
                if "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(".html"):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid artifact path"})
                    return
                artifact_id = filename[:-5]
                try:
                    with state.lock:
                        html_path = state.store.artifact_file_path(artifact_id)
                        if not html_path.is_file():
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Artifact not found: {artifact_id}"})
                            return
                        body = html_path.read_bytes()
                except ArtifactStoreError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_bytes(HTTPStatus.OK, body, "text/html; charset=utf-8")
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/api/artifacts":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {parsed.path}"})
                return
            try:
                body = self._read_json_body()
                raw_html = body.get("html")
                if not isinstance(raw_html, str) or not raw_html.strip():
                    raise ArtifactStoreError("Field 'html' must be a non-empty string")
                raw_title = body.get("title")
                raw_kind = body.get("kind")
                raw_project = body.get("project")
                raw_tags = body.get("tags")
                raw_summary = body.get("summary")
                raw_slug = body.get("slug")
                pinned = bool(body.get("pinned", False))
                overwrite = bool(body.get("overwrite", False))

                kind = normalize_kind(raw_kind) if isinstance(raw_kind, str) and raw_kind in VALID_KINDS else None
                tags_arg: list[str] | str | None = None
                if isinstance(raw_tags, str):
                    tags_arg = raw_tags
                elif isinstance(raw_tags, list):
                    tags_arg = [t for t in raw_tags if isinstance(t, str)]

                with state.lock:
                    rec = state.store.add_artifact(
                        raw_html,
                        title=raw_title if isinstance(raw_title, str) else None,
                        kind=kind,
                        project=raw_project if isinstance(raw_project, str) else None,
                        tags=tags_arg,
                        summary=raw_summary if isinstance(raw_summary, str) else None,
                        slug=raw_slug if isinstance(raw_slug, str) else None,
                        pinned=pinned,
                        overwrite=overwrite,
                    )
            except ArtifactExistsError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return
            except ArtifactStoreError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            self._send_json(
                HTTPStatus.CREATED,
                {
                    "artifact": rec.to_dict(),
                    "viewer_url": state.config.viewer_url(rec.id),
                    "direct_url": state.config.direct_url(rec.id),
                },
            )

        def do_PATCH(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not parsed.path.startswith("/api/artifacts/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {parsed.path}"})
                return
            artifact_id = unquote(parsed.path[len("/api/artifacts/") :]).strip("/")
            try:
                body = self._read_json_body()
                raw_title = body.get("title")
                raw_kind = body.get("kind")
                raw_project = body.get("project")
                raw_tags = body.get("tags")
                raw_summary = body.get("summary")
                raw_pinned = body.get("pinned")

                kind = normalize_kind(raw_kind) if isinstance(raw_kind, str) and raw_kind in VALID_KINDS else None
                tags_arg: list[str] | str | None = None
                if isinstance(raw_tags, str):
                    tags_arg = raw_tags
                elif isinstance(raw_tags, list):
                    tags_arg = [t for t in raw_tags if isinstance(t, str)]
                pinned_arg = raw_pinned if isinstance(raw_pinned, bool) else None

                with state.lock:
                    rec = state.store.update_artifact(
                        artifact_id,
                        title=raw_title if isinstance(raw_title, str) else None,
                        kind=kind,
                        project=raw_project if isinstance(raw_project, str) else None,
                        tags=tags_arg,
                        summary=raw_summary if isinstance(raw_summary, str) else None,
                        pinned=pinned_arg,
                    )
            except ArtifactNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return
            except ArtifactStoreError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.OK, {"artifact": rec.to_dict()})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not parsed.path.startswith("/api/artifacts/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {parsed.path}"})
                return
            artifact_id = unquote(parsed.path[len("/api/artifacts/") :]).strip("/")
            try:
                with state.lock:
                    rec = state.store.remove_artifact(artifact_id)
            except ArtifactNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return
            except ArtifactStoreError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"deleted": rec.to_dict()})

    return ArtifactsRequestHandler


def create_server(cfg: ArtifactsConfig) -> ThreadingHTTPServer:
    """Create (without starting forever) a ThreadingHTTPServer bound to cfg.host:cfg.port."""
    state = ArtifactsServerState(cfg)
    handler_cls = _make_handler(state)
    return ThreadingHTTPServer((cfg.host, cfg.port), handler_cls)


def serve_artifacts(cfg: ArtifactsConfig, *, open_browser: bool = False) -> int:
    """Run the local artifacts HTTP server until interrupted."""
    server = create_server(cfg)
    actual_port = server.server_address[1]
    display_host = "127.0.0.1" if cfg.host in ("0.0.0.0", "::", "") else cfg.host
    url = f"http://{display_host}:{actual_port}/"
    print(f"Peanuts Artifacts Viewer running at {url}")
    print(f"  Artifacts dir: {cfg.artifacts_dir}")
    print(f"  Direct HTMLs:  http://{display_host}:{actual_port}/artifacts/<id>.html")
    print("  Press Ctrl+C to stop.")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0
