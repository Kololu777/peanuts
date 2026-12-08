import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from threading import Barrier

import pytest

from canban.backend.errors import (
    CardNotFoundError,
    ContentKeyConflictError,
    ContentRevisionConflictError,
    EnvelopeRevisionConflictError,
    IdempotencyConflictError,
    InvalidOperationError,
    StageNotFoundError,
    TransitionNotAllowedError,
    WIPLimitExceededError,
)
from canban.backend.kernel import ArchiveCardOp, CreateCardOp, MoveCardOp, PatchContentOp, UnarchiveCardOp
from canban.backend.store import CanbanStore


def test_embedded_store_runs_without_site_packages(board_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            """
from pathlib import Path
from sys import argv
from canban.backend import CanbanStore
from canban.backend.kernel import CreateCardOp
with CanbanStore(Path(argv[1])) as store:
    assert store.apply_op(CreateCardOp("create", "Embedded")).card.key == "CAN-1"
""",
            str(board_path),
        ],
        env=os.environ | {"PYTHONPATH": str(root / "src")},
        check=True,
    )


def test_delayed_move_cannot_overwrite_latest_choice(store: CanbanStore) -> None:
    card = store.apply_op(CreateCardOp("create", "task")).card
    accepted = store.apply_op(MoveCardOp("newer", card.id, 1, "done"))
    assert accepted.card.envelope_rev == 2
    with pytest.raises(EnvelopeRevisionConflictError) as exc:
        store.apply_op(MoveCardOp("delayed", card.key.lower(), 1, "review"))
    assert exc.value.details == {"current_card": asdict(accepted.card), "latest_seq": 2}
    assert store.get_card(card.key) == accepted.card
    assert store.latest_seq() == 2


@pytest.mark.parametrize("edit_first", [True, False])
def test_envelope_and_content_commit_independently(store: CanbanStore, edit_first: bool) -> None:
    card = store.apply_op(CreateCardOp("c", "old")).card
    move = MoveCardOp("m", card.key, 1, "review")
    edit = PatchContentOp("p", card.id, 1, "new", "code-diff", {"file": "a"})
    for op in (edit, move) if edit_first else (move, edit):
        store.apply_op(op)
    current = store.get_card(card.id)
    assert (current.envelope_rev, current.content_rev, current.title_rev) == (2, 2, 2)
    assert (current.stage_id, current.title, current.card_type, current.payload) == (
        "review",
        "new",
        "code-diff",
        {"file": "a"},
    )
    assert current.payload_key_revs == {"file": 2}


@pytest.mark.parametrize("reverse", [True, False])
def test_disjoint_patches_merge_from_the_same_base(store: CanbanStore, reverse: bool) -> None:
    card = store.apply_op(CreateCardOp("c", "task", payload={"keep": {"nested": [7]}})).card
    edits = [
        PatchContentOp("a", card.id, 1, set_keys={"foo": [1, 2]}),
        PatchContentOp("b", card.id, 1, set_keys={"bar": None}),
    ]
    for op in reversed(edits) if reverse else edits:
        store.apply_op(op)
    result = store.get_card(card.id)
    assert result.payload == {"keep": {"nested": [7]}, "foo": [1, 2], "bar": None}
    assert result.content_rev == 3 and result.envelope_rev == result.title_rev == 1
    assert result.payload_key_revs == {"keep": 1, "foo": 3 if reverse else 2, "bar": 2 if reverse else 3}


def test_conflicts_tombstones_and_convergent_noops(store: CanbanStore) -> None:
    card = store.apply_op(CreateCardOp("c", "start", payload={"del": None, "x": {"nested": 1}, "keep": 7})).card
    changed = store.apply_op(
        PatchContentOp("p", card.id, 1, title="new", set_keys={"x": {"nested": 2}, "fresh": False}, unset_keys=["del"])
    ).card
    assert changed.payload_key_revs == {"del": 2, "x": 2, "keep": 1, "fresh": 2}
    conflict = PatchContentOp(
        "bad",
        card.id,
        1,
        title="clobber",
        set_keys={"del": None, "x": {"other": 3}, "innocent": 4},
        unset_keys=["fresh"],
    )
    with pytest.raises(ContentKeyConflictError) as exc:
        store.apply_op(conflict)
    assert exc.value.details == {
        "conflicting_keys": ["$title", "del", "fresh", "x"],
        "current_card": asdict(changed),
        "latest_seq": 2,
    }
    assert store.get_card(card.id) == changed
    noop = store.apply_op(
        PatchContentOp("noop", card.id, 1, "new", "markdown", {"x": {"nested": 2}, "keep": 7}, ["del", "absent"])
    )
    assert noop.card == changed and noop.noop and noop.event is None and noop.latest_seq == 2
    new = store.apply_op(
        PatchContentOp("fresh-write", card.id, 2, set_keys={"del": None}, unset_keys=["keep", "keep"])
    ).card
    assert new.payload == {"del": None, "x": {"nested": 2}, "fresh": False}
    assert new.payload_key_revs == {"del": 3, "x": 2, "fresh": 2, "keep": 3}
    assert new.title_rev == 2
    assert store.apply_op(PatchContentOp("type", card.id, 1, card_type="calendar")).card.card_type == "calendar"


