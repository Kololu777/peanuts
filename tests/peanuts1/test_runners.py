"""Unit tests for Claude, Codex, and Antigravity (agy) CLI runners, and structured action parsing."""

from __future__ import annotations

import json
import sys

import pytest

from peanuts1.completion import complete_commands
from peanuts1.config import PeanutsConfig
from peanuts1.models import AskHumanAction, DelegateAction, IntegrateAction, ReplyAction
from peanuts1.protocol import parse_agent_action
from peanuts1.runners.agy import build_agy_command, extract_agy_progress, parse_agy_json
from peanuts1.runners.base import RunnerError
from peanuts1.runners.claude import build_claude_command, extract_claude_progress, parse_claude_json
from peanuts1.runners.codex import build_codex_command, extract_codex_progress, parse_codex_jsonl


def test_claude_command_and_json_parsing() -> None:
    assert build_claude_command("claude", "hello", None) == [
        "claude",
        "-p",
        "hello",
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    assert build_claude_command("claude", "follow up", "sess-123", permission_mode="auto") == [
        "claude",
        "-p",
        "follow up",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "auto",
        "--resume",
        "sess-123",
    ]

    # Single-object JSON format (backwards compatibility)
    stdout = json.dumps(
        {
            "session_id": "3823925d-28c3-428d-9cc0-ffc90921699e",
            "result": "Fixed the bug.",
            "is_error": False,
        }
    )
    out = parse_claude_json(stdout)
    assert out.text == "Fixed the bug."
    assert out.provider_session_id == "3823925d-28c3-428d-9cc0-ffc90921699e"

    # Streaming JSONL format (`--output-format stream-json --verbose`)
    stream_events = [
        {
            "type": "assistant",
            "session_id": "sess-stream-1",
            "message": {
                "content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}},
                ]
            },
        },
        {
            "type": "user",
            "session_id": "sess-stream-1",
            "message": {
                "content": [
                    {"type": "tool_result", "content": "15 passed", "is_error": False},
                ]
            },
        },
        {
            "type": "result",
            "session_id": "sess-stream-1",
            "result": "All tests pass.",
            "is_error": False,
        },
    ]
    assert extract_claude_progress(stream_events[0]) == ["Tool Bash: pytest -q"]
    assert extract_claude_progress(stream_events[1]) == ["Tool done: 15 passed"]
    stream_out = parse_claude_json("\n".join(json.dumps(e) for e in stream_events))
    assert stream_out.provider_session_id == "sess-stream-1"
    assert stream_out.text == "All tests pass."

    err_stdout = json.dumps({"session_id": "s1", "result": "Auth expired", "is_error": True})
    with pytest.raises(RunnerError, match="Auth expired"):
        parse_claude_json(err_stdout)


def test_codex_command_and_jsonl_parsing() -> None:
    assert build_codex_command("codex", "fix tests", None) == ["codex", "exec", "--json", "fix tests"]
    assert build_codex_command(
        "codex",
        "continue",
        "0199a213-thread",
        sandbox="workspace-write",
        network_access=True,
    ) == [
        "codex",
        "exec",
        "--sandbox",
        "workspace-write",
        "-c",
        "sandbox_workspace_write.network_access=true",
        "--json",
        "resume",
        "0199a213-thread",
        "continue",
    ]

    jsonl = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "reasoning", "text": "thinking"}}),
            json.dumps(
                {"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "All tests pass."}}
            ),
            json.dumps({"type": "turn.completed"}),
        ]
    )
    out = parse_codex_jsonl(jsonl)
    assert out.provider_session_id == "0199a213-81c0-7800-8aa1-bbab2a035a53"
    assert out.text == "All tests pass."
    assert extract_codex_progress(
        {"type": "item.started", "item": {"type": "command_execution", "command": "uv run pytest"}}
    ) == ["Running command: uv run pytest"]

    err_jsonl = json.dumps({"type": "turn.failed", "message": "Sandbox denied"})
    with pytest.raises(RunnerError, match="Sandbox denied"):
        parse_codex_jsonl(err_jsonl)


