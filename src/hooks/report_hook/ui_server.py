"""Zero-dependency local HTTP server for the PoC report-hook tuning HTML UI (stdlib only)."""

from __future__ import annotations

import json
import secrets
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override
from urllib.parse import parse_qs, urlparse

from hooks.report_hook.config import (
    ConfigError,
    ReportHookConfig,
    config_to_dict,
    dump_config_toml,
    load_config,
    parse_config_dict,
)
from hooks.report_hook.evaluator import build_artifact_target_path, evaluate_trigger
from hooks.report_hook.guide import ScopeKind, detect_repo_pin, generate_setup_guide, resolve_default_runner_command
from hooks.report_hook.metrics import TurnMetrics
from hooks.report_hook.printer_test import run_live_printer_test, run_offline_printer_tests
from hooks.report_hook.providers import ALL_PROVIDERS, ProviderName, format_stop_response
from hooks.report_hook.state import (
    ArmedProvider,
    arm_printer_test,
    read_armed_test,
    read_decision_log,
    read_test_receipt,
)

UI_HTML_PATH = Path(__file__).resolve().parent / "ui.html"


def _parse_providers_list(raw: object) -> tuple[ProviderName, ...]:
    if not isinstance(raw, list) or not raw:
        return ALL_PROVIDERS
    selected: list[ProviderName] = []
    for item in raw:
        if isinstance(item, str) and item in ("agy", "claude", "codex"):
            typed: ProviderName = "agy" if item == "agy" else ("claude" if item == "claude" else "codex")
            if typed not in selected:
                selected.append(typed)
    return tuple(selected) if selected else ALL_PROVIDERS


def _as_number(value: object, default: float = 0.0) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return default


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        return int(value)
    return default


