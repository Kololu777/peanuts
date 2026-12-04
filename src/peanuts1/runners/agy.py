"""Subscription-authenticated Antigravity CLI runner (`agy -p --output-format stream-json`)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from peanuts1.models import ProviderName
from peanuts1.runners.base import ProgressCallback, RunnerError, TurnInput, TurnOutput

_STREAM_BUFFER_LIMIT = 10 * 1024 * 1024  # 10 MB per JSONL line
_BYPASS_MODES = frozenset({"bypass", "dangerously-skip-permissions"})
_TOOL_PARAM_KEYS = (
    "CommandLine",
    "command",
    "Path",
    "TargetFile",
    "DirectoryPath",
    "file_path",
    "path",
    "Query",
    "SearchPath",
    "pattern",
    "query",
    "description",
)


def _truncate(text: str, max_len: int = 220) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1] + "…"


def build_agy_command(
    binary: str,
    prompt: str,
    conversation_id: str | None,
    *,
    mode: str | None = None,
) -> list[str]:
    """Build non-interactive streaming Antigravity CLI (`agy`) arguments."""
    cmd = [binary, "-p", prompt, "--output-format", "stream-json"]
    if mode != "plan":
        cmd.append("--disable-slash-commands")
    if mode in _BYPASS_MODES:
        cmd.append("--dangerously-skip-permissions")
    elif mode:
        cmd.extend(["--mode", mode])
    if conversation_id:
        cmd.extend(["--resume", conversation_id])
    return cmd


def extract_agy_progress(event: dict[str, Any]) -> list[str]:
    """Extract human-readable progress summaries from a single AGY stream-json event."""
    if event.get("event") != "step_update":
        return []
    step = event.get("step_update")
    if not isinstance(step, dict):
        return []

    step_type = str(step.get("step_type") or "")
    state = str(step.get("state") or "").upper()

    if step_type == "tool":
        tool_info = step.get("tool_info")
        info_dict = tool_info if isinstance(tool_info, dict) else {}
        name = str(step.get("tool_name") or info_dict.get("name") or "tool")
        if state == "ACTIVE":
            params = info_dict.get("parameters")
            detail = ""
            if isinstance(params, dict):
                for key in _TOOL_PARAM_KEYS:
                    val = params.get(key)
                    if isinstance(val, str) and val.strip():
                        detail = f": {_truncate(val, 140)}"
                        break
            return [f"Tool {name}{detail}"]
        if state in {"DONE", "ERROR", "FAILED"}:
            is_err = state in {"ERROR", "FAILED"} or bool(info_dict.get("is_error") or info_dict.get("error"))
            raw_res = info_dict.get("error") or info_dict.get("output")
            preview = _truncate(str(raw_res), 140) if raw_res else ""
            prefix = f"Tool error ({name})" if is_err else f"Tool done ({name})"
            return [f"{prefix}: {preview}" if preview else prefix]
    elif step_type == "thinking":
        txt = step.get("text_delta") or step.get("text")
        if isinstance(txt, str) and txt.strip():
            return [f"Thinking: {_truncate(txt, 160)}"]

    return []


def _extract_conversation_id(payload: dict[str, Any]) -> str | None:
    cid = payload.get("conversation_id")
    if isinstance(cid, str) and cid:
        return cid
    return None


def parse_agy_json(stdout: str, fallback_conversation_id: str | None = None) -> TurnOutput:
    """Parse either single-JSON (`--output-format json`) or NDJSON (`--output-format stream-json`) stdout."""
    raw = stdout.strip()
    if not raw:
        raise RunnerError("AGY CLI returned empty stdout")

    conversation_id: str | None = fallback_conversation_id
    result_payload: dict[str, Any] | None = None
    response_deltas: list[str] = []
    errors: list[str] = []
    tool_errors: list[str] = []

    # Try single JSON object first (compatible with --output-format json)
    try:
        parsed_full = json.loads(raw)
        if isinstance(parsed_full, dict):
            ev_name = parsed_full.get("event")
            if ev_name == "result":
                inner = parsed_full.get("result")
                result_payload = inner if isinstance(inner, dict) else parsed_full
            elif ev_name is None and any(k in parsed_full for k in ("response", "status", "conversation_id", "error")):
                result_payload = parsed_full
    except json.JSONDecodeError:
        pass

    if result_payload is None:
        for line in raw.splitlines():
            line_s = line.strip()
            if not line_s.startswith("{"):
                continue
            try:
                event: Any = json.loads(line_s)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue

            cid = _extract_conversation_id(event)
            if cid is not None:
                conversation_id = cid

            ev_name = event.get("event")
            if ev_name == "result":
                inner = event.get("result")
                result_payload = inner if isinstance(inner, dict) else event
            elif ev_name == "error":
                err = event.get("error") or event.get("message") or str(event)
                errors.append(str(err))
            elif ev_name == "step_update":
                step = event.get("step_update")
                if isinstance(step, dict):
                    step_cid = _extract_conversation_id(step)
                    if step_cid is not None:
                        conversation_id = step_cid
                    step_type = step.get("step_type")
                    if step_type == "agent_response":
                        delta = step.get("text_delta")
                        if isinstance(delta, str):
                            response_deltas.append(delta)
                    elif step_type == "tool":
                        state = str(step.get("state") or "").upper()
                        tool_info = step.get("tool_info")
                        info_dict = tool_info if isinstance(tool_info, dict) else {}
                        err_val = info_dict.get("error")
                        if state in {"ERROR", "FAILED"} or err_val or info_dict.get("is_error"):
                            detail = err_val or info_dict.get("output") or f"tool {step.get('tool_name') or 'unknown'}"
                            tool_errors.append(_truncate(str(detail), 240))

    if result_payload is not None:
        res_cid = _extract_conversation_id(result_payload)
        if res_cid is not None:
            conversation_id = res_cid

        status = result_payload.get("status")
        is_failed = (isinstance(status, str) and status.upper() not in {"SUCCESS", "OK", ""}) or (
            result_payload.get("is_error") is True
        )
        if is_failed:
            err_msg = str(
                result_payload.get("error")
                or result_payload.get("message")
                or result_payload.get("response")
                or f"AGY CLI reported status {status}"
            )
            raise RunnerError(err_msg)

        res = result_payload.get("response")
        if isinstance(res, str) and res.strip():
            return TurnOutput(text=res.strip(), provider_session_id=conversation_id, raw_stdout=stdout)

        streamed = "".join(response_deltas).strip()
        if streamed:
            return TurnOutput(text=streamed, provider_session_id=conversation_id, raw_stdout=stdout)

        if tool_errors:
            raise RunnerError(f"AGY CLI returned empty response (last tool error: {tool_errors[-1]})")
        if errors:
            raise RunnerError(f"AGY CLI returned empty response ({'; '.join(errors)})")
        raise RunnerError("AGY CLI returned empty response")

    streamed = "".join(response_deltas).strip()
    if errors and not streamed:
        raise RunnerError(f"AGY CLI reported error: {'; '.join(errors)}")

    if streamed:
        return TurnOutput(text=streamed, provider_session_id=conversation_id, raw_stdout=stdout)

    return TurnOutput(text=raw, provider_session_id=conversation_id, raw_stdout=stdout)


class AgyRunner:
    """Runs turns via the local subscription-authenticated `agy` CLI with live progress streaming."""

    provider: ProviderName = "agy"

    def __init__(self, binary: str = "agy") -> None:
        self.binary = binary

    async def run_turn(
        self,
        turn: TurnInput,
        on_progress: ProgressCallback | None = None,
    ) -> TurnOutput:
        cmd = build_agy_command(
            self.binary,
            turn.prompt,
            turn.agent.provider_session_id,
            mode=turn.agy_mode,
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(turn.cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_STREAM_BUFFER_LIMIT,
            )
        except FileNotFoundError as exc:
            raise RunnerError(
                f"AGY CLI binary '{self.binary}' was not found in PATH. "
                "Install Antigravity CLI (`agy`) and sign in with your account."
            ) from exc

        stdout_lines: list[str] = []
        stderr_task = asyncio.create_task(proc.stderr.read()) if proc.stderr is not None else None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + turn.timeout_seconds

        try:
            if proc.stdout is not None:
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise TimeoutError
                    raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                    if not raw_line:
                        break
                    decoded = raw_line.decode("utf-8", errors="replace")
                    stdout_lines.append(decoded)
                    if on_progress is not None:
                        stripped = decoded.strip()
                        if stripped.startswith("{"):
                            try:
                                ev = json.loads(stripped)
                                if isinstance(ev, dict):
                                    for progress_line in extract_agy_progress(ev):
                                        await on_progress(progress_line)
                            except Exception:
                                pass
            remaining = max(0.1, deadline - loop.time())
            await asyncio.wait_for(proc.wait(), timeout=remaining)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            if stderr_task is not None:
                stderr_task.cancel()
            raise RunnerError(f"AGY CLI timed out after {turn.timeout_seconds}s") from exc

        stderr_b = await stderr_task if stderr_task is not None else b""
        stdout = "".join(stdout_lines)
        stderr = stderr_b.decode("utf-8", errors="replace").strip()

        if proc.returncode != 0:
            detail = stderr or stdout.strip() or f"exit code {proc.returncode}"
            raise RunnerError(f"AGY CLI failed ({proc.returncode}): {detail}")

        return parse_agy_json(stdout, fallback_conversation_id=turn.agent.provider_session_id)
