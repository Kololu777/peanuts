"""Stdlib-only local HTTP API and SPA static file server for `prss ui` (no external dependencies)."""

from __future__ import annotations

import json
import logging
import mimetypes
import threading
import urllib.parse
import webbrowser
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast, override

from bots.rss.cloud import build_cloud_watch_prompt
from bots.rss.config import RssBotConfig
from bots.rss.models import SourceKind
from bots.rss.runner import collect_cloud_sources, dispatch_cloud_sources, fetch_sources
from bots.rss.state import RssStateStore

DEFAULT_UI_HOST = "127.0.0.1"
DEFAULT_UI_PORT = 8791
DEFAULT_DIST_DIR = Path(__file__).resolve().parent / "frontend" / "dist"
_MAX_REQUEST_BODY_BYTES = 1024 * 1024

_MISSING_DIST_HTML = """<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Peanuts RSS UI — Build Required</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 680px; margin: 48px auto; padding: 0 20px; line-height: 1.6; color: #1f2937; }
    pre { background: #111827; color: #f9fafb; padding: 14px 16px; border-radius: 8px; overflow-x: auto; }
    code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  </style>
</head>
<body>
  <h1>Peanuts RSS UI (<code>prss ui</code>)</h1>
  <p>API サーバーは稼働中ですが、React フロントエンドのビルド成果物 (<code>src/bots/rss/frontend/dist/</code>) がまだ生成されていません。</p>
  <pre>cd src/bots/rss/frontend
npm install
npm run build</pre>
  <p>開発モードで起動する場合は別ターミナルで <code>npm run dev</code> を実行してください。</p>
</body>
</html>
"""