def test_json_boolean_does_not_alias_number_in_nested_object(store: CanbanStore) -> None:
    card = store.apply_op(CreateCardOp("c", "task", payload={"value": [{"x": False}]})).card
    result = store.apply_op(PatchContentOp("p", card.id, 1, set_keys={"value": [{"x": 0}]}))
    assert not result.noop
    assert type(result.card.payload["value"][0]["x"]) is int


def test_validation_failure_is_atomic_and_op_id_can_be_retried(store: CanbanStore) -> None:
    card = store.apply_op(CreateCardOp("c", "task")).card
    for base_rev in (0, -1, 2):
        with pytest.raises(ContentRevisionConflictError) as exc:
            store.apply_op(PatchContentOp("p", card.id, base_rev))
        assert exc.value.status_code == 409 and exc.value.details == {"current_card": asdict(card), "latest_seq": 1}
    with pytest.raises(InvalidOperationError) as invalid:
        store.apply_op(PatchContentOp("p", card.id, 1, set_keys={"a": 1}, unset_keys=["a"]))
    assert invalid.value.status_code == 422
    with pytest.raises(CardNotFoundError):
        store.apply_op(ArchiveCardOp("p", "CAN-999", 1))
    with pytest.raises(StageNotFoundError):
        store.apply_op(MoveCardOp("p", card.id, 1, "missing"))
    with pytest.raises(InvalidOperationError):
        store.apply_op(CreateCardOp(" ", "no id"))
    assert store.latest_seq() == 1
    assert store.apply_op(PatchContentOp("p", card.id, 1, set_keys={"a": 1})).latest_seq == 2


def test_idempotency_after_reopen_returns_original_snapshots(store: CanbanStore, board_path: Path) -> None:
    create = CreateCardOp("c", "task", payload={"a": 1, "b": 2})
    created = store.apply_op(create)
    noop = MoveCardOp("noop", created.card.id, 1, "waiting")
    unchanged = store.apply_op(noop)
    move = MoveCardOp("m", created.card.id, 1, "review")
    moved = store.apply_op(move)
    store.apply_op(PatchContentOp("p", created.card.id, 1, title="later"))
    with CanbanStore(board_path) as other:
        assert other.apply_op(replace(create, payload={"b": 2, "a": 1})) == replace(created, deduplicated=True)
        assert other.apply_op(noop) == replace(unchanged, deduplicated=True)
        assert other.apply_op(move) == replace(moved, deduplicated=True)
        for other_op in (replace(move, target_stage_id="done"), PatchContentOp("m", created.card.id, 1)):
            with pytest.raises(IdempotencyConflictError):
                other.apply_op(other_op)
        assert other.get_card(created.card.key).title == "later"
        assert [e.seq for e in other.list_events()] == [1, 2, 3]


def test_anchors_noops_and_sibling_order(store: CanbanStore) -> None:
    a = store.apply_op(CreateCardOp("a", "a")).card
    b = store.apply_op(CreateCardOp("b", "b")).card
    c = store.apply_op(CreateCardOp("c", "c", before_card_ref=b.key.lower())).card
    d = store.apply_op(CreateCardOp("d", "d", after_card_ref=a.id)).card
    assert [card.title for card in store.board().cards] == ["a", "d", "c", "b"]
    for i, (before, after) in enumerate(
        [(d.key.lower(), None), (None, d.id), (None, a.key), (c.id, None), (None, None)]
    ):
        noop = store.apply_op(MoveCardOp(f"noop{i}", d.key, 1, "waiting", before, after))
        assert noop.card == d and noop.event is None and noop.latest_seq == 4
    for before, after in [(d.id, b.id), ("", None), ("missing", None)]:
        with pytest.raises(InvalidOperationError):
            store.apply_op(MoveCardOp("bad", d.id, 1, "waiting", before, after))
    with pytest.raises(InvalidOperationError):
        store.apply_op(MoveCardOp("bad", d.id, 1, "review", d.id))
    assert store.apply_op(MoveCardOp("reorder", d.id, 1, "waiting", after_card_ref=b.key)).card.envelope_rev == 2
    assert [card.title for card in store.board().cards] == ["a", "c", "b", "d"]
    store.apply_op(ArchiveCardOp("archive", c.id, 1))
    with pytest.raises(InvalidOperationError):
        store.apply_op(CreateCardOp("bad", "bad", after_card_ref=c.key))
    store.apply_op(MoveCardOp("other", b.id, 1, "review"))
    with pytest.raises(InvalidOperationError):
        store.apply_op(MoveCardOp("bad", d.id, 2, "waiting", before_card_ref=b.id))


