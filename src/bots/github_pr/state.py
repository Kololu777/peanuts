"""SQLite-backed ACID PR & CI check status tracker + durable delivery/job queue (stdlib only)."""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from bots.github_pr.events import PullRequestEvent

CheckState = Literal["success", "failure", "pending", "not_run"]
OverallStatus = Literal["passing", "failing", "pending", "not_run"]
PendingJobStatus = Literal["queued", "running", "done", "failed"]

_DEFAULT_MAX_DELIVERIES = 1000
_MAX_CLOSED_PRS = 200
_MAX_UNREFERENCED_COMMITS = 500
_MAX_RESUME_ATTEMPTS = 3
_SQLITE_HEADER = b"SQLite format 3\x00"
_SQLITE_TIMEOUT_SECONDS = 10.0

_logger = logging.getLogger("bots.github_pr.state")


def classify_check_state(raw_status: str | None, conclusion: str | None) -> CheckState:
    """Map raw GitHub `check_run` / `status` fields onto a 4-state check summary."""
    status_norm = (raw_status or "").strip().lower()
    conc_norm = (conclusion or "").strip().lower()

    if conc_norm in ("success", "neutral", "skipped"):
        return "success"
    if conc_norm in ("failure", "timed_out", "cancelled", "action_required", "stale", "error", "startup_failure"):
        return "failure"
    if status_norm in ("queued", "in_progress", "waiting", "pending", "requested"):
        return "pending"
    if status_norm == "completed":
        return "failure" if conc_norm else "pending"
    if not status_norm and not conc_norm:
        return "not_run"
    return "pending"


def _check_status_rank(raw_status: str | None, conclusion: str | None) -> int:
    state = classify_check_state(raw_status, conclusion)
    if state in ("success", "failure"):
        return 3
    status_norm = (raw_status or "").strip().lower()
    if status_norm == "completed":
        return 3
    if status_norm == "in_progress":
        return 2
    if status_norm in ("queued", "waiting", "pending", "requested"):
        return 1
    return 0


def _state_severity(state: CheckState) -> int:
    """Precedence when merging same-named `check_run` and `status` entries: failure > pending > success > not_run."""
    if state == "failure":
        return 3
    if state == "pending":
        return 2
    if state == "success":
        return 1
    return 0


def _load_sha_edges(raw: str, current_sha: str) -> dict[str, str]:
    text = raw.strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, dict):
                return {str(k).lower(): str(v) for k, v in loaded.items() if k and v}
        except ValueError:
            return {}
    if current_sha and text.lower() != current_sha.lower():
        return {text.lower(): current_sha}
    return {}


def _dump_sha_edges(edges: dict[str, str]) -> str:
    if not edges:
        return ""
    if len(edges) > 32:
        keys = list(edges.keys())[-32:]
        edges = {k: edges[k] for k in keys}
    return json.dumps(edges, separators=(",", ":"))


def _walk_sha_edges(start_sha: str, edges: dict[str, str]) -> str:
    cur = start_sha
    visited: set[str] = set()
    while cur and cur.lower() in edges and cur.lower() not in visited:
        visited.add(cur.lower())
        nxt = edges[cur.lower()]
        if not nxt or nxt.lower() == cur.lower():
            break
        cur = nxt
    return cur


def _parse_iso_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt
    except ValueError:
        return None


@dataclass(frozen=True)
class CheckEntry:
    """Status of a single CI check on a PR's current `head_sha`."""

    name: str
    state: CheckState
    required: bool
    source_event: str = ""
    raw_status: str | None = None
    conclusion: str | None = None
    details_url: str | None = None
    description: str | None = None
    updated_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "state": self.state,
            "required": self.required,
            "source_event": self.source_event,
            "raw_status": self.raw_status,
            "conclusion": self.conclusion,
            "details_url": self.details_url,
            "description": self.description,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class PRCheckSummary:
    """Aggregated CI check status for a tracked Pull Request at its latest `head_sha`."""

    repository: str
    pr_number: int
    pr_title: str
    pr_url: str
    pr_state: str
    pr_author: str
    base_branch: str
    head_branch: str
    head_sha: str
    overall_status: OverallStatus
    checks: tuple[CheckEntry, ...]
    updated_at: str

    @property
    def succeeded_checks(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.checks if c.state == "success")

    @property
    def failed_checks(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.checks if c.state == "failure")

    @property
    def pending_checks(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.checks if c.state == "pending")

    @property
    def not_run_checks(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.checks if c.state == "not_run")

    def to_dict(self) -> dict[str, object]:
        return {
            "repository": self.repository,
            "pr_number": self.pr_number,
            "pr_title": self.pr_title,
            "pr_url": self.pr_url,
            "pr_state": self.pr_state,
            "pr_author": self.pr_author,
            "base_branch": self.base_branch,
            "head_branch": self.head_branch,
            "head_sha": self.head_sha,
            "overall_status": self.overall_status,
            "succeeded_checks": list(self.succeeded_checks),
            "failed_checks": list(self.failed_checks),
            "pending_checks": list(self.pending_checks),
            "not_run_checks": list(self.not_run_checks),
            "updated_at": self.updated_at,
            "checks": [c.to_dict() for c in self.checks],
        }


@dataclass(frozen=True)
class PendingJob:
    """Durable background job entry persisted in SQLite until completion."""

    job_id: int
    delivery_id: str
    rule_name: str
    event_dict: dict[str, object]
    status: PendingJobStatus