def _parse_since_param(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    unit_map = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
    if len(cleaned) >= 2 and cleaned[:-1].isdigit() and cleaned[-1].lower() in unit_map:
        amount = int(cleaned[:-1])
        unit = unit_map[cleaned[-1].lower()]
        return (datetime.now(UTC) - timedelta(**{unit: amount})).isoformat()
    iso_candidate = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    dt = datetime.fromisoformat(iso_candidate)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def _safe_static_path(dist_dir: Path, raw_path: str) -> Path | None:
    rel = raw_path.lstrip("/")
    if not rel:
        rel = "index.html"
    resolved_root = dist_dir.resolve()
    candidate = (resolved_root / rel).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return None
    if candidate.is_file():
        return candidate
    return None


def _resolve_source_icon(
    *,
    config_icon: str | None,
    discovered_icon: str | None,
    source_url: str | None,
    targets: tuple[str, ...],
) -> str | None:
    if config_icon and config_icon.startswith(("http://", "https://")):
        return config_icon
    if discovered_icon and discovered_icon.startswith(("http://", "https://")):
        return discovered_icon
    candidate_url = source_url or (targets[0] if targets else None)
    if candidate_url and candidate_url.startswith(("http://", "https://")):
        host = urllib.parse.urlsplit(candidate_url).hostname
        if host and "." in host and host not in {"localhost"}:
            return f"https://www.google.com/s2/favicons?domain={urllib.parse.quote(host, safe='')}&sz=64"
    return None


class RssUiServer(ThreadingHTTPServer):
    """ThreadingHTTPServer holding validated RSS bot config, lock, and dist path."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        config: RssBotConfig,
        *,
        dist_dir: Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.rss_config = config
        self.dist_dir = (dist_dir or DEFAULT_DIST_DIR).resolve()
        self.rss_logger = logger or logging.getLogger("bots.rss.ui")
        self.db_lock = threading.Lock()
        super().__init__(server_address, _RssUiRequestHandler)


class _RssUiRequestHandler(BaseHTTPRequestHandler):
    @property
    def _ui_server(self) -> RssUiServer:
        return cast(RssUiServer, self.server)

    @override
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        self._ui_server.rss_logger.debug("http %s - %s", self.address_string(), format % args)

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, object]:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length < 0 or length > _MAX_REQUEST_BODY_BYTES:
            raise ValueError("Request body size out of bounds")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return cast(dict[str, object], parsed)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path.startswith("/api/v1/"):
            self._handle_api_get(path, qs)
            return

        self._serve_static(path)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if not path.startswith("/api/v1/"):
            self._send_json(404, {"error": "Not found"})
            return
        self._handle_api_post(path)

    def _serve_static(self, path: str) -> None:
        dist_dir = self._ui_server.dist_dir
        if not dist_dir.is_dir():
            self._send_bytes(200, _MISSING_DIST_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return

        if ".." in path.split("/"):
            self._send_json(400, {"error": "Invalid path"})
            return

        file_path = _safe_static_path(dist_dir, path)
        if file_path is None:
            # SPA fallback for non-asset routes
            if "." in Path(path).name:
                self._send_json(404, {"error": "Asset not found"})
                return
            index_path = dist_dir / "index.html"
            if not index_path.is_file():
                self._send_bytes(200, _MISSING_DIST_HTML.encode("utf-8"), "text/html; charset=utf-8")
                return
            file_path = index_path

        mime, _enc = mimetypes.guess_type(str(file_path))
        content_type = mime or "application/octet-stream"
        if content_type.startswith(("text/", "application/javascript", "application/json")):
            content_type = f"{content_type}; charset=utf-8"
        self._send_bytes(200, file_path.read_bytes(), content_type)

    def _handle_api_get(self, path: str, qs: dict[str, list[str]]) -> None:
        cfg = self._ui_server.rss_config

        if path == "/api/v1/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "sources_count": len(cfg.sources),
                    "timezone": cfg.timezone_name,
                    "db_path": str(cfg.db_path),
                },
            )
            return

        if path == "/api/v1/sources":
            with self._ui_server.db_lock, RssStateStore(cfg.db_path) as state:
                states = state.list_source_states()
                pending_by_source: dict[str, int] = {}
                for task in state.list_cloud_tasks(status="pending"):
                    pending_by_source[task.source_name] = pending_by_source.get(task.source_name, 0) + 1
                total_unread = state.count_unread()
                total_starred = state.count_starred()
                tag_counts = [{"tag": t, "count": c} for t, c in state.list_tag_counts()]
                sources_payload = []
                for src in cfg.sources:
                    st = states.get(src.name)
                    icon_url = _resolve_source_icon(
                        config_icon=src.icon_url,
                        discovered_icon=st.icon_url if st else None,
                        source_url=src.url,
                        targets=src.targets,
                    )
                    sources_payload.append(
                        {
                            "name": src.name,
                            "type": src.type,
                            "provider": src.provider or "local",
                            "enabled": src.enabled,
                            "tags": list(src.tags),
                            "url": src.url,
                            "targets": list(src.targets),
                            "topic": src.topic,
                            "github_repo": src.github_repo,
                            "output_file": src.output_file,
                            "icon_url": icon_url,
                            "unread": state.count_unread(src.name),
                            "pending_cloud_tasks": pending_by_source.get(src.name, 0),
                            "last_status": st.last_status if st else None,
                            "last_fetched_at": st.last_fetched_at if st else None,
                            "last_error": st.last_error if st else None,
                        }
                    )
            self._send_json(
                200,
                {
                    "total_unread": total_unread,
                    "total_starred": total_starred,
                    "tags": tag_counts,
                    "sources": sources_payload,
                },
            )
            return

        if path == "/api/v1/items":
            source_name = (qs.get("source") or [None])[0] or None
            tag = (qs.get("tag") or [None])[0] or None
            query = (qs.get("q") or [None])[0] or None
            unread_raw = (qs.get("unread") or ["false"])[0].lower()
            unread_only = unread_raw in {"1", "true", "yes"}
            starred_raw = (qs.get("starred") or ["false"])[0].lower()
            starred_only = starred_raw in {"1", "true", "yes"}
            limit_raw = (qs.get("limit") or ["100"])[0]
            try:
                limit = max(1, min(500, int(limit_raw)))
                since_iso = _parse_since_param((qs.get("since") or [None])[0])
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return

            with self._ui_server.db_lock, RssStateStore(cfg.db_path) as state:
                items = state.query_items(
                    source_name=source_name,
                    tag=tag,
                    unread_only=unread_only,
                    starred_only=starred_only,
                    since_iso=since_iso,
                    query=query,
                    limit=limit,
                )
                total_unread = state.count_unread()
            self._send_json(
                200,
                {
                    "count": len(items),
                    "total_unread": total_unread,
                    "items": [item.to_dict() for item in items],
                },
            )
            return

        if path == "/api/v1/cloud/prompt":
            source_name = (qs.get("source") or [""])[0].strip()
            match = next((s for s in cfg.sources if s.name == source_name), None)
            if match is None:
                self._send_json(404, {"error": f"Unknown source: {source_name!r}"})
                return
            if match.type != "cloud_watch":
                self._send_json(400, {"error": f"Source {source_name!r} is not a cloud_watch source"})
                return
            self._send_json(
                200,
                {
                    "source_name": match.name,
                    "provider": match.provider,
                    "output_file": match.output_file,
                    "github_repo": match.github_repo,
                    "prompt": build_cloud_watch_prompt(match),
                },
            )
            return

        self._send_json(404, {"error": f"Unknown API endpoint: {path}"})

    def _handle_api_post(self, path: str) -> None:
        cfg = self._ui_server.rss_config
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return

        if path == "/api/v1/items/mark-read":
            raw_keys = body.get("item_keys")
            item_keys = [str(k) for k in raw_keys] if isinstance(raw_keys, list) else []
            source_name = str(body["source"]) if isinstance(body.get("source"), str) and body["source"] else None
            all_items = bool(body.get("all", False))
            with self._ui_server.db_lock, RssStateStore(cfg.db_path) as state:
                updated = state.mark_read(item_keys=item_keys, source_name=source_name, all_items=all_items)
                total_unread = state.count_unread()
            self._send_json(200, {"updated": updated, "total_unread": total_unread})
            return

        if path == "/api/v1/items/mark-unread":
            raw_keys = body.get("item_keys")
            if not isinstance(raw_keys, list) or not raw_keys:
                self._send_json(400, {"error": "'item_keys' must be a non-empty list"})
                return
            item_keys = [str(k) for k in raw_keys]
            with self._ui_server.db_lock, RssStateStore(cfg.db_path) as state:
                updated = state.mark_unread(item_keys=item_keys)
                total_unread = state.count_unread()
            self._send_json(200, {"updated": updated, "total_unread": total_unread})
            return

        if path == "/api/v1/items/star":
            raw_keys = body.get("item_keys")
            if not isinstance(raw_keys, list) or not raw_keys:
                self._send_json(400, {"error": "'item_keys' must be a non-empty list"})
                return
            starred = bool(body.get("starred", True))
            item_keys = [str(k) for k in raw_keys]
            with self._ui_server.db_lock, RssStateStore(cfg.db_path) as state:
                updated = state.set_starred(item_keys=item_keys, starred=starred)
                total_starred = state.count_starred()
            self._send_json(200, {"updated": updated, "total_starred": total_starred})
            return

        if path == "/api/v1/retag":
            with self._ui_server.db_lock, RssStateStore(cfg.db_path) as state:
                updated = state.retag_items(cfg.tag_rules)
            self._send_json(200, {"updated": updated})
            return

        if path == "/api/v1/fetch":
            source_name = str(body["source"]) if isinstance(body.get("source"), str) and body["source"] else None
            raw_kind = body.get("kind")
            kind: SourceKind | None = None
            if raw_kind in {"feed", "cloud_watch"}:
                kind = cast(SourceKind, raw_kind)
            emit_outputs = bool(body.get("emit_outputs", True))
            with self._ui_server.db_lock, RssStateStore(cfg.db_path) as state:
                try:
                    results = fetch_sources(
                        cfg,
                        state,
                        source_names=(source_name,) if source_name else (),
                        kind=kind,
                        emit_outputs=emit_outputs,
                        logger=self._ui_server.rss_logger,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
            self._send_json(200, {"results": [r.to_dict() for r in results]})
            return

        if path == "/api/v1/cloud/dispatch":
            source_name = str(body["source"]) if isinstance(body.get("source"), str) and body["source"] else None
            with self._ui_server.db_lock, RssStateStore(cfg.db_path) as state:
                try:
                    results = dispatch_cloud_sources(
                        cfg,
                        state,
                        source_names=(source_name,) if source_name else (),
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
            self._send_json(200, {"results": [r.to_dict() for r in results]})
            return

        if path == "/api/v1/cloud/collect":
            source_name = str(body["source"]) if isinstance(body.get("source"), str) and body["source"] else None
            emit_outputs = bool(body.get("emit_outputs", True))
            with self._ui_server.db_lock, RssStateStore(cfg.db_path) as state:
                try:
                    results = collect_cloud_sources(
                        cfg,
                        state,
                        source_names=(source_name,) if source_name else (),
                        emit_outputs=emit_outputs,
                        logger=self._ui_server.rss_logger,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
            self._send_json(200, {"results": [r.to_dict() for r in results]})
            return

        self._send_json(404, {"error": f"Unknown API endpoint: {path}"})


def serve_ui(
    config: RssBotConfig,
    *,
    host: str = DEFAULT_UI_HOST,
    port: int = DEFAULT_UI_PORT,
    dist_dir: Path | None = None,
    open_browser: bool = False,
    logger: logging.Logger | None = None,
) -> int:
    """Start the local RSS UI HTTP server and block until Ctrl-C."""
    server = RssUiServer((host, port), config, dist_dir=dist_dir, logger=logger)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}/"
    print(f"Peanuts RSS UI listening on {url}")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Peanuts RSS UI...")
    finally:
        server.server_close()
    return 0
