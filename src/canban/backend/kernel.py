"""Operation vocabulary and pure card placement and content-merge rules."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from math import isfinite
from typing import Any, ClassVar

from canban.backend.errors import ContentKeyConflictError, ContentRevisionConflictError, InvalidOperationError
from canban.backend.rank import between


@dataclass(frozen=True)
class CardRecord:
    id: str
    key: str
    stage_id: str
    rank_key: str
    archived: bool
    archived_at: str | None
    envelope_rev: int
    title: str
    card_type: str
    payload: dict[str, Any]
    content_rev: int
    title_rev: int
    payload_key_revs: dict[str, int]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class EventRecord:
    seq: int
    type: str
    op_id: str
    card: CardRecord
    created_at: str


@dataclass(frozen=True)
class OpOutcome:
    card: CardRecord
    event: EventRecord | None
    noop: bool
    deduplicated: bool
    latest_seq: int


@dataclass(frozen=True)
class CreateCardOp:
    op: ClassVar[str] = "create_card"
    op_id: str
    title: str
    stage_id: str | None = None
    card_type: str = "markdown"
    payload: dict[str, Any] = field(default_factory=dict)
    before_card_ref: str | None = None
    after_card_ref: str | None = None


@dataclass(frozen=True)
class MoveCardOp:
    op: ClassVar[str] = "move_card"
    op_id: str
    card_ref: str
    expected_envelope_rev: int | None
    target_stage_id: str
    before_card_ref: str | None = None
    after_card_ref: str | None = None


@dataclass(frozen=True)
class PatchContentOp:
    op: ClassVar[str] = "patch_content"
    op_id: str
    card_ref: str
    base_content_rev: int | None
    title: str | None = None
    card_type: str | None = None
    set_keys: dict[str, Any] = field(default_factory=dict)
    unset_keys: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ArchiveCardOp:
    op: ClassVar[str] = "archive_card"
    op_id: str
    card_ref: str
    expected_envelope_rev: int | None


@dataclass(frozen=True)
class UnarchiveCardOp:
    op: ClassVar[str] = "unarchive_card"
    op_id: str
    card_ref: str
    expected_envelope_rev: int | None
    target_stage_id: str | None = None


Operation = CreateCardOp | MoveCardOp | PatchContentOp | ArchiveCardOp | UnarchiveCardOp


@dataclass(frozen=True)
class RankedCard:
    id: str
    key: str
    rank_key: str


def placement_rank(
    siblings: Sequence[RankedCard],
    *,
    moving: CardRecord | None,
    target_stage_id: str,
    before_card_ref: str | None,
    after_card_ref: str | None,
) -> str | None:
    """Choose a rank among ordered active siblings. None means the position is unchanged."""
    if before_card_ref is not None and after_card_ref is not None:
        raise InvalidOperationError("Specify at most one of before_card_ref and after_card_ref")
    anchor = before_card_ref if before_card_ref is not None else after_card_ref
    same_stage = moving is not None and moving.stage_id == target_stage_id
    if same_stage and anchor is None:
        return None

    original_index = None
    anchor_index = None
    others = []
    for sibling in siblings:
        matches = anchor is not None and (anchor == sibling.id or anchor.casefold() == sibling.key.casefold())
        if moving is not None and sibling.id == moving.id:
            if matches and same_stage:
                return None
            original_index = len(others)
        else:
            if matches:
                anchor_index = len(others)
            others.append(sibling)
    if anchor is None:
        index = len(others)
    elif anchor_index is None:
        raise InvalidOperationError(f"Anchor {anchor!r} is not active in stage {target_stage_id!r}")
    else:
        index = anchor_index + int(after_card_ref is not None)
    if same_stage and original_index == index:
        return None
    lo = others[index - 1].rank_key if index else None
    hi = others[index].rank_key if index < len(others) else None
    return between(lo, hi)


def _is_json_value(value: object) -> bool:
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_json_value(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_is_json_value(v) for v in value)
    if isinstance(value, float):
        return isfinite(value)
    return value is None or isinstance(value, (int, str))


def validate_json_object(value: object, name: str) -> None:
    if not isinstance(value, dict) or not _is_json_value(value):
        raise InvalidOperationError(f"{name} must be a JSON object with string keys and JSON values")


def _json_equal(a: object, b: object) -> bool:
    # JSON booleans are distinct from numbers, including inside nested payloads.
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_json_equal(v, b[k]) for k, v in a.items())
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b, strict=True))
    return a == b


def compute_content_patch(card: CardRecord, op: PatchContentOp, latest_seq: int) -> CardRecord:
    """Return the original card for a no-op, or the merged card before timestamping."""
    validate_json_object(op.set_keys, "set_keys")
    if not isinstance(op.unset_keys, list) or not all(isinstance(k, str) for k in op.unset_keys):
        raise InvalidOperationError("unset_keys must be an array of string keys")
    if not op.set_keys.keys().isdisjoint(op.unset_keys):
        raise InvalidOperationError("set_keys and unset_keys must be disjoint")
    base = op.base_content_rev if op.base_content_rev is not None else card.content_rev
    if not 1 <= base <= card.content_rev:
        raise ContentRevisionConflictError("Invalid base_content_rev", current_card=asdict(card), latest_seq=latest_seq)
    title_changed = op.title is not None and op.title != card.title
    type_changed = op.card_type is not None and op.card_type != card.card_type
    changed_set = {k: v for k, v in op.set_keys.items() if k not in card.payload or not _json_equal(card.payload[k], v)}
    changed_unset = {k for k in op.unset_keys if k in card.payload}
    conflicts = [k for k in changed_set.keys() | changed_unset if card.payload_key_revs.get(k, 0) > base]
    if title_changed and card.title_rev > base:
        conflicts.append("$title")
    if conflicts:
        raise ContentKeyConflictError(
            "Concurrent edits to the same fields",
            conflicting_keys=sorted(conflicts),
            current_card=asdict(card),
            latest_seq=latest_seq,
        )
    if not (title_changed or type_changed or changed_set or changed_unset):
        return card
    rev = card.content_rev + 1
    payload = card.payload | changed_set
    for key in changed_unset:
        del payload[key]
    return replace(
        card,
        title=card.title if op.title is None else op.title,
        title_rev=rev if title_changed else card.title_rev,
        card_type=card.card_type if op.card_type is None else op.card_type,
        payload=payload,
        content_rev=rev,
        payload_key_revs=card.payload_key_revs | dict.fromkeys(changed_set.keys() | changed_unset, rev),
    )
