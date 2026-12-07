"""Pluggable output sinks (command stdin JSON, HTTP webhook, JSONL) for the GitHub PR bot (stdlib only)."""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import os
import re
import signal
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING, Literal, Protocol, TypeVar

from bots.github_pr.events import PullRequestEvent

_F = TypeVar("_F", bound=Callable[..., object])
if TYPE_CHECKING:
    from typing import override
else:
    try:
        from typing import override
    except ImportError:  # Python 3.11 compatibility (PEP 698 added in 3.12)

        def override(func: _F, /) -> _F:  # noqa: UP047
            return func


OutputType = Literal["command", "webhook", "jsonl"]
OutputWhen = Literal["always", "on_success", "on_failure"]

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_KILL_GRACE_SECONDS = 5.0
_MAX_CMD_OUTPUT_BYTES = 256 * 1024
_NEVER_PASSABLE_BOT_SECRETS = frozenset({"GITHUB_WEBHOOK_SECRET", "SMEE_URL"})
_DEFAULT_STRIPPED_SECRET_ENV_NAMES = frozenset(
    {
        "GITHUB_WEBHOOK_SECRET",
        "SMEE_URL",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GITHUB_PAT",
        "BUILDKITE_API_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "CLAUDE_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GCP_SERVICE_ACCOUNT_KEY",
        "SSH_AUTH_SOCK",
        "NPM_TOKEN",
        "PYPI_TOKEN",
        "HF_TOKEN",
        "SLACK_WEBHOOK_URL",
        "DOCKER_AUTH_CONFIG",
        "DOCKER_CONFIG",
        "GIT_ASKPASS",
        "PGPASSWORD",
        "MYSQL_PWD",
        "DATABASE_URL",
        "REDIS_URL",
        "MONGODB_URI",
        "KUBECONFIG",
        "TS_AUTHKEY",
        "TAILSCALE_AUTHKEY",
        "CLOUDFLARE_API_TOKEN",
        "DIGITALOCEAN_ACCESS_TOKEN",
        "VAULT_TOKEN",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PYTHONSTARTUP",
        "BASH_ENV",
        "ENV",
    }
)
_SECRET_ENV_SUFFIXES = (
    "_SECRET",
    "_SECRET_KEY",
    "_ACCESS_KEY",
    "_TOKEN",
    "_API_KEY",
    "_PASSWORD",
    "_PRIVATE_KEY",
    "_AUTHKEY",
    "_CREDENTIAL",
    "_CREDENTIALS",
)
_PROXY_ENV_NAMES = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"})


def _is_default_stripped_env(name: str, value: str = "") -> bool:
    upper = name.upper()
    if upper in _DEFAULT_STRIPPED_SECRET_ENV_NAMES:
        return True
    if upper.startswith("AWS_"):
        return True
    if upper in _PROXY_ENV_NAMES and "@" in value:
        return True
    return upper.endswith(_SECRET_ENV_SUFFIXES)