def test_agy_command_and_json_parsing() -> None:
    assert build_agy_command("agy", "hello", None) == [
        "agy",
        "-p",
        "hello",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
    ]
    assert build_agy_command("agy", "follow up", "conv-123", mode="accept-edits") == [
        "agy",
        "-p",
        "follow up",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--mode",
        "accept-edits",
        "--resume",
        "conv-123",
    ]
    assert build_agy_command("agy", "run tests", "conv-123", mode="bypass") == [
        "agy",
        "-p",
        "run tests",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--dangerously-skip-permissions",
        "--resume",
        "conv-123",
    ]
    assert build_agy_command("agy", "plan work", None, mode="plan") == [
        "agy",
        "-p",
        "plan work",
        "--output-format",
        "stream-json",
        "--mode",
        "plan",
    ]

    # Single-object JSON format (`--output-format json`)
    stdout = json.dumps(
        {
            "conversation_id": "5a0969f5-90d1-4a6b-8c19-12e6cc0eb559",
            "status": "SUCCESS",
            "response": "Fixed the bug.\n",
        }
    )
    out = parse_agy_json(stdout)
    assert out.text == "Fixed the bug."
    assert out.provider_session_id == "5a0969f5-90d1-4a6b-8c19-12e6cc0eb559"

    # Streaming NDJSON format (`--output-format stream-json`), including non-JSON warning lines
    stream_events = [
        {"event": "init", "conversation_id": "conv-stream-1", "init": {"cwd": "/tmp"}},
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-stream-1",
                "step_index": 2,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"name": "run_command", "parameters": {"CommandLine": "uv run pytest"}},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-stream-1",
                "step_index": 2,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"name": "run_command", "output": "58 passed"},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-stream-1",
                "step_index": 3,
                "state": "ACTIVE",
                "step_type": "agent_response",
                "text_delta": "All tests pass.",
            },
        },
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-stream-1",
                "status": "SUCCESS",
                "response": "All tests pass.\n",
            },
        },
    ]
    assert extract_agy_progress(stream_events[1]) == ["Tool run_command: uv run pytest"]
    assert extract_agy_progress(stream_events[2]) == ["Tool done (run_command): 58 passed"]
    stream_stdout = "warning: ignored banner\n" + "\n".join(json.dumps(e) for e in stream_events)
    stream_out = parse_agy_json(stream_stdout)
    assert stream_out.provider_session_id == "conv-stream-1"
    assert stream_out.text == "All tests pass."

    err_stdout = json.dumps(
        {
            "event": "result",
            "result": {"conversation_id": "c1", "status": "FAILED", "error": "Auth expired"},
        }
    )
    with pytest.raises(RunnerError, match="Auth expired"):
        parse_agy_json(err_stdout)

    # Empty response after a tool permission error must fail explicitly instead of succeeding with ""
    empty_after_denied = "\n".join(
        json.dumps(e)
        for e in [
            {"event": "init", "conversation_id": "c-empty"},
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "c-empty",
                    "step_type": "tool",
                    "state": "DONE",
                    "tool_name": "run_command",
                    "tool_info": {
                        "name": "run_command",
                        "error": {"type": "TOOL_ERROR", "message": "permission check failed"},
                    },
                },
            },
            {
                "event": "result",
                "result": {"conversation_id": "c-empty", "status": "SUCCESS", "response": ""},
            },
        ]
    )
    with pytest.raises(RunnerError, match="permission check failed"):
        parse_agy_json(empty_after_denied)

    # Provider detection & slash command completion include agy
    cfg = PeanutsConfig(claude_bin="absent-claude", codex_bin="absent-codex", agy_bin=sys.executable)
    detected = {item.name: item for item in cfg.detect_providers()}
    assert detected["agy"].available is True
    assert cfg.resolve_root_provider() == "agy"
    assert any(item.value == "/provider agy" for item in complete_commands("provider"))


def test_parse_agent_action_variants() -> None:
    fenced_delegate = (
        "Routing this now.\n"
        "```peanuts-action\n"
        '{"action": "delegate", "message": "splitting", "tasks": ['
        '{"theme": "auth", "provider": "codex", "prompt": "check jwt"}, '
        '{"theme": "ui", "provider": "agy", "prompt": "polish tui"}'
        "]}\n"
        "```"
    )
    act = parse_agent_action(fenced_delegate)
    assert isinstance(act, DelegateAction)
    assert len(act.tasks) == 2
    assert act.tasks[0].theme == "auth"
    assert act.tasks[0].provider == "codex"
    assert act.tasks[1].theme == "ui"
    assert act.tasks[1].provider == "agy"

    raw_ask = '{"action": "ask_human", "question": "Proceed with drop table?"}'
    act2 = parse_agent_action(raw_ask)
    assert isinstance(act2, AskHumanAction)
    assert act2.question == "Proceed with drop table?"

    plain = "Just a normal markdown reply from Claude or Codex."
    act3 = parse_agent_action(plain)
    assert isinstance(act3, ReplyAction)
    assert act3.message == plain

    raw_integrate = (
        "```peanuts-action\n"
        '{"action": "integrate", "mode": "instruction", "instruction": "git add -A && git commit -m init", "message": "committing"}\n'
        "```"
    )
    act4 = parse_agent_action(raw_integrate)
    assert isinstance(act4, IntegrateAction)
    assert act4.mode == "instruction"
    assert "git commit" in act4.instruction