def _as_dict(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return {}


def _as_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _as_opt_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_opt_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _as_opt_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    return None


def _compute_overall_status(checks: tuple[CheckEntry, ...]) -> OverallStatus:
    if not checks:
        return "not_run"
    if any(c.state == "failure" for c in checks):
        return "failing"
    if any(c.state == "pending" for c in checks):
        return "pending"
    if any(c.state == "not_run" for c in checks):
        return "not_run"
    return "passing"


def resolve_required_checks(
    repository: str,
    required_checks: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """Return all required check names whose repo glob pattern matches `repository`."""
    repo_lower = repository.lower()
    seen: set[str] = set()
    ordered: list[str] = []
    for pattern, names in required_checks.items():
        if fnmatch.fnmatchcase(repo_lower, pattern.lower()):
            for name in names:
                if name not in seen:
                    seen.add(name)
                    ordered.append(name)
    return tuple(ordered)


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS prs (
    pr_key TEXT PRIMARY KEY,
    repository TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    pr_title TEXT NOT NULL DEFAULT '',
    pr_url TEXT NOT NULL DEFAULT '',
    pr_state TEXT NOT NULL DEFAULT 'open',
    pr_draft INTEGER,
    pr_merged INTEGER,
    pr_is_fork INTEGER,
    pr_author TEXT NOT NULL DEFAULT '',
    base_branch TEXT NOT NULL DEFAULT '',
    head_branch TEXT NOT NULL DEFAULT '',
    head_sha TEXT NOT NULL DEFAULT '',
    last_action TEXT NOT NULL DEFAULT '',
    last_sha_action TEXT NOT NULL DEFAULT '',
    last_before_sha TEXT NOT NULL DEFAULT '',
    is_stub INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT '',
    github_updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_prs_repo_sha ON prs (lower(repository), lower(head_sha));

CREATE TABLE IF NOT EXISTS commit_checks (
    commit_key TEXT NOT NULL,
    source_event TEXT NOT NULL,
    check_name TEXT NOT NULL,
    check_scope TEXT NOT NULL DEFAULT '',
    raw_status TEXT,
    conclusion TEXT,
    details_url TEXT,
    description TEXT,
    updated_at TEXT NOT NULL DEFAULT '',
    github_updated_at TEXT,
    check_run_id INTEGER,
    PRIMARY KEY (commit_key, source_event, check_name, check_scope)
);

CREATE TABLE IF NOT EXISTS seen_deliveries (
    delivery_key TEXT PRIMARY KEY,
    seq INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_seen_deliveries_seq ON seen_deliveries (seq);

CREATE TABLE IF NOT EXISTS pending_jobs (
    job_id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id TEXT NOT NULL,
    rule_name TEXT NOT NULL,
    event_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pending_jobs_status ON pending_jobs (status);
"""


class PRStateStore:
    """SQLite WAL-backed ACID store for PR metadata, per-commit checks, delivery dedup, and durable jobs."""

    def __init__(
        self,
        path: Path,
        *,
        max_deliveries: int = _DEFAULT_MAX_DELIVERIES,
        read_only: bool = False,
    ) -> None:
        self.path = path
        self._max_deliveries = max(0, max_deliveries)
        self._read_only = read_only
        self._legacy_ro_data: dict[str, object] | None = None
        self._db_unavailable_ro: bool = False
        self._init_storage()

    def _pr_key(self, repository: str, pr_number: int) -> str:
        return f"{repository.lower()}#{pr_number}"

    def _commit_key(self, repository: str, sha: str) -> str:
        return f"{repository.lower()}@{sha.lower()}"

    def _is_sqlite_file(self, p: Path) -> bool:
        try:
            with p.open("rb") as fh:
                return fh.read(16) == _SQLITE_HEADER
        except OSError:
            return False

    def _chmod_db_files(self, db_path: Path) -> None:
        for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
            if candidate.exists() and not candidate.is_symlink():
                try:
                    os.chmod(candidate, 0o600)
                except OSError:
                    pass

    def _ensure_0600_file(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if not db_path.exists():
            fd = os.open(db_path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
        self._chmod_db_files(db_path)

    def _connect(self, *, read_only: bool = False, target_path: Path | None = None) -> sqlite3.Connection:
        db_file = target_path or self.path
        if read_only:
            # F-13: Percent-encode `#`, `?`, `%`, spaces in SQLite `file:` URI paths!
            quoted = urllib.parse.quote(db_file.resolve().as_posix(), safe="/:")
            uri = f"file:{quoted}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=_SQLITE_TIMEOUT_SECONDS, isolation_level=None)
        else:
            self._ensure_0600_file(db_file)
            conn = sqlite3.connect(str(db_file), timeout=_SQLITE_TIMEOUT_SECONDS, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            self._chmod_db_files(db_file)
        conn.execute(f"PRAGMA busy_timeout={int(_SQLITE_TIMEOUT_SECONDS * 1000)}")
        conn.row_factory = sqlite3.Row
        return conn

    def _upgrade_existing_schema(self, conn: sqlite3.Connection) -> None:
        pr_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(prs)").fetchall()}
        if "last_before_sha" not in pr_cols:
            conn.execute("ALTER TABLE prs ADD COLUMN last_before_sha TEXT NOT NULL DEFAULT ''")

        job_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(pending_jobs)").fetchall()}
        if "attempts" not in job_cols:
            conn.execute("ALTER TABLE pending_jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")

        chk_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(commit_checks)").fetchall()}
        if "check_scope" not in chk_cols:
            # MED-10: Run schema migration inside a single explicit atomic transaction (never `executescript`,
            # which implicitly commits after each statement and risks data loss on crash).
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("ALTER TABLE commit_checks RENAME TO commit_checks_old")
                conn.execute(
                    """
                    CREATE TABLE commit_checks (
                        commit_key TEXT NOT NULL,
                        source_event TEXT NOT NULL,
                        check_name TEXT NOT NULL,
                        check_scope TEXT NOT NULL DEFAULT '',
                        raw_status TEXT,
                        conclusion TEXT,
                        details_url TEXT,
                        description TEXT,
                        updated_at TEXT NOT NULL DEFAULT '',
                        github_updated_at TEXT,
                        check_run_id INTEGER,
                        PRIMARY KEY (commit_key, source_event, check_name, check_scope)
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO commit_checks (
                        commit_key, source_event, check_name, check_scope, raw_status, conclusion,
                        details_url, description, updated_at, github_updated_at, check_run_id
                    )
                    SELECT commit_key, source_event, check_name, '', raw_status, conclusion,
                           details_url, description, updated_at, github_updated_at, check_run_id
                    FROM commit_checks_old
                    """
                )
                conn.execute("DROP TABLE commit_checks_old")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def _init_storage(self) -> None:
        if self._read_only:
            if not self.path.is_file():
                self._db_unavailable_ro = True
                return
            if not self._is_sqlite_file(self.path):
                # Read-only legacy JSON support (never creates .corrupt.* or mutates disk).
                try:
                    parsed = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        self._legacy_ro_data = parsed
                        return
                except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                    pass
                self._db_unavailable_ro = True
                return
            return

        # Writable mode: migrate legacy JSON atomically via temp SQLite DB so mid-migration crashes never lose data!
        if self.path.is_file() and self.path.stat().st_size > 0 and not self._is_sqlite_file(self.path):
            try:
                raw_legacy = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw_legacy, dict):
                    raise ValueError("non-object JSON")
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_raw = tempfile.mkstemp(prefix=f".{self.path.name}.mig.", dir=str(self.path.parent))
                os.close(fd)
                tmp_db = Path(tmp_raw)
                try:
                    os.chmod(tmp_db, 0o600)
                    mig_conn = sqlite3.connect(str(tmp_db), timeout=_SQLITE_TIMEOUT_SECONDS, isolation_level=None)
                    mig_conn.row_factory = sqlite3.Row
                    try:
                        mig_conn.executescript(_SCHEMA_SQL)
                        self._import_legacy_json(mig_conn, raw_legacy)
                    finally:
                        mig_conn.close()
                    backup = self.path.with_name(f"{self.path.name}.legacy-json.{os.getpid()}")
                    shutil.copy2(self.path, backup)
                    os.chmod(backup, 0o600)
                    os.replace(tmp_db, self.path)
                    _logger.info("Migrated legacy JSON state file %s to SQLite (backup: %s)", self.path, backup)
                finally:
                    tmp_db.unlink(missing_ok=True)
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                backup = self.path.with_name(f"{self.path.name}.corrupt.{os.getpid()}")
                try:
                    shutil.copy2(self.path, backup)
                    os.chmod(backup, 0o600)
                except OSError:
                    pass
                try:
                    self.path.unlink()
                except OSError:
                    pass
                _logger.warning(
                    "Backed up corrupt state file %s to %s and initialized fresh SQLite DB.", self.path, backup
                )

        conn = self._connect(read_only=False)
        try:
            conn.executescript(_SCHEMA_SQL)
            self._upgrade_existing_schema(conn)
        finally:
            conn.close()
        self._chmod_db_files(self.path)

    def _import_legacy_json(self, conn: sqlite3.Connection, raw: dict[str, object]) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for key, entry in _as_dict(raw.get("prs")).items():
                if not isinstance(entry, dict):
                    continue
                d = _as_dict(entry)
                pr_draft_raw = d.get("pr_draft")
                pr_merged_raw = d.get("pr_merged")
                pr_is_fork_raw = d.get("pr_is_fork")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO prs (
                        pr_key, repository, pr_number, pr_title, pr_url, pr_state,
                        pr_draft, pr_merged, pr_is_fork, pr_author, base_branch, head_branch,
                        head_sha, last_action, last_sha_action, is_stub, updated_at, github_updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        _as_str(d.get("repository")),
                        _as_opt_int(d.get("pr_number")) or 0,
                        _as_str(d.get("pr_title")),
                        _as_str(d.get("pr_url")),
                        _as_str(d.get("pr_state")) or "open",
                        int(pr_draft_raw) if isinstance(pr_draft_raw, bool) else None,
                        int(pr_merged_raw) if isinstance(pr_merged_raw, bool) else None,
                        int(pr_is_fork_raw) if isinstance(pr_is_fork_raw, bool) else None,
                        _as_str(d.get("pr_author")),
                        _as_str(d.get("base_branch")),
                        _as_str(d.get("head_branch")),
                        _as_str(d.get("head_sha")),
                        _as_str(d.get("last_action")),
                        _as_str(d.get("last_action")),
                        0,
                        _as_str(d.get("updated_at")),
                        _as_opt_str(d.get("github_updated_at")),
                    ),
                )
            for ckey, checks_map in _as_dict(raw.get("commits")).items():
                if not isinstance(checks_map, dict):
                    continue
                for cname, cval in checks_map.items():
                    if not isinstance(cval, dict):
                        continue
                    cd = _as_dict(cval)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO commit_checks (
                            commit_key, source_event, check_name, raw_status, conclusion,
                            details_url, description, updated_at, github_updated_at, check_run_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ckey,
                            _as_str(cd.get("source_event")) or "check_run",
                            str(cname),
                            _as_opt_str(cd.get("raw_status")),
                            _as_opt_str(cd.get("conclusion")),
                            _as_opt_str(cd.get("details_url")),
                            _as_opt_str(cd.get("description")),
                            _as_str(cd.get("updated_at")),
                            _as_opt_str(cd.get("github_updated_at")),
                            _as_opt_int(cd.get("check_run_id")),
                        ),
                    )
            raw_delivs = raw.get("seen_deliveries")
            if isinstance(raw_delivs, list):
                for idx, item in enumerate(raw_delivs, start=1):
                    if isinstance(item, str) and item:
                        conn.execute(
                            "INSERT OR REPLACE INTO seen_deliveries (delivery_key, seq) VALUES (?, ?)",
                            (item, idx),
                        )
            self._prune_in_tx(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _next_seq(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM seen_deliveries").fetchone()
        return (int(row["m"]) if row is not None else 0) + 1

    def _prune_in_tx(self, conn: sqlite3.Connection) -> None:
        if self._max_deliveries > 0:
            # Each signed delivery stores both `delivery_id` and `body:<sha256>`, so retain 2x rows.
            row_limit = self._max_deliveries * 2
            conn.execute(
                """
                DELETE FROM seen_deliveries
                WHERE delivery_key NOT IN (
                    SELECT delivery_key FROM seen_deliveries ORDER BY seq DESC LIMIT ?
                )
                """,
                (row_limit,),
            )

        conn.execute(
            """
            DELETE FROM prs
            WHERE lower(pr_state) != 'open'
              AND pr_key NOT IN (
                  SELECT pr_key FROM prs WHERE lower(pr_state) != 'open'
                  ORDER BY updated_at DESC LIMIT ?
              )
            """,
            (_MAX_CLOSED_PRS,),
        )

        referenced = {
            self._commit_key(str(r["repository"]), str(r["head_sha"]))
            for r in conn.execute("SELECT repository, head_sha FROM prs WHERE head_sha != ''").fetchall()
        }
        all_commit_keys = [
            str(r["commit_key"])
            for r in conn.execute(
                "SELECT commit_key, MAX(updated_at) AS latest FROM commit_checks GROUP BY commit_key ORDER BY latest ASC"
            ).fetchall()
        ]
        unreferenced = [k for k in all_commit_keys if k not in referenced]
        overflow = len(unreferenced) - _MAX_UNREFERENCED_COMMITS
        if overflow > 0:
            for stale_key in unreferenced[:overflow]:
                conn.execute("DELETE FROM commit_checks WHERE commit_key = ?", (stale_key,))

    def is_tracked_pr(self, repository: str, pr_number: int) -> bool:
        """Return True if `(repository, pr_number)` is currently tracked in the store."""
        if self._db_unavailable_ro:
            return False
        if self._legacy_ro_data is not None:
            return self._pr_key(repository, pr_number) in _as_dict(self._legacy_ro_data.get("prs"))
        conn = self._connect(read_only=self._read_only)
        try:
            row = conn.execute(
                "SELECT 1 FROM prs WHERE pr_key = ?",
                (self._pr_key(repository, pr_number),),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def has_tracked_sha(self, repository: str, sha: str) -> bool:
        """Return True if any tracked PR in `repository` currently has `head_sha == sha`."""
        if self._db_unavailable_ro or not sha:
            return False
        if self._legacy_ro_data is not None:
            r_low, s_low = repository.lower(), sha.lower()
            for entry in _as_dict(self._legacy_ro_data.get("prs")).values():
                if isinstance(entry, dict):
                    if (
                        _as_str(entry.get("repository")).lower() == r_low
                        and _as_str(entry.get("head_sha")).lower() == s_low
                    ):
                        return True
            return False
        conn = self._connect(read_only=self._read_only)
        try:
            row = conn.execute(
                "SELECT 1 FROM prs WHERE lower(repository) = ? AND lower(head_sha) = ? LIMIT 1",
                (repository.lower(), sha.lower()),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def has_seen_delivery(self, delivery_id: str) -> bool:
        """Return True if `delivery_id` (or body digest key) was previously persisted."""
        if self._max_deliveries <= 0 or not delivery_id or self._db_unavailable_ro:
            return False
        if self._legacy_ro_data is not None:
            raw_d = self._legacy_ro_data.get("seen_deliveries")
            return isinstance(raw_d, list) and delivery_id in raw_d
        conn = self._connect(read_only=self._read_only)
        try:
            row = conn.execute(
                "SELECT 1 FROM seen_deliveries WHERE delivery_key = ?",
                (delivery_id,),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def mark_delivery_seen(self, delivery_id: str) -> None:
        """Persist `delivery_id` into the bounded SQLite deduplication table."""
        self.mark_deliveries_seen((delivery_id,))

    def mark_deliveries_seen(self, delivery_keys: Sequence[str]) -> None:
        """Atomically persist one or more deduplication keys (delivery ID and/or body SHA-256)."""
        valid = [k for k in delivery_keys if k]
        if self._max_deliveries <= 0 or not valid:
            return
        conn = self._connect(read_only=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                seq = self._next_seq(conn)
                for key in valid:
                    conn.execute(
                        "INSERT OR REPLACE INTO seen_deliveries (delivery_key, seq) VALUES (?, ?)",
                        (key, seq),
                    )
                    seq += 1
                self._prune_in_tx(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def _apply_event_in_tx(
        self,
        conn: sqlite3.Connection,
        event: PullRequestEvent,
        *,
        allow_stub_pr: bool = True,
    ) -> bool:
        recv_ts = event.received_at.isoformat()
        recv_dt = _parse_iso_ts(recv_ts)
        gh_ts = event.github_updated_at
        gh_dt = _parse_iso_ts(gh_ts)
        effective_ts = gh_ts or recv_ts

        if event.github_event == "pull_request" and event.pr_number is not None:
            key = self._pr_key(event.repository, event.pr_number)
            row = conn.execute("SELECT * FROM prs WHERE pr_key = ?", (key,)).fetchone()
            existing_is_stub = bool(row["is_stub"]) if row is not None else False

            if row is not None and not existing_is_stub:
                existing_gh_dt = _parse_iso_ts(_as_opt_str(row["github_updated_at"]))
                existing_dt = _parse_iso_ts(_as_opt_str(row["updated_at"]))
                existing_sha = _as_str(row["head_sha"])
                existing_action = _as_str(row["last_action"])
                existing_sha_action = _as_str(row["last_sha_action"])
                existing_before_sha = _as_str(row["last_before_sha"])
                existing_state = _as_str(row["pr_state"])

                # Monotonicity guard 1: strictly older GitHub updated_at is stale, EXCEPT a causally linked
                # delayed `synchronize(before=existing_sha -> after=new_sha)` arriving after a non-SHA event (HIGH-03).
                is_delayed_causal_sync = (
                    event.action == "synchronize"
                    and bool(event.before_sha)
                    and bool(existing_sha)
                    and bool(event.head_sha)
                    and event.before_sha.lower() == existing_sha.lower()
                    and event.head_sha.lower() != existing_sha.lower()
                )
                strictly_older_gh_ts = existing_gh_dt is not None and gh_dt is not None and gh_dt < existing_gh_dt
                if strictly_older_gh_ts:
                    if not is_delayed_causal_sync:
                        return False
                elif existing_gh_dt is None and gh_dt is None:
                    if (
                        existing_dt is not None
                        and recv_dt is not None
                        and recv_dt < existing_dt
                        and not is_delayed_causal_sync
                    ):
                        return False

                # Monotonicity guard 2 (F-11 + HIGH-03):
                # - Whenever `strictly_newer_gh_ts` is True, accept `event.head_sha` even on non-SHA actions
                #   (`labeled` / `edited`) so advancing `github_updated_at` can NEVER pin a stale SHA!
                # - Same-second `opened` / `reopened` / `synchronize` events are ordered causally via `before -> after`.
                strictly_newer_gh_ts = existing_gh_dt is not None and gh_dt is not None and gh_dt > existing_gh_dt
                sha_updating_actions = {"opened", "synchronize", "reopened", ""}
                edges = {} if strictly_newer_gh_ts else _load_sha_edges(existing_before_sha, existing_sha)
                next_sha = existing_sha
                next_sha_action = existing_sha_action
                if event.head_sha and (
                    not existing_sha or strictly_newer_gh_ts or event.action in sha_updating_actions
                ):
                    if strictly_newer_gh_ts:
                        if (
                            event.action == "synchronize"
                            and event.before_sha
                            and event.before_sha.lower() != event.head_sha.lower()
                        ):
                            edges[event.before_sha.lower()] = event.head_sha
                        next_sha = event.head_sha
                        if event.action in ("opened", "synchronize", "reopened"):
                            next_sha_action = event.action
                        elif existing_sha and event.head_sha.lower() != existing_sha.lower():
                            next_sha_action = "synchronize"
                    elif event.action == "opened":
                        if existing_sha and existing_sha_action in ("synchronize", "reopened"):
                            next_sha = _walk_sha_edges(existing_sha, edges)
                        else:
                            next_sha = _walk_sha_edges(event.head_sha, edges)
                            next_sha_action = "opened"
                    elif event.action == "synchronize":
                        b_low = event.before_sha.lower() if event.before_sha else ""
                        a_low = event.head_sha.lower()
                        if b_low and b_low != a_low:
                            if existing_sha and b_low == existing_sha.lower():
                                # Only break an actual revert cycle (`a_low -> ... -> b_low`), never a forward chain!
                                if _walk_sha_edges(event.head_sha, edges).lower() == b_low:
                                    edges.pop(a_low, None)
                                edges[b_low] = event.head_sha
                            else:
                                edges.setdefault(b_low, event.head_sha)
                        walked_existing = _walk_sha_edges(existing_sha, edges) if existing_sha else ""
                        walked_event = _walk_sha_edges(event.head_sha, edges)
                        if existing_sha and b_low == existing_sha.lower():
                            next_sha = walked_event
                            next_sha_action = "synchronize"
                        elif walked_existing and walked_existing != existing_sha:
                            next_sha = walked_existing
                            next_sha_action = "synchronize"
                        elif existing_sha and walked_event.lower() == existing_sha.lower():
                            next_sha = existing_sha
                        elif existing_sha and existing_sha_action in ("synchronize", "reopened") and b_low:
                            next_sha = existing_sha
                        else:
                            next_sha = walked_event
                            next_sha_action = "synchronize"
                    elif event.action == "reopened":
                        next_sha = _walk_sha_edges(event.head_sha, edges)
                        if next_sha.lower() == event.head_sha.lower():
                            next_sha_action = "reopened"
                        else:
                            next_sha_action = "synchronize"
                    else:
                        next_sha = _walk_sha_edges(event.head_sha, edges)
                next_before_sha = _dump_sha_edges(edges)

                # Monotonicity guard 3: never revert `closed` -> `open` unless `reopened` or strictly newer GH ts.
                next_state = event.pr_state or existing_state or "open"
                if (
                    existing_state.lower() == "closed"
                    and next_state.lower() == "open"
                    and event.action != "reopened"
                    and not strictly_newer_gh_ts
                ):
                    next_state = existing_state

                pr_title = event.pr_title or _as_str(row["pr_title"])
                pr_url = event.pr_url or _as_str(row["pr_url"])
                pr_draft = int(event.pr_draft) if event.pr_draft is not None else row["pr_draft"]
                pr_merged = int(event.pr_merged) if event.pr_merged is not None else row["pr_merged"]
                pr_is_fork = int(event.pr_is_fork) if event.pr_is_fork is not None else row["pr_is_fork"]
                pr_author = event.pr_author or _as_str(row["pr_author"])
                base_branch = event.base_branch or _as_str(row["base_branch"])
                head_branch = event.head_branch or _as_str(row["head_branch"])
                last_action = existing_action if strictly_older_gh_ts else (event.action or existing_action)
                next_gh_ts = (
                    _as_opt_str(row["github_updated_at"])
                    if strictly_older_gh_ts
                    else (gh_ts or _as_opt_str(row["github_updated_at"]))
                )
            else:
                # Fresh PR OR replacing a temporary stub PR created by an out-of-order check_run:
                # always accept the real `pull_request` metadata so stubs can never stay stuck!
                next_sha = event.head_sha or (_as_str(row["head_sha"]) if row is not None else "")
                next_sha_action = event.action if event.action in ("opened", "synchronize", "reopened") else ""
                init_edges = (
                    {event.before_sha.lower(): event.head_sha}
                    if event.action == "synchronize"
                    and event.before_sha
                    and event.head_sha
                    and event.before_sha.lower() != event.head_sha.lower()
                    else {}
                )
                next_before_sha = _dump_sha_edges(init_edges)
                next_state = event.pr_state or "open"
                pr_title = event.pr_title
                pr_url = event.pr_url
                pr_draft = int(event.pr_draft) if event.pr_draft is not None else None
                pr_merged = int(event.pr_merged) if event.pr_merged is not None else None
                pr_is_fork = int(event.pr_is_fork) if event.pr_is_fork is not None else None
                pr_author = event.pr_author
                base_branch = event.base_branch
                head_branch = event.head_branch
                last_action = event.action
                next_gh_ts = gh_ts

            conn.execute(
                """
                INSERT OR REPLACE INTO prs (
                    pr_key, repository, pr_number, pr_title, pr_url, pr_state,
                    pr_draft, pr_merged, pr_is_fork, pr_author, base_branch, head_branch,
                    head_sha, last_action, last_sha_action, last_before_sha, is_stub, updated_at, github_updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    key,
                    event.repository,
                    event.pr_number,
                    pr_title,
                    pr_url,
                    next_state,
                    pr_draft,
                    pr_merged,
                    pr_is_fork,
                    pr_author,
                    base_branch,
                    head_branch,
                    next_sha,
                    last_action,
                    next_sha_action,
                    next_before_sha,
                    effective_ts,
                    next_gh_ts,
                ),
            )
            return True

        if event.github_event in ("check_run", "status") and event.check_name and event.head_sha:
            ckey = self._commit_key(event.repository, event.head_sha)
            source_ev = event.github_event
            # F-11: Disambiguate same-named jobs across distinct workflows (`check_suite_id` / `check_run_id`)
            # so a passing job in Workflow B can NEVER overwrite a failing job of the same name in Workflow A,
            # while re-runs within the same check_suite cleanly replace prior attempts!
            if source_ev == "check_run":
                if event.check_suite_id is not None:
                    check_scope = f"suite:{event.check_suite_id}"
                elif event.check_run_id is not None:
                    check_scope = f"run:{event.check_run_id}"
                else:
                    check_scope = ""
            else:
                check_scope = ""

            prev_row = conn.execute(
                """
                SELECT * FROM commit_checks
                WHERE commit_key = ? AND source_event = ? AND check_name = ? AND check_scope = ?
                """,
                (ckey, source_ev, event.check_name, check_scope),
            ).fetchone()
            if prev_row is not None:
                prev_run_id = _as_opt_int(prev_row["check_run_id"])
                new_run_id = event.check_run_id
                prev_gh_dt = _parse_iso_ts(_as_opt_str(prev_row["github_updated_at"]))
                prev_dt = _parse_iso_ts(_as_opt_str(prev_row["updated_at"]))
                prev_rank = _check_status_rank(
                    _as_opt_str(prev_row["raw_status"]),
                    _as_opt_str(prev_row["conclusion"]),
                )
                new_rank = _check_status_rank(event.check_status, event.check_conclusion)

                if prev_run_id is not None and new_run_id is not None and new_run_id != prev_run_id:
                    if new_run_id < prev_run_id:
                        return False
                else:
                    if prev_gh_dt is not None and gh_dt is not None and gh_dt < prev_gh_dt:
                        return False
                    if prev_gh_dt is None and gh_dt is None:
                        if prev_dt is not None and recv_dt is not None and recv_dt < prev_dt:
                            return False
                    if new_rank < prev_rank:
                        same_run = prev_run_id is not None and new_run_id is not None and prev_run_id == new_run_id
                        if same_run or not (prev_gh_dt is not None and gh_dt is not None and gh_dt > prev_gh_dt):
                            return False

            conn.execute(
                """
                INSERT OR REPLACE INTO commit_checks (
                    commit_key, source_event, check_name, check_scope, raw_status, conclusion,
                    details_url, description, updated_at, github_updated_at, check_run_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ckey,
                    source_ev,
                    event.check_name,
                    check_scope,
                    event.check_status,
                    event.check_conclusion,
                    event.comment_url,
                    event.comment_body,
                    effective_ts,
                    gh_ts,
                    event.check_run_id,
                ),
            )

            if allow_stub_pr and event.pr_number is not None:
                pkey = self._pr_key(event.repository, event.pr_number)
                exists_row = conn.execute("SELECT 1 FROM prs WHERE pr_key = ?", (pkey,)).fetchone()
                if exists_row is None:
                    # Mark stub PR with `is_stub = 1` and `github_updated_at = NULL` so the first real
                    # `pull_request` event always replaces it cleanly (prevents stub PR lock-in).
                    conn.execute(
                        """
                        INSERT INTO prs (
                            pr_key, repository, pr_number, pr_title, pr_url, pr_state,
                            pr_draft, pr_merged, pr_is_fork, pr_author, base_branch, head_branch,
                            head_sha, last_action, last_sha_action, last_before_sha, is_stub, updated_at, github_updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'open', NULL, NULL, ?, ?, ?, ?, ?, '', '', '', 1, ?, NULL)
                        """,
                        (
                            pkey,
                            event.repository,
                            event.pr_number,
                            event.pr_title,
                            event.pr_url,
                            int(event.pr_is_fork) if event.pr_is_fork is not None else None,
                            event.pr_author,
                            event.base_branch,
                            event.head_branch,
                            event.head_sha,
                            effective_ts,
                        ),
                    )
            return True

        return False

    def record_event(self, event: PullRequestEvent, *, allow_stub_pr: bool = True) -> bool:
        """Atomically record a single PR or check event in SQLite."""
        conn = self._connect(read_only=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = self._apply_event_in_tx(conn, event, allow_stub_pr=allow_stub_pr)
                if changed:
                    self._prune_in_tx(conn)
                conn.execute("COMMIT")
                return changed
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def check_and_commit_delivery_transaction(
        self,
        events_to_record: Sequence[tuple[PullRequestEvent, bool]],
        *,
        delivery_keys: Sequence[str] = (),
        pending_jobs: Sequence[tuple[str, str, PullRequestEvent]] = (),
    ) -> tuple[bool, list[int]]:
        """Atomically deduplicate `delivery_keys` (`INSERT OR IGNORE`) and persist PR/check/job state.

        Returns `(was_duplicate, job_ids)`. If ANY key in `delivery_keys` already exists in
        `seen_deliveries`, rolls back without mutating `prs`, `commit_checks`, or `pending_jobs` (F-08)!
        """
        now_iso = datetime.now(UTC).isoformat()
        conn = self._connect(read_only=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Deduplicate unique keys within this single delivery (e.g. if caller repeated a key)
                valid_keys = list(dict.fromkeys(k for k in delivery_keys if k))
                if self._max_deliveries > 0 and valid_keys:
                    seq = self._next_seq(conn)
                    for dk in valid_keys:
                        cur_dup = conn.execute(
                            "INSERT OR IGNORE INTO seen_deliveries (delivery_key, seq) VALUES (?, ?)",
                            (dk, seq),
                        )
                        if cur_dup.rowcount == 0:
                            conn.execute("ROLLBACK")
                            return True, []
                        seq += 1

                for ev, allow_stub in events_to_record:
                    self._apply_event_in_tx(conn, ev, allow_stub_pr=allow_stub)

                job_ids: list[int] = []
                for delivery_id, rule_name, ev in pending_jobs:
                    cur = conn.execute(
                        """
                        INSERT INTO pending_jobs (
                            delivery_id, rule_name, event_json, status, attempts, created_at, updated_at
                        ) VALUES (?, ?, ?, 'queued', 0, ?, ?)
                        """,
                        (
                            delivery_id,
                            rule_name,
                            json.dumps(ev.to_dict(), ensure_ascii=False),
                            now_iso,
                            now_iso,
                        ),
                    )
                    assert cur.lastrowid is not None
                    job_ids.append(int(cur.lastrowid))

                self._prune_in_tx(conn)
                conn.execute("COMMIT")
                return False, job_ids
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def commit_delivery_transaction(
        self,
        events_to_record: Sequence[tuple[PullRequestEvent, bool]],
        *,
        delivery_keys: Sequence[str] = (),
        pending_jobs: Sequence[tuple[str, str, PullRequestEvent]] = (),
    ) -> list[int]:
        """Atomically persist PR/check updates, delivery dedup keys, and queued jobs in ONE SQLite transaction."""
        _was_dup, job_ids = self.check_and_commit_delivery_transaction(
            events_to_record,
            delivery_keys=delivery_keys,
            pending_jobs=pending_jobs,
        )
        return job_ids

    def mark_job_status(self, job_id: int, status: PendingJobStatus) -> None:
        """Transition a durable job's lifecycle state (`queued` -> `running` -> `done` / `failed`)."""
        now_iso = datetime.now(UTC).isoformat()
        conn = self._connect(read_only=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if status in ("done", "failed"):
                    conn.execute(
                        "UPDATE pending_jobs SET status = ?, updated_at = ? WHERE job_id = ?",
                        (status, now_iso, job_id),
                    )
                    # Keep bounded history of finished jobs
                    conn.execute(
                        """
                        DELETE FROM pending_jobs
                        WHERE status IN ('done', 'failed')
                          AND job_id NOT IN (
                              SELECT job_id FROM pending_jobs
                              WHERE status IN ('done', 'failed')
                              ORDER BY job_id DESC LIMIT 500
                          )
                        """
                    )
                else:
                    conn.execute(
                        "UPDATE pending_jobs SET status = ?, updated_at = ? WHERE job_id = ?",
                        (status, now_iso, job_id),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def claim_unfinished_jobs(self) -> list[PendingJob]:
        """Atomically claim `queued`/`running` jobs persisted prior to a crash/restart (bounded retries)."""
        if self._read_only or self._db_unavailable_ro:
            return []
        now_iso = datetime.now(UTC).isoformat()
        conn = self._connect(read_only=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE pending_jobs
                    SET status = 'failed', updated_at = ?
                    WHERE status IN ('queued', 'running') AND attempts >= ?
                    """,
                    (now_iso, _MAX_RESUME_ATTEMPTS),
                )
                rows = conn.execute(
                    """
                    SELECT job_id, delivery_id, rule_name, event_json, status
                    FROM pending_jobs
                    WHERE status IN ('queued', 'running')
                    ORDER BY job_id ASC
                    """
                ).fetchall()
                if rows:
                    conn.execute(
                        """
                        UPDATE pending_jobs
                        SET status = 'queued', attempts = attempts + 1, updated_at = ?
                        WHERE status IN ('queued', 'running')
                        """,
                        (now_iso,),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

            jobs: list[PendingJob] = []
            for r in rows:
                try:
                    ev_dict = _as_dict(json.loads(str(r["event_json"])))
                except json.JSONDecodeError:
                    self.mark_job_status(int(r["job_id"]), "failed")
                    continue
                st_raw = str(r["status"])
                st: PendingJobStatus = "running" if st_raw == "running" else "queued"
                jobs.append(
                    PendingJob(
                        job_id=int(r["job_id"]),
                        delivery_id=str(r["delivery_id"]),
                        rule_name=str(r["rule_name"]),
                        event_dict=ev_dict,
                        status=st,
                    )
                )
            return jobs
        finally:
            conn.close()

    def _list_summaries_from_legacy_ro(
        self,
        *,
        required_checks: Mapping[str, tuple[str, ...]],
        repo_filter: str | None,
        pr_number: int | None,
        include_closed: bool,
        only_status: OverallStatus | None,
    ) -> list[PRCheckSummary]:
        assert self._legacy_ro_data is not None
        prs_map = _as_dict(self._legacy_ro_data.get("prs"))
        commits_map = _as_dict(self._legacy_ro_data.get("commits"))
        summaries: list[PRCheckSummary] = []
        for raw_pr in prs_map.values():
            if not isinstance(raw_pr, dict):
                continue
            repo = _as_str(raw_pr.get("repository"))
            num = _as_opt_int(raw_pr.get("pr_number")) or 0
            pr_state = _as_str(raw_pr.get("pr_state")) or "open"
            if not include_closed and pr_state.lower() != "open":
                continue
            if repo_filter and not fnmatch.fnmatchcase(repo.lower(), repo_filter.lower()):
                continue
            if pr_number is not None and num != pr_number:
                continue
            head_sha = _as_str(raw_pr.get("head_sha"))
            observed_raw = _as_dict(commits_map.get(self._commit_key(repo, head_sha))) if head_sha else {}
            obs_rows: list[dict[str, object]] = [
                _as_dict(v) | {"check_name": str(k)} for k, v in observed_raw.items() if isinstance(v, dict)
            ]
            summary = self._build_pr_summary(
                repo=repo,
                num=num,
                pr_title=_as_str(raw_pr.get("pr_title")),
                pr_url=_as_str(raw_pr.get("pr_url")),
                pr_state=pr_state,
                pr_author=_as_str(raw_pr.get("pr_author")),
                base_branch=_as_str(raw_pr.get("base_branch")),
                head_branch=_as_str(raw_pr.get("head_branch")),
                head_sha=head_sha,
                updated_at=_as_str(raw_pr.get("updated_at")),
                obs_rows=obs_rows,
                required_checks=required_checks,
            )
            if only_status is not None and summary.overall_status != only_status:
                continue
            summaries.append(summary)
        summaries.sort(key=lambda s: (s.repository.lower(), s.pr_number))
        return summaries

    def _build_pr_summary(
        self,
        *,
        repo: str,
        num: int,
        pr_title: str,
        pr_url: str,
        pr_state: str,
        pr_author: str,
        base_branch: str,
        head_branch: str,
        head_sha: str,
        updated_at: str,
        obs_rows: Sequence[Mapping[str, object]],
        required_checks: Mapping[str, tuple[str, ...]],
    ) -> PRCheckSummary:
        # Merge same-named check_run & status rows with failure > pending > success precedence
        # so a passing Commit Status can NEVER mask a failing Check Run of the same name.
        merged_by_name: dict[str, tuple[CheckState, Mapping[str, object]]] = {}
        for row in obs_rows:
            cname = _as_str(row.get("check_name"))
            if not cname:
                continue
            st = classify_check_state(_as_opt_str(row.get("raw_status")), _as_opt_str(row.get("conclusion")))
            prev = merged_by_name.get(cname)
            if prev is None or _state_severity(st) > _state_severity(prev[0]):
                merged_by_name[cname] = (st, row)

        expected_names = resolve_required_checks(repo, required_checks)
        entries: list[CheckEntry] = []
        seen_names: set[str] = set()

        for req_name in expected_names:
            seen_names.add(req_name)
            found = merged_by_name.get(req_name)
            if found is None:
                entries.append(CheckEntry(name=req_name, state="not_run", required=True))
            else:
                st, raw_chk = found
                entries.append(
                    CheckEntry(
                        name=req_name,
                        state=st,
                        required=True,
                        source_event=_as_str(raw_chk.get("source_event")),
                        raw_status=_as_opt_str(raw_chk.get("raw_status")),
                        conclusion=_as_opt_str(raw_chk.get("conclusion")),
                        details_url=_as_opt_str(raw_chk.get("details_url")),
                        description=_as_opt_str(raw_chk.get("description")),
                        updated_at=_as_opt_str(raw_chk.get("updated_at")),
                    )
                )

        for cname in sorted(merged_by_name.keys()):
            if cname in seen_names:
                continue
            st, raw_chk = merged_by_name[cname]
            entries.append(
                CheckEntry(
                    name=cname,
                    state=st,
                    required=False,
                    source_event=_as_str(raw_chk.get("source_event")),
                    raw_status=_as_opt_str(raw_chk.get("raw_status")),
                    conclusion=_as_opt_str(raw_chk.get("conclusion")),
                    details_url=_as_opt_str(raw_chk.get("details_url")),
                    description=_as_opt_str(raw_chk.get("description")),
                    updated_at=_as_opt_str(raw_chk.get("updated_at")),
                )
            )

        entry_tuple = tuple(entries)
        return PRCheckSummary(
            repository=repo,
            pr_number=num,
            pr_title=pr_title,
            pr_url=pr_url,
            pr_state=pr_state,
            pr_author=pr_author,
            base_branch=base_branch,
            head_branch=head_branch,
            head_sha=head_sha,
            overall_status=_compute_overall_status(entry_tuple),
            checks=entry_tuple,
            updated_at=updated_at,
        )

    def list_summaries(
        self,
        *,
        required_checks: Mapping[str, tuple[str, ...]] | None = None,
        repo_filter: str | None = None,
        pr_number: int | None = None,
        include_closed: bool = False,
        only_status: OverallStatus | None = None,
    ) -> list[PRCheckSummary]:
        """Build aggregated CI status summaries for tracked PRs."""
        req_map = required_checks or {}
        if self._db_unavailable_ro:
            return []
        if self._legacy_ro_data is not None:
            return self._list_summaries_from_legacy_ro(
                required_checks=req_map,
                repo_filter=repo_filter,
                pr_number=pr_number,
                include_closed=include_closed,
                only_status=only_status,
            )

        conn = self._connect(read_only=self._read_only)
        try:
            pr_rows = conn.execute("SELECT * FROM prs").fetchall()
            summaries: list[PRCheckSummary] = []
            for row in pr_rows:
                repo = _as_str(row["repository"])
                num = _as_opt_int(row["pr_number"]) or 0
                pr_state = _as_str(row["pr_state"]) or "open"
                if not include_closed and pr_state.lower() != "open":
                    continue
                if repo_filter and not fnmatch.fnmatchcase(repo.lower(), repo_filter.lower()):
                    continue
                if pr_number is not None and num != pr_number:
                    continue

                head_sha = _as_str(row["head_sha"])
                obs_rows: list[dict[str, object]] = []
                if head_sha:
                    ckey = self._commit_key(repo, head_sha)
                    chk_rows = conn.execute(
                        "SELECT * FROM commit_checks WHERE commit_key = ?",
                        (ckey,),
                    ).fetchall()
                    obs_rows = [dict(cr) for cr in chk_rows]

                summary = self._build_pr_summary(
                    repo=repo,
                    num=num,
                    pr_title=_as_str(row["pr_title"]),
                    pr_url=_as_str(row["pr_url"]),
                    pr_state=pr_state,
                    pr_author=_as_str(row["pr_author"]),
                    base_branch=_as_str(row["base_branch"]),
                    head_branch=_as_str(row["head_branch"]),
                    head_sha=head_sha,
                    updated_at=_as_str(row["updated_at"]),
                    obs_rows=obs_rows,
                    required_checks=req_map,
                )
                if only_status is not None and summary.overall_status != only_status:
                    continue
                summaries.append(summary)

            summaries.sort(key=lambda s: (s.repository.lower(), s.pr_number))
            return summaries
        finally:
            conn.close()
