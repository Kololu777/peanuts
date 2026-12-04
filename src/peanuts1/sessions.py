"""Session SQLite DB discovery, creation, last-session tracking, and deletion."""

from __future__ import annotations

import re
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel

_PEANUTS_DIR = ".peanuts"
_SESSIONS_SUBDIR = "sessions"
_LAST_SESSION_FILE = "last_session"
_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_SIDECAR_SUFFIXES = ("-wal", "-shm")


class SessionInfo(BaseModel):
    """Metadata summary for a persisted Peanuts session database."""

    name: str
    path: Path
    is_last: bool = False
    updated_at: datetime
    agent_count: int = 0
    message_count: int = 0
    root_provider: str | None = None
    preview: str = ""


def _peanuts_dir(cwd: Path) -> Path:
    return cwd.resolve() / _PEANUTS_DIR


def _sessions_dir(cwd: Path) -> Path:
    return _peanuts_dir(cwd) / _SESSIONS_SUBDIR


def _last_session_file(cwd: Path) -> Path:
    return _peanuts_dir(cwd) / _LAST_SESSION_FILE


def _resolve_against_cwd(cwd: Path, path: Path) -> Path:
    if path.is_absolute():
        return path.resolve()
    return (cwd.resolve() / path).resolve()


def _latest_mtime(db_path: Path) -> datetime:
    latest = db_path.stat().st_mtime
    for suffix in _SIDECAR_SUFFIXES:
        sidecar = db_path.with_name(db_path.name + suffix)
        if sidecar.is_file():
            latest = max(latest, sidecar.stat().st_mtime)
    return datetime.fromtimestamp(latest, tz=UTC)


def _truncate_preview(text: str, max_len: int = 60) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1] + "…"


def _inspect_sqlite_metadata(db_path: Path) -> tuple[int, int, str | None, str]:
    """Read lightweight summary stats from a session DB without modifying it."""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
    except sqlite3.Error:
        return 0, 0, None, ""

    try:
        agent_row = conn.execute("SELECT COUNT(*) FROM agents").fetchone()
        agent_count = int(agent_row[0]) if agent_row is not None else 0

        msg_row = conn.execute("SELECT COUNT(*) FROM messages WHERE role IN ('human', 'agent')").fetchone()
        message_count = int(msg_row[0]) if msg_row is not None else 0

        root_row = conn.execute("SELECT provider FROM agents WHERE id = 'root'").fetchone()
        root_provider = root_row[0] if (root_row is not None and isinstance(root_row[0], str)) else None

        preview_row = conn.execute(
            "SELECT content FROM messages WHERE role = 'human' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        preview = (
            _truncate_preview(preview_row[0]) if (preview_row is not None and isinstance(preview_row[0], str)) else ""
        )
        return agent_count, message_count, root_provider, preview
    except sqlite3.Error:
        return 0, 0, None, ""
    finally:
        conn.close()


def get_last_session_path(cwd: Path) -> Path | None:
    """Return the last-used session DB path if recorded and still present on disk."""
    marker = _last_session_file(cwd)
    if not marker.is_file():
        return None
    raw = marker.read_text(encoding="utf-8").strip()
    if not raw:
        return None
    candidate = _resolve_against_cwd(cwd, Path(raw))
    if candidate.is_file():
        return candidate
    return None


def record_last_session(cwd: Path, db_path: Path) -> None:
    """Persist the active session DB path so plain `peanuts` resumes it next time."""
    if str(db_path) == ":memory:":
        return
    base = cwd.resolve()
    resolved = _resolve_against_cwd(base, db_path)
    try:
        stored = str(resolved.relative_to(base))
    except ValueError:
        stored = str(resolved)
    marker = _last_session_file(base)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(stored + "\n", encoding="utf-8")


def new_session_path(cwd: Path, *, name: str | None = None) -> Path:
    """Allocate a fresh, non-colliding session DB path under `.peanuts/sessions/`."""
    sessions_dir = _sessions_dir(cwd)
    sessions_dir.mkdir(parents=True, exist_ok=True)

    if name is not None and name.strip():
        slug = _SLUG_RE.sub("-", name.strip()).strip("-") or "session"
        candidate = sessions_dir / f"{slug}.db"
        if not candidate.exists():
            return candidate
        return sessions_dir / f"{slug}-{uuid.uuid4().hex[:4]}.db"

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    while True:
        candidate = sessions_dir / f"{stamp}-{uuid.uuid4().hex[:4]}.db"
        if not candidate.exists():
            return candidate