class UIAppState:
    """Thread-safe container holding the active config path and current config."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path.expanduser().resolve()
        self._lock = threading.Lock()
        if self.config_path.is_file():
            self._config = load_config(self.config_path)
            self._exists_on_disk = True
        else:
            self._config = ReportHookConfig(source_path=self.config_path)
            self._exists_on_disk = False

    def snapshot(self) -> tuple[ReportHookConfig, bool]:
        with self._lock:
            return self._config, self._exists_on_disk

    def parse_candidate(self, raw_cfg: dict[str, object]) -> ReportHookConfig:
        return parse_config_dict(
            raw_cfg,
            base_dir=self.config_path.parent,
            source_path=self.config_path,
        )

    def save_config(self, cfg: ReportHookConfig) -> str:
        toml_text = dump_config_toml(cfg)
        with self._lock:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(self.config_path.suffix + f".{secrets.token_hex(4)}.tmp")
            tmp.write_text(toml_text, encoding="utf-8")
            tmp.replace(self.config_path)
            self._config = cfg
            self._exists_on_disk = True
        return toml_text


def _make_handler(app_state: UIAppState) -> type[BaseHTTPRequestHandler]:
    html_bytes = UI_HTML_PATH.read_bytes()

    class ReportHookUIHandler(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            # Keep terminal output quiet unless debugging
            return

        def _send_json(self, status: int, payload: dict[str, object]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, body: bytes) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, object]:
            length_str = self.headers.get("Content-Length", "0")
            try:
                length = max(0, int(length_str))
            except ValueError:
                length = 0
            if length == 0:
                return {}
            if length > 1024 * 1024:
                raise ConfigError("Request body too large")
            raw = self.rfile.read(length)
            try:
                parsed: object = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ConfigError(f"Invalid JSON payload: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ConfigError("JSON body must be an object")
            out: dict[str, object] = {}
            for k, v in parsed.items():
                if isinstance(k, str):
                    out[k] = v
            return out

        def _resolve_cfg_from_body(self, body: dict[str, object]) -> ReportHookConfig:
            raw_cfg = body.get("config")
            if isinstance(raw_cfg, dict):
                clean: dict[str, object] = {str(k): v for k, v in raw_cfg.items()}
                return app_state.parse_candidate(clean)
            cfg, _ = app_state.snapshot()
            return cfg

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            route = parsed.path

            if route in ("/", "/index.html"):
                self._send_html(html_bytes)
                return

            if route == "/api/config":
                cfg, exists_on_disk = app_state.snapshot()
                pin = detect_repo_pin()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "config": config_to_dict(cfg),
                        "config_path": str(app_state.config_path),
                        "exists_on_disk": exists_on_disk,
                        "toml": dump_config_toml(cfg),
                        "runner_command": resolve_default_runner_command(repo_url=pin.repo_url, ref=pin.ref),
                        "repo_pin": {
                            "repo_url": pin.repo_url,
                            "ref": pin.ref,
                            "is_dirty": pin.is_dirty,
                        },
                    },
                )
                return

            if route == "/api/test-status":
                cfg, _ = app_state.snapshot()
                armed = read_armed_test(cfg.state.state_dir)
                receipt = read_test_receipt(cfg.state.state_dir)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "armed": (
                            {
                                "test_id": armed.test_id,
                                "provider": armed.provider,
                                "armed_at": armed.armed_at,
                                "expires_at": armed.expires_at,
                                "expired": armed.is_expired(),
                            }
                            if armed is not None
                            else None
                        ),
                        "receipt": (
                            {
                                "test_id": receipt.test_id,
                                "provider": receipt.provider,
                                "fired_at": receipt.fired_at,
                                "decision": receipt.decision,
                                "cwd": receipt.cwd,
                                "conversation_id": receipt.conversation_id,
                            }
                            if receipt is not None
                            else None
                        ),
                    },
                )
                return

            if route == "/api/history":
                cfg, _ = app_state.snapshot()
                qs = parse_qs(parsed.query)
                raw_limit = qs.get("limit", ["30"])[0]
                try:
                    limit = max(1, min(200, int(raw_limit)))
                except ValueError:
                    limit = 30
                fired_only = qs.get("fired_only", ["false"])[0].lower() in ("1", "true", "yes")
                entries = read_decision_log(cfg.state.state_dir, limit=limit, fired_only=fired_only)
                self._send_json(HTTPStatus.OK, {"entries": list(reversed(entries))})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {route}"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            route = parsed.path

            try:
                body = self._read_json_body()

                if route == "/api/config":
                    cfg = self._resolve_cfg_from_body(body)
                    save = bool(body.get("save", True))
                    toml_text = app_state.save_config(cfg) if save else dump_config_toml(cfg)
                    _, exists_on_disk = app_state.snapshot()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "saved": save,
                            "exists_on_disk": exists_on_disk,
                            "config": config_to_dict(cfg),
                            "config_path": str(app_state.config_path),
                            "toml": toml_text,
                        },
                    )
                    return

                if route == "/api/simulate":
                    cfg = self._resolve_cfg_from_body(body)
                    raw_metrics = body.get("metrics")
                    m_dict: dict[str, object] = raw_metrics if isinstance(raw_metrics, dict) else {}
                    metrics = TurnMetrics(
                        duration_seconds=max(0.0, _as_number(m_dict.get("duration_seconds"), 0.0)),
                        tool_calls=max(0, _as_int(m_dict.get("tool_calls"), 0)),
                        assistant_turns=max(0, _as_int(m_dict.get("assistant_turns"), 0)),
                        changed_files=max(0, _as_int(m_dict.get("changed_files"), 0)),
                        changed_lines=max(0, _as_int(m_dict.get("changed_lines"), 0)),
                        transcript_found=True,
                        git_available=True,
                    )
                    artifact_path = (
                        build_artifact_target_path(cfg.artifacts.dir, cwd=app_state.config_path.parent)
                        if cfg.artifacts.dir is not None
                        else None
                    )
                    evaluation = evaluate_trigger(
                        cfg.trigger,
                        cfg.prompt,
                        metrics,
                        artifacts_dir=cfg.artifacts.dir,
                        artifact_path=artifact_path,
                    )
                    effective_fire = cfg.enabled and evaluation.should_fire
                    reason_text = evaluation.reason_text if effective_fire else ""
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "enabled": cfg.enabled,
                            "should_fire": effective_fire,
                            "matched_rules": list(evaluation.matched_rules),
                            "unmatched_rules": list(evaluation.unmatched_rules),
                            "reason_text": reason_text,
                            "responses": {
                                "agy": format_stop_response("agy", fire=effective_fire, reason=reason_text),
                                "claude": format_stop_response("claude", fire=effective_fire, reason=reason_text),
                                "codex": format_stop_response("codex", fire=effective_fire, reason=reason_text),
                            },
                        },
                    )
                    return

                if route == "/api/guide":
                    cfg = self._resolve_cfg_from_body(body)
                    providers = _parse_providers_list(body.get("providers"))
                    raw_scope = body.get("scope", "global")
                    scope: ScopeKind = "project" if raw_scope == "project" else "global"
                    raw_cmd = body.get("base_command")
                    base_cmd = raw_cmd.strip() if isinstance(raw_cmd, str) and raw_cmd.strip() else None
                    raw_repo = body.get("repo_url")
                    repo_url = raw_repo.strip() if isinstance(raw_repo, str) and raw_repo.strip() else None
                    raw_ref = body.get("ref")
                    ref = raw_ref.strip() if isinstance(raw_ref, str) and raw_ref.strip() else None
                    markdown = generate_setup_guide(
                        cfg,
                        config_path=app_state.config_path,
                        providers=providers,
                        scope=scope,
                        base_command=base_cmd,
                        repo_url=repo_url,
                        ref=ref,
                    )
                    self._send_json(HTTPStatus.OK, {"markdown": markdown})
                    return

                if route == "/api/test-fire":
                    cfg = self._resolve_cfg_from_body(body)
                    providers = _parse_providers_list(body.get("providers"))
                    checks = run_offline_printer_tests(cfg, providers=providers)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "all_passed": all(item.passed for item in checks),
                            "checks": [
                                {
                                    "provider": item.provider,
                                    "scenario": item.scenario,
                                    "passed": item.passed,
                                    "detail": item.detail,
                                }
                                for item in checks
                            ],
                        },
                    )
                    return

                if route == "/api/test-arm":
                    cfg = self._resolve_cfg_from_body(body)
                    raw_prov = body.get("provider", "any")
                    armed_prov: ArmedProvider = (
                        "agy"
                        if raw_prov == "agy"
                        else ("claude" if raw_prov == "claude" else ("codex" if raw_prov == "codex" else "any"))
                    )
                    ttl = max(10.0, min(600.0, _as_number(body.get("ttl"), 120.0)))
                    armed = arm_printer_test(cfg.state.state_dir, provider=armed_prov, ttl_seconds=ttl)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "test_id": armed.test_id,
                            "provider": armed.provider,
                            "armed_at": armed.armed_at,
                            "expires_at": armed.expires_at,
                        },
                    )
                    return

                if route == "/api/test-live":
                    cfg = self._resolve_cfg_from_body(body)
                    raw_prov = body.get("provider", "agy")
                    if raw_prov not in ("agy", "claude", "codex"):
                        raise ConfigError("provider must be one of: agy, claude, codex")
                    prov: ProviderName = "agy" if raw_prov == "agy" else ("claude" if raw_prov == "claude" else "codex")
                    timeout = max(10.0, min(180.0, _as_number(body.get("timeout"), 90.0)))
                    res = run_live_printer_test(cfg, provider=prov, timeout_seconds=timeout)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "provider": res.provider,
                            "test_id": res.test_id,
                            "passed": res.passed,
                            "echoed_ack": res.echoed_ack,
                            "message": res.message,
                            "receipt": (
                                {
                                    "test_id": res.receipt.test_id,
                                    "provider": res.receipt.provider,
                                    "fired_at": res.receipt.fired_at,
                                    "decision": res.receipt.decision,
                                }
                                if res.receipt is not None
                                else None
                            ),
                        },
                    )
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {route}"})
            except ConfigError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Internal error: {exc}"})

    return ReportHookUIHandler


def create_ui_server(
    config_path: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
) -> ThreadingHTTPServer:
    """Create a configured `ThreadingHTTPServer` for the report-hook tuning UI."""
    app_state = UIAppState(config_path)
    handler_cls = _make_handler(app_state)
    return ThreadingHTTPServer((host, port), handler_cls)


def serve_ui(
    config_path: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    open_browser: bool = True,
) -> int:
    """Start the local PoC UI server and block until Ctrl-C."""
    server = create_ui_server(config_path, host=host, port=port)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}/"
    print(f"Report Hook PoC UI running at {url}")
    print(f"Config target: {config_path.expanduser().resolve()}")
    print("Press Ctrl-C to stop.")
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