def filter_safe_child_env(
    base_env: dict[str, str] | os._Environ[str],
    *,
    pass_env: Sequence[str] = (),
    never_pass: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Strip host credential/secret environment variables by default, forwarding only explicit `pass_env` keys.

    Bot webhook signing secrets (`never_pass` + `_NEVER_PASSABLE_BOT_SECRETS`) are ALWAYS stripped
    case-insensitively, even if listed in `pass_env`.
    """
    forbidden_upper = {s.upper() for s in (_NEVER_PASSABLE_BOT_SECRETS | never_pass)}
    allowed_upper = {k.upper() for k in pass_env if k.upper() not in forbidden_upper}
    filtered: dict[str, str] = {}
    for k, v in base_env.items():
        ku = k.upper()
        if ku in forbidden_upper:
            continue
        if ku in allowed_upper or not _is_default_stripped_env(k, v):
            filtered[k] = v
    return filtered


class _EmittableRuleResult(Protocol):
    @property
    def rule_name(self) -> str: ...

    @property
    def event(self) -> PullRequestEvent: ...

    @property
    def has_command(self) -> bool: ...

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
    pass_env: tuple[str, ...] = ()
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    payload: dict[str, object] | None = None
    path: Path | None = None
    timeout_seconds: float = 30.0


@dataclass(frozen=True)
class OutputDeliveryResult:
    """Outcome of delivering a handled PR event to one output sink."""

    output_name: str
    output_type: OutputType
    succeeded: bool
    skipped: bool = False
    detail: str = ""
    error: str | None = None


def expand_env_vars(text: str, *, never_pass: frozenset[str] = frozenset()) -> str:
    """Expand `${VAR_NAME}` placeholders from `os.environ`, rejecting unset or forbidden bot secret vars."""
    forbidden_upper = {s.upper() for s in never_pass}
    missing: list[str] = []
    forbidden_hit: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        if var_name.upper() in forbidden_upper:
            forbidden_hit.append(var_name)
            return match.group(0)
        val = os.environ.get(var_name)
        if val is None:
            missing.append(var_name)
            return match.group(0)
        return val

    rendered = _ENV_VAR_RE.sub(_replace, text)
    if forbidden_hit:
        raise ValueError(
            f"Forbidden secret environment variable(s) in child env: {', '.join(sorted(set(forbidden_hit)))}"
        )
    if missing:
        raise ValueError(f"Unset environment variable(s): {', '.join(sorted(set(missing)))}")
    return rendered


def extract_env_var_names(text: str | None) -> set[str]:
    """Return all `${VAR_NAME}` identifiers referenced in `text`."""
    if not text:
        return set()
    return set(_ENV_VAR_RE.findall(text))


def _result_status(result: _EmittableRuleResult) -> str:
    if not result.has_command:
        return "matched"
    if result.succeeded:
        return "ok"
    if result.timed_out:
        return "timeout"
    if result.error is not None:
        return "error"
    return "failed"


def build_event_payload(result: _EmittableRuleResult) -> dict[str, object]:
    """Build the standardized JSON-serializable event payload for a matched/handled PR rule."""
    duration = round((result.finished_at - result.started_at).total_seconds(), 6)
    ev = result.event
    return {
        "schema_version": 1,
        "event": "github.pr.handled",
        "rule_name": result.rule_name,
        "status": _result_status(result),
        "succeeded": result.succeeded,
        "has_command": result.has_command,
        "returncode": result.returncode,
        "timed_out": result.timed_out,
        "error": result.error,
        "started_at": result.started_at.isoformat(),
        "finished_at": result.finished_at.isoformat(),
        "duration_seconds": duration,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "delivery_id": ev.delivery_id,
        "source": ev.source,
        "github_event": ev.github_event,
        "action": ev.action,
        "repository": ev.repository,
        "pr_number": ev.pr_number,
        "pr_title": ev.pr_title,
        "pr_url": ev.pr_url,
        "pr_state": ev.pr_state,
        "pr_draft": ev.pr_draft,
        "pr_merged": ev.pr_merged,
        "pr_is_fork": ev.pr_is_fork,
        "pr_author": ev.pr_author,
        "sender": ev.sender,
        "author_association": ev.author_association,
        "base_branch": ev.base_branch,
        "head_branch": ev.head_branch,
        "head_sha": ev.head_sha,
        "labels": list(ev.labels),
        "added_label": ev.added_label,
        "review_state": ev.review_state,
        "check_name": ev.check_name,
        "check_status": ev.check_status,
        "check_conclusion": ev.check_conclusion,
        "comment_body": ev.comment_body,
        "comment_url": ev.comment_url,
        "comment_path": ev.comment_path,
    }


def should_emit(when: OutputWhen, *, succeeded: bool) -> bool:
    """Return True if an output with the given `when` policy should fire."""
    if when == "always":
        return True
    if when == "on_success":
        return succeeded
    return not succeeded


def _single_pass_replace(text: str, tokens: dict[str, str]) -> str:
    """Replace all known `{token}` keys in a single regex pass to prevent chained double-expansion."""
    if not tokens:
        return text
    pattern = re.compile("|".join(re.escape(k) for k in tokens))
    return pattern.sub(lambda m: tokens[m.group(0)], text)


def _render_template_value(value: object, tokens: dict[str, str]) -> object:
    """Recursively substitute known `{token}` placeholders inside strings of a payload template."""
    if isinstance(value, str):
        return _single_pass_replace(value, tokens)
    if isinstance(value, list):
        return [_render_template_value(item, tokens) for item in value]
    if isinstance(value, dict):
        return {str(k): _render_template_value(v, tokens) for k, v in value.items()}
    return value


def _build_webhook_body(output: OutputConfig, payload_data: dict[str, object]) -> bytes:
    if output.payload is None:
        body_obj: object = payload_data
    else:
        labels_raw = payload_data.get("labels")
        labels_str = ", ".join(str(x) for x in labels_raw) if isinstance(labels_raw, list) else ""
        repo_str = str(payload_data["repository"])
        tokens = {
            "{rule_name}": str(payload_data["rule_name"]),
            "{status}": str(payload_data["status"]),
            "{succeeded}": str(payload_data["succeeded"]).lower(),
            "{returncode}": "" if payload_data["returncode"] is None else str(payload_data["returncode"]),
            "{duration_seconds}": str(payload_data["duration_seconds"]),
            "{started_at}": str(payload_data["started_at"]),
            "{finished_at}": str(payload_data["finished_at"]),
            "{stdout}": str(payload_data["stdout"]).rstrip("\n"),
            "{stderr}": str(payload_data["stderr"]).rstrip("\n"),
            "{error}": "" if payload_data["error"] is None else str(payload_data["error"]),
            "{delivery_id}": str(payload_data["delivery_id"]),
            "{source}": str(payload_data["source"]),
            "{github_event}": str(payload_data["github_event"]),
            "{action}": str(payload_data["action"]),
            "{repo}": repo_str,
            "{repository}": repo_str,
            "{pr_number}": "" if payload_data["pr_number"] is None else str(payload_data["pr_number"]),
            "{pr_title}": str(payload_data["pr_title"]),
            "{pr_url}": str(payload_data["pr_url"]),
            "{pr_state}": str(payload_data["pr_state"]),
            "{pr_author}": str(payload_data["pr_author"]),
            "{sender}": str(payload_data["sender"]),
            "{author_association}": (
                "" if payload_data["author_association"] is None else str(payload_data["author_association"])
            ),
            "{base_branch}": str(payload_data["base_branch"]),
            "{head_branch}": str(payload_data["head_branch"]),
            "{head_sha}": str(payload_data["head_sha"]),
            "{labels}": labels_str,
            "{review_state}": "" if payload_data["review_state"] is None else str(payload_data["review_state"]),
            "{check_name}": "" if payload_data["check_name"] is None else str(payload_data["check_name"]),
            "{check_status}": "" if payload_data["check_status"] is None else str(payload_data["check_status"]),
            "{check_conclusion}": (
                "" if payload_data["check_conclusion"] is None else str(payload_data["check_conclusion"])
            ),
            "{comment_body}": "" if payload_data["comment_body"] is None else str(payload_data["comment_body"]),
            "{comment_url}": "" if payload_data["comment_url"] is None else str(payload_data["comment_url"]),
        }
        body_obj = _render_template_value(output.payload, tokens)
    return json.dumps(body_obj, ensure_ascii=False, default=str).encode("utf-8", errors="replace")


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse cross-origin redirects, HTTPS downgrades, or method-changing redirects on POST webhooks.

    Constructs the 307/308 POST Request directly because CPython's `HTTPRedirectHandler.redirect_request`
    does not preserve POST bodies across 307/308 redirects.
    """

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        del fp, msg, headers
        if code not in (307, 308):
            raise urllib.error.URLError(f"Refusing HTTP {code} redirect on POST webhook (only 307/308 allowed)")
        orig = urllib.parse.urlsplit(req.full_url)
        resolved_newurl = urllib.parse.urljoin(req.full_url, newurl)
        dest = urllib.parse.urlsplit(resolved_newurl)
        if dest.netloc.lower() != orig.netloc.lower():
            raise urllib.error.URLError(f"Refusing cross-origin webhook redirect to {dest.netloc}")
        if orig.scheme.lower() == "https" and dest.scheme.lower() != "https":
            raise urllib.error.URLError("Refusing HTTPS-to-HTTP webhook redirect downgrade")
        # Preserve method, body, and headers directly for same-origin 307/308 redirects.
        new_headers = {k: v for k, v in req.header_items() if k.lower() != "host"}
        return urllib.request.Request(
            resolved_newurl,
            data=req.data,
            headers=new_headers,
            origin_req_host=req.origin_req_host,
            unverifiable=True,
            method=req.get_method(),
        )


def _post_webhook_sync(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, str]:
    req_headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "peanuts-bot-github-pr"}
    req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    opener = urllib.request.build_opener(_SameOriginRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        status = int(resp.status)
        raw_resp = resp.read(1024)
        resp_body = raw_resp.decode("utf-8", errors="replace") if isinstance(raw_resp, bytes) else str(raw_resp)
        return status, resp_body


async def _deliver_webhook(output: OutputConfig, event: dict[str, object]) -> OutputDeliveryResult:
    assert output.url is not None
    try:
        url = expand_env_vars(output.url)
        if not (url.startswith("http://") or url.startswith("https://")):
            raise ValueError("Expanded webhook URL must start with http:// or https://")
        headers = {k: expand_env_vars(v) for k, v in output.headers.items()}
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
    except (urllib.error.URLError, http.client.HTTPException, ValueError, OSError, TimeoutError) as exc:
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="webhook",
            succeeded=False,
            error=str(exc),
        )


