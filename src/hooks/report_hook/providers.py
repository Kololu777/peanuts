"""Provider adapters for Antigravity (agy), Claude Code, and OpenAI Codex CLI."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ProviderName = Literal["agy", "claude", "codex"]
ProviderChoice = Literal["auto", "agy", "claude", "codex"]

ALL_PROVIDERS: tuple[ProviderName, ...] = ("agy", "claude", "codex")


@dataclass(frozen=True)
class ProviderInput:
    """Normalized Stop hook input across agy, claude, and codex."""

    provider: ProviderName
    conversation_id: str
    transcript_path: Path | None
    cwd: Path | None
    loop_active: bool
    allow_trigger: bool
    skip_reason: str | None = None
    last_user_input: str = ""
    is_subagent: bool = False
    is_read_only: bool = False


def _as_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _as_optional_path(value: object) -> Path | None:
    if isinstance(value, str) and value.strip():
        return Path(value.strip()).expanduser()
    return None


def _detect_subagent_payload(payload: dict[str, object], transcript_path: Path | None) -> bool:
    """Detect explicit subagent markers in Stop/SubagentStop hook stdin JSON."""
    event_name = _as_str(payload.get("hookEventName") or payload.get("hook_event_name")).strip()
    if event_name == "SubagentStop":
        return True
    if payload.get("isSubagent") is True or payload.get("is_subagent") is True:
        return True
    for key in (
        "agentId",
        "agent_id",
        "parentConversationId",
        "parent_conversation_id",
        "parentSessionId",
        "parent_session_id",
        "agentTranscriptPath",
        "agent_transcript_path",
    ):
        if _as_str(payload.get(key)).strip():
            return True
    if transcript_path is not None and any(part.lower() == "subagents" for part in transcript_path.parts):
        return True
    return False


def _detect_read_only_payload(payload: dict[str, object]) -> bool:
    """Detect explicit read-only session markers in hook stdin JSON."""
    if payload.get("readOnly") is True or payload.get("read_only") is True:
        return True
    for key in ("sandboxMode", "sandbox_mode", "accessMode", "access_mode"):
        val = _as_str(payload.get(key)).strip().lower()
        if val in ("read-only", "readonly", "read_only"):
            return True
    return False


def detect_provider(payload: dict[str, object]) -> ProviderName:
    """Infer which CLI invoked the hook from its stdin JSON keys and environment."""
    agy_keys = ("continuationActive", "conversationId", "transcriptPath", "terminationReason", "artifactDirectoryPath")
    if any(k in payload for k in agy_keys):
        return "agy"

    transcript = _as_str(payload.get("transcript_path")).lower()
    if "codex" in transcript or os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SANDBOX"):
        return "codex"

    return "claude"


def parse_provider_input(
    payload: dict[str, object],
    *,
    provider: ProviderChoice = "auto",
) -> ProviderInput:
    """Normalize a raw Stop hook stdin JSON object into `ProviderInput`."""
    resolved: ProviderName = detect_provider(payload) if provider == "auto" else provider

    if resolved == "agy":
        conversation_id = _as_str(payload.get("conversationId")) or _as_str(payload.get("session_id"))
        transcript_path = _as_optional_path(payload.get("transcriptPath") or payload.get("transcript_path"))
        cwd = _as_optional_path(payload.get("cwd"))
        if cwd is None:
            ws = payload.get("workspacePaths")
            if isinstance(ws, list) and ws and isinstance(ws[0], str):
                cwd = _as_optional_path(ws[0])
        loop_active = bool(payload.get("continuationActive", False))
        termination_reason = _as_str(payload.get("terminationReason"))
        fully_idle = payload.get("fullyIdle", True)
        last_user_input = _as_str(payload.get("lastUserInput"))

        allow_trigger = True
        skip_reason: str | None = None
        if loop_active:
            allow_trigger = False
            skip_reason = "continuation_active"
        elif termination_reason and termination_reason != "NO_TOOL_CALL":
            allow_trigger = False
            skip_reason = f"termination_reason={termination_reason}"
        elif fully_idle is False:
            allow_trigger = False
            skip_reason = "not_fully_idle"

        return ProviderInput(
            provider="agy",
            conversation_id=conversation_id,
            transcript_path=transcript_path,
            cwd=cwd,
            loop_active=loop_active,
            allow_trigger=allow_trigger,
            skip_reason=skip_reason,
            last_user_input=last_user_input,
            is_subagent=_detect_subagent_payload(payload, transcript_path),
            is_read_only=_detect_read_only_payload(payload),
        )

    # Claude Code & Codex CLI share the same Stop hook stdin contract
    conversation_id = _as_str(payload.get("session_id")) or _as_str(payload.get("conversationId"))
    transcript_path = _as_optional_path(payload.get("transcript_path") or payload.get("transcriptPath"))
    cwd = _as_optional_path(payload.get("cwd"))
    if cwd is None:
        env_cwd = os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("CODEX_PROJECT_DIR")
        if env_cwd:
            cwd = Path(env_cwd).expanduser()
    loop_active = bool(payload.get("stop_hook_active", False))

    allow_trigger = not loop_active
    skip_reason = "stop_hook_active" if loop_active else None

    return ProviderInput(
        provider=resolved,
        conversation_id=conversation_id,
        transcript_path=transcript_path,
        cwd=cwd,
        loop_active=loop_active,
        allow_trigger=allow_trigger,
        skip_reason=skip_reason,
        is_subagent=_detect_subagent_payload(payload, transcript_path),
        is_read_only=_detect_read_only_payload(payload),
    )


def format_stop_response(provider: ProviderName, *, fire: bool, reason: str = "") -> dict[str, object]:
    """Build the provider-specific stdout JSON response for a Stop hook."""
    if not fire:
        return {}
    if provider == "agy":
        return {
            "decision": "continue",
            "reason": reason,
        }
    # Claude Code and Codex CLI expect decision: "block" to keep the agent working
    return {
        "decision": "block",
        "reason": reason,
    }


def trigger_decision_value(provider: ProviderName) -> str:
    """Return the expected JSON `decision` string when a Stop hook triggers."""
    return "continue" if provider == "agy" else "block"


def format_session_start_response(provider: ProviderName, *, message: str) -> dict[str, object]:
    """Build the provider-specific stdout JSON response for a SessionStart hook."""
    cleaned = message.strip()
    if not cleaned:
        return {}
    if provider == "agy":
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": cleaned,
                    }
                }
            ]
        }
    # Claude Code & Codex CLI both expect hookSpecificOutput.additionalContext
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": cleaned,
        }
    }
