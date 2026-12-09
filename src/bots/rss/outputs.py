"""Pluggable output sinks (command stdin JSON, HTTP webhook, JSONL) for the RSS bot (stdlib only)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import urllib.error
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from bots.rss.models import FeedItem, FetchResult, OutputConfig, OutputDeliveryResult, OutputWhen
from bots.rss.security import SecurityError, expand_env_vars, safe_http_request


def build_item_event(item: FeedItem) -> dict[str, object]:
    """Build a standardized `rss.item.new` event payload."""
    return {
        "schema_version": 1,
        "event": "rss.item.new",
        "source_name": item.source_name,
        "source_kind": item.source_kind,
        "emitted_at": datetime.now(UTC).isoformat(),
        "item": item.to_dict(),
    }


def build_digest_event(source_name: str, items: Sequence[FeedItem]) -> dict[str, object]:
    """Build a standardized `rss.digest` event payload."""
    lines = [f"# {source_name} ({len(items)} new)"]
    for item in items:
        link_part = f"[{item.title}]({item.url})" if item.url else item.title
        lines.append(f"- {link_part}")
        if item.summary:
            lines.append(f"  {item.summary}")
    return {
        "schema_version": 1,
        "event": "rss.digest",
        "source_name": source_name,
        "count": len(items),
        "emitted_at": datetime.now(UTC).isoformat(),
        "markdown": "\n".join(lines),
        "items": [item.to_dict() for item in items],
    }


def build_error_event(result: FetchResult) -> dict[str, object]:
    """Build a standardized `rss.source.error` event payload."""
    return {
        "schema_version": 1,
        "event": "rss.source.error",
        "source_name": result.source_name,
        "source_type": result.source_type,
        "status": result.status,
        "error": result.error or "",
        "emitted_at": datetime.now(UTC).isoformat(),
    }


def _should_emit_for_result(when: OutputWhen, result: FetchResult) -> bool:
    if when == "always":
        return bool(result.new_items) or not result.succeeded
    if when == "on_new":
        return result.succeeded and bool(result.new_items)
    return not result.succeeded


def _render_template_value(value: object, tokens: dict[str, str]) -> object:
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
        raw_item = event.get("item")
        item_obj: dict[object, object] = raw_item if isinstance(raw_item, dict) else {}
        tokens = {
            "{event}": str(event.get("event", "")),
            "{source_name}": str(event.get("source_name", "")),
            "{title}": str(item_obj.get("title", "")),
            "{url}": str(item_obj.get("url", "")),
            "{summary}": str(item_obj.get("summary", "")),
            "{published_at}": str(item_obj.get("published_at") or ""),
            "{markdown}": str(event.get("markdown", "")),
            "{count}": str(event.get("count", 1 if item_obj else 0)),
            "{error}": str(event.get("error", "")),
        }
        body_obj = _render_template_value(output.payload, tokens)
    return json.dumps(body_obj, ensure_ascii=False).encode("utf-8")


def _deliver_webhook(
    output: OutputConfig,
    event: dict[str, object],
    *,
    allow_private: bool = False,
) -> OutputDeliveryResult:
    assert output.url is not None
    try:
        url = expand_env_vars(output.url)
        headers = {k: expand_env_vars(v) for k, v in output.headers.items()}
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
        body = _build_webhook_body(output, event)
        resp = safe_http_request(
            url,
            method="POST",
            headers=headers,
            data=body,
            timeout=output.timeout_seconds,
            allow_private=allow_private,
            user_agent="peanuts-bot-rss/0.1",
        )
        if 200 <= resp.status < 300:
            return OutputDeliveryResult(
                output_name=output.name,
                output_type="webhook",
                succeeded=True,
                detail=f"HTTP {resp.status}",
            )
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="webhook",
            succeeded=False,
            error=f"HTTP {resp.status}",
        )
    except urllib.error.HTTPError as exc:
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="webhook",
            succeeded=False,
            error=f"HTTP {exc.code}: {exc.reason}",
        )
    except (urllib.error.URLError, SecurityError, ValueError, OSError, TimeoutError) as exc:
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="webhook",
            succeeded=False,
            error=str(exc),
        )


def _deliver_command(output: OutputConfig, event: dict[str, object]) -> OutputDeliveryResult:
    assert output.command is not None
    payload_bytes = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        env = os.environ.copy()
        for k, v in output.env.items():
            env[k] = expand_env_vars(v)
        cwd = str(output.cwd) if output.cwd is not None else None
        proc = subprocess.run(
            list(output.command),
            input=payload_bytes,
            capture_output=True,
            cwd=cwd,
            env=env,
            timeout=output.timeout_seconds,
            check=False,
        )
        if proc.returncode == 0:
            return OutputDeliveryResult(
                output_name=output.name,
                output_type="command",
                succeeded=True,
                detail="rc=0",
            )
        err_text = proc.stderr.decode("utf-8", errors="replace").strip()
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="command",
            succeeded=False,
            error=f"rc={proc.returncode}" + (f": {err_text}" if err_text else ""),
        )
    except subprocess.TimeoutExpired:
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="command",
            succeeded=False,
            error=f"Timed out after {output.timeout_seconds}s",
        )
    except (OSError, ValueError) as exc:
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="command",
            succeeded=False,
            error=str(exc),
        )


def _append_jsonl(path: Path, event: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def _deliver_jsonl(output: OutputConfig, event: dict[str, object]) -> OutputDeliveryResult:
    assert output.path is not None
    try:
        _append_jsonl(output.path, event)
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


def _deliver_one_event(
    output: OutputConfig,
    event: dict[str, object],
    *,
    allow_private: bool = False,
) -> OutputDeliveryResult:
    if output.type == "webhook":
        return _deliver_webhook(output, event, allow_private=allow_private)
    if output.type == "command":
        return _deliver_command(output, event)
    return _deliver_jsonl(output, event)


def dispatch_outputs(
    outputs: Sequence[OutputConfig],
    result: FetchResult,
    *,
    allow_private: bool = False,
    logger: logging.Logger | None = None,
) -> list[OutputDeliveryResult]:
    """Deliver new items or source errors to all matching configured output sinks."""
    if not outputs:
        return []

    log = logger or logging.getLogger("bots.rss")
    deliveries: list[OutputDeliveryResult] = []

    for output in outputs:
        if not _should_emit_for_result(output.when, result):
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

        events: list[dict[str, object]] = []
        if not result.succeeded:
            events.append(build_error_event(result))
        elif output.mode == "digest":
            events.append(build_digest_event(result.source_name, result.new_items))
        else:
            events.extend(build_item_event(item) for item in result.new_items)

        for event in events:
            delivery = _deliver_one_event(output, event, allow_private=allow_private)
            deliveries.append(delivery)
            if delivery.succeeded:
                log.info(
                    "source=%s output=%s type=%s event=delivered detail=%s",
                    result.source_name,
                    delivery.output_name,
                    delivery.output_type,
                    delivery.detail,
                )
            else:
                log.error(
                    "source=%s output=%s type=%s event=delivery_failed error=%r",
                    result.source_name,
                    delivery.output_name,
                    delivery.output_type,
                    delivery.error,
                )

    return deliveries
