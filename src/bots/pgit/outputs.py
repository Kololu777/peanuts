"""Pluggable output sinks (command stdin JSON, HTTP webhook, JSONL) and optional desktop notifications (stdlib only)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

OutputType = Literal["command", "webhook", "jsonl"]
OutputWhen = Literal["always", "on_success", "on_failure"]

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class OutputDeliveryError(RuntimeError):
    """Raised when an output sink fails validation or delivery."""


@dataclass(frozen=True)
class OutputConfig:
    """Configuration for a single output sink."""

    name: str
    type: OutputType
    when: OutputWhen = "always"
    command: tuple[str, ...] | None = None
    cwd: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    payload: dict[str, object] | None = None
    path: Path | None = None
    timeout_seconds: float = 30.0


@dataclass(frozen=True)
class OutputDeliveryResult:
    """Outcome of delivering a completion event to one output sink."""

    output_name: str
    output_type: OutputType
    succeeded: bool
    skipped: bool = False
    detail: str = ""
    error: str | None = None


def expand_env_vars(raw: str, environ: Mapping[str, str] | None = None) -> str:
    """Expand `${VAR}` placeholders from `environ` (defaults to `os.environ`)."""
    env_map = os.environ if environ is None else environ

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        if var_name not in env_map:
            raise OutputDeliveryError(f"Environment variable ${{{var_name}}} is not set")
        return env_map[var_name]

    return _ENV_VAR_RE.sub(_replace, raw)


def _expand_nested_payload(value: object, event: Mapping[str, object], environ: Mapping[str, str]) -> object:
    if isinstance(value, str):
        expanded = expand_env_vars(value, environ)
        for key, item in event.items():
            placeholder = "{" + key + "}"
            if placeholder in expanded:
                expanded = expanded.replace(placeholder, "" if item is None else str(item))
        return expanded
    if isinstance(value, list):
        return [_expand_nested_payload(v, event, environ) for v in value]
    if isinstance(value, dict):
        return {str(k): _expand_nested_payload(v, event, environ) for k, v in value.items()}
    return value


def _should_deliver(when: OutputWhen, succeeded: bool) -> bool:
    if when == "always":
        return True
    if when == "on_success":
        return succeeded
    return not succeeded


def deliver_output(
    cfg: OutputConfig,
    event: Mapping[str, object],
    *,
    succeeded: bool,
    environ: Mapping[str, str] | None = None,
) -> OutputDeliveryResult:
    """Deliver `event` to a single configured sink without raising."""
    if not _should_deliver(cfg.when, succeeded):
        return OutputDeliveryResult(
            output_name=cfg.name,
            output_type=cfg.type,
            succeeded=True,
            skipped=True,
            detail=f"skipped (when={cfg.when})",
        )

    env_map = os.environ if environ is None else environ
    try:
        if cfg.type == "jsonl":
            if cfg.path is None:
                raise OutputDeliveryError("jsonl output requires 'path'")
            cfg.path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(dict(event), ensure_ascii=False) + "\n"
            with cfg.path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            return OutputDeliveryResult(
                output_name=cfg.name,
                output_type="jsonl",
                succeeded=True,
                detail=str(cfg.path),
            )

        if cfg.type == "webhook":
            if not cfg.url:
                raise OutputDeliveryError("webhook output requires 'url'")
            url = expand_env_vars(cfg.url, env_map)
            headers = {"Content-Type": "application/json; charset=utf-8"}
            for h_key, h_val in cfg.headers.items():
                headers[h_key] = expand_env_vars(h_val, env_map)
            body_obj = _expand_nested_payload(cfg.payload, event, env_map) if cfg.payload is not None else dict(event)
            body_bytes = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=cfg.timeout_seconds) as resp:  # noqa: S310
                code = int(resp.status)
            return OutputDeliveryResult(
                output_name=cfg.name,
                output_type="webhook",
                succeeded=200 <= code < 300,
                detail=f"HTTP {code}",
                error=None if 200 <= code < 300 else f"HTTP status {code}",
            )

        if cfg.type == "command":
            if not cfg.command:
                raise OutputDeliveryError("command output requires non-empty 'command' array")
            child_env = dict(env_map)
            for e_key, e_val in cfg.env.items():
                child_env[e_key] = expand_env_vars(e_val, env_map)
            stdin_json = json.dumps(dict(event), ensure_ascii=False)
            completed = subprocess.run(
                list(cfg.command),
                input=stdin_json,
                text=True,
                capture_output=True,
                cwd=str(cfg.cwd) if cfg.cwd is not None else None,
                env=child_env,
                timeout=cfg.timeout_seconds,
                check=False,
            )
            ok = completed.returncode == 0
            return OutputDeliveryResult(
                output_name=cfg.name,
                output_type="command",
                succeeded=ok,
                detail=f"exit {completed.returncode}",
                error=None if ok else (completed.stderr.strip() or f"exit {completed.returncode}"),
            )

        raise OutputDeliveryError(f"Unsupported output type: {cfg.type}")
    except (OSError, subprocess.SubprocessError, urllib.error.URLError, OutputDeliveryError, ValueError) as exc:
        return OutputDeliveryResult(
            output_name=cfg.name,
            output_type=cfg.type,
            succeeded=False,
            error=str(exc),
        )


def deliver_all_outputs(
    outputs: Sequence[OutputConfig],
    event: Mapping[str, object],
    *,
    succeeded: bool,
    environ: Mapping[str, str] | None = None,
) -> tuple[OutputDeliveryResult, ...]:
    """Deliver `event` across all configured sinks in order."""
    return tuple(deliver_output(cfg, event, succeeded=succeeded, environ=environ) for cfg in outputs)


def send_desktop_notification(title: str, body: str) -> bool:
    """Send a best-effort OS desktop notification via direct array exec (never raises)."""
    clean_title = " ".join(title.split())[:120]
    clean_body = " ".join(body.split())[:300]
    try:
        if sys.platform.startswith("linux"):
            notify_bin = shutil.which("notify-send")
            if not notify_bin:
                return False
            res = subprocess.run(
                [notify_bin, "--app-name=pgit", "--", clean_title, clean_body],
                capture_output=True,
                timeout=5.0,
                check=False,
            )
            return res.returncode == 0
        if sys.platform == "darwin":
            osa_bin = shutil.which("osascript")
            if not osa_bin:
                return False
            script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
            res = subprocess.run(
                [osa_bin, "-e", script, clean_title, clean_body],
                capture_output=True,
                timeout=5.0,
                check=False,
            )
            return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    return False
