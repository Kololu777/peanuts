"""Shared BYOT configuration primitives: root resolution, trust store, TOML loading, and binary discovery."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from skills._common.report_cache import atomic_write_text

MAX_TIMEOUT_S = 86400
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True, slots=True)
class ConfigLayout:
    """Tool-specific paths and environment variable names for BYOT configuration and trust state."""

    repo_config_names: tuple[str, ...]
    global_config_name: str
    state_dir_env_var: str
    state_app_name: str


def safe_home() -> Path | None:
    """Return `Path.home()` or `None` when HOME cannot be resolved."""
    try:
        return Path.home()
    except RuntimeError:
        return None


def get_default_global_config(layout: ConfigLayout) -> Path | None:
    """Return default global config path lazily without failing if HOME is unset."""
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
    if xdg_cfg:
        return Path(xdg_cfg).expanduser() / "peanuts" / layout.global_config_name
    home = safe_home()
    if home is None:
        return None
    return home / ".config" / "peanuts" / layout.global_config_name


def get_state_dir(layout: ConfigLayout, *, error_cls: type[Exception]) -> Path:
    """Return state directory for trust store and auxiliary state."""
    override = os.environ.get(layout.state_dir_env_var)
    if override:
        return Path(override).expanduser()
    xdg_state = os.environ.get("XDG_STATE_HOME")
    if xdg_state:
        return Path(xdg_state).expanduser() / layout.state_app_name
    home = safe_home()
    if home is None:
        raise error_cls("Cannot determine state directory: HOME and XDG_STATE_HOME are unset")
    return home / ".local" / "state" / layout.state_app_name


def get_trust_store_path(layout: ConfigLayout, *, error_cls: type[Exception]) -> Path:
    """Return path to the SHA-256 repository config trust store."""
    return get_state_dir(layout, error_cls=error_cls) / "trusted.json"


def read_trust_store(path: Path, *, error_cls: type[Exception]) -> dict[str, dict[str, str]]:
    """Read and validate the local SHA-256 trust store JSON file."""
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, RecursionError) as exc:
        raise error_cls(f"Failed to read trust store {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise error_cls(f"Corrupt trust store {path}: expected JSON object")
    trusted = data.get("trusted", {})
    if not isinstance(trusted, dict):
        raise error_cls(f"Corrupt trust store {path}: 'trusted' must be an object")
    result: dict[str, dict[str, str]] = {}
    for k, v in trusted.items():
        if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("sha256"), str):
            entry: dict[str, str] = {"sha256": v["sha256"]}
            if isinstance(v.get("trusted_at"), str):
                entry["trusted_at"] = v["trusted_at"]
            result[k] = entry
    return result


def write_trust_store(
    path: Path,
    trusted: dict[str, dict[str, str]],
    *,
    error_cls: type[Exception],
) -> None:
    """Atomically write the trust store JSON file with 0700 parent dir and 0600 file permissions."""
    payload = json.dumps({"version": 1, "trusted": trusted}, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        atomic_write_text(path, payload, prefix=".tmp-trust-", suffix=".json", dir_mode=0o700)
    except OSError as exc:
        raise error_cls(f"Failed to write trust store {path}: {exc}") from exc


def read_regular_file_bytes(path: Path, *, error_cls: type[Exception]) -> bytes:
    """Read bytes from `path` after verifying it is a regular file."""
    try:
        st = path.stat()
    except OSError as exc:
        raise error_cls(f"Failed to stat config file {path}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise error_cls(f"Config path is not a regular file: {path}")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise error_cls(f"Failed to read config file {path}: {exc}") from exc


def compute_sha256(raw: bytes) -> str:
    """Return hex-encoded SHA-256 digest of `raw`."""
    return hashlib.sha256(raw).hexdigest()


def parse_toml_bytes(raw: bytes, path: Path, *, error_cls: type[Exception]) -> dict[str, Any]:
    """Decode UTF-8 TOML bytes and verify the root is a TOML table."""
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise error_cls(f"Invalid TOML in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise error_cls(f"Config root must be a TOML table in {path}")
    return parsed


def read_toml_file(path: Path, *, error_cls: type[Exception]) -> dict[str, Any]:
    """Read a regular TOML file and parse its root table."""
    raw = read_regular_file_bytes(path, error_cls=error_cls)
    return parse_toml_bytes(raw, path, error_cls=error_cls)


def find_repo_config(directory: Path, layout: ConfigLayout, *, error_cls: type[Exception]) -> Path | None:
    """Locate repository config in `directory`, rejecting ambiguous duplicate filenames."""
    found = [directory / name for name in layout.repo_config_names if (directory / name).is_file()]
    if len(found) > 1:
        names = ", ".join(p.name for p in found)
        raise error_cls(f"Multiple repository configs found in {directory} ({names}); keep only one")
    return found[0] if found else None


def is_repo_config_trusted(
    repo_cfg: Path,
    *,
    layout: ConfigLayout,
    error_cls: type[Exception],
    digest: str | None = None,
    trust_store_path: Path | None = None,
) -> bool:
    """Check whether `repo_cfg`'s SHA-256 matches an entry in the local trust store."""
    store_path = trust_store_path if trust_store_path is not None else get_trust_store_path(layout, error_cls=error_cls)
    if not store_path.is_file():
        return False
    trusted = read_trust_store(store_path, error_cls=error_cls)
    key = str(repo_cfg.resolve())
    entry = trusted.get(key)
    if entry is None:
        return False
    expected = entry.get("sha256", "")
    actual = digest if digest is not None else compute_sha256(read_regular_file_bytes(repo_cfg, error_cls=error_cls))
    return hmac.compare_digest(expected, actual)


