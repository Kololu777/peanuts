"""Tests for Peanuts Toy: Agent Vlog Replay (`src/toys/vlog`)."""

from __future__ import annotations

import json
from pathlib import Path

from toys.vlog.cli import main
from toys.vlog.parser import build_demo_timeline, parse_transcript_file
from toys.vlog.renderer import render_vlog_html
from toys.vlog.sanitize import json_for_html_script, redact_sensitive


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return path


def test_parse_agy_transcript_with_skill_subagent_and_tests(tmp_path: Path) -> None:
    sub_id = "11111111-2222-3333-4444-555555555555"
    brain = tmp_path / "brain"
    main_log = brain / "00000000-0000-0000-0000-000000000001" / ".system_generated" / "logs" / "transcript.jsonl"
    sub_log = brain / sub_id / ".system_generated" / "logs" / "transcript.jsonl"

    _write_jsonl(
        sub_log,
        [
            {
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-09T05:00:15Z",
                "model": "gemini-3-flash",
                "input_tokens": 500,
                "output_tokens": 80,
                "tool_calls": [{"name": "read_file", "args": {"Path": '"/repo/app.py"'}}],
            }
        ],
    )

    _write_jsonl(
        main_log,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-09T05:00:00Z",
                "content": "<USER_REQUEST>\nFix the bug\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-09T05:00:08Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 1200,
                "output_tokens": 150,
                "thinking": "Checking skill instructions first.",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": '"/home/alice/.agents/skills/run-workflow/SKILL.md"'}},
                    {"name": "invoke_subagent", "args": {"Role": '"Code Detective"', "Prompt": '"Inspect app.py"'}},
                ],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-12-09T05:00:10Z",
                "content": "Created At: 2026-12-09T14:00:08+09:00\nCompleted At: 2026-12-09T14:00:10+09:00\n# Skill doc",
            },
            {
                "step_index": 3,
                "type": "GENERIC",
                "created_at": "2026-12-09T05:00:12Z",
                "content": f"Subagent started with conversationId={sub_id}",
            },
            {
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-09T05:00:20Z",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"uv run pytest -q"'}}],
            },
            {
                "step_index": 5,
                "type": "GENERIC",
                "created_at": "2026-12-09T05:00:24Z",
                "content": "Command exited with code 0.\n12 passed in 0.4s",
            },
        ],
    )

    tl = parse_transcript_file(main_log)
    assert tl.provider == "agy"
    assert tl.stats.skill_triggers == 1
    assert tl.stats.subagent_spawns == 1
    assert tl.stats.test_passes == 1
    assert "run-workflow" in tl.stats.skills_used
    assert any(ev.effect == "skill_burst" for ev in tl.events)
    assert any(ev.effect == "subagent_summon" for ev in tl.events)
    assert any(ev.effect == "victory_confetti" for ev in tl.events)
    # Merged sibling sub-agent event is present
    assert any(ev.is_subagent and "Code Detective" in ev.actor for ev in tl.events)


def test_parse_claude_transcript_and_subagent_dir(tmp_path: Path) -> None:
    session_file = tmp_path / "sess-123.jsonl"
    sub_file = tmp_path / "sess-123" / "subagents" / "agent-abc12345.jsonl"

    _write_jsonl(
        sub_file,
        [
            {
                "type": "assistant",
                "timestamp": "2026-12-09T05:00:12.000Z",
                "message": {
                    "model": "claude-haiku-4-5",
                    "content": [
                        {"type": "tool_use", "id": "st1", "name": "Read", "input": {"file_path": "/repo/x.py"}}
                    ],
                },
            }
        ],
    )

    _write_jsonl(
        session_file,
        [
            {
                "type": "user",
                "timestamp": "2026-12-09T05:00:00.000Z",
                "message": {"content": "Run skill and tests"},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-09T05:00:09.000Z",
                "message": {
                    "model": "claude-opus-4-6",
                    "usage": {"input_tokens": 2000, "output_tokens": 300, "cache_read_input_tokens": 1500},
                    "content": [
                        {"type": "thinking", "thinking": ""},
                        {"type": "tool_use", "id": "t1", "name": "Skill", "input": {"skill": "peanuts-tester"}},
                        {
                            "type": "tool_use",
                            "id": "t2",
                            "name": "Agent",
                            "input": {"description": "Scout", "prompt": "check"},
                        },
                        {"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "pytest tests/"}},
                    ],
                },
            },
            {
                "type": "user",
                "timestamp": "2026-12-09T05:00:15.000Z",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t3", "content": "FAILED 1 test", "is_error": True},
                    ]
                },
            },
        ],
    )

    tl = parse_transcript_file(session_file)
    assert tl.provider == "claude"
    assert tl.stats.skill_triggers == 1
    assert tl.stats.subagent_spawns == 1
    assert tl.stats.errors == 1
    assert any(ev.kind == "test_fail" and ev.effect == "error_shake" for ev in tl.events)
    assert any(ev.is_subagent for ev in tl.events)


def test_parse_codex_transcript(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-2026-12-09.jsonl"
    _write_jsonl(
        rollout,
        [
            {"type": "session_meta", "timestamp": "2026-12-09T05:00:00Z", "payload": {"model": "gpt-5-codex"}},
            {
                "type": "event_msg",
                "timestamp": "2026-12-09T05:00:01Z",
                "payload": {"type": "user_message", "message": "Edit file"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-09T05:00:05Z",
                "payload": {
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "edit_file",
                    "arguments": json.dumps({"path": "/repo/main.py", "old_string": "x = 1", "new_string": "x = 2"}),
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-09T05:00:07Z",
                "payload": {"type": "function_call_output", "call_id": "c1", "output": "ok"},
            },
        ],
    )

    tl = parse_transcript_file(rollout)
    assert tl.provider == "codex"
    assert tl.stats.edits == 1
    assert any("- x = 1" in ev.detail and "+ x = 2" in ev.detail for ev in tl.events)


def test_redaction_and_safe_html_embedding() -> None:
    dirty = "token=ghp_1234567890abcdefghijklmnop key=sk-ant-1234567890abcdefghijklmnop path=/home/secretuser/work </script><img src=x>"
    redacted = redact_sensitive(dirty)
    assert "ghp_123456" not in redacted
    assert "sk-ant-123456" not in redacted
    assert "/home/secretuser" not in redacted

    embedded = json_for_html_script({"x": "</script><script>alert(1)</script>"})
    assert "</script>" not in embedded
    assert "\\u003c/script\\u003e" in embedded


def test_demo_renderer_and_cli(tmp_path: Path) -> None:
    tl = build_demo_timeline(default_speed=10.0)
    html_out = render_vlog_html(tl)
    assert "<!DOCTYPE html>" in html_out
    assert "SUB-AGENT SUMMONED!!" in html_out
    assert "memory-profiler" in html_out
    assert (
        "</script>"
        not in html_out.split('<script id="vlog-data" type="application/json">', 1)[1].split("</script>", 1)[0]
    )

    out_html = tmp_path / "demo.html"
    assert main(["--demo", "-o", str(out_html)]) == 0
    assert out_html.is_file()

    out_json = tmp_path / "demo.json"
    assert main(["--demo", "--json", "-o", str(out_json)]) == 0
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert parsed["provider"] == "demo"
    assert parsed["stats"]["subagent_spawns"] == 2
    assert parsed["stats"]["skill_triggers"] == 2
