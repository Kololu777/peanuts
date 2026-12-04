"""Tests for transcript parsing (agy / claude / codex) and git diff metrics."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tools.report_hook.metrics import collect_git_metrics, matches_exclude_patterns, parse_transcript_metrics


def _write_jsonl(path: Path, entries: list[dict[str, object]]) -> None:
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")


def test_agy_transcript_slices_latest_user_turn(tmp_path: Path) -> None:
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    old_ts = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    cur_ts = (now - timedelta(minutes=7)).isoformat().replace("+00:00", "Z")
    mid_ts = (now - timedelta(minutes=2)).isoformat().replace("+00:00", "Z")

    transcript = tmp_path / "agy.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": old_ts},
            {"type": "PLANNER_RESPONSE", "created_at": old_ts, "tool_calls": [{"name": "a"}, {"name": "b"}]},
            # New turn starts here
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": cur_ts},
            {
                "type": "PLANNER_RESPONSE",
                "created_at": mid_ts,
                "tool_calls": [{"name": "read_file"}, {"name": "edit_file"}],
            },
            {"type": "GENERIC", "created_at": mid_ts},
            {"type": "PLANNER_RESPONSE", "created_at": mid_ts, "tool_calls": [{"name": "run_command"}]},
            {"type": "PLANNER_RESPONSE", "created_at": mid_ts},
        ],
    )

    duration, tool_calls, assistant_turns, found = parse_transcript_metrics(transcript, now=now)
    assert found is True
    assert duration == 420.0
    assert tool_calls == 3
    assert assistant_turns == 3


def test_claude_transcript_ignores_tool_result_user_entries(tmp_path: Path) -> None:
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    turn_start = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    mid = (now - timedelta(minutes=4)).isoformat().replace("+00:00", "Z")

    transcript = tmp_path / "claude.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "user", "timestamp": turn_start, "message": {"role": "user", "content": "Refactor module"}},
            {
                "type": "assistant",
                "timestamp": mid,
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "Read"},
                        {"type": "tool_use", "name": "Edit"},
                    ],
                },
            },
            # Tool result arrives as type="user" with tool_result content; MUST NOT reset turn start!
            {
                "type": "user",
                "timestamp": mid,
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": "ok"}]},
            },
            {
                "type": "assistant",
                "timestamp": mid,
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Done"}]},
            },
        ],
    )

    duration, tool_calls, assistant_turns, found = parse_transcript_metrics(transcript, now=now)
    assert found is True
    assert duration == 600.0
    assert tool_calls == 2
    assert assistant_turns == 2


def test_codex_transcript_counts_function_calls_and_messages(tmp_path: Path) -> None:
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    start = (now - timedelta(seconds=180)).isoformat().replace("+00:00", "Z")
    mid = (now - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")

    transcript = tmp_path / "codex.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "event_msg", "timestamp": start, "payload": {"type": "user_message", "message": "Fix bug"}},
            {"type": "response_item", "timestamp": mid, "payload": {"type": "function_call", "name": "shell"}},
            {"type": "response_item", "timestamp": mid, "payload": {"type": "custom_tool_call", "name": "apply_patch"}},
            {
                "type": "response_item",
                "timestamp": mid,
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Fixed"}],
                },
            },
        ],
    )

    duration, tool_calls, assistant_turns, found = parse_transcript_metrics(transcript, now=now)
    assert found is True
    assert duration == 180.0
    assert tool_calls == 2
    assert assistant_turns == 1


def test_git_metrics_counts_tracked_and_untracked_with_exclusions(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)

    (tmp_path / "app.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)

    # Modify tracked file (+3 lines)
    (tmp_path / "app.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n", encoding="utf-8")
    # Add new untracked file (+4 lines)
    (tmp_path / "new_mod.py").write_text("x\ny\nz\nw\n", encoding="utf-8")
    # Add lockfile that should be excluded
    (tmp_path / "uv.lock").write_text("ignored\n" * 100, encoding="utf-8")

    files, lines, git_ok = collect_git_metrics(
        tmp_path,
        exclude_paths=("*.lock",),
        include_untracked=True,
    )
    assert git_ok is True
    assert files == 2
    assert lines == 7


def test_matches_exclude_patterns_gitignore_and_glob_syntax() -> None:
    patterns = (
        "# comment line",
        "*.lock",
        "!important.lock",
        "dist/",
        "/root-only/",
        "**/*.snap",
        "src/gen/**",
    )
    assert matches_exclude_patterns("uv.lock", patterns) is True
    assert matches_exclude_patterns("web/pnpm.lock", patterns) is True
    assert matches_exclude_patterns("important.lock", patterns) is False
    assert matches_exclude_patterns("dist/bundle.js", patterns) is True
    assert matches_exclude_patterns("web/dist/bundle.js", patterns) is True
    assert matches_exclude_patterns("dist", patterns) is False  # dir-only trailing slash
    assert matches_exclude_patterns("root-only/a.txt", patterns) is True
    assert matches_exclude_patterns("sub/root-only/a.txt", patterns) is False  # anchored to root
    assert matches_exclude_patterns("a/b/foo.snap", patterns) is True
    assert matches_exclude_patterns("foo.snap", patterns) is True
    assert matches_exclude_patterns("src/gen/nested/file.py", patterns) is True
    assert matches_exclude_patterns("src/app.py", patterns) is False


def test_git_metrics_respect_gitignore_for_tracked_and_untracked(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)

    (tmp_path / ".gitignore").write_text("build/\n*.log\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tracked.log").write_text("old\n", encoding="utf-8")
    subprocess.run(["git", "add", "-f", ".gitignore", "app.py", "tracked.log"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)

    # Modify normal file (+2 lines), modify ignored-but-tracked file (+3 lines), add ignored untracked file (+5 lines)
    (tmp_path / "app.py").write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")
    (tmp_path / "tracked.log").write_text("old\na\nb\nc\n", encoding="utf-8")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "out.txt").write_text("1\n2\n3\n4\n5\n", encoding="utf-8")

    # With respect_gitignore=True: only app.py is counted
    files_ig, lines_ig, ok = collect_git_metrics(tmp_path, respect_gitignore=True, include_untracked=True)
    assert ok is True
    assert files_ig == 1
    assert lines_ig == 2

    # With respect_gitignore=False: tracked.log and build/out.txt are also counted
    files_all, lines_all, ok2 = collect_git_metrics(tmp_path, respect_gitignore=False, include_untracked=True)
    assert ok2 is True
    assert files_all == 3
    assert lines_all == 10