def _signal_process_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    try:
        if hasattr(os, "killpg") and proc.pid is not None:
            os.killpg(proc.pid, sig)
        elif sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        try:
            if sig == signal.SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except OSError:
            pass


class BoundedStreamBuffer:
    """Memory-bounded head+tail stream accumulator (never exceeds `max_bytes` in RAM)."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max(2, max_bytes)
        self._half = self._max_bytes // 2
        self._head = bytearray()
        self._tail = bytearray()
        self._dropped = 0

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if len(self._head) < self._half:
            need = self._half - len(self._head)
            self._head.extend(chunk[:need])
            chunk = chunk[need:]
        if chunk:
            if len(chunk) >= self._half:
                self._dropped += len(self._tail) + (len(chunk) - self._half)
                self._tail = bytearray(chunk[-self._half :])
            else:
                self._tail.extend(chunk)
                overflow = len(self._tail) - self._half
                if overflow > 0:
                    self._dropped += overflow
                    del self._tail[:overflow]

    def to_bytes(self) -> bytes:
        if self._dropped > 0:
            marker = f"\n... ({self._dropped} bytes truncated) ...\n".encode("ascii")
            return bytes(self._head) + marker + bytes(self._tail)
        return bytes(self._head) + bytes(self._tail)

    def to_text(self) -> str:
        return self.to_bytes().decode("utf-8", errors="replace")


async def drain_stream_into(stream: asyncio.StreamReader | None, buf: BoundedStreamBuffer) -> None:
    """Drain an async subprocess pipe into `buf` in fixed 16 KiB chunks."""
    if stream is None:
        return
    while True:
        chunk = await stream.read(16_384)
        if not chunk:
            break
        buf.feed(chunk)


async def write_stdin_safely(proc: asyncio.subprocess.Process, payload: bytes | None) -> None:
    if proc.stdin is None:
        return
    try:
        if payload:
            proc.stdin.write(payload)
            await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass


async def _deliver_command(
    output: OutputConfig,
    event: dict[str, object],
    *,
    extra_stripped_env: frozenset[str] = frozenset(),
) -> OutputDeliveryResult:
    assert output.command is not None
    try:
        payload_bytes = (json.dumps(event, ensure_ascii=False, default=str) + "\n").encode("utf-8", errors="replace")
        env = filter_safe_child_env(os.environ, pass_env=output.pass_env, never_pass=extra_stripped_env)
        forbidden_child_secrets = _NEVER_PASSABLE_BOT_SECRETS | extra_stripped_env
        for k, v in output.env.items():
            env[k] = expand_env_vars(v, never_pass=forbidden_child_secrets)
        cwd = str(output.cwd) if output.cwd is not None else None

        if isinstance(output.command, str):
            proc = await asyncio.create_subprocess_shell(
                output.command,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                *output.command,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )

        out_buf = BoundedStreamBuffer(_MAX_CMD_OUTPUT_BYTES)
        err_buf = BoundedStreamBuffer(_MAX_CMD_OUTPUT_BYTES)
        stdin_task = asyncio.create_task(write_stdin_safely(proc, payload_bytes))
        out_task = asyncio.create_task(drain_stream_into(proc.stdout, out_buf))
        err_task = asyncio.create_task(drain_stream_into(proc.stderr, err_buf))
        try:
            # Wait on proc.wait() ONLY so pipe readers keep draining during SIGTERM grace.
            await asyncio.wait_for(proc.wait(), timeout=output.timeout_seconds)
            # MED-04: Bound post-exit pipe drain so detached grandchildren holding pipe FDs cannot hang forever.
            try:
                await asyncio.wait_for(
                    asyncio.gather(stdin_task, out_task, err_task, return_exceptions=True),
                    timeout=5.0,
                )
            except TimeoutError:
                _signal_process_group(proc, signal.SIGKILL)
                for t in (stdin_task, out_task, err_task):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(stdin_task, out_task, err_task, return_exceptions=True)
        except TimeoutError:
            _signal_process_group(proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=_KILL_GRACE_SECONDS)
            except TimeoutError:
                pass
            # Always SIGKILL the process group after grace to eliminate surviving grandchildren.
            _signal_process_group(proc, signal.SIGKILL)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                pass
            for t in (stdin_task, out_task, err_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(stdin_task, out_task, err_task, return_exceptions=True)
            return OutputDeliveryResult(
                output_name=output.name,
                output_type="command",
                succeeded=False,
                error=f"Timed out after {output.timeout_seconds}s",
            )
        except asyncio.CancelledError:
            _signal_process_group(proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                pass
            _signal_process_group(proc, signal.SIGKILL)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                pass
            for t in (stdin_task, out_task, err_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(stdin_task, out_task, err_task, return_exceptions=True)
            raise

        if proc.returncode == 0:
            return OutputDeliveryResult(
                output_name=output.name,
                output_type="command",
                succeeded=True,
                detail="rc=0",
            )
        err_text = err_buf.to_text().strip()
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


def _append_jsonl_sync(path: Path, line_bytes: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab") as fh:
        fh.write(line_bytes)


async def _deliver_jsonl(output: OutputConfig, event: dict[str, object]) -> OutputDeliveryResult:
    assert output.path is not None
    try:
        line_bytes = (json.dumps(event, ensure_ascii=False, default=str) + "\n").encode("utf-8", errors="replace")
        await asyncio.to_thread(_append_jsonl_sync, output.path, line_bytes)
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="jsonl",
            succeeded=True,
            detail=str(output.path),
        )
    except (OSError, ValueError) as exc:
        return OutputDeliveryResult(
            output_name=output.name,
            output_type="jsonl",
            succeeded=False,
            error=str(exc),
        )


async def dispatch_outputs(
    outputs: Sequence[OutputConfig],
    result: _EmittableRuleResult,
    *,
    logger: logging.Logger | None = None,
    extra_stripped_env: frozenset[str] = frozenset(),
) -> list[OutputDeliveryResult]:
    """Deliver a rule handling result to all matching configured outputs."""
    if not outputs:
        return []

    log = logger or logging.getLogger("bots.github_pr")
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
            delivery = await _deliver_command(output, event, extra_stripped_env=extra_stripped_env)
        else:
            delivery = await _deliver_jsonl(output, event)

        deliveries.append(delivery)
        if delivery.succeeded:
            log.info(
                "rule=%s delivery=%s output=%s type=%s event=delivered detail=%s",
                result.rule_name,
                result.event.delivery_id,
                delivery.output_name,
                delivery.output_type,
                delivery.detail,
            )
        else:
            log.error(
                "rule=%s delivery=%s output=%s type=%s event=delivery_failed error=%r",
                result.rule_name,
                result.event.delivery_id,
                delivery.output_name,
                delivery.output_type,
                delivery.error,
            )

    return deliveries
