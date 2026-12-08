import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from canban.backend.cli import app
from canban.backend.config import PresetName, init_save_path, load_config, render_preset_toml
from canban.backend.errors import ConfigError, OrphanedStageError, WIPLimitExceededError
from canban.backend.kernel import ArchiveCardOp, CreateCardOp, MoveCardOp, PatchContentOp
from canban.backend.store import CanbanStore

STAGE = '[[stages]]\nid = "old"\nlabel = "Old"\ncategory = "backlog"\n'


@pytest.mark.parametrize(
    ("preset", "labels"),
    [("review", ["待ち", "作業中", "レビュー", "完了"]), ("design", ["待ち", "相談中", "設計中", "実装", "完了"])],
)
def test_presets_and_existing_file(tmp_path: Path, preset: PresetName, labels: list[str]) -> None:
    cfg, path, db = init_save_path(tmp_path, preset=preset)
    assert [s.label for s in cfg.stages] == labels
    assert db.is_file()
    custom = "# handwritten\n" + render_preset_toml(board_id="custom", title='A "quoted" title')
    path.write_text(custom)
    runner = CliRunner()
    result = runner.invoke(app, ["init", "--path", str(tmp_path), "--preset", preset, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["config"]["board"]["title"] == 'A "quoted" title'
    assert path.read_text() == custom
    result = runner.invoke(app, ["init", "-p", str(tmp_path), "--preset", preset, "--force-config", "--json"])
    assert result.exit_code == 0, result.output
    assert load_config(path) == cfg


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "stages = []",
        "stages = 3",
        "schema_version = true\n" + STAGE,
        "version = 1\n" + STAGE,
        "[board]\nextra = 2\n" + STAGE,
        STAGE + "extra = 2",
        STAGE + "[ui]\nextra = false",
        STAGE + STAGE,
        STAGE.replace('"old"', '"Upper"'),
        STAGE.replace('"old"', '"あ"'),
        STAGE.replace('"old"', '"_no"'),
        STAGE.replace('"backlog"', '"pending"'),
        STAGE + "wip_limit = -1",
        STAGE + "wip_limit = true",
        STAGE + 'wip_limit = "2"',
        STAGE + 'renamed_from = ["old"]',
        STAGE + 'renamed_from = ["past"]\n' + STAGE.replace('"old"', '"other"') + 'renamed_from = ["past"]',
        STAGE + 'transitions = "old"',
        "[board]\nallow_any_transition = false\n" + STAGE + 'transitions = ["missing"]',
        STAGE + '[ui]\ndiff_mode = "side"',
        STAGE + '[ui]\ntheme = "bright"',
        STAGE + "bad toml",
    ],
)
def test_invalid_config_is_preserved(tmp_path: Path, raw: str) -> None:
    path = tmp_path / "canban.toml"
    path.write_text(raw)
    with pytest.raises(ConfigError):
        init_save_path(tmp_path)
    assert path.read_text() == raw
    assert not (tmp_path / "canban.db").exists()


def test_rename_including_archived_is_atomic_and_only_runs_once(tmp_path: Path) -> None:
    path = tmp_path / "canban.toml"
    path.write_text(STAGE)
    with CanbanStore(tmp_path) as store:
        a = store.apply_op(CreateCardOp("a", "Active")).card
        b = store.apply_op(CreateCardOp("b", "Archived", payload={"n": 7})).card
        store.apply_op(ArchiveCardOp("archive", b.id, 1))
        path.write_text(STAGE.replace('"old"', '"new"') + 'renamed_from = ["old"]')
        assert store.board().cards[0].stage_id == "new"
        store.reload_config()
    with CanbanStore(tmp_path) as store:
        active, archived = store.get_card(a.id), store.get_card(b.id)
        assert (active.stage_id, active.envelope_rev) == ("new", 2)
        assert (archived.stage_id, archived.envelope_rev, archived.archived) == ("new", 3, True)
        assert archived.content_rev == 1 and archived.payload == {"n": 7}
        assert [e.type for e in store.list_events(3)] == ["stage_migrated"] * 2


