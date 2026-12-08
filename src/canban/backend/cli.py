"""Command-line access to a local Canban board."""

import json
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

import typer

from canban.backend.config import PresetName, init_save_path
from canban.backend.errors import CanbanError, InvalidOperationError
from canban.backend.kernel import (
    ArchiveCardOp,
    CardRecord,
    CreateCardOp,
    MoveCardOp,
    Operation,
    PatchContentOp,
    UnarchiveCardOp,
)
from canban.backend.store import CanbanStore

app = typer.Typer(help="Manage a Peanuts Canban board.", no_args_is_help=True)
PathOption = Annotated[Path, typer.Option("--path", "-p", envvar="CANBAN_PATH", help="Board directory.")]
JSONOption = Annotated[bool, typer.Option("--json", help="Write machine-readable JSON.")]
OpId = Annotated[str | None, typer.Option("--op-id", help="Stable ID for an idempotent retry.")]
ExpectedRev = Annotated[int | None, typer.Option("--expected-rev", help="Require this envelope revision.")]
_DEFAULT = Path(".canban")


@contextmanager
def _errors(as_json: bool) -> Generator[None, None, None]:
    try:
        yield
    except CanbanError as exc:
        typer.echo(json.dumps(exc.to_dict(), ensure_ascii=False) if as_json else str(exc), err=True)
        raise typer.Exit(1) from exc


def _emit(data: Any, as_json: bool, display: str) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False) if as_json else display)


def _summary(card: CardRecord) -> str:
    return f"{card.key}  {card.stage_id}  {card.title}" + ("  [archived]" if card.archived else "")


def _op_id(value: str | None) -> str:
    return uuid4().hex if value is None else value


def _object(text: str) -> dict[str, Any]:
    try:
        result = json.loads(text)
    except ValueError as exc:
        raise InvalidOperationError(f"Invalid JSON object: {exc}") from exc
    if not isinstance(result, dict):
        raise InvalidOperationError("Expected a JSON object")
    return result


def _apply(path: Path, op: Operation, as_json: bool) -> None:
    with CanbanStore(path) as store:
        result = store.apply_op(op)
        _emit(asdict(result), as_json, _summary(result.card))


@app.command()
def init(
    path: PathOption = _DEFAULT, preset: PresetName = "review", force_config: bool = False, as_json: JSONOption = False
) -> None:
    """Initialize a board, preserving an existing configuration by default."""
    with _errors(as_json):
        config, config_path, db_path = init_save_path(path, preset=preset, overwrite_config=force_config)
        _emit(
            {"config": asdict(config), "config_path": str(config_path), "db_path": str(db_path)},
            as_json,
            f"{config.board.title}  {db_path}",
        )


@app.command()
def serve(
    path: PathOption = _DEFAULT,
    host: str = "127.0.0.1",
    port: int = 8790,
    reload_config: Annotated[
        bool, typer.Option("--reload-config", help="Apply config changes even while idle.")
    ] = False,
    as_json: JSONOption = False,
) -> None:
    """Run the board's REST and WebSocket API."""
    import uvicorn

    from canban.backend.server import create_app

    with _errors(as_json):
        with CanbanStore(path):
            pass
        if as_json:
            typer.echo(json.dumps({"path": str(path), "host": host, "port": port}))
        uvicorn.run(create_app(path, reload_config=reload_config), host=host, port=port)


@app.command()
def stages(path: PathOption = _DEFAULT, as_json: JSONOption = False) -> None:
    """List stages in configured order with active card counts."""
    with _errors(as_json), CanbanStore(path) as store:
        rows = store.board().stages
        _emit(
            [asdict(s) for s in rows],
            as_json,
            "\n".join(f"{s.id}  {s.label}  {s.active_count}/{s.wip_limit or '∞'}" for s in rows),
        )


@app.command()
def add(
    title: str,
    path: PathOption = _DEFAULT,
    stage: str | None = None,
    card_type: Annotated[str, typer.Option("--type")] = "markdown",
    payload: str = "{}",
    before: str | None = None,
    after: str | None = None,
    op_id: OpId = None,
    as_json: JSONOption = False,
) -> None:
    """Create a card."""
    with _errors(as_json):
        _apply(path, CreateCardOp(_op_id(op_id), title, stage, card_type, _object(payload), before, after), as_json)


