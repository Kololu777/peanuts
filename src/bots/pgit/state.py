"""SQLite WAL state store for `pgit-agent` runs, superseding, and caller Agent Inbox (stdlib only)."""

from __future__ import annotations

import os
import re
import secrets
import signal
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from bots.pgit.config import ProviderName, RoleName

RunStatus = Literal["queued", "running", "superseded", "cancelled", "completed", "failed"]
RunPhase = Literal[
    "starting",
    "ensuring_pr",
    "watching_ci_and_review",
    "fixing",
    "publishing_pr",
    "delivering_to_caller",
    "done",
]
CIStateSummary = Literal["pending", "passing", "failing", "none"]
ReviewStateSummary = Literal["pending", "approved", "findings", "none"]
InboxKind = Literal["action_needed", "patch_ready", "completed"]

_RUN_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,80}$")
_SQLITE_TIMEOUT_SECONDS = 10.0

_UPDATABLE_RUN_COLUMNS = frozenset(
    {
        "github_repo",
        "base_branch",
        "current_sha",
        "status",
        "phase",
        "round",
        "worker_pid",
        "pr_number",
        "pr_url",
        "pr_is_draft",
        "ci_status",
        "review_status",
        "summary_markdown",
        "patch_path",
        "log_path",
        "outcome",
        "error",
        "finished_at",
    }
)


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_run_id(now: datetime | None = None) -> str:
    ts = (now or datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")
    return f"pg-{ts}-{secrets.token_hex(3)}"


@dataclass(frozen=True)
class RunRecord:
    """Persistent state of a single `pgit-agent` background run."""

    run_id: str
    repo_root: str
    github_repo: str
    remote: str
    branch: str
    base_branch: str
    initial_sha: str
    current_sha: str
    role: RoleName
    llm_spec: str
    status: RunStatus
    phase: RunPhase
    round: int
    max_rounds: int
    worker_pid: int | None
    caller_provider: ProviderName | None
    caller_session_id: str
    caller_pid: int | None
    caller_transcript: str | None
    pr_number: int | None
    pr_url: str | None
    pr_is_draft: bool
    ci_status: CIStateSummary
    review_status: ReviewStateSummary
    summary_markdown: str
    patch_path: str | None
    log_path: str | None
    outcome: str
    error: str | None
    created_at: str
    updated_at: str
    finished_at: str | None


@dataclass(frozen=True)
class InboxMessage:
    """Feedback message queued for the calling Agent session."""

    msg_id: int
    run_id: str
    caller_provider: str
    caller_session_id: str
    repo_root: str
    branch: str
    sha: str
    kind: InboxKind
    title: str
    body_markdown: str
    patch_path: str | None
    pr_url: str | None
    consumed: bool
    created_at: str
    consumed_at: str | None


def _row_to_run(row: sqlite3.Row) -> RunRecord:
    raw_prov = row["caller_provider"]
    prov: ProviderName | None = raw_prov if raw_prov in ("agy", "claude", "codex") else None
    raw_role = row["role"]
    role: RoleName = raw_role if raw_role in ("messenger", "copilot", "autopilot") else "messenger"
    raw_status = row["status"]
    status: RunStatus = (
        raw_status
        if raw_status in ("queued", "running", "superseded", "cancelled", "completed", "failed")
        else "failed"
    )
    raw_phase = row["phase"]
    phase: RunPhase = (
        raw_phase
        if raw_phase
        in (
            "starting",
            "ensuring_pr",
            "watching_ci_and_review",
            "fixing",
            "publishing_pr",
            "delivering_to_caller",
            "done",
        )
        else "done"
    )
    raw_ci = row["ci_status"]
    ci_status: CIStateSummary = raw_ci if raw_ci in ("pending", "passing", "failing", "none") else "pending"
    raw_rev = row["review_status"]
    rev_status: ReviewStateSummary = raw_rev if raw_rev in ("pending", "approved", "findings", "none") else "pending"
    return RunRecord(
        run_id=str(row["run_id"]),
        repo_root=str(row["repo_root"]),
        github_repo=str(row["github_repo"]),
        remote=str(row["remote"]),
        branch=str(row["branch"]),
        base_branch=str(row["base_branch"]),
        initial_sha=str(row["initial_sha"]),
        current_sha=str(row["current_sha"]),
        role=role,
        llm_spec=str(row["llm_spec"]),
        status=status,
        phase=phase,
        round=int(row["round"]),
        max_rounds=int(row["max_rounds"]),
        worker_pid=int(row["worker_pid"]) if row["worker_pid"] is not None else None,
        caller_provider=prov,
        caller_session_id=str(row["caller_session_id"] or ""),
        caller_pid=int(row["caller_pid"]) if row["caller_pid"] is not None else None,
        caller_transcript=str(row["caller_transcript"]) if row["caller_transcript"] is not None else None,
        pr_number=int(row["pr_number"]) if row["pr_number"] is not None else None,
        pr_url=str(row["pr_url"]) if row["pr_url"] is not None else None,
        pr_is_draft=bool(row["pr_is_draft"]),
        ci_status=ci_status,
        review_status=rev_status,
        summary_markdown=str(row["summary_markdown"] or ""),
        patch_path=str(row["patch_path"]) if row["patch_path"] is not None else None,
        log_path=str(row["log_path"]) if row["log_path"] is not None else None,
        outcome=str(row["outcome"] or ""),
        error=str(row["error"]) if row["error"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
    )


def _row_to_inbox(row: sqlite3.Row) -> InboxMessage:
    raw_kind = row["kind"]
    kind: InboxKind = raw_kind if raw_kind in ("action_needed", "patch_ready", "completed") else "action_needed"
    return InboxMessage(
        msg_id=int(row["msg_id"]),
        run_id=str(row["run_id"]),
        caller_provider=str(row["caller_provider"] or ""),
        caller_session_id=str(row["caller_session_id"] or ""),
        repo_root=str(row["repo_root"]),
        branch=str(row["branch"]),
        sha=str(row["sha"]),
        kind=kind,
        title=str(row["title"]),
        body_markdown=str(row["body_markdown"]),
        patch_path=str(row["patch_path"]) if row["patch_path"] is not None else None,
        pr_url=str(row["pr_url"]) if row["pr_url"] is not None else None,
        consumed=bool(row["consumed"]),
        created_at=str(row["created_at"]),
        consumed_at=str(row["consumed_at"]) if row["consumed_at"] is not None else None,
    )


class PGitStateStore:
    """Durable SQLite WAL store (`0o600`) for `pgit-agent` runs and caller Agent inboxes."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir.expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass
        self.db_path = self.state_dir / "state.db"
        self._init_schema()

    def run_dir(self, run_id: str) -> Path:
        if not _RUN_ID_SAFE_RE.match(run_id):
            raise ValueError(f"Unsafe run_id: {run_id!r}")
        target = self.state_dir / "runs" / run_id
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        return target

    def worktrees_dir(self) -> Path:
        target = self.state_dir / "worktrees"
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        return target

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=_SQLITE_TIMEOUT_SECONDS, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    repo_root TEXT NOT NULL,
                    github_repo TEXT NOT NULL DEFAULT '',
                    remote TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    base_branch TEXT NOT NULL DEFAULT '',
                    initial_sha TEXT NOT NULL,
                    current_sha TEXT NOT NULL,
                    role TEXT NOT NULL,
                    llm_spec TEXT NOT NULL,
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    round INTEGER NOT NULL DEFAULT 0,
                    max_rounds INTEGER NOT NULL DEFAULT 2,
                    worker_pid INTEGER,
                    caller_provider TEXT,
                    caller_session_id TEXT NOT NULL DEFAULT '',
                    caller_pid INTEGER,
                    caller_transcript TEXT,
                    pr_number INTEGER,
                    pr_url TEXT,
                    pr_is_draft INTEGER NOT NULL DEFAULT 0,
                    ci_status TEXT NOT NULL DEFAULT 'pending',
                    review_status TEXT NOT NULL DEFAULT 'pending',
                    summary_markdown TEXT NOT NULL DEFAULT '',
                    patch_path TEXT,
                    log_path TEXT,
                    outcome TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_repo_branch ON runs (repo_root, branch, created_at DESC)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS inbox (
                    msg_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    caller_provider TEXT NOT NULL DEFAULT '',
                    caller_session_id TEXT NOT NULL DEFAULT '',
                    repo_root TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    sha TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body_markdown TEXT NOT NULL,
                    patch_path TEXT,
                    pr_url TEXT,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    consumed_at TEXT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_inbox_session ON inbox (caller_session_id, consumed, created_at)"
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def create_run(
        self,
        *,
        run_id: str | None = None,
        repo_root: Path | str,
        github_repo: str = "",
        remote: str = "origin",
        branch: str,
        base_branch: str = "",
        sha: str,
        role: RoleName,
        llm_spec: str,
        max_rounds: int = 2,
        caller_provider: ProviderName | None = None,
        caller_session_id: str = "",
        caller_pid: int | None = None,
        caller_transcript: str | None = None,
    ) -> RunRecord:
        rid = run_id or generate_run_id()
        log_file = self.run_dir(rid) / "worker.log"
        now = utc_now_iso()
        norm_root = str(Path(repo_root).resolve())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, repo_root, github_repo, remote, branch, base_branch,
                    initial_sha, current_sha, role, llm_spec, status, phase,
                    round, max_rounds, caller_provider, caller_session_id,
                    caller_pid, caller_transcript, log_path, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'starting', 0, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rid,
                    norm_root,
                    github_repo,
                    remote,
                    branch,
                    base_branch,
                    sha,
                    sha,
                    role,
                    llm_spec,
                    max_rounds,
                    caller_provider,
                    caller_session_id,
                    caller_pid,
                    caller_transcript,
                    str(log_file),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (rid,)).fetchone()
            conn.execute("COMMIT")
            if row is None:
                raise RuntimeError(f"Failed to read newly inserted run {rid}")
            return _row_to_run(row)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def supersede_older_runs(
        self,
        *,
        repo_root: Path | str,
        branch: str,
        keep_run_id: str,
        terminate_processes: bool = True,
    ) -> list[RunRecord]:
        """Mark older active runs on `(repo_root, branch)` as `superseded` and optionally SIGTERM their workers."""
        norm_root = str(Path(repo_root).resolve())
        now = utc_now_iso()
        conn = self._connect()
        superseded: list[RunRecord] = []
        try:
            conn.execute("BEGIN IMMEDIATE")
            keep_row = conn.execute("SELECT rowid FROM runs WHERE run_id = ?", (keep_run_id,)).fetchone()
            keep_rowid = int(keep_row["rowid"]) if keep_row is not None else None
            if keep_rowid is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE repo_root = ? AND branch = ? AND rowid < ? AND status IN ('queued', 'running')
                    """,
                    (norm_root, branch, keep_rowid),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE repo_root = ? AND branch = ? AND run_id != ? AND status IN ('queued', 'running')
                    """,
                    (norm_root, branch, keep_run_id),
                ).fetchall()
            for row in rows:
                superseded.append(_row_to_run(row))
            if superseded:
                ids = [r.run_id for r in superseded]
                ph = ", ".join("?" for _ in ids)
                conn.execute(
                    f"""
                    UPDATE runs
                    SET status = 'superseded', phase = 'done', outcome = 'superseded',
                        updated_at = ?, finished_at = ?
                    WHERE run_id IN ({ph}) AND status IN ('queued', 'running')
                    """,
                    [now, now, *ids],
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        if terminate_processes:
            my_pid = os.getpid()
            for rec in superseded:
                if rec.worker_pid and rec.worker_pid != my_pid and rec.worker_pid > 1:
                    _terminate_worker_pid(rec.worker_pid)
        return superseded

    def update_run(self, run_id: str, **updates: object) -> RunRecord:
        unknown = set(updates.keys()) - _UPDATABLE_RUN_COLUMNS
        if unknown:
            raise ValueError(f"Disallowed run update columns: {sorted(unknown)}")
        now = utc_now_iso()
        assignments: list[str] = ["updated_at = ?"]
        params: list[object] = [now]
        for col, val in updates.items():
            assignments.append(f"{col} = ?")
            if col == "pr_is_draft" and isinstance(val, bool):
                params.append(1 if val else 0)
            else:
                params.append(val)
        params.append(run_id)

        sql = f"UPDATE runs SET {', '.join(assignments)} WHERE run_id = ?"
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(sql, params)
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            conn.execute("COMMIT")
            if row is None:
                raise KeyError(f"Unknown run_id: {run_id}")
            return _row_to_run(row)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_run(self, run_id: str | None = None, *, repo_root: Path | str | None = None) -> RunRecord | None:
        conn = self._connect()
        try:
            if run_id is not None:
                row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
                return _row_to_run(row) if row is not None else None
            if repo_root is not None:
                norm_root = str(Path(repo_root).resolve())
                row = conn.execute(
                    "SELECT * FROM runs WHERE repo_root = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (norm_root,),
                ).fetchone()
                return _row_to_run(row) if row is not None else None
            row = conn.execute("SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT 1").fetchone()
            return _row_to_run(row) if row is not None else None
        finally:
            conn.close()

    def list_runs(self, *, repo_root: Path | str | None = None, limit: int = 20) -> list[RunRecord]:
        capped = max(1, min(limit, 200))
        conn = self._connect()
        try:
            if repo_root is not None:
                norm_root = str(Path(repo_root).resolve())
                rows = conn.execute(
                    "SELECT * FROM runs WHERE repo_root = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (norm_root, capped),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (capped,),
                ).fetchall()
            return [_row_to_run(r) for r in rows]
        finally:
            conn.close()

    def cancel_run(self, run_id: str) -> RunRecord:
        rec = self.get_run(run_id)
        if rec is None:
            raise KeyError(f"Unknown run_id: {run_id}")
        if rec.status not in ("queued", "running"):
            return rec
        if rec.worker_pid and rec.worker_pid != os.getpid() and rec.worker_pid > 1:
            _terminate_worker_pid(rec.worker_pid)
        return self.update_run(
            run_id,
            status="cancelled",
            phase="done",
            outcome="cancelled",
            finished_at=utc_now_iso(),
        )

    def enqueue_inbox(
        self,
        *,
        run_id: str,
        caller_provider: str,
        caller_session_id: str,
        repo_root: Path | str,
        branch: str,
        sha: str,
        kind: InboxKind,
        title: str,
        body_markdown: str,
        patch_path: str | None = None,
        pr_url: str | None = None,
    ) -> InboxMessage:
        now = utc_now_iso()
        norm_root = str(Path(repo_root).resolve())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                INSERT INTO inbox (
                    run_id, caller_provider, caller_session_id, repo_root, branch, sha,
                    kind, title, body_markdown, patch_path, pr_url, consumed, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    run_id,
                    caller_provider,
                    caller_session_id,
                    norm_root,
                    branch,
                    sha,
                    kind,
                    title,
                    body_markdown,
                    patch_path,
                    pr_url,
                    now,
                ),
            )
            msg_id = int(cur.lastrowid or 0)
            row = conn.execute("SELECT * FROM inbox WHERE msg_id = ?", (msg_id,)).fetchone()
            conn.execute("COMMIT")
            if row is None:
                raise RuntimeError("Failed to load inserted inbox message")
            return _row_to_inbox(row)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def mark_inbox_consumed(self, msg_id: int) -> None:
        now = utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE inbox SET consumed = 1, consumed_at = ? WHERE msg_id = ?", (now, msg_id))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_inbox(
        self,
        *,
        caller_session_id: str | None = None,
        unaddressed_only: bool = False,
        repo_root: Path | str | None = None,
        kinds: tuple[InboxKind, ...] | None = None,
        unconsumed_only: bool = True,
        consume: bool = False,
        limit: int = 50,
    ) -> list[InboxMessage]:
        clauses: list[str] = []
        params: list[object] = []
        if unconsumed_only:
            clauses.append("consumed = 0")
        if unaddressed_only:
            clauses.append("caller_session_id = ''")
        elif caller_session_id:
            clauses.append("caller_session_id = ?")
            params.append(caller_session_id)
        if repo_root is not None:
            clauses.append("repo_root = ?")
            params.append(str(Path(repo_root).resolve()))
        if kinds:
            placeholders = ", ".join("?" for _ in kinds)
            clauses.append(f"kind IN ({placeholders})")
            params.extend(kinds)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        capped = max(1, min(limit, 200))
        sql = f"SELECT * FROM inbox {where} ORDER BY msg_id ASC LIMIT ?"
        params.append(capped)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(sql, params).fetchall()
            messages = [_row_to_inbox(r) for r in rows]
            if consume and messages:
                now = utc_now_iso()
                ids = [m.msg_id for m in messages]
                id_ph = ", ".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE inbox SET consumed = 1, consumed_at = ? WHERE msg_id IN ({id_ph})",
                    [now, *ids],
                )
                rows = conn.execute(
                    f"SELECT * FROM inbox WHERE msg_id IN ({id_ph}) ORDER BY msg_id ASC",
                    ids,
                ).fetchall()
                messages = [_row_to_inbox(r) for r in rows]
            conn.execute("COMMIT")
            return messages
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def _terminate_worker_pid(pid: int) -> None:
    try:
        pgid = os.getpgid(pid)
        if pgid == pid:
            os.killpg(pgid, signal.SIGTERM)
            return
    except OSError:
        pass
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