def test_transitions_wip_archive_and_unarchive(board_path: Path) -> None:
    path = board_path / "canban.toml"
    path.write_text(
        path.read_text()
        .replace("allow_any_transition = true", "allow_any_transition = false")
        .replace(
            'label = "作業中"\ncategory = "active"\nwip_limit = 0',
            'label = "作業中"\ncategory = "active"\nwip_limit = 1',
        )
    )
    with CanbanStore(board_path) as store:
        a = store.apply_op(CreateCardOp("a", "a")).card
        with pytest.raises(TransitionNotAllowedError):
            store.apply_op(MoveCardOp("forbidden", a.id, 1, "done"))
        store.apply_op(MoveCardOp("move", a.id, 1, "in_progress"))
        with pytest.raises(WIPLimitExceededError):
            store.apply_op(CreateCardOp("b", "b", "in_progress"))
        archived = store.apply_op(ArchiveCardOp("archive", a.id, 2)).card
        assert archived.archived_at and archived.envelope_rev == 3
        assert store.apply_op(ArchiveCardOp("again", a.id, 3)).noop
        with pytest.raises(InvalidOperationError):
            store.apply_op(MoveCardOp("bad", a.id, 3, "review"))
        b = store.apply_op(CreateCardOp("b", "b", "in_progress")).card
        with pytest.raises(WIPLimitExceededError):
            store.apply_op(UnarchiveCardOp("unarchive", a.id, 3))
        store.apply_op(MoveCardOp("leave", b.id, 1, "review"))
        restored = store.apply_op(UnarchiveCardOp("unarchive", a.id, 3, "review")).card
        assert restored.archived_at is None and not restored.archived
        assert restored.envelope_rev == 4 and restored.content_rev == 1
        assert [c.key for c in store.board().cards] == [b.key, a.key]
        assert store.apply_op(UnarchiveCardOp("already", a.id, 4)).noop


@pytest.mark.parametrize("shared_connection", [True, False])
def test_ten_simultaneous_moves_respect_wip(board_path: Path, shared_connection: bool) -> None:
    path = board_path / "canban.toml"
    path.write_text(
        path.read_text().replace(
            'label = "レビュー"\ncategory = "active"\nwip_limit = 0',
            'label = "レビュー"\ncategory = "active"\nwip_limit = 2',
        )
    )
    barrier = Barrier(10, timeout=10)
    with CanbanStore(board_path) as shared:
        cards = [shared.apply_op(CreateCardOp(str(i), str(i))).card for i in range(10)]

        def move(i: int) -> bool:
            def attempt(store: CanbanStore) -> bool:
                barrier.wait()
                try:
                    store.apply_op(MoveCardOp(f"move-{i}", cards[i].id, 1, "review"))
                except WIPLimitExceededError:
                    return False
                return True

            if shared_connection:
                return attempt(shared)
            with CanbanStore(board_path) as other:
                return attempt(other)

        with ThreadPoolExecutor(max_workers=10) as workers:
            assert sum(workers.map(move, range(10))) == 2
        assert sum(c.stage_id == "review" for c in shared.board().cards) == 2
        assert shared.latest_seq() == 12


def test_injected_event_failure_rolls_back_card_and_receipt(board_path: Path) -> None:
    with CanbanStore(board_path) as store, sqlite3.connect(board_path / "canban.db") as db:
        op = CreateCardOp("c", "task")
        db.execute("CREATE TRIGGER fail_event BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT, 'injected'); END")
        with pytest.raises(sqlite3.IntegrityError, match="injected"):
            store.apply_op(op)
        assert store.board().cards == [] and store.latest_seq() == 0
        db.execute("DROP TRIGGER fail_event")
        assert store.apply_op(op).card.key == "CAN-1"


def test_case_insensitive_lookup_after_prefix_change(board_path: Path) -> None:
    path = board_path / "canban.toml"
    path.write_text(path.read_text().replace('"CAN"', '"Straße"'))
    with CanbanStore(board_path) as store:
        first = store.apply_op(CreateCardOp("a", "first")).card
        assert first.key == "Straße-1"
        path.write_text(path.read_text().replace('"Straße"', '"New"'))
        assert store.apply_op(CreateCardOp("b", "second", before_card_ref="STRASSE-1")).card.key == "New-2"
        assert store.get_card("STRASSE-1") == first
        with pytest.raises(CardNotFoundError):
            store.get_card("new-1")


@pytest.mark.parametrize("value", [{1: "numeric key"}, {"nested": ("tuple",)}, {"bad": float("inf")}])
def test_embedded_writes_require_json_payload_values(store: CanbanStore, value: dict[str, object]) -> None:
    with pytest.raises(InvalidOperationError):
        store.apply_op(CreateCardOp("retry", "task", payload=value))
    assert store.latest_seq() == 0
    card = store.apply_op(CreateCardOp("retry", "task")).card
    with pytest.raises(InvalidOperationError):
        store.apply_op(PatchContentOp("invalid", card.id, 1, set_keys=value))
    assert store.get_card(card.id) == card
