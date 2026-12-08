"""SQLite layout and record codecs. The events table holds immutable card snapshots."""

import json
import sqlite3
from dataclasses import asdict
from typing import Any

from canban.backend.kernel import CardRecord, EventRecord

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
    card_number INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    key TEXT COLLATE NOCASE NOT NULL UNIQUE,
    stage_id TEXT NOT NULL,
    rank_key TEXT NOT NULL,
    archived INTEGER NOT NULL,
    archived_at TEXT,
    envelope_rev INTEGER NOT NULL,
    title TEXT NOT NULL,
    card_type TEXT NOT NULL,
    payload TEXT NOT NULL,
    content_rev INTEGER NOT NULL,
    title_rev INTEGER NOT NULL,
    payload_key_revs TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS stage_order ON cards(stage_id, archived, rank_key, id);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    op_id TEXT NOT NULL,
    card_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS applied_ops (
    op_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    event_seq INTEGER REFERENCES events(seq),
    result_json TEXT,
    latest_seq INTEGER NOT NULL
);
"""


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def card_values(card: CardRecord) -> dict[str, Any]:
    values = asdict(card)
    values["payload"] = canonical_json(values["payload"])
    values["payload_key_revs"] = canonical_json(values["payload_key_revs"])
    return values


def read_card(row: sqlite3.Row) -> CardRecord:
    values = dict(row)
    del values["card_number"]
    values["archived"] = bool(values["archived"])
    values["payload"] = json.loads(values["payload"])
    values["payload_key_revs"] = json.loads(values["payload_key_revs"])
    return CardRecord(**values)


def read_event(row: sqlite3.Row) -> EventRecord:
    return EventRecord(
        row["seq"], row["type"], row["op_id"], CardRecord(**json.loads(row["card_json"])), row["created_at"]
    )