def list_sessions(cwd: Path) -> list[SessionInfo]:
    """List persisted session DBs in `.peanuts/` and `.peanuts/sessions/`, newest first."""
    base = cwd.resolve()
    last_path = get_last_session_path(base)
    candidates: list[Path] = []

    pdir = _peanuts_dir(base)
    if pdir.is_dir():
        candidates.extend(sorted(pdir.glob("*.db")))
    sdir = _sessions_dir(base)
    if sdir.is_dir():
        candidates.extend(sorted(sdir.glob("*.db")))
    if last_path is not None and last_path.is_file():
        candidates.append(last_path)

    seen: set[Path] = set()
    sessions: list[SessionInfo] = []
    for path in candidates:
        if not path.is_file():
            continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        agent_count, message_count, root_provider, preview = _inspect_sqlite_metadata(resolved)
        sessions.append(
            SessionInfo(
                name=resolved.stem,
                path=resolved,
                is_last=(last_path is not None and resolved == last_path),
                updated_at=_latest_mtime(resolved),
                agent_count=agent_count,
                message_count=message_count,
                root_provider=root_provider,
                preview=preview,
            )
        )

    sessions.sort(key=lambda s: (s.is_last, s.updated_at), reverse=True)
    if sessions and not any(s.is_last for s in sessions):
        sessions[0] = sessions[0].model_copy(update={"is_last": True})
    return sessions


def resolve_session_db(
    cwd: Path,
    *,
    db: Path | None = None,
    new: bool = False,
) -> Path:
    """Resolve which SQLite DB path to open given `--db` and `--new` options.

    - `--new`: create a fresh session DB path under `.peanuts/sessions/`
    - `--db <path|name>`: open an explicit path or a matching session name under `.peanuts/sessions/`
    - neither: resume the last-used session DB (or newest existing DB), creating a new one if none exist
    """
    if new and db is not None:
        raise ValueError("Cannot combine --new and --db; choose one.")

    base = cwd.resolve()
    if new:
        return new_session_path(base)

    if db is not None:
        if str(db) == ":memory:":
            return db
        direct = _resolve_against_cwd(base, db)
        if direct.is_file():
            return direct
        if db.parent == Path("."):
            stem = db.stem if db.suffix == ".db" else db.name
            for candidate in (_sessions_dir(base) / f"{stem}.db", _peanuts_dir(base) / f"{stem}.db"):
                if candidate.is_file():
                    return candidate.resolve()
        return direct

    last_path = get_last_session_path(base)
    if last_path is not None:
        return last_path

    existing = list_sessions(base)
    if existing:
        return existing[0].path

    return new_session_path(base)


def find_session_target(cwd: Path, target: str) -> Path:
    """Resolve a user-supplied session selector (1-based index, session name, or file path)."""
    cleaned = target.strip()
    if not cleaned:
        raise FileNotFoundError("Session target must not be empty.")

    sessions = list_sessions(cwd)
    if cleaned.isdigit():
        idx = int(cleaned)
        if 1 <= idx <= len(sessions):
            return sessions[idx - 1].path
        raise FileNotFoundError(f"Session #{idx} not found (available: 1..{len(sessions)}).")

    stem = cleaned[:-3] if cleaned.endswith(".db") else cleaned
    for info in sessions:
        if info.name == stem or info.path.name == cleaned:
            return info.path

    direct = _resolve_against_cwd(cwd, Path(cleaned))
    if direct.is_file():
        return direct

    raise FileNotFoundError(f"Session DB not found: {cleaned}")


def delete_session(cwd: Path, target: str) -> Path:
    """Delete a session DB (and its SQLite WAL/SHM sidecars), updating the last-session pointer."""
    base = cwd.resolve()
    db_path = find_session_target(base, target)
    was_last = get_last_session_path(base) == db_path

    db_path.unlink()
    for suffix in _SIDECAR_SUFFIXES:
        sidecar = db_path.with_name(db_path.name + suffix)
        if sidecar.exists():
            sidecar.unlink()

    if was_last:
        remaining = list_sessions(base)
        if remaining:
            record_last_session(base, remaining[0].path)
        else:
            marker = _last_session_file(base)
            if marker.exists():
                marker.unlink()

    return db_path
