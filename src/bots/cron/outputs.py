"""Pluggable output sinks (command stdin JSON, HTTP webhook, JSONL) for the cron bot (stdlib only)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

OutputType = Literal["command", "webhook", "jsonl"]
OutputWhen = Literal["always", "on_success", "on_failure"]

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_KILL_GRACE_SECONDS = 5.0


class _EmittableResult(Protocol):
    @property
    def job_name(self) -> str: ...

    @property
    def scheduled_for(self) -> datetime: ...

    @property
    def started_at(self) -> datetime: ...

    @property
    def finished_at(self) -> datetime: ...

    @property
    def returncode(self) -> int | None: ...

    @property
    def stdout(self) -> str: ...

    @property
    def stderr(self) -> str: ...

    @property
    def timed_out(self) -> bool: ...

    @property
    def error(self) -> str | None: ...

    @property
    def run_log_path(self) -> Path | None: ...

    @property
    def succeeded(self) -> bool: ...


@dataclass(frozen=True)
class OutputConfig:
    """Configuration for a single output sink."""

    name: str
    type: OutputType
    when: OutputWhen = "always"
    command: str | tuple[str, ...] | None = None
    cwd: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    payload: dict[str, object] | None = None
    path: Path | None = None
    timeout_seconds: float = 30.0


@dataclass(frozen=True)
class OutputDeliveryResult:
    """Outcome of delivering a job result to one output sink."""

    output_name: str
    output_type: OutputType
    succeeded: bool
    skipped: bool = False
    detail: str = ""
    error: str | None = None


def _result_status(result: _EmittableResult) -> str:
    if result.succeeded:
        return "ok"
    if result.timed_out:
        return "timeout"
    if result.error is not None:
        return "error"
    return "failed"


def build_event_payload(result: _EmittableResult) -> dict[str, object]:
    """Build the standardized JSON-serializable completion event for a job run."""
    duration = round((result.finished_at - result.started_at).total_seconds(), 6)
    return {
        "schema_version": 1,
        "event": "cron.job.completed",
        "job_name": result.job_name,
        "status": _result_status(result),
        "succeeded": result.succeeded,
        "returncode": result.returncode,
        "timed_out": result.timed_out,
        "error": result.error,
        "scheduled_for": result.scheduled_for.isoformat(),
        "started_at": result.started_at.isoformat(),
        "finished_at": result.finished_at.isoformat(),
        "duration_seconds": duration,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "run_log_path": str(result.run_log_path) if result.run_log_path is not None else None,
    }


def should_emit(when: OutputWhen, *, succeeded: bool) -> bool:
    """Return True if an output with the given `when` policy should fire."""
    if when == "always":
        return True
    if when == "on_success":
        return succeeded
    return not succeeded


def _expand_env_vars(text: str) -> str:
    """Expand `${VAR_NAME}` placeholders from `os.environ`, raising ValueError if unset."""
    missing: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        val = os.environ.get(var_name)
        if val is None:
            missing.append(var_name)
            return match.group(0)
        return val

    rendered = _ENV_VAR_RE.sub(_replace, text)
    if missing:
        raise ValueError(f"Unset environment variable(s): {', '.join(sorted(set(missing)))}")
    return rendered


def _render_template_value(value: object, tokens: dict[str, str]) -> object:
    """Recursively substitute known `{token}` placeholders inside strings of a payload template."""
    if isinstance(value, str):
        rendered = value
        for token, replacement in tokens.items():
            rendered = rendered.replace(token, replacement)
        return rendered
    if isinstance(value, list):
        return [_render_template_value(item, tokens) for item in value]
    if isinstance(value, dict):
        return {str(k): _render_template_value(v, tokens) for k, v in value.items()}
    return value


def _build_webhook_body(output: OutputConfig, event: dict[str, object]) -> bytes:
    if output.payload is None:
        body_obj: object = event
    else:
        tokens = {
            "{job_name}": str(event["job_name"]),
            "{status}": str(event["status"]),
            "{succeeded}": str(event["succeeded"]).lower(),
            "{returncode}": "" if event["returncode"] is None else str(event["returncode"]),
            "{duration_seconds}": str(event["duration_seconds"]),
            "{scheduled_for}": str(event["scheduled_for"]),
            "{started_at}": str(event["started_at"]),
            "{finished_at}": str(event["finished_at"]),
            "{stdout}": str(event["stdout"]).rstrip("\n"),
            "{stderr}": str(event["stderr"]).rstrip("\n"),
            "{error}": "" if event["error"] is None else str(event["error"]),
            "{run_log_path}": "" if event["run_log_path"] is None else str(event["run_log_path"]),
        }
        body_obj = _render_template_value(output.payload, tokens)
    return json.dumps(body_obj, ensure_ascii=False).encode("utf-8")


def _post_webhook_sync(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, str]:
    req_headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "peanuts-bot-cron"}
    req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = int(resp.status)
        raw_resp = resp.read(1024)
        resp_body = raw_resp.decode("utf-8", errors="replace") if isinstance(raw_resp, bytes) else str(raw_resp)
        return status, resp_body


async def _deliver_webhook(output: OutputConfig, event: dict[str, object]) -> OutputDeliveryResult:
    assert output.url is not None
    try:
        url = _expand_env_vars(output.url)
        headers = {k: _expand_env_vars(v) for k, v in output.headers.items()}
        body = _build_webhook_body(output, event)
        status, _resp_body = await asyncio.to_thread(_post_webhook_sync, url, headers, body, output.timeout_seconds)
        if 200 <= status < 300:
            return OutputDeliveryResult(
                output_name=output.name,
                output_type="webhook",
                succeeded=True,
                detail=f"HTTP {status}",
            )
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="webhook",
            succeeded=False,
            error=f"HTTP {status}",
        )
    except urllib.error.HTTPError as exc:
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="webhook",
            succeeded=False,
            error=f"HTTP {exc.code}: {exc.reason}",
        )
    except (urllib.error.URLError, ValueError, OSError, TimeoutError) as exc:
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="webhook",
            succeeded=False,
            error=str(exc),
        )


async def _deliver_command(output: OutputConfig, event: dict[str, object]) -> OutputDeliveryResult:
    assert output.command is not None
    payload_bytes = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")

    try:
        env = os.environ.copy()
        for k, v in output.env.items():
            env[k] = _expand_env_vars(v)
        cwd = str(output.cwd) if output.cwd is not None else None

        if isinstance(output.command, str):
            proc = await asyncio.create_subprocess_shell(
                output.command,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                *output.command,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

        try:
            _out, raw_err = await asyncio.wait_for(
                proc.communicate(input=payload_bytes),
                timeout=output.timeout_seconds,
            )
        except TimeoutError:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.communicate(), timeout=_KILL_GRACE_SECONDS)
            except TimeoutError:
                proc.kill()
                await proc.communicate()
            return OutputDeliveryResult(
                output_name=output.name,
                output_type="command",
                succeeded=False,
                error=f"Timed out after {output.timeout_seconds}s",
            )

        if proc.returncode == 0:
            return OutputDeliveryResult(
                output_name=output.name,
                output_type="command",
                succeeded=True,
                detail="rc=0",
            )
        err_text = raw_err.decode("utf-8", errors="replace").strip()
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="command",
            succeeded=False,
            error=f"rc={proc.returncode}" + (f": {err_text}" if err_text else ""),
        )
    except (OSError, ValueError) as exc:
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="command",
            succeeded=False,
            error=str(exc),
        )


def _append_jsonl_sync(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


async def _deliver_jsonl(output: OutputConfig, event: dict[str, object]) -> OutputDeliveryResult:
    assert output.path is not None
    try:
        line = json.dumps(event, ensure_ascii=False) + "\n"
        await asyncio.to_thread(_append_jsonl_sync, output.path, line)
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="jsonl",
            succeeded=True,
            detail=str(output.path),
        )
    except OSError as exc:
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="jsonl",
            succeeded=False,
            error=str(exc),
        )


async def dispatch_outputs(
    outputs: Sequence[OutputConfig],
    result: _EmittableResult,
    *,
    logger: logging.Logger | None = None,
) -> list[OutputDeliveryResult]:
    """Deliver a job's completion event to all matching configured outputs."""
    if not outputs:
        return []

    log = logger or logging.getLogger("bots.cron")
    event = build_event_payload(result)
    deliveries: list[OutputDeliveryResult] = []

    for output in outputs:
        if not should_emit(output.when, succeeded=result.succeeded):
            deliveries.append(
                OutputDeliveryResult(
                    output_name=output.name,
                    output_type=output.type,
                    succeeded=True,
                    skipped=True,
                    detail=f"when={output.when}",
                )
            )
            continue

        if output.type == "webhook":
            delivery = await _deliver_webhook(output, event)
        elif output.type == "command":
            delivery = await _deliver_command(output, event)
        else:
            delivery = await _deliver_jsonl(output, event)

        deliveries.append(delivery)
        if delivery.succeeded:
            log.info(
                "job=%s output=%s type=%s event=delivered detail=%s",
                result.job_name,
                delivery.output_name,
                delivery.output_type,
                delivery.detail,
            )
        else:
            log.error(
                "job=%s output=%s type=%s event=delivery_failed error=%r",
                result.job_name,
                delivery.output_name,
                delivery.output_type,
                delivery.error,
            )

    return deliveries
