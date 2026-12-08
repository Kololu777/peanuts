"""Thread-safe Canban store with durable, cross-process operation serialization."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from types import TracebackType
from typing import Any, Self
from uuid import uuid4

from canban.backend.config import CanbanConfig, StageConfig, load_config
from canban.backend.db import SCHEMA, canonical_json, card_values, read_card, read_event
from canban.backend.errors import (
    CardNotFoundError,
    EnvelopeRevisionConflictError,
    IdempotencyConflictError,
    InvalidOperationError,
    OrphanedStageError,
    TransitionNotAllowedError,
    WIPLimitExceededError,
)
from canban.backend.kernel import (
    ArchiveCardOp,
    CardRecord,
    CreateCardOp,
    EventRecord,
    MoveCardOp,
    Operation,
    OpOutcome,
    PatchContentOp,
    RankedCard,
    UnarchiveCardOp,
    compute_content_patch,
    placement_rank,
    validate_json_object,
)
from canban.backend.models import BoardSnapshot, StageStatus
from canban.backend.rank import between


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _fingerprint(op: str, params: dict[str, Any]) -> str:
    try:
        data = canonical_json({"op": op, **params})
    except (TypeError, ValueError) as exc:
        raise InvalidOperationError(f"Invalid JSON parameters: {exc}") from exc
    return hashlib.sha256(data.encode()).hexdigest()


class CanbanStore:
    def __init__(self, save_path: Path, *, allow_orphans_for_migration: bool = False) -> None:
        self.config_path = save_path / "canban.toml"
        self.db_path = save_path / "canban.db"
        self.config = load_config(self.config_path)
        self._maintenance = allow_orphans_for_migration
        self._data_version: int | None = None
        self._lock = RLock()
        self._db = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA busy_timeout = 5000")
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = FULL")
            self._db.executescript(SCHEMA)
            if not self._maintenance:
                self.reload_config()
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self, *, force_sync: bool = False, migration: bool = False) -> Generator[CanbanConfig, None, None]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                # Read after acquiring the writer lock so an old process cannot undo a stage migration.
                config = load_config(self.config_path)
                data_version = int(self._db.execute("PRAGMA data_version").fetchone()[0])
                if not migration and (force_sync or data_version != self._data_version or config != self.config):
                    self._sync_stages(config)
                yield config
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self.config = config
            self._data_version = None if migration else data_version

    def reload_config(self) -> CanbanConfig:
        with self._transaction(force_sync=True) as config:
            return config

    def _sync_stages(self, config: CanbanConfig, *, allow_remaining: bool = False) -> None:
        for stage in config.stages:
            for old in stage.renamed_from:
                self._migrate(old, stage, uuid4().hex)
        counts = {
            r["stage_id"]: r["n"]
            for r in self._db.execute("SELECT stage_id, COUNT(*) AS n FROM cards GROUP BY stage_id")
        }
        for stage in config.stages:
            counts.pop(stage.id, None)
        if counts and not allow_remaining:
            raise OrphanedStageError(counts)

    def _check_capacity(self, stage: StageConfig, *, additions: int = 1) -> None:
        if stage.wip_limit:
            count = self._db.execute(
                "SELECT COUNT(*) FROM cards WHERE stage_id = ? AND archived = 0", (stage.id,)
            ).fetchone()[0]
            if count + additions > stage.wip_limit:
                raise WIPLimitExceededError(
                    f"Stage {stage.id!r} has a WIP limit of {stage.wip_limit}",
                    stage_id=stage.id,
                    active_count=count,
                    wip_limit=stage.wip_limit,
                )

    def _tail(self, stage_id: str) -> str:
        row = self._db.execute(
            "SELECT MAX(rank_key) FROM cards WHERE stage_id = ? AND archived = 0", (stage_id,)
        ).fetchone()
        return between(row[0], None)

    def _migrate(self, old: str, target: StageConfig, op_id: str) -> int:
        rows = self._db.execute("SELECT * FROM cards WHERE stage_id = ? ORDER BY rank_key, id", (old,)).fetchall()
        active_moving = sum(1 for row in rows if not row["archived"])
        if active_moving:
            self._check_capacity(target, additions=active_moving)
        tail = self._db.execute("SELECT MAX(rank_key) FROM cards WHERE stage_id = ?", (target.id,)).fetchone()[0]
        for row in rows:
            card = read_card(row)
            tail = between(tail, None)
            migrated = replace(
                card,
                stage_id=target.id,
                rank_key=tail,
                envelope_rev=card.envelope_rev + 1,
                updated_at=_now(),
            )
            self._update_card(migrated)
            self._append_event("stage_migrated", op_id, migrated)
        return len(rows)

    def migrate_stage(self, from_stage_id: str, to_stage_id: str, op_id: str | None = None) -> int:
        operation_id = uuid4().hex if op_id is None else op_id
        fingerprint = _fingerprint("migrate_stage", {"from_stage_id": from_stage_id, "to_stage_id": to_stage_id})
        with self._transaction(migration=True) as config:
            receipt = self._receipt(operation_id, fingerprint)
            if receipt is not None:
                return int(receipt["result_json"])
            target = config.stage(to_stage_id)
            if from_stage_id == to_stage_id:
                raise InvalidOperationError("Source and destination must differ")
            count = self._migrate(from_stage_id, target, operation_id)
            self._sync_stages(config, allow_remaining=self._maintenance)
            self._save_receipt(operation_id, fingerprint, None, count, self.latest_seq())
            return count

    def latest_seq(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])

    def list_events(self, after_seq: int = 0, limit: int = 500) -> list[EventRecord]:
        if after_seq < 0 or limit < 1:
            raise InvalidOperationError("after_seq must be non-negative and limit must be positive")
        # SQLite sequence numbers and bound integers are signed 64-bit.
        max_seq = (1 << 63) - 1
        if after_seq >= max_seq:
            return []
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?", (after_seq, min(limit, max_seq))
            )
            return [read_event(row) for row in rows]

    def _get_card(self, ref: str) -> CardRecord:
        # The number is immutable and indexed. Python casefold also supports non-ASCII board prefixes.
        suffix = ref.rpartition("-")[2]
        number = int(suffix) if suffix.isascii() and suffix.isdigit() else -1
        row = self._db.execute("SELECT * FROM cards WHERE id = ? OR card_number = ?", (ref, number)).fetchone()
        if row is None or (row["id"] != ref and row["key"].casefold() != ref.casefold()):
            raise CardNotFoundError(f"Unknown card {ref!r}", card_ref=ref)
        return read_card(row)

    def get_card(self, card_ref: str) -> CardRecord:
        with self._transaction():
            return self._get_card(card_ref)

    def board(self, *, include_archived: bool = False) -> BoardSnapshot:
        with self._transaction() as config:
            where = "" if include_archived else "WHERE archived = 0"
            rows = self._db.execute(f"SELECT * FROM cards {where} ORDER BY rank_key, id")
            cards = [read_card(row) for row in rows]
            counts = Counter(c.stage_id for c in cards if not c.archived)
            stage_order = {stage.id: i for i, stage in enumerate(config.stages)}
            cards.sort(key=lambda c: stage_order[c.stage_id])
            stages = [StageStatus(**asdict(stage), active_count=counts[stage.id]) for stage in config.stages]
            return BoardSnapshot(config, stages, cards, self.latest_seq())

    def _receipt(self, op_id: str, fingerprint: str) -> sqlite3.Row | None:
        if not isinstance(op_id, str) or not op_id.strip():
            raise InvalidOperationError("op_id must be a non-empty string")
        row: sqlite3.Row | None = self._db.execute("SELECT * FROM applied_ops WHERE op_id = ?", (op_id,)).fetchone()
        if row is not None and row["fingerprint"] != fingerprint:
            raise IdempotencyConflictError(
                f"Operation ID {op_id!r} was already used with different parameters", op_id=op_id
            )
        return row

    def _save_receipt(self, op_id: str, fingerprint: str, event_seq: int | None, result: Any, latest_seq: int) -> None:
        self._db.execute(
            "INSERT INTO applied_ops (op_id, fingerprint, event_seq, result_json, latest_seq) VALUES (?, ?, ?, ?, ?)",
            (op_id, fingerprint, event_seq, canonical_json(result) if result is not None else None, latest_seq),
        )

    def apply_op(self, op: Operation) -> OpOutcome:
        with self._transaction() as config:
            params = asdict(op)
            del params["op_id"]
            fingerprint = _fingerprint(op.op, params)
            receipt = self._receipt(op.op_id, fingerprint)
            if receipt is not None:
                if receipt["event_seq"] is None:
                    return OpOutcome(
                        CardRecord(**json.loads(receipt["result_json"])), None, True, True, receipt["latest_seq"]
                    )
                event = read_event(
                    self._db.execute("SELECT * FROM events WHERE seq = ?", (receipt["event_seq"],)).fetchone()
                )
                return OpOutcome(event.card, event, False, True, receipt["latest_seq"])

            if isinstance(op, CreateCardOp):
                card, kind = self._create(config, op), "card_created"
            else:
                current = self._get_card(op.card_ref)
                if isinstance(op, PatchContentOp):
                    card, kind = compute_content_patch(current, op, self.latest_seq()), "card_content_patched"
                else:
                    card, kind = self._change_envelope(config, current, op)
                if card is current:
                    seq = self.latest_seq()
                    self._save_receipt(op.op_id, fingerprint, None, asdict(card), seq)
                    return OpOutcome(card, None, True, False, seq)
                card = replace(card, updated_at=_now())
                self._update_card(card)
            event = self._append_event(kind, op.op_id, card)
            self._save_receipt(op.op_id, fingerprint, event.seq, None, event.seq)
            return OpOutcome(card, event, False, False, event.seq)

    def _append_event(self, kind: str, op_id: str, card: CardRecord) -> EventRecord:
        cursor = self._db.execute(
            "INSERT INTO events (type, op_id, card_json, created_at) VALUES (?, ?, ?, ?)",
            (kind, op_id, canonical_json(asdict(card)), card.updated_at),
        )
        seq = cursor.lastrowid
        assert seq is not None
        return EventRecord(seq, kind, op_id, card, card.updated_at)

    def _update_card(self, card: CardRecord) -> None:
        self._db.execute(
            """
            UPDATE cards SET stage_id=:stage_id, rank_key=:rank_key, archived=:archived, archived_at=:archived_at,
                envelope_rev=:envelope_rev, title=:title, card_type=:card_type, payload=:payload, content_rev=:content_rev,
                title_rev=:title_rev, payload_key_revs=:payload_key_revs, updated_at=:updated_at WHERE id=:id
            """,
            card_values(card),
        )

    def _rank(self, stage: StageConfig, op: CreateCardOp | MoveCardOp, moving: CardRecord | None = None) -> str | None:
        if op.before_card_ref is None and op.after_card_ref is None:
            return None if moving is not None and moving.stage_id == stage.id else self._tail(stage.id)
        rows = self._db.execute(
            "SELECT id, key, rank_key FROM cards WHERE stage_id = ? AND archived = 0 ORDER BY rank_key, id", (stage.id,)
        )
        return placement_rank(
            [RankedCard(*row) for row in rows],
            moving=moving,
            target_stage_id=stage.id,
            before_card_ref=op.before_card_ref,
            after_card_ref=op.after_card_ref,
        )

    def _create(self, config: CanbanConfig, op: CreateCardOp) -> CardRecord:
        validate_json_object(op.payload, "payload")
        stage = config.stage(config.stages[0].id if op.stage_id is None else op.stage_id)
        self._check_capacity(stage)
        rank = self._rank(stage, op)
        assert rank is not None
        number = self._db.execute("SELECT COALESCE(MAX(card_number), 0) + 1 FROM cards").fetchone()[0]
        now = _now()
        card = CardRecord(
            id=f"crd_{uuid4().hex}",
            key=f"{config.board.card_prefix}-{number}",
            stage_id=stage.id,
            rank_key=rank,
            archived=False,
            archived_at=None,
            envelope_rev=1,
            title=op.title,
            card_type=op.card_type,
            payload=op.payload,
            content_rev=1,
            title_rev=1,
            payload_key_revs=dict.fromkeys(op.payload, 1),
            created_at=now,
            updated_at=now,
        )
        values = card_values(card) | {"card_number": number}
        self._db.execute(
            f"INSERT INTO cards ({', '.join(values)}) VALUES ({', '.join(':' + k for k in values)})", values
        )
        return card

    def _change_envelope(
        self, config: CanbanConfig, card: CardRecord, op: MoveCardOp | ArchiveCardOp | UnarchiveCardOp
    ) -> tuple[CardRecord, str]:
        if isinstance(op, MoveCardOp) and card.archived:
            raise InvalidOperationError("Cannot move an archived card. Unarchive it first.", status_code=409)
        if op.expected_envelope_rev is not None and op.expected_envelope_rev != card.envelope_rev:
            raise EnvelopeRevisionConflictError(
                "Stale expected_envelope_rev", current_card=asdict(card), latest_seq=self.latest_seq()
            )
        rev = card.envelope_rev + 1
        if isinstance(op, ArchiveCardOp):
            if card.archived:
                return card, "card_archived"
            return replace(card, archived=True, archived_at=_now(), envelope_rev=rev), "card_archived"
        if isinstance(op, UnarchiveCardOp):
            stage = config.stage(card.stage_id if op.target_stage_id is None else op.target_stage_id)
            if not card.archived:
                return card, "card_unarchived"
            self._check_capacity(stage)
            return replace(
                card,
                archived=False,
                archived_at=None,
                stage_id=stage.id,
                rank_key=self._tail(stage.id),
                envelope_rev=rev,
            ), "card_unarchived"

        target = config.stage(op.target_stage_id)
        rank = self._rank(target, op, card)
        if rank is None:
            return card, "card_moved"
        if target.id != card.stage_id:
            if not config.board.allow_any_transition and target.id not in config.stage(card.stage_id).transitions:
                raise TransitionNotAllowedError(
                    f"Transition from {card.stage_id!r} to {target.id!r} is not allowed",
                    from_stage_id=card.stage_id,
                    to_stage_id=target.id,
                )
            self._check_capacity(target)
        return replace(card, stage_id=target.id, rank_key=rank, envelope_rev=rev), "card_moved"
