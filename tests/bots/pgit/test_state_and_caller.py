"""Unit tests for `bots.pgit.state` and `bots.pgit.caller`."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path

from bots.pgit.caller import deliver_to_caller, detect_caller_identity, handle_stop_hook
from bots.pgit.state import PGitStateStore


def test_state_store_supersede_and_atomic_inbox(tmp_path: Path) -> None:
    store = PGitStateStore(tmp_path / "state")
    repo = tmp_path / "repo"
    repo.mkdir()

    r1 = store.create_run(
        run_id="pg-20261208-000001-aaaaaa",
        repo_root=repo,
        github_repo="Kololu777/peanuts",
        branch="feat/pgit",
        sha="1" * 40,
        role="messenger",
        llm_spec="agy@low",
    )
    store.update_run(r1.run_id, status="running")

    r2 = store.create_run(
        run_id="pg-20261208-000002-bbbbbb",
        repo_root=repo,
        github_repo="Kololu777/peanuts",
        branch="feat/pgit",
        sha="2" * 40,
        role="messenger",
        llm_spec="agy@low",
    )
    superseded = store.supersede_older_runs(
        repo_root=repo,
        branch="feat/pgit",
        keep_run_id=r2.run_id,
        terminate_processes=False,
    )
    assert [s.run_id for s in superseded] == [r1.run_id]
    reloaded_r1 = store.get_run(r1.run_id)
    assert reloaded_r1 is not None and reloaded_r1.status == "superseded"

    store.enqueue_inbox(
        run_id=r2.run_id,
        caller_provider="agy",
        caller_session_id="conv-123",
        repo_root=repo,
        branch="feat/pgit",
        sha="2" * 40,
        kind="action_needed",
        title="CI failed",
        body_markdown="pytest failed in test_x",
    )
    consumed_first = store.list_inbox(caller_session_id="conv-123", consume=True)
    assert len(consumed_first) == 1
    assert consumed_first[0].consumed is True
    assert store.list_inbox(caller_session_id="conv-123", unconsumed_only=True) == []


def test_detect_caller_identity_from_explicit_and_env(tmp_path: Path) -> None:
    c1 = detect_caller_identity(tmp_path, explicit="agy:conv-abc", environ={})
    assert c1.provider == "agy"
    assert c1.session_id == "conv-abc"

    c2 = detect_caller_identity(tmp_path, environ={"CODEX_THREAD_ID": "th-999"})
    assert c2.provider == "codex"
    assert c2.session_id == "th-999"


def test_deliver_to_caller_avoids_concurrent_resume_when_tui_alive(tmp_path: Path) -> None:
    store = PGitStateStore(tmp_path / "state")
    repo = tmp_path / "repo"
    repo.mkdir()
    invoked: list[list[str]] = []

    def fake_resume(cmd: Sequence[str], _cwd: Path, _timeout: float) -> tuple[int, str, str]:
        invoked.append(list(cmd))
        return 0, "", ""

    # Live PID (`os.getpid()`) -> must NOT invoke `--resume`, keep unread in Inbox
    res_live = deliver_to_caller(
        store,
        run_id="pg-live-1",
        caller_provider="agy",
        caller_session_id="conv-live",
        caller_pid=os.getpid(),
        repo_root=repo,
        branch="feat/live",
        sha="a" * 40,
        kind="action_needed",
        title="CodeRabbit findings",
        body_markdown="Fix null check",
        mode="auto",
        resume_runner=fake_resume,
    )
    assert res_live.method == "inbox_only"
    assert invoked == []
    assert len(store.list_inbox(caller_session_id="conv-live", unconsumed_only=True)) == 1

    # Unknown caller PID (`caller_pid=None`) in `auto` mode -> stays in inbox to avoid concurrent resume
    res_unknown_pid = deliver_to_caller(
        store,
        run_id="pg-unknown-pid",
        caller_provider="claude",
        caller_session_id="sess-unknown",
        caller_pid=None,
        repo_root=repo,
        branch="feat/unknown",
        sha="d" * 40,
        kind="action_needed",
        title="Review findings",
        body_markdown="Check edge case",
        mode="auto",
        resume_runner=fake_resume,
    )
    assert res_unknown_pid.method == "inbox_only"
    assert invoked == []

    # Exited caller (`caller_pid=999_999_999`) -> invokes `--resume` and marks inbox item consumed
    res_exited = deliver_to_caller(
        store,
        run_id="pg-exited-1",
        caller_provider="claude",
        caller_session_id="sess-done",
        caller_pid=999_999_999,
        repo_root=repo,
        branch="feat/done",
        sha="b" * 40,
        kind="action_needed",
        title="CI failed",
        body_markdown="AssertionError in test_auth",
        mode="auto",
        resume_runner=fake_resume,
    )
    assert res_exited.method == "resumed_caller"
    assert len(invoked) == 1
    assert "--resume" in invoked[0] and "sess-done" in invoked[0]
    assert store.list_inbox(caller_session_id="sess-done", unconsumed_only=True) == []


def test_stop_hook_injection_session_isolation_and_loop_guard(tmp_path: Path) -> None:
    store = PGitStateStore(tmp_path / "state")
    repo = tmp_path / "repo"
    repo.mkdir()

    store.enqueue_inbox(
        run_id="pg-stop-1",
        caller_provider="agy",
        caller_session_id="conv-agy-1",
        repo_root=repo,
        branch="feat/stop",
        sha="c" * 40,
        kind="patch_ready",
        title="CI failed with patch",
        body_markdown="Suggested fix ready",
        patch_path="/tmp/fix.patch",
    )

    # Another session B in the same repo must NOT consume session A's message
    other_sess = handle_stop_hook(
        json.dumps(
            {
                "conversationId": "conv-agy-2",
                "cwd": str(repo),
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
            }
        ),
        store,
    )
    assert other_sess == {}

    # Loop guard active -> must return empty `{}` without consuming
    guarded = handle_stop_hook(
        json.dumps({"conversationId": "conv-agy-1", "continuationActive": True}),
        store,
    )
    assert guarded == {}

    # Normal Stop on `agy` session A -> returns `decision: "continue"` and consumes item
    fired = handle_stop_hook(
        json.dumps({"conversationId": "conv-agy-1", "continuationActive": False, "terminationReason": "NO_TOOL_CALL"}),
        store,
    )
    assert fired.get("decision") == "continue"
    assert "pgit agent apply pg-stop-1" in str(fired.get("reason"))
    assert handle_stop_hook(json.dumps({"conversationId": "conv-agy-1"}), store) == {}


def test_older_worker_cannot_supersede_newer_run(tmp_path: Path) -> None:
    store = PGitStateStore(tmp_path / "state")
    repo = tmp_path / "repo"
    repo.mkdir()

    older = store.create_run(repo_root=repo, branch="feat/race", sha="1" * 40, role="messenger", llm_spec="agy@low")
    newer = store.create_run(repo_root=repo, branch="feat/race", sha="2" * 40, role="messenger", llm_spec="agy@low")

    # If `older` starts late and calls `supersede_older_runs(keep_run_id=older.run_id)`, `newer` must NOT be superseded
    superseded = store.supersede_older_runs(
        repo_root=repo,
        branch="feat/race",
        keep_run_id=older.run_id,
        terminate_processes=False,
    )
    assert superseded == []
    reloaded_newer = store.get_run(newer.run_id)
    assert reloaded_newer is not None and reloaded_newer.status == "queued"
