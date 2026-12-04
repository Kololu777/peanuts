"""Tests for session DB management (`--new`, `--db`, `db-list`, `db-delete`)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from peanuts1 import cli
from peanuts1.db import PeanutsRepository
from peanuts1.models import ProviderName
from peanuts1.sessions import (
    delete_session,
    get_last_session_path,
    list_sessions,
    new_session_path,
    record_last_session,
    resolve_session_db,
)


def _create_populated_db(db_path: Path, *, provider: ProviderName, prompt: str) -> None:
    repo = PeanutsRepository(db_path)
    try:
        repo.ensure_root_agent(provider)
        repo.enqueue_human_message("root", prompt)
    finally:
        repo.close()


def test_session_resolution_lifecycle(tmp_path: Path) -> None:
    # 1. Fresh workspace allocates a new session DB under .peanuts/sessions/
    first = resolve_session_db(tmp_path)
    assert first.parent == (tmp_path / ".peanuts" / "sessions").resolve()
    assert first.suffix == ".db"

    _create_populated_db(first, provider="claude", prompt="first task")
    record_last_session(tmp_path, first)
    assert get_last_session_path(tmp_path) == first

    # 2. Default invocation resumes the previous session
    assert resolve_session_db(tmp_path) == first

    # 3. --new creates a distinct fresh session DB
    second = resolve_session_db(tmp_path, new=True)
    assert second != first
    assert second.parent == (tmp_path / ".peanuts" / "sessions").resolve()
    _create_populated_db(second, provider="agy", prompt="second task")
    record_last_session(tmp_path, second)
    assert resolve_session_db(tmp_path) == second

    # 4. --db resolves either an explicit path or a short session name
    assert resolve_session_db(tmp_path, db=first) == first
    assert resolve_session_db(tmp_path, db=Path(first.stem)) == first

    # 5. Combining --new and --db is rejected
    with pytest.raises(ValueError, match="Cannot combine --new and --db"):
        resolve_session_db(tmp_path, db=first, new=True)


def test_legacy_peanuts_db_and_delete_updates_last_session(tmp_path: Path) -> None:
    legacy = tmp_path / ".peanuts" / "peanuts.db"
    _create_populated_db(legacy, provider="codex", prompt="legacy conversation")

    # Without last_session marker, legacy .peanuts/peanuts.db is picked up automatically
    assert resolve_session_db(tmp_path) == legacy.resolve()

    extra = new_session_path(tmp_path, name="feature-a")
    _create_populated_db(extra, provider="agy", prompt="build feature a")
    record_last_session(tmp_path, extra)

    sessions = list_sessions(tmp_path)
    assert [s.name for s in sessions] == ["feature-a", "peanuts"]
    assert sessions[0].is_last is True
    assert sessions[0].root_provider == "agy"
    assert sessions[0].preview == "build feature a"
    assert sessions[1].root_provider == "codex"
    assert sessions[1].preview == "legacy conversation"

    # Deleting the last session removes sidecars too and promotes the remaining session
    sidecar_wal = extra.with_name(extra.name + "-wal")
    sidecar_wal.write_text("dummy", encoding="utf-8")
    deleted = delete_session(tmp_path, "feature-a")
    assert deleted == extra.resolve()
    assert not extra.exists()
    assert not sidecar_wal.exists()
    assert get_last_session_path(tmp_path) == legacy.resolve()

    # Deleting the final remaining session removes the last_session marker
    delete_session(tmp_path, "1")
    assert list_sessions(tmp_path) == []
    assert get_last_session_path(tmp_path) is None


def test_cli_db_list_and_db_delete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    s1 = new_session_path(tmp_path, name="alpha")
    s2 = new_session_path(tmp_path, name="beta")
    _create_populated_db(s1, provider="claude", prompt="alpha prompt")
    _create_populated_db(s2, provider="agy", prompt="beta prompt")
    record_last_session(tmp_path, s2)

    # Non-interactive list
    res_list = runner.invoke(cli.app, ["db-list", "--no-select"])
    assert res_list.exit_code == 0, res_list.output
    assert "beta" in res_list.output
    assert "alpha" in res_list.output
    assert "beta prompt" in res_list.output

    # Interactive selection: delete #1 (beta), then open remaining #1 (alpha)
    opened: list[tuple[Path | None, bool]] = []

    def _fake_tui(**kwargs: object) -> None:
        db_val = kwargs.get("db")
        new_val = bool(kwargs.get("new", False))
        opened.append((db_val if isinstance(db_val, Path) else None, new_val))

    with monkeypatch.context() as mp:
        mp.setattr(cli, "tui", _fake_tui)
        res_pick = runner.invoke(cli.app, ["db-list", "--select"], input="d 1\n1\n")
        assert res_pick.exit_code == 0, res_pick.output
        assert not s2.exists()
        assert opened == [(s1.resolve(), False)]

        # Interactive new session via `n`
        opened.clear()
        res_new = runner.invoke(cli.app, ["db-list", "--select"], input="n\n")
        assert res_new.exit_code == 0, res_new.output
        assert opened == [(None, True)]

    # Direct db-delete command
    res_del = runner.invoke(cli.app, ["db-delete", "alpha", "--yes"])
    assert res_del.exit_code == 0, res_del.output
    assert not s1.exists()

    # --new + --db conflict fails cleanly
    res_conflict = runner.invoke(cli.app, ["--new", "--db", "x.db"])
    assert res_conflict.exit_code == 1
    assert "Cannot combine --new and --db" in res_conflict.output
