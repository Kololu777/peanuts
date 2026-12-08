"""Tests for transcript parsing (agy / claude / codex) and git diff metrics."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hooks.report_hook.metrics import (
    analyze_transcript,
    collect_git_snapshot,
    collect_turn_metrics,
    compute_git_delta,
    matches_exclude_patterns,
)


def _snapshot_totals(snapshot: dict[str, dict[str, object]]) -> tuple[int, int]:
    total_lines = 0
    for item in snapshot.values():
        added = item.get("added")
        deleted = item.get("deleted")
        if isinstance(added, int):
            total_lines += added
        if isinstance(deleted, int):
            total_lines += deleted
    return len(snapshot), total_lines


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

    analysis = analyze_transcript(transcript, now=now, include_edits=False)
    assert analysis.transcript_found is True
    assert analysis.duration_seconds == 420.0
    assert analysis.tool_calls == 3
    assert analysis.assistant_turns == 3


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

    analysis = analyze_transcript(transcript, now=now, include_edits=False)
    assert analysis.transcript_found is True
    assert analysis.duration_seconds == 600.0
    assert analysis.tool_calls == 2
    assert analysis.assistant_turns == 2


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

    analysis = analyze_transcript(transcript, now=now, include_edits=False)
    assert analysis.transcript_found is True
    assert analysis.duration_seconds == 180.0
    assert analysis.tool_calls == 2
    assert analysis.assistant_turns == 1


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

    snapshot, git_ok = collect_git_snapshot(
        tmp_path,
        exclude_paths=("*.lock",),
        include_untracked=True,
    )
    assert git_ok is True
    files, lines = _snapshot_totals(snapshot)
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
    snap_ig, ok = collect_git_snapshot(tmp_path, respect_gitignore=True, include_untracked=True)
    assert ok is True
    files_ig, lines_ig = _snapshot_totals(snap_ig)
    assert files_ig == 1
    assert lines_ig == 2

    # With respect_gitignore=False: tracked.log and build/out.txt are also counted
    snap_all, ok2 = collect_git_snapshot(tmp_path, respect_gitignore=False, include_untracked=True)
    assert ok2 is True
    files_all, lines_all = _snapshot_totals(snap_all)
    assert files_all == 3
    assert lines_all == 10


def test_parse_transcript_turn_edits_across_agy_claude_codex(tmp_path: Path) -> None:
    # 1. AGY JSON-encoded args (only latest turn counted, lockfiles excluded)
    agy_path = tmp_path / "agy_edits.jsonl"
    _write_jsonl(
        agy_path,
        [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-04T11:00:00Z"},
            {
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": json.dumps("old.py"), "Content": json.dumps("a\nb\nc\n")}}
                ],
            },
            # Latest turn starts here
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-04T12:00:00Z"},
            {
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {
                        "name": "edit_file",
                        "args": {
                            "Path": json.dumps(str(tmp_path / "src/app.py")),
                            "Target": json.dumps("x = 1\ny = 2\n"),
                            "Replacement": json.dumps("x = 1\ny = 20\nz = 30\n"),
                        },
                    },
                    {
                        "name": "write_file",
                        "args": {
                            "Path": json.dumps(str(tmp_path / "uv.lock")),
                            "Content": json.dumps("ignored\n" * 50),
                        },
                    },
                ],
            },
        ],
    )
    agy_res = analyze_transcript(agy_path, cwd=tmp_path, exclude_paths=("*.lock",), include_edits=True)
    assert agy_res.edited_files == 1
    assert agy_res.edited_lines == 3  # 1 deleted ('y = 2') + 2 inserted ('y = 20', 'z = 30')
    assert agy_res.used_shell_tool is False

    # 2. Claude Code Write + Edit
    claude_path = tmp_path / "claude_edits.jsonl"
    _write_jsonl(
        claude_path,
        [
            {"type": "user", "timestamp": "2026-12-04T12:00:00Z", "message": {"role": "user", "content": "edit"}},
            {
                "type": "assistant",
                "timestamp": "2026-12-04T12:01:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Write",
                            "input": {"file_path": "a.py", "content": "1\n2\n3\n4\n"},
                        },
                        {
                            "type": "tool_use",
                            "name": "Edit",
                            "input": {"file_path": "b.py", "old_string": "old\n", "new_string": "new1\nnew2\n"},
                        },
                    ],
                },
            },
        ],
    )
    cl_res = analyze_transcript(claude_path, include_edits=True)
    assert cl_res.edited_files == 2
    assert cl_res.edited_lines == 7
    assert cl_res.used_shell_tool is False

    # 3. Codex CLI apply_patch
    codex_path = tmp_path / "codex_edits.jsonl"
    _write_jsonl(
        codex_path,
        [
            {"type": "event_msg", "timestamp": "2026-12-04T12:00:00Z", "payload": {"type": "user_message"}},
            {
                "type": "response_item",
                "timestamp": "2026-12-04T12:01:00Z",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "apply_patch",
                    "input": "*** Update File: c.py\n@@\n-old\n+new\n+more\n*** Add File: d.py\n+hello\n",
                },
            },
        ],
    )
    cx_res = analyze_transcript(codex_path, include_edits=True)
    assert cx_res.edited_files == 2
    assert cx_res.edited_lines == 4
    assert cx_res.used_shell_tool is False


def test_git_delta_only_counts_new_changes_not_old_uncommitted_files(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "seed.py").write_text("a = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "seed.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)

    # Pre-existing dirty files from an earlier turn
    for i in range(5):
        (tmp_path / f"old_{i}.py").write_text("x\n" * 50, encoding="utf-8")

    snap1, ok1 = collect_git_snapshot(tmp_path)
    assert ok1 is True
    assert len(snap1) == 5

    # Next turn makes NO edits -> delta is 0!
    snap2, _ = collect_git_snapshot(tmp_path)
    assert compute_git_delta(snap2, snap1) == (0, 0)

    # Next turn adds 1 new file (10 lines) -> delta is (1, 10), NOT (6, 260)!
    (tmp_path / "new_turn.py").write_text("line\n" * 10, encoding="utf-8")
    snap3, _ = collect_git_snapshot(tmp_path)
    assert compute_git_delta(snap3, snap2) == (1, 10)


def test_detect_subagent_in_transcript_and_stable_fingerprint(tmp_path: Path) -> None:
    # 1. AGY subagent: no USER_INPUT, starts with SessionStart + parent [Message] sender=...
    sub_agy = tmp_path / "agy_subagent.jsonl"
    _write_jsonl(
        sub_agy,
        [
            {
                "step_index": 0,
                "source": "SYSTEM_SDK",
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-06T09:57:55Z",
                "content": "The following system message was injected by a SessionStart hook:",
            },
            {
                "step_index": 1,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-06T09:57:55Z",
                "content": "[Message] timestamp=2026-12-06T09:57:55Z sender=parent-uuid content=Research topic",
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-06T09:58:00Z",
                "tool_calls": [{"name": "search_web", "args": {}}],
            },
        ],
    )
    sub_agy_res = analyze_transcript(sub_agy, include_edits=False)
    assert sub_agy_res.is_subagent is True
    fp1 = sub_agy_res.turn_fingerprint
    assert fp1 == "m1:2026-12-06T09:57:55+00:00"

    # Appending Stop hook block notice MUST NOT alter the turn fingerprint
    with sub_agy.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "step_index": 3,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-12-06T10:00:28Z",
                    "content": "Stop hook blocked termination: ...",
                }
            )
            + "\n"
        )
    assert analyze_transcript(sub_agy, include_edits=False).turn_fingerprint == fp1

    # 2. AGY parent session: has USER_INPUT AND receives a [Message] reply from a child -> NOT a subagent
    parent_agy = tmp_path / "agy_parent.jsonl"
    _write_jsonl(
        parent_agy,
        [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-06T09:50:00Z"},
            {
                "step_index": 1,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-06T09:59:00Z",
                "content": "[Message] timestamp=2026-12-06T09:59:00Z sender=child-uuid content=Summary",
            },
        ],
    )
    assert analyze_transcript(parent_agy, include_edits=False).is_subagent is False

    # 3. Claude Code sidechain subagent transcript
    sub_claude = tmp_path / "claude_subagent.jsonl"
    _write_jsonl(
        sub_claude,
        [
            {
                "type": "user",
                "isSidechain": True,
                "timestamp": "2026-12-06T09:57:55Z",
                "message": {"role": "user", "content": "Explore repo"},
            },
        ],
    )
    assert analyze_transcript(sub_claude, include_edits=False).is_subagent is True

    # 4. System-only transcript without USER_INPUT or [Message] still produces a stable s0 fingerprint
    sys_only = tmp_path / "sys_only.jsonl"
    _write_jsonl(
        sys_only,
        [{"type": "PLANNER_RESPONSE", "created_at": "2026-12-06T09:57:55Z", "tool_calls": [{"name": "a"}]}],
    )
    sys_res = analyze_transcript(sys_only, include_edits=False)
    assert sys_res.is_subagent is False
    assert sys_res.turn_fingerprint == "s0:2026-12-06T09:57:55+00:00"


def test_collect_turn_metrics_skips_git_on_read_only_turn_with_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hooks.report_hook.metrics as metrics_mod

    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    transcript = tmp_path / "read_only.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-07T11:59:30Z"},
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-07T11:59:55Z",
                "tool_calls": [{"name": "read_file", "args": {"Path": json.dumps("README.md")}}],
            },
        ],
    )

    def _boom(*args: object, **kwargs: object) -> tuple[dict[str, dict[str, object]], bool]:
        raise AssertionError("collect_git_snapshot should be skipped on non-shell zero-edit turns with baseline")

    monkeypatch.setattr(metrics_mod, "collect_git_snapshot", _boom)

    prev_baseline: dict[str, dict[str, object]] = {"dirty.py": {"added": 10, "deleted": 0, "sha1": "abc"}}
    analysis = analyze_transcript(transcript, cwd=tmp_path, now=now)
    turn_metrics, snap = collect_turn_metrics(
        transcript_path=transcript,
        cwd=tmp_path,
        diff_scope="turn",
        previous_git_snapshot=prev_baseline,
        now=now,
        transcript_analysis=analysis,
    )

    assert snap is prev_baseline
    assert turn_metrics.transcript_found is True
    assert turn_metrics.git_available is True
    assert turn_metrics.tool_calls == 1
    assert turn_metrics.changed_files == 0
    assert turn_metrics.changed_lines == 0
    assert turn_metrics.duration_seconds == 30.0
