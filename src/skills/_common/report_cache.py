"""Atomic report cache I/O, JSON report parsing, and shared doctor JSON rendering (stdlib only)."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol


class RootedReport(Protocol):
    """Protocol for parsed report objects carrying a repository `root` string."""

    @property
    def root(self) -> str: ...


class DoctorEntryLike(Protocol):
    """Protocol for doctor diagnostic entries rendered into JSON summary payloads."""

    @property
    def status(self) -> str: ...

    def to_dict(self) -> dict[str, Any]: ...


def get_cache_dir(*, env_var: str, app_name: str, error_cls: type[Exception]) -> Path:
    """Resolve cache directory from tool override, XDG_CACHE_HOME, or ~/.cache."""
    override = os.environ.get(env_var)
    if override:
        return Path(override).expanduser()
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        return Path(xdg_cache).expanduser() / app_name
    try:
        home = Path.home()
    except RuntimeError as exc:
        raise error_cls("Cannot determine cache directory: HOME and XDG_CACHE_HOME are unset") from exc
    return home / ".cache" / app_name


def repo_cache_filename(root: Path, slot: str = "latest") -> str:
    """Return deterministic SHA-256 prefix filename for repo-isolated report cache entries."""
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return f"{digest}.json" if slot == "latest" else f"{digest}-{slot}.json"


def atomic_write_text(
    target: Path,
    content: str,
    *,
    prefix: str = ".tmp-",
    suffix: str = ".json",
    dir_mode: int | None = None,
) -> None:
    """Atomically write UTF-8 text to `target` with 0600 permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if dir_mode is not None:
        try:
            os.chmod(target.parent, dir_mode)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=str(target.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_cache_payload(
    payload: str,
    *,
    root: Path,
    cache_dir: Path,
    extra_slots: Sequence[str] = (),
    tool_label: str,
) -> Path | None:
    """Atomically persist a serialized report payload to repo-scoped, optional slot, and latest caches."""
    try:
        repo_target = cache_dir / "reports" / repo_cache_filename(root)
        atomic_write_text(repo_target, payload)
        for slot in extra_slots:
            slot_target = cache_dir / "reports" / repo_cache_filename(root, slot=slot)
            atomic_write_text(slot_target, payload)
        atomic_write_text(cache_dir / "latest.json", payload)
        return repo_target
    except Exception as exc:
        print(f"{tool_label}: warning: failed to write cache: {exc}", file=sys.stderr)
        return None


def parse_report_json[T](
    raw: str,
    source_label: str,
    *,
    from_dict: Callable[[Any], T],
    error_cls: type[Exception],
) -> T:
    """Parse JSON report text safely and validate via `from_dict`, raising `error_cls` on invalid input."""
    if not raw.strip():
        raise error_cls(f"Empty JSON input from {source_label}")
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise error_cls(f"Invalid JSON from {source_label}: {exc}") from exc
    return from_dict(data)


def load_cache_report[T: RootedReport](
    *,
    cache_dir: Path,
    root: Path | None = None,
    slot: str = "latest",
    allow_latest_fallback: bool = False,
    from_dict: Callable[[Any], T],
    error_cls: type[Exception],
    no_repo_cache_msg: str,
    no_cache_msg: str,
) -> T:
    """Load cached report for `root`, refusing cross-repo fallback unless `allow_latest_fallback=True`."""
    if root is not None:
        repo_path = cache_dir / "reports" / repo_cache_filename(root, slot=slot)
        if repo_path.is_file():
            try:
                raw = repo_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise error_cls(f"Failed to read cached report {repo_path}: {exc}") from exc
            report = parse_report_json(raw, str(repo_path), from_dict=from_dict, error_cls=error_cls)
            if Path(report.root).resolve() == root.resolve():
                return report
        if not allow_latest_fallback:
            raise error_cls(no_repo_cache_msg)

    latest_path = cache_dir / "latest.json"
    if latest_path.is_file():
        try:
            raw = latest_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise error_cls(f"Failed to read cached report {latest_path}: {exc}") from exc
        return parse_report_json(raw, str(latest_path), from_dict=from_dict, error_cls=error_cls)

    raise error_cls(no_cache_msg)


def render_doctor_json(entries: Sequence[DoctorEntryLike]) -> str:
    """Render doctor diagnostic entries and status counts as formatted JSON."""
    payload = {
        "entries": [e.to_dict() for e in entries],
        "summary": {
            "total": len(entries),
            "ready": sum(1 for e in entries if e.status == "ready"),
            "missing_required": sum(1 for e in entries if e.status == "missing_required"),
            "missing_optional": sum(1 for e in entries if e.status == "missing_optional"),
            "inactive": sum(1 for e in entries if e.status == "inactive"),
            "invalid_cwd": sum(1 for e in entries if e.status == "invalid_cwd"),
        },
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
