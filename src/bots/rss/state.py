"""SQLite state store for deduplication, HTTP cursors, read state, and cloud task tracking (stdlib only)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from bots.rss.filters import compute_enriched_tags
from bots.rss.models import CloudProvider, CloudTaskRecord, CloudTaskStatus, FeedItem, InitialMode, SourceState, TagRule

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sources (
    source_name TEXT PRIMARY KEY,
    etag TEXT,
    last_modified TEXT,
    last_fetched_at TEXT,
    last_status TEXT,
    last_error TEXT,
    initialized INTEGER NOT NULL DEFAULT 0,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    icon_url TEXT
);

CREATE TABLE IF NOT EXISTS items (
    item_key TEXT PRIMARY KEY,
    source_name TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    summary TEXT NOT NULL,
    published_at TEXT,
    author TEXT,
    tags_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    read_at TEXT,
    image_url TEXT,
    starred INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_items_source_fetched
    ON items (source_name, fetched_at DESC);

CREATE INDEX IF NOT EXISTS idx_items_unread_fetched
    ON items (read_at, fetched_at DESC);

CREATE TABLE IF NOT EXISTS cloud_tasks (
    task_id TEXT PRIMARY KEY,
    source_name TEXT NOT NULL,
    provider TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    pr_number INTEGER,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_cloud_tasks_source_status
    ON cloud_tasks (source_name, status);

CREATE TABLE IF NOT EXISTS processed_prs (
    source_name TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    processed_at TEXT NOT NULL,
    PRIMARY KEY (source_name, repo, pr_number, head_sha)
);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class RssStateStore:
    """SQLite-backed persistent state for `bots.rss`."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA_SQL)
        self._migrate_schema()
        self._conn.commit()

    def _migrate_schema(self) -> None:
        source_cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(sources)").fetchall()}
        if "icon_url" not in source_cols:
            self._conn.execute("ALTER TABLE sources ADD COLUMN icon_url TEXT")
        item_cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(items)").fetchall()}
        if "image_url" not in item_cols:
            self._conn.execute("ALTER TABLE items ADD COLUMN image_url TEXT")
        if "starred" not in item_cols:
            self._conn.execute("ALTER TABLE items ADD COLUMN starred INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> RssStateStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Source cursors & health
    # ------------------------------------------------------------------
    def get_source_state(self, source_name: str) -> SourceState:
        row = self._conn.execute(
            "SELECT * FROM sources WHERE source_name = ?",
            (source_name,),
        ).fetchone()
        if row is None:
            return SourceState(source_name=source_name)
        return SourceState(
            source_name=str(row["source_name"]),
            etag=row["etag"],
            last_modified=row["last_modified"],
            last_fetched_at=row["last_fetched_at"],
            last_status=row["last_status"],
            last_error=row["last_error"],
            initialized=bool(row["initialized"]),
            consecutive_errors=int(row["consecutive_errors"]),
            icon_url=row["icon_url"],
        )

    def list_source_states(self) -> dict[str, SourceState]:
        rows = self._conn.execute("SELECT * FROM sources").fetchall()
        return {
            str(row["source_name"]): SourceState(
                source_name=str(row["source_name"]),
                etag=row["etag"],
                last_modified=row["last_modified"],
                last_fetched_at=row["last_fetched_at"],
                last_status=row["last_status"],
                last_error=row["last_error"],
                initialized=bool(row["initialized"]),
                consecutive_errors=int(row["consecutive_errors"]),
                icon_url=row["icon_url"],
            )
            for row in rows
        }

    def record_source_success(
        self,
        source_name: str,
        *,
        status: str,
        etag: str | None = None,
        last_modified: str | None = None,
        initialized: bool | None = None,
        icon_url: str | None = None,
    ) -> None:
        existing = self.get_source_state(source_name)
        now = _now_iso()
        new_etag = etag if etag is not None else existing.etag
        new_lm = last_modified if last_modified is not None else existing.last_modified
        new_init = int(existing.initialized if initialized is None else initialized)
        new_icon = icon_url if icon_url is not None else existing.icon_url
        self._conn.execute(
            """
            INSERT INTO sources (
                source_name, etag, last_modified, last_fetched_at,
                last_status, last_error, initialized, consecutive_errors, icon_url
            ) VALUES (?, ?, ?, ?, ?, NULL, ?, 0, ?)
            ON CONFLICT(source_name) DO UPDATE SET
                etag = excluded.etag,
                last_modified = excluded.last_modified,
                last_fetched_at = excluded.last_fetched_at,
                last_status = excluded.last_status,
                last_error = NULL,
                initialized = excluded.initialized,
                consecutive_errors = 0,
                icon_url = excluded.icon_url
            """,
            (source_name, new_etag, new_lm, now, status, new_init, new_icon),
        )
        self._conn.commit()

    def record_source_error(self, source_name: str, error: str) -> None:
        existing = self.get_source_state(source_name)
        now = _now_iso()
        self._conn.execute(
            """
            INSERT INTO sources (
                source_name, etag, last_modified, last_fetched_at,
                last_status, last_error, initialized, consecutive_errors
            ) VALUES (?, ?, ?, ?, 'error', ?, ?, ?)
            ON CONFLICT(source_name) DO UPDATE SET
                last_fetched_at = excluded.last_fetched_at,
                last_status = 'error',
                last_error = excluded.last_error,
                consecutive_errors = sources.consecutive_errors + 1
            """,
            (
                source_name,
                existing.etag,
                existing.last_modified,
                now,
                error,
                int(existing.initialized),
                existing.consecutive_errors + 1,
            ),
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Feed items & deduplication
    # ------------------------------------------------------------------
    def ingest_items(
        self,
        source_name: str,
        items: Sequence[FeedItem],
        *,
        initial_mode: InitialMode = "seed",
        force_seed: bool = False,
        dry_run: bool = False,
    ) -> tuple[list[FeedItem], bool]:
        """Insert unseen items into SQLite and return `(emittable_new_items, was_seeded)`.

        If this is the source's first run and `initial_mode == "seed"` (or `force_seed=True`),
        items are stored marked as read and `([], True)` is returned to prevent notification floods.
        """
        state = self.get_source_state(source_name)
        seeding = force_seed or (not state.initialized and initial_mode == "seed")

        new_items: list[FeedItem] = []
        seen_in_batch: set[str] = set()
        now = _now_iso()

        for item in items:
            if item.item_key in seen_in_batch:
                continue
            seen_in_batch.add(item.item_key)
            row = self._conn.execute(
                "SELECT image_url FROM items WHERE item_key = ?",
                (item.item_key,),
            ).fetchone()
            if row is not None:
                if not dry_run and item.image_url and not row["image_url"]:
                    self._conn.execute(
                        "UPDATE items SET image_url = ? WHERE item_key = ?",
                        (item.image_url, item.item_key),
                    )
                continue
            new_items.append(item)
            if not dry_run:
                self._conn.execute(
                    """
                    INSERT INTO items (
                        item_key, source_name, source_kind, external_id,
                        title, url, summary, published_at, author,
                        tags_json, fetched_at, read_at, image_url, starred
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.item_key,
                        item.source_name,
                        item.source_kind,
                        item.external_id,
                        item.title,
                        item.url,
                        item.summary,
                        item.published_at,
                        item.author,
                        json.dumps(list(item.tags), ensure_ascii=False),
                        item.fetched_at,
                        now if seeding else None,
                        item.image_url,
                        int(item.starred),
                    ),
                )

        if not dry_run:
            self._conn.commit()

        if seeding:
            return [], True
        return new_items, False

    def _row_to_item(self, row: sqlite3.Row) -> FeedItem:
        raw_tags = json.loads(str(row["tags_json"]))
        tags = tuple(str(t) for t in raw_tags) if isinstance(raw_tags, list) else ()
        return FeedItem(
            source_name=str(row["source_name"]),
            source_kind=str(row["source_kind"]),
            item_key=str(row["item_key"]),
            external_id=str(row["external_id"]),
            title=str(row["title"]),
            url=str(row["url"]),
            summary=str(row["summary"]),
            published_at=row["published_at"],
            author=row["author"],
            tags=tags,
            fetched_at=str(row["fetched_at"]),
            read_at=row["read_at"],
            image_url=row["image_url"],
            starred=bool(row["starred"]),
        )

    def query_items(
        self,
        *,
        source_name: str | None = None,
        tag: str | None = None,
        unread_only: bool = False,
        starred_only: bool = False,
        since_iso: str | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> list[FeedItem]:
        clauses: list[str] = []
        params: list[object] = []

        if source_name:
            clauses.append("source_name = ?")
            params.append(source_name)
        if unread_only:
            clauses.append("read_at IS NULL")
        if starred_only:
            clauses.append("starred = 1")
        if since_iso:
            clauses.append("COALESCE(published_at, fetched_at) >= ?")
            params.append(since_iso)
        if query:
            like = f"%{query.lower()}%"
            clauses.append("(LOWER(title) LIKE ? OR LOWER(summary) LIKE ?)")
            params.extend([like, like])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM items
            {where}
            ORDER BY COALESCE(published_at, fetched_at) DESC, fetched_at DESC
            LIMIT ?
        """
        fetch_limit = max(limit * 4, 200) if tag else limit
        params.append(fetch_limit)

        rows = self._conn.execute(sql, params).fetchall()
        results: list[FeedItem] = []
        tag_lower = tag.lower() if tag else None
        for row in rows:
            item = self._row_to_item(row)
            if tag_lower is not None and not any(t.lower() == tag_lower for t in item.tags):
                continue
            results.append(item)
            if len(results) >= limit:
                break
        return results

    def mark_read(
        self,
        *,
        item_keys: Sequence[str] = (),
        source_name: str | None = None,
        all_items: bool = False,
    ) -> int:
        now = _now_iso()
        if item_keys:
            placeholders = ",".join("?" for _ in item_keys)
            cur = self._conn.execute(
                f"UPDATE items SET read_at = COALESCE(read_at, ?) WHERE item_key IN ({placeholders})",
                [now, *item_keys],
            )
            self._conn.commit()
            return cur.rowcount
        if source_name:
            cur = self._conn.execute(
                "UPDATE items SET read_at = ? WHERE source_name = ? AND read_at IS NULL",
                (now, source_name),
            )
            self._conn.commit()
            return cur.rowcount
        if all_items:
            cur = self._conn.execute("UPDATE items SET read_at = ? WHERE read_at IS NULL", (now,))
            self._conn.commit()
            return cur.rowcount
        return 0

    def mark_unread(self, *, item_keys: Sequence[str]) -> int:
        if not item_keys:
            return 0
        placeholders = ",".join("?" for _ in item_keys)
        cur = self._conn.execute(
            f"UPDATE items SET read_at = NULL WHERE item_key IN ({placeholders})",
            list(item_keys),
        )
        self._conn.commit()
        return cur.rowcount

    def count_unread(self, source_name: str | None = None) -> int:
        if source_name:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM items WHERE source_name = ? AND read_at IS NULL",
                (source_name,),
            ).fetchone()
        else:
            row = self._conn.execute("SELECT COUNT(*) FROM items WHERE read_at IS NULL").fetchone()
        return int(row[0]) if row else 0

    def count_starred(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM items WHERE starred = 1").fetchone()
        return int(row[0]) if row else 0

    def set_starred(self, *, item_keys: Sequence[str], starred: bool) -> int:
        if not item_keys:
            return 0
        placeholders = ",".join("?" for _ in item_keys)
        cur = self._conn.execute(
            f"UPDATE items SET starred = ? WHERE item_key IN ({placeholders})",
            [int(starred), *item_keys],
        )
        self._conn.commit()
        return cur.rowcount

    def list_tag_counts(self, *, unread_only: bool = False) -> list[tuple[str, int]]:
        where = "WHERE read_at IS NULL" if unread_only else ""
        rows = self._conn.execute(f"SELECT tags_json FROM items {where}").fetchall()
        counts: dict[str, int] = {}
        canonical: dict[str, str] = {}
        for row in rows:
            raw = json.loads(str(row["tags_json"]))
            if not isinstance(raw, list):
                continue
            for entry in raw:
                if not isinstance(entry, str) or not entry.strip():
                    continue
                tag = entry.strip()
                low = tag.lower()
                canonical.setdefault(low, tag)
                counts[low] = counts.get(low, 0) + 1
        return sorted(
            ((canonical[low], count) for low, count in counts.items()),
            key=lambda pair: (-pair[1], pair[0].lower()),
        )

    def retag_items(self, tag_rules: Sequence[TagRule]) -> int:
        if not tag_rules:
            return 0
        rows = self._conn.execute("SELECT item_key, title, summary, tags_json FROM items").fetchall()
        updated = 0
        for row in rows:
            raw_tags = json.loads(str(row["tags_json"]))
            existing = tuple(str(t) for t in raw_tags) if isinstance(raw_tags, list) else ()
            enriched = compute_enriched_tags(str(row["title"]), str(row["summary"]), existing, tag_rules)
            if enriched != existing:
                self._conn.execute(
                    "UPDATE items SET tags_json = ? WHERE item_key = ?",
                    (json.dumps(list(enriched), ensure_ascii=False), str(row["item_key"])),
                )
                updated += 1
        if updated:
            self._conn.commit()
        return updated

    # ------------------------------------------------------------------
    # Cloud tasks & GitHub PR tracking
    # ------------------------------------------------------------------
    def save_cloud_task(
        self,
        *,
        task_id: str,
        source_name: str,
        provider: CloudProvider,
        status: CloudTaskStatus = "pending",
        pr_number: int | None = None,
        detail: str = "",
    ) -> CloudTaskRecord:
        now = _now_iso()
        self._conn.execute(
            """
            INSERT INTO cloud_tasks (task_id, source_name, provider, status, created_at, updated_at, pr_number, detail)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                status = excluded.status,
                updated_at = excluded.updated_at,
                pr_number = COALESCE(excluded.pr_number, cloud_tasks.pr_number),
                detail = excluded.detail
            """,
            (task_id, source_name, provider, status, now, now, pr_number, detail),
        )
        self._conn.commit()
        return CloudTaskRecord(
            task_id=task_id,
            source_name=source_name,
            provider=provider,
            status=status,
            created_at=now,
            updated_at=now,
            pr_number=pr_number,
            detail=detail,
        )

    def list_cloud_tasks(
        self,
        *,
        source_name: str | None = None,
        status: CloudTaskStatus | None = None,
    ) -> list[CloudTaskRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if source_name:
            clauses.append("source_name = ?")
            params.append(source_name)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM cloud_tasks {where} ORDER BY created_at ASC",
            params,
        ).fetchall()
        return [
            CloudTaskRecord(
                task_id=str(row["task_id"]),
                source_name=str(row["source_name"]),
                provider=cast(CloudProvider, str(row["provider"])),
                status=cast(CloudTaskStatus, str(row["status"])),
                created_at=str(row["created_at"]),
                updated_at=str(row["updated_at"]),
                pr_number=int(row["pr_number"]) if row["pr_number"] is not None else None,
                detail=str(row["detail"]),
            )
            for row in rows
        ]

    def update_cloud_task(
        self,
        task_id: str,
        *,
        status: CloudTaskStatus,
        pr_number: int | None = None,
        detail: str = "",
    ) -> None:
        now = _now_iso()
        self._conn.execute(
            """
            UPDATE cloud_tasks
            SET status = ?, updated_at = ?, pr_number = COALESCE(?, pr_number), detail = ?
            WHERE task_id = ?
            """,
            (status, now, pr_number, detail, task_id),
        )
        self._conn.commit()

    def is_pr_processed(self, source_name: str, repo: str, pr_number: int, head_sha: str) -> bool:
        row = self._conn.execute(
            """
            SELECT 1 FROM processed_prs
            WHERE source_name = ? AND repo = ? AND pr_number = ? AND head_sha = ?
            """,
            (source_name, repo, pr_number, head_sha),
        ).fetchone()
        return row is not None

    def list_processed_prs(self, source_name: str, repo: str) -> set[tuple[int, str]]:
        rows = self._conn.execute(
            "SELECT pr_number, head_sha FROM processed_prs WHERE source_name = ? AND repo = ?",
            (source_name, repo),
        ).fetchall()
        return {(int(row["pr_number"]), str(row["head_sha"])) for row in rows}

    def mark_pr_processed(self, source_name: str, repo: str, pr_number: int, head_sha: str) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO processed_prs (source_name, repo, pr_number, head_sha, processed_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (source_name, repo, pr_number, head_sha, _now_iso()),
        )
        self._conn.commit()