@app.command("list")
def list_cards(
    path: PathOption = _DEFAULT, stage: str | None = None, include_archived: bool = False, as_json: JSONOption = False
) -> None:
    """List cards in board order."""
    with _errors(as_json), CanbanStore(path) as store:
        board = store.board(include_archived=include_archived)
        if stage is not None:
            board.config.stage(stage)
        cards = [c for c in board.cards if stage is None or c.stage_id == stage]
        _emit([asdict(c) for c in cards], as_json, "\n".join(_summary(c) for c in cards))


@app.command()
def show(card_ref: str, path: PathOption = _DEFAULT, as_json: JSONOption = False) -> None:
    """Show one card by ID or key."""
    with _errors(as_json), CanbanStore(path) as store:
        card = store.get_card(card_ref)
        _emit(asdict(card), as_json, f"{_summary(card)}\n{json.dumps(card.payload, ensure_ascii=False, indent=2)}")


@app.command()
def move(
    card_ref: str,
    target_stage: str,
    path: PathOption = _DEFAULT,
    expected_rev: ExpectedRev = None,
    before: str | None = None,
    after: str | None = None,
    op_id: OpId = None,
    as_json: JSONOption = False,
) -> None:
    """Move or reorder a card."""
    with _errors(as_json):
        _apply(path, MoveCardOp(_op_id(op_id), card_ref, expected_rev, target_stage, before, after), as_json)


@app.command()
def patch(
    card_ref: str,
    path: PathOption = _DEFAULT,
    base_rev: int | None = None,
    title: str | None = None,
    card_type: Annotated[str | None, typer.Option("--type")] = None,
    assignments: Annotated[list[str] | None, typer.Option("--set", help="Repeat KEY=VALUE_OR_JSON.")] = None,
    merge_json: str = "{}",
    unset: Annotated[list[str] | None, typer.Option("--unset")] = None,
    op_id: OpId = None,
    as_json: JSONOption = False,
) -> None:
    """Merge edits to top-level payload keys."""
    with _errors(as_json):
        changed = _object(merge_json)
        for assignment in assignments or []:
            key, sep, value = assignment.partition("=")
            if not sep:
                raise InvalidOperationError("--set expects KEY=VALUE_OR_JSON")
            try:
                changed[key] = json.loads(value)
            except ValueError:
                changed[key] = value
        _apply(path, PatchContentOp(_op_id(op_id), card_ref, base_rev, title, card_type, changed, unset or []), as_json)


@app.command()
def archive(
    card_ref: str,
    path: PathOption = _DEFAULT,
    expected_rev: ExpectedRev = None,
    op_id: OpId = None,
    as_json: JSONOption = False,
) -> None:
    """Archive a card and release its WIP slot."""
    with _errors(as_json):
        _apply(path, ArchiveCardOp(_op_id(op_id), card_ref, expected_rev), as_json)


@app.command()
def unarchive(
    card_ref: str,
    path: PathOption = _DEFAULT,
    stage: Annotated[str | None, typer.Option("--stage", "--target-stage")] = None,
    expected_rev: ExpectedRev = None,
    op_id: OpId = None,
    as_json: JSONOption = False,
) -> None:
    """Restore an archived card at the tail of its destination stage."""
    with _errors(as_json):
        _apply(path, UnarchiveCardOp(_op_id(op_id), card_ref, expected_rev, stage), as_json)


@app.command()
def events(path: PathOption = _DEFAULT, after_seq: int = 0, limit: int = 100, as_json: JSONOption = False) -> None:
    """Read events strictly after a sequence number."""
    with _errors(as_json), CanbanStore(path) as store:
        rows = store.list_events(after_seq, limit)
        _emit([asdict(e) for e in rows], as_json, "\n".join(f"{e.seq}  {e.type}  {e.card.key}" for e in rows))


@app.command("migrate-stage")
def migrate_stage(
    from_stage: Annotated[str, typer.Option("--from")],
    to_stage: Annotated[str, typer.Option("--to")],
    path: PathOption = _DEFAULT,
    op_id: OpId = None,
    as_json: JSONOption = False,
) -> None:
    """Recover cards in a removed stage, including archived cards."""
    with _errors(as_json), CanbanStore(path, allow_orphans_for_migration=True) as store:
        count = store.migrate_stage(from_stage, to_stage, op_id)
        _emit({"migrated": count}, as_json, f"Migrated {count} cards from {from_stage} to {to_stage}.")


def main() -> None:
    app()