def trust_repo_config(
    root: Path,
    *,
    layout: ConfigLayout,
    validate_fn: Callable[[dict[str, Any], Path], None],
    error_cls: type[Exception],
    trust_store_path: Path | None = None,
) -> tuple[Path, str]:
    """Validate repository config under `root` and record its SHA-256 in the trust store."""
    repo_cfg = find_repo_config(root, layout, error_cls=error_cls)
    if repo_cfg is None:
        expected = " or ".join(str(root / name) for name in layout.repo_config_names)
        raise error_cls(f"No repository config found at {expected}")
    raw = read_regular_file_bytes(repo_cfg, error_cls=error_cls)
    data = parse_toml_bytes(raw, repo_cfg, error_cls=error_cls)
    validate_fn(data, repo_cfg)

    digest = compute_sha256(raw)
    resolved_cfg = repo_cfg.resolve()
    store_path = trust_store_path if trust_store_path is not None else get_trust_store_path(layout, error_cls=error_cls)
    trusted = read_trust_store(store_path, error_cls=error_cls)
    trusted[str(resolved_cfg)] = {
        "sha256": digest,
        "trusted_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    write_trust_store(store_path, trusted, error_cls=error_cls)
    return resolved_cfg, digest


def untrust_repo_config(
    root: Path,
    *,
    layout: ConfigLayout,
    error_cls: type[Exception],
    trust_store_path: Path | None = None,
) -> tuple[Path, bool]:
    """Remove repository config under `root` from the local trust store if present."""
    existing = find_repo_config(root, layout, error_cls=error_cls)
    candidates = (
        [existing.resolve()] if existing is not None else [(root / name).resolve() for name in layout.repo_config_names]
    )
    store_path = trust_store_path if trust_store_path is not None else get_trust_store_path(layout, error_cls=error_cls)
    if not store_path.is_file():
        return candidates[0], False
    trusted = read_trust_store(store_path, error_cls=error_cls)
    for cfg_path in candidates:
        key = str(cfg_path)
        if key in trusted:
            del trusted[key]
            write_trust_store(store_path, trusted, error_cls=error_cls)
            return cfg_path, True
    return candidates[0], False


def resolve_root(
    explicit_root: Path | None,
    *,
    layout: ConfigLayout,
    error_cls: type[Exception],
    cwd: Path | None = None,
) -> Path:
    """Resolve repository root in a single upward walk: --root > nearest (repo config / .git) > cwd."""
    base = (cwd or Path.cwd()).resolve()
    if explicit_root is not None:
        candidate = explicit_root if explicit_root.is_absolute() else (base / explicit_root)
        resolved = candidate.resolve()
        if not resolved.is_dir():
            raise error_cls(f"--root does not exist or is not a directory: {explicit_root}")
        return resolved

    for parent in (base, *base.parents):
        if any((parent / name).is_file() for name in layout.repo_config_names):
            return parent
        if (parent / ".git").exists():
            return parent
    return base


def resolve_scoped_cwd(
    root: Path,
    rel_cwd: str,
    *,
    field_label: str = "cwd",
    error_cls: type[Exception],
) -> Path:
    """Validate and resolve a relative `cwd` inside `root`, preventing path or symlink traversal."""
    if not isinstance(rel_cwd, str) or not rel_cwd.strip() or "\x00" in rel_cwd:
        raise error_cls(f"{field_label} must be a non-empty relative path string without NUL bytes")
    raw_path = Path(rel_cwd)
    if raw_path.is_absolute() or ".." in raw_path.parts:
        raise error_cls(f"{field_label} must stay inside root (got {rel_cwd!r})")

    root_resolved = root.resolve()
    candidate = (root_resolved / raw_path).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise error_cls(f"{field_label} escapes repository root via symlink: {rel_cwd!r}")
    return candidate


def validate_identifier(value: str, kind: str, origin_label: str, *, error_cls: type[Exception]) -> None:
    """Validate task/check/suite/baseline identifier against safe identifier regex."""
    if not isinstance(value, str) or not ID_RE.match(value):
        raise error_cls(f"Invalid {kind} {value!r} in {origin_label}; must match {ID_RE.pattern!r}")


def validate_when_exists_patterns(
    patterns: Any,
    *,
    label: str,
    origin_label: str,
    error_cls: type[Exception],
) -> tuple[str, ...]:
    """Validate `when_exists` relative glob patterns, rejecting escapes and NUL bytes."""
    if not isinstance(patterns, list):
        raise error_cls(f"{label} must be a list of strings ({origin_label})")
    validated: list[str] = []
    for pat in patterns:
        if not isinstance(pat, str) or not pat.strip() or "\x00" in pat:
            raise error_cls(f"{label} entries must be non-empty strings without NUL bytes")
        p = Path(pat)
        if p.is_absolute() or ".." in p.parts:
            raise error_cls(f"{label} pattern escapes root: {pat!r}")
        validated.append(pat)
    return tuple(validated)


def parse_int_list(
    raw: Any,
    label: str,
    origin_label: str,
    *,
    non_empty: bool,
    error_cls: type[Exception],
) -> tuple[int, ...]:
    """Validate a TOML integer list (excluding booleans)."""
    if not isinstance(raw, list) or (non_empty and not raw):
        req = "non-empty list" if non_empty else "list"
        raise error_cls(f"{label} must be a {req} of integers ({origin_label})")
    out: list[int] = []
    for c in raw:
        if isinstance(c, bool) or not isinstance(c, int):
            req = "non-empty list" if non_empty else "list"
            raise error_cls(f"{label} must be a {req} of integers ({origin_label})")
        out.append(c)
    return tuple(out)


def parse_env_table(
    raw: Any,
    label: str,
    origin_label: str,
    *,
    error_cls: type[Exception],
) -> dict[str, str]:
    """Validate an environment override TOML table mapping non-empty keys without `=`/NUL to strings."""
    if not isinstance(raw, dict):
        raise error_cls(f"{label} must be a table of string values ({origin_label})")
    env_dict: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k or "=" in k or "\x00" in k:
            raise error_cls(f"{label} contains invalid key {k!r} ({origin_label})")
        if not isinstance(v, str) or "\x00" in v:
            raise error_cls(f"{label}[{k!r}] must be a string without NUL bytes ({origin_label})")
        env_dict[k] = v
    return env_dict


def parse_timeout_s(
    raw: Any,
    label: str,
    origin_label: str,
    *,
    error_cls: type[Exception],
    max_timeout_s: int = MAX_TIMEOUT_S,
) -> int:
    """Validate `timeout_s` as a bounded positive integer."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0 or raw > max_timeout_s:
        raise error_cls(f"{label} must be an integer between 1 and {max_timeout_s} ({origin_label})")
    return raw


def normalize_scopes(
    scopes: Sequence[str],
    *,
    root: Path,
    cwd: Path,
    must_exist: bool = True,
    error_cls: type[Exception],
) -> tuple[str, ...]:
    """Normalize CLI `--scope` paths to clean POSIX prefixes relative to `root`."""
    root_resolved = root.resolve()
    cwd_resolved = cwd.resolve()
    normalized: list[str] = []
    for raw in scopes:
        text = raw.strip()
        if not text:
            continue
        if "\x00" in text:
            raise error_cls(f"--scope contains NUL byte: {raw!r}")
        p = Path(text)
        candidate = p.resolve() if p.is_absolute() else (cwd_resolved / p).resolve()
        if not candidate.is_relative_to(root_resolved):
            alt = (root_resolved / p).resolve()
            if alt.is_relative_to(root_resolved):
                candidate = alt
            else:
                raise error_cls(f"--scope path is outside repository root: {raw!r}")
        elif not p.is_absolute() and not candidate.exists():
            alt = (root_resolved / p).resolve()
            if alt.is_relative_to(root_resolved) and alt.exists():
                candidate = alt
        if must_exist and not candidate.exists():
            raise error_cls(f"--scope path does not exist: {raw!r}")
        rel = candidate.relative_to(root_resolved).as_posix()
        if rel and rel != ".":
            normalized.append(rel.rstrip("/"))
    return tuple(dict.fromkeys(normalized))


def resolve_binary(
    bin_name: str,
    *,
    root: Path,
    scoped_cwd: Path,
    langs: Sequence[str] = (),
    allow_local_bin: bool = True,
    env_path: str | None = None,
    local_scope_prefix: Literal["check", "suite"] = "check",
) -> tuple[Path | None, str | None]:
    """Resolve executable path without dereferencing symlinks, restricting repo-local lookup by ecosystem."""
    if "/" in bin_name or "\\" in bin_name:
        p = Path(bin_name)
        if not p.is_absolute():
            if not allow_local_bin:
                return None, None
            candidate = scoped_cwd / p
            try:
                if not candidate.resolve().is_relative_to(root.resolve()):
                    return None, None
            except OSError:
                return None, None
        else:
            candidate = p
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return Path(os.path.abspath(candidate)), "explicit"
        return None, None

    if allow_local_bin:
        lang_set = set(langs)
        search_candidates: list[tuple[Path, str]] = []
        if "py" in lang_set:
            search_candidates.extend(
                [
                    (scoped_cwd / ".venv" / "bin" / bin_name, f"{local_scope_prefix}_venv"),
                    (scoped_cwd / "venv" / "bin" / bin_name, f"{local_scope_prefix}_venv"),
                    (root / ".venv" / "bin" / bin_name, "root_venv"),
                    (root / "venv" / "bin" / bin_name, "root_venv"),
                ]
            )
        if "ts" in lang_set or "js" in lang_set:
            search_candidates.extend(
                [
                    (scoped_cwd / "node_modules" / ".bin" / bin_name, f"{local_scope_prefix}_node_modules"),
                    (root / "node_modules" / ".bin" / bin_name, "root_node_modules"),
                ]
            )

        seen: set[str] = set()
        for candidate, source in search_candidates:
            abs_str = os.path.abspath(candidate)
            if abs_str in seen:
                continue
            seen.add(abs_str)
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return Path(abs_str), source

    found = shutil.which(bin_name, path=env_path)
    if found:
        return Path(os.path.abspath(found)), "path"
    return None, None