def test_orphans_rollback_and_cli_recovery(tmp_path: Path) -> None:
    path = tmp_path / "canban.toml"
    path.write_text(STAGE + STAGE.replace('"old"', '"other"'))
    with CanbanStore(tmp_path) as store:
        store.apply_op(CreateCardOp("1", "mapped"))
        store.apply_op(CreateCardOp("2", "unmapped", "other"))
        store.apply_op(CreateCardOp("3", "archived", "other"))
        store.apply_op(ArchiveCardOp("4", "CAN-3", 1))
    path.write_text(STAGE.replace('"old"', '"new"') + 'renamed_from = ["old"]')
    with pytest.raises(OrphanedStageError) as exc:
        init_save_path(tmp_path)
    assert exc.value.orphaned_counts == {"other": 2}
    assert "migrate-stage" in str(exc.value)
    with sqlite3.connect(tmp_path / "canban.db") as conn:
        assert conn.execute("SELECT stage_id, envelope_rev FROM cards WHERE key='CAN-1'").fetchone() == ("old", 1)
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone() == (4,)
    result = CliRunner().invoke(
        app,
        ["migrate-stage", "--path", str(tmp_path), "--from", "other", "--to", "new", "--op-id", "recover", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"migrated": 2}
    with CanbanStore(tmp_path) as store:
        assert store.migrate_stage("other", "new", "recover") == 2
        board = store.board(include_archived=True)
        assert {c.stage_id for c in board.cards} == {"new"}
        assert (len(board.cards), board.stages[0].active_count, board.latest_seq) == (3, 2, 7)


def test_migration_capacity_failure_can_be_retried(tmp_path: Path) -> None:
    path = tmp_path / "canban.toml"
    path.write_text(STAGE)
    with CanbanStore(tmp_path) as store:
        for i in range(2):
            store.apply_op(CreateCardOp(str(i), "active"))
    new = STAGE.replace('"old"', '"new"')
    path.write_text(new + "wip_limit = 1")
    with CanbanStore(tmp_path, allow_orphans_for_migration=True) as admin:
        with pytest.raises(WIPLimitExceededError):
            admin.migrate_stage("old", "new", "recover")
        assert admin.latest_seq() == 2
        path.write_text(new + "wip_limit = 2")
        assert admin.migrate_stage("old", "new", "recover") == 2
        assert admin.latest_seq() == 4


def test_old_writer_detects_restored_config_after_external_migration(tmp_path: Path) -> None:
    path = tmp_path / "canban.toml"
    path.write_text(STAGE)
    with CanbanStore(tmp_path) as original:
        original.apply_op(CreateCardOp("1", "card"))
        path.write_text(STAGE.replace('"old"', '"new"') + 'renamed_from = ["old"]')
        with CanbanStore(tmp_path) as second:
            assert second.get_card("can-1").stage_id == "new"
        path.write_text(STAGE)
        with pytest.raises(OrphanedStageError):
            original.apply_op(CreateCardOp("2", "blocked"))


def test_lowering_wip_limit_allows_draining_stage_without_bricking_board(tmp_path: Path) -> None:
    path = tmp_path / "canban.toml"
    done_stage = STAGE.replace('"old"', '"done"').replace('"backlog"', '"done"')
    path.write_text(STAGE + done_stage)
    with CanbanStore(tmp_path) as store:
        c1 = store.apply_op(CreateCardOp("1", "first")).card
        c2 = store.apply_op(CreateCardOp("2", "second")).card
        store.apply_op(CreateCardOp("3", "third"))
        # User tightens wip_limit below current active count (3 -> 1).
        path.write_text(STAGE + "wip_limit = 1\n" + done_stage)
        snap = store.board()
        assert snap.stages[0].active_count == 3 and snap.stages[0].wip_limit == 1
        # New admissions into the over-capacity stage are blocked...
        with pytest.raises(WIPLimitExceededError):
            store.apply_op(CreateCardOp("4", "fourth", "old"))
        # ...but editing content, reordering, archiving, and moving cards OUT work cleanly!
        assert store.apply_op(PatchContentOp("p1", c1.id, 1, set_keys={"note": "ok"})).card.content_rev == 2
        assert store.apply_op(MoveCardOp("m1", c1.id, 1, "done")).card.stage_id == "done"
        assert store.apply_op(ArchiveCardOp("a2", c2.id, 1)).card.archived
        assert store.board().stages[0].active_count == 1
