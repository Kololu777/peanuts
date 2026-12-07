"""Root resolution, 4-layer TOML configuration loading, SHA-256 trust store, and binary discovery."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import tempfile
import tomllib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .converters import CONVERTERS
from .models import (
    FAIL_ON_VALUES,
    SEVERITY_VALUES,
    CheckSpec,
    ConfigError,
    ConfigSource,
    FailOn,
    Selection,
    Severity,
    SweeperConfig,
    TaskSpec,
)
from .presets import get_builtin_config, normalize_lang

REPO_CONFIG_NAME = ".peanuts-sweeper.toml"
REPO_CONFIG_NAMES: tuple[str, ...] = ("peanuts-sweeper.toml", ".peanuts-sweeper.toml")
_MAX_TIMEOUT_S = 86400
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_ALLOWED_TOP_KEYS: frozenset[str] = frozenset({"tasks", "checks"})
_ALLOWED_TASK_KEYS: frozenset[str] = frozenset({"checks", "fail_on"})
_ALLOWED_CHECK_KEYS: frozenset[str] = frozenset(
    {
        "tool",
        "langs",
        "cmd",
        "converter",
        "cwd",
        "when_exists",
        "ok_exit_codes",
        "no_input_exit_codes",
        "timeout_s",
        "optional",
        "default_severity",
        "env",
    }
)


def _safe_home() -> Path | None:
    try:
        return Path.home()
    except RuntimeError:
        return None


def get_default_global_config() -> Path | None:
    """Return default global config path lazily without failing if HOME is unset."""
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
    if xdg_cfg:
        return Path(xdg_cfg).expanduser() / "peanuts" / "sweeper.toml"
    home = _safe_home()
    if home is None:
        return None
    return home / ".config" / "peanuts" / "sweeper.toml"


def get_trust_store_path() -> Path:
    """Return path to the SHA-256 repository config trust store."""
    override = os.environ.get("PEANUTS_SWEEPER_STATE_DIR")
    if override:
        return Path(override).expanduser() / "trusted.json"
    xdg_state = os.environ.get("XDG_STATE_HOME")
    if xdg_state:
        return Path(xdg_state).expanduser() / "peanuts-sweeper" / "trusted.json"
    home = _safe_home()
    if home is None:
        raise ConfigError("Cannot determine trust store directory: HOME and XDG_STATE_HOME are unset")
    return home / ".local" / "state" / "peanuts-sweeper" / "trusted.json"


def _read_trust_store(path: Path) -> dict[str, dict[str, str]]:
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Failed to read trust store {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Corrupt trust store {path}: expected JSON object")
    trusted = data.get("trusted", {})
    if not isinstance(trusted, dict):
        raise ConfigError(f"Corrupt trust store {path}: 'trusted' must be an object")
    result: dict[str, dict[str, str]] = {}
    for k, v in trusted.items():
        if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("sha256"), str):
            entry: dict[str, str] = {"sha256": v["sha256"]}
            if isinstance(v.get("trusted_at"), str):
                entry["trusted_at"] = v["trusted_at"]
            result[k] = entry
    return result


def _write_trust_store(path: Path, trusted: dict[str, dict[str, str]]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        payload = json.dumps({"version": 1, "trusted": trusted}, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-trust-", suffix=".json", dir=str(path.parent))
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise ConfigError(f"Failed to write trust store {path}: {exc}") from exc


def _read_regular_file_bytes(path: Path) -> bytes:
    try:
        st = path.stat()
    except OSError as exc:
        raise ConfigError(f"Failed to stat config file {path}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"Config path is not a regular file: {path}")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"Failed to read config file {path}: {exc}") from exc


def compute_sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def is_repo_config_trusted(
    repo_cfg: Path,
    *,
    digest: str | None = None,
    trust_store_path: Path | None = None,
) -> bool:
    """Check whether `repo_cfg`'s SHA-256 matches an entry in the local trust store."""
    store_path = trust_store_path if trust_store_path is not None else get_trust_store_path()
    if not store_path.is_file():
        return False
    trusted = _read_trust_store(store_path)
    key = str(repo_cfg.resolve())
    entry = trusted.get(key)
    if entry is None:
        return False
    expected = entry.get("sha256", "")
    actual = digest if digest is not None else compute_sha256(_read_regular_file_bytes(repo_cfg))
    return hmac.compare_digest(expected, actual)


def find_repo_config(directory: Path) -> Path | None:
    """Locate repository config (`peanuts-sweeper.toml` or `.peanuts-sweeper.toml`) in `directory`."""
    found = [directory / name for name in REPO_CONFIG_NAMES if (directory / name).is_file()]
    if len(found) > 1:
        names = ", ".join(p.name for p in found)
        raise ConfigError(f"Multiple repository configs found in {directory} ({names}); keep only one")
    return found[0] if found else None


def trust_repo_config(
    root: Path,
    *,
    trust_store_path: Path | None = None,
) -> tuple[Path, str]:
    """Validate `<root>/peanuts-sweeper.toml` (or `.peanuts-sweeper.toml`) and record its SHA-256."""
    repo_cfg = find_repo_config(root)
    if repo_cfg is None:
        expected = " or ".join(str(root / name) for name in REPO_CONFIG_NAMES)
        raise ConfigError(f"No repository config found at {expected}")
    raw = _read_regular_file_bytes(repo_cfg)
    data = _parse_toml_bytes(raw, repo_cfg)
    # Validate syntax & schema before trusting so broken configs are rejected early.
    builtin = get_builtin_config()
    tasks = dict(builtin.tasks)
    checks = dict(builtin.checks)
    _apply_layer(tasks, checks, data, source="repo", origin_label=str(repo_cfg), root=root)

    digest = compute_sha256(raw)
    resolved_cfg = repo_cfg.resolve()
    store_path = trust_store_path if trust_store_path is not None else get_trust_store_path()
    trusted = _read_trust_store(store_path)
    trusted[str(resolved_cfg)] = {
        "sha256": digest,
        "trusted_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _write_trust_store(store_path, trusted)
    return resolved_cfg, digest


def untrust_repo_config(
    root: Path,
    *,
    trust_store_path: Path | None = None,
) -> tuple[Path, bool]:
    """Remove `<root>/peanuts-sweeper.toml` / `.peanuts-sweeper.toml` from the trust store if present."""
    existing = find_repo_config(root)
    candidates = (
        [existing.resolve()] if existing is not None else [(root / name).resolve() for name in REPO_CONFIG_NAMES]
    )
    store_path = trust_store_path if trust_store_path is not None else get_trust_store_path()
    if not store_path.is_file():
        return candidates[0], False
    trusted = _read_trust_store(store_path)
    for cfg_path in candidates:
        key = str(cfg_path)
        if key in trusted:
            del trusted[key]
            _write_trust_store(store_path, trusted)
            return cfg_path, True
    return candidates[0], False


def resolve_root(explicit_root: Path | None, cwd: Path | None = None) -> Path:
    """Resolve repository root in a single upward walk: --root > nearest (peanuts-sweeper.toml / .peanuts-sweeper.toml / .git) > cwd."""
    base = (cwd or Path.cwd()).resolve()
    if explicit_root is not None:
        candidate = explicit_root if explicit_root.is_absolute() else (base / explicit_root)
        resolved = candidate.resolve()
        if not resolved.is_dir():
            raise ConfigError(f"--root does not exist or is not a directory: {explicit_root}")
        return resolved

    for parent in (base, *base.parents):
        if any((parent / name).is_file() for name in REPO_CONFIG_NAMES):
            return parent
        if (parent / ".git").exists():
            return parent
    return base


def resolve_check_cwd(root: Path, rel_cwd: str) -> Path:
    """Validate and resolve a check's `cwd` relative to `root`, preventing path traversal."""
    if not isinstance(rel_cwd, str) or not rel_cwd.strip() or "\x00" in rel_cwd:
        raise ConfigError("check.cwd must be a non-empty relative path string without NUL bytes")
    raw_path = Path(rel_cwd)
    if raw_path.is_absolute() or ".." in raw_path.parts:
        raise ConfigError(f"check.cwd must stay inside root (got {rel_cwd!r})")

    root_resolved = root.resolve()
    candidate = (root_resolved / raw_path).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise ConfigError(f"check.cwd escapes repository root via symlink: {rel_cwd!r}")
    return candidate


def _validate_identifier(value: str, kind: str, origin_label: str) -> None:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ConfigError(f"Invalid {kind} {value!r} in {origin_label}; must match {_ID_RE.pattern!r}")


def _validate_when_exists_patterns(patterns: Sequence[str], check_id: str) -> tuple[str, ...]:
    validated: list[str] = []
    for pat in patterns:
        if not isinstance(pat, str) or not pat.strip() or "\x00" in pat:
            raise ConfigError(f"checks.{check_id}.when_exists entries must be non-empty strings without NUL bytes")
        p = Path(pat)
        if p.is_absolute() or ".." in p.parts:
            raise ConfigError(f"checks.{check_id}.when_exists pattern escapes root: {pat!r}")
        validated.append(pat)
    return tuple(validated)


def _parse_toml_bytes(raw: bytes, path: Path) -> dict[str, Any]:
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Invalid TOML in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConfigError(f"Config root must be a TOML table in {path}")
    return parsed


def _read_toml_file(path: Path) -> dict[str, Any]:
    raw = _read_regular_file_bytes(path)
    return _parse_toml_bytes(raw, path)


def _apply_layer(
    tasks: dict[str, TaskSpec],
    checks: dict[str, CheckSpec],
    data: dict[str, Any],
    *,
    source: ConfigSource,
    origin_label: str,
    root: Path,
) -> None:
    unknown_top = set(data.keys()) - _ALLOWED_TOP_KEYS
    if unknown_top:
        raise ConfigError(f"Unknown top-level keys in {origin_label}: {sorted(unknown_top)}")

    raw_checks = data.get("checks", {})
    if not isinstance(raw_checks, dict):
        raise ConfigError(f"[checks] must be a table in {origin_label}")
    for check_id, spec_raw in raw_checks.items():
        _validate_identifier(check_id, "check ID", origin_label)
        if not isinstance(spec_raw, dict):
            raise ConfigError(f"[checks.{check_id}] must be a table in {origin_label}")
        checks[check_id] = _parse_check_spec(check_id, spec_raw, source=source, origin_label=origin_label, root=root)

    raw_tasks = data.get("tasks", {})
    if not isinstance(raw_tasks, dict):
        raise ConfigError(f"[tasks] must be a table in {origin_label}")
    for task_name, task_raw in raw_tasks.items():
        _validate_identifier(task_name, "task name", origin_label)
        if not isinstance(task_raw, dict):
            raise ConfigError(f"[tasks.{task_name}] must be a table in {origin_label}")
        tasks[task_name] = _merge_task_spec(
            task_name,
            task_raw,
            existing=tasks.get(task_name),
            source=source,
            origin_label=origin_label,
        )


def _parse_severity(raw: Any, origin_label: str, field_label: str) -> Severity:
    if raw == "error":
        return "error"
    if raw == "warning":
        return "warning"
    if raw == "info":
        return "info"
    raise ConfigError(f"Invalid {field_label} {raw!r} ({origin_label}); expected one of {sorted(SEVERITY_VALUES)}")


def _parse_check_spec(
    check_id: str,
    raw: dict[str, Any],
    *,
    source: ConfigSource,
    origin_label: str,
    root: Path,
) -> CheckSpec:
    unknown = set(raw.keys()) - _ALLOWED_CHECK_KEYS
    if unknown:
        raise ConfigError(f"Unknown keys in [checks.{check_id}] ({origin_label}): {sorted(unknown)}")

    for req in ("cmd", "converter", "langs"):
        if req not in raw:
            raise ConfigError(f"Missing required key {req!r} in [checks.{check_id}] ({origin_label})")

    tool_raw = raw.get("tool", check_id)
    if not isinstance(tool_raw, str) or not tool_raw.strip() or "\x00" in tool_raw:
        raise ConfigError(f"checks.{check_id}.tool must be a non-empty string ({origin_label})")

    langs_raw = raw["langs"]
    if not isinstance(langs_raw, list) or not all(
        isinstance(x, str) and x.strip() and "\x00" not in x for x in langs_raw
    ):
        raise ConfigError(f"checks.{check_id}.langs must be a list of non-empty strings ({origin_label})")
    langs = tuple(normalize_lang(x) for x in langs_raw)

    cmd_raw = raw["cmd"]
    if (
        not isinstance(cmd_raw, list)
        or not cmd_raw
        or not all(isinstance(x, str) and x != "" and "\x00" not in x for x in cmd_raw)
    ):
        raise ConfigError(
            f"checks.{check_id}.cmd must be a non-empty list of strings without NUL bytes ({origin_label})"
        )
    cmd0 = cmd_raw[0]
    if ("/" in cmd0 or "\\" in cmd0) and not Path(cmd0).is_absolute() and ".." in Path(cmd0).parts:
        raise ConfigError(f"checks.{check_id}.cmd[0] relative executable escapes root: {cmd0!r} ({origin_label})")
    for tok in cmd_raw:
        if tok.startswith("{glob:") and tok.endswith("}"):
            pat = tok[6:-1]
            if not pat.strip() or Path(pat).is_absolute() or ".." in Path(pat).parts:
                raise ConfigError(f"checks.{check_id}.cmd glob pattern escapes root: {tok!r} ({origin_label})")

    converter = raw["converter"]
    if not isinstance(converter, str) or converter not in CONVERTERS:
        raise ConfigError(
            f"Unknown converter {converter!r} in [checks.{check_id}] ({origin_label}). Supported: {sorted(CONVERTERS)}"
        )

    cwd_raw = raw.get("cwd", ".")
    if not isinstance(cwd_raw, str):
        raise ConfigError(f"checks.{check_id}.cwd must be a string ({origin_label})")
    resolve_check_cwd(root, cwd_raw)

    when_raw = raw.get("when_exists", [])
    if not isinstance(when_raw, list):
        raise ConfigError(f"checks.{check_id}.when_exists must be a list of strings ({origin_label})")
    when_exists = _validate_when_exists_patterns(when_raw, check_id)

    ok_codes_raw = raw.get("ok_exit_codes", [0, 1])
    if (
        not isinstance(ok_codes_raw, list)
        or not ok_codes_raw
        or not all(isinstance(c, int) and not isinstance(c, bool) for c in ok_codes_raw)
    ):
        raise ConfigError(f"checks.{check_id}.ok_exit_codes must be a non-empty list of integers ({origin_label})")

    no_input_raw = raw.get("no_input_exit_codes", [])
    if not isinstance(no_input_raw, list) or not all(
        isinstance(c, int) and not isinstance(c, bool) for c in no_input_raw
    ):
        raise ConfigError(f"checks.{check_id}.no_input_exit_codes must be a list of integers ({origin_label})")

    timeout_raw = raw.get("timeout_s", 120)
    if (
        isinstance(timeout_raw, bool)
        or not isinstance(timeout_raw, int)
        or timeout_raw <= 0
        or timeout_raw > _MAX_TIMEOUT_S
    ):
        raise ConfigError(
            f"checks.{check_id}.timeout_s must be an integer between 1 and {_MAX_TIMEOUT_S} ({origin_label})"
        )

    optional_raw = raw.get("optional", False)
    if not isinstance(optional_raw, bool):
        raise ConfigError(f"checks.{check_id}.optional must be a boolean ({origin_label})")

    default_severity: Severity | None = None
    if "default_severity" in raw:
        default_severity = _parse_severity(raw["default_severity"], origin_label, f"checks.{check_id}.default_severity")

    env_raw = raw.get("env", {})
    if not isinstance(env_raw, dict):
        raise ConfigError(f"checks.{check_id}.env must be a table of string values ({origin_label})")
    env_dict: dict[str, str] = {}
    for k, v in env_raw.items():
        if not isinstance(k, str) or not k or "=" in k or "\x00" in k:
            raise ConfigError(f"checks.{check_id}.env contains invalid key {k!r} ({origin_label})")
        if not isinstance(v, str) or "\x00" in v:
            raise ConfigError(f"checks.{check_id}.env[{k!r}] must be a string without NUL bytes ({origin_label})")
        env_dict[k] = v

    return CheckSpec(
        id=check_id,
        tool=tool_raw,
        langs=langs,
        cmd=tuple(cmd_raw),
        converter=converter,
        cwd=cwd_raw,
        when_exists=when_exists,
        ok_exit_codes=tuple(ok_codes_raw),
        no_input_exit_codes=tuple(no_input_raw),
        timeout_s=timeout_raw,
        optional=optional_raw,
        default_severity=default_severity,
        env=env_dict,
        source=source,
    )


def _parse_fail_on(raw: Any, origin_label: str, task_name: str) -> FailOn:
    if raw == "never":
        return "never"
    if raw == "error":
        return "error"
    if raw == "warning":
        return "warning"
    if raw == "info":
        return "info"
    raise ConfigError(
        f"Invalid fail_on {raw!r} in [tasks.{task_name}] ({origin_label}); expected one of {sorted(FAIL_ON_VALUES)}"
    )


def _merge_task_spec(
    task_name: str,
    raw: dict[str, Any],
    *,
    existing: TaskSpec | None,
    source: ConfigSource,
    origin_label: str,
) -> TaskSpec:
    unknown = set(raw.keys()) - _ALLOWED_TASK_KEYS
    if unknown:
        raise ConfigError(f"Unknown keys in [tasks.{task_name}] ({origin_label}): {sorted(unknown)}")

    if "checks" in raw:
        checks_raw = raw["checks"]
        if (
            not isinstance(checks_raw, list)
            or not checks_raw
            or not all(isinstance(x, str) and x.strip() for x in checks_raw)
        ):
            raise ConfigError(f"tasks.{task_name}.checks must be a non-empty list of check IDs ({origin_label})")
        if len(set(checks_raw)) != len(checks_raw):
            raise ConfigError(f"tasks.{task_name}.checks contains duplicate check IDs ({origin_label})")
        checks = tuple(checks_raw)
    elif existing is not None:
        checks = existing.checks
    else:
        raise ConfigError(f"Missing required key 'checks' in new [tasks.{task_name}] ({origin_label})")

    if "fail_on" in raw:
        fail_on = _parse_fail_on(raw["fail_on"], origin_label, task_name)
    elif existing is not None:
        fail_on = existing.fail_on
    else:
        fail_on = "warning"

    return TaskSpec(name=task_name, checks=checks, fail_on=fail_on, source=source)


def load_config(
    root: Path,
    *,
    global_config: Path | None = None,
    explicit_config: Path | None = None,
    no_repo_config: bool = False,
    trust_repo_config: bool = False,
    trust_store_path: Path | None = None,
) -> SweeperConfig:
    """Load and validate 4 config layers: Builtin < Global < Repo (trust-gated) < Explicit (-c)."""
    builtin = get_builtin_config()
    tasks = dict(builtin.tasks)
    checks = dict(builtin.checks)
    sources: list[str] = ["builtin"]

    # Layer 2: Global config (PEANUTS_SWEEPER_CONFIG must exist when explicitly set)
    env_cfg = os.environ.get("PEANUTS_SWEEPER_CONFIG")
    if global_config is not None:
        resolved_global: Path | None = global_config
        global_must_exist = False
    elif env_cfg:
        resolved_global = Path(env_cfg).expanduser()
        global_must_exist = True
    else:
        resolved_global = get_default_global_config()
        global_must_exist = False

    if resolved_global is not None:
        if resolved_global.is_file():
            _apply_layer(
                tasks,
                checks,
                _read_toml_file(resolved_global),
                source="global",
                origin_label=str(resolved_global),
                root=root,
            )
            sources.append(f"global:{resolved_global}")
        elif global_must_exist:
            raise ConfigError(f"PEANUTS_SWEEPER_CONFIG file not found: {resolved_global}")

    # Layer 3: Repo config (<root>/peanuts-sweeper.toml or .peanuts-sweeper.toml), trust-gated via SHA-256
    if not no_repo_config:
        repo_cfg = find_repo_config(root)
        if repo_cfg is not None:
            raw_bytes = _read_regular_file_bytes(repo_cfg)
            digest = compute_sha256(raw_bytes)
            if not trust_repo_config and not is_repo_config_trusted(
                repo_cfg, digest=digest, trust_store_path=trust_store_path
            ):
                raise ConfigError(
                    f"Untrusted repository config {repo_cfg} (sha256:{digest[:12]}). "
                    f"Inspect the file and run `swep trust --root {root}`, pass `--trust-repo-config`, "
                    "or ignore it with `--no-repo-config`."
                )
            _apply_layer(
                tasks,
                checks,
                _parse_toml_bytes(raw_bytes, repo_cfg),
                source="repo",
                origin_label=str(repo_cfg),
                root=root,
            )
            sources.append(f"repo:{repo_cfg}")

    # Layer 4: Explicit CLI config (-c <file>), must exist if provided
    if explicit_config is not None:
        if not explicit_config.is_file():
            raise ConfigError(f"Explicit config file not found: {explicit_config}")
        _apply_layer(
            tasks,
            checks,
            _read_toml_file(explicit_config),
            source="cli",
            origin_label=str(explicit_config),
            root=root,
        )
        sources.append(f"cli:{explicit_config}")

    # Referential integrity validation across final merged layers
    for task_name, task_spec in tasks.items():
        for cid in task_spec.checks:
            if cid not in checks:
                raise ConfigError(f"Task {task_name!r} references undefined check {cid!r}")

    return SweeperConfig(tasks=tasks, checks=checks, sources=tuple(sources))


def normalize_scopes(
    scopes: Sequence[str],
    *,
    root: Path,
    cwd: Path,
    must_exist: bool = True,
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
            raise ConfigError(f"--scope contains NUL byte: {raw!r}")
        p = Path(text)
        candidate = p.resolve() if p.is_absolute() else (cwd_resolved / p).resolve()
        if not candidate.is_relative_to(root_resolved) or (must_exist and not candidate.exists()):
            # Also try relative to root directly (common when invoked from subdir with repo-relative path).
            alt = (root_resolved / p).resolve()
            if alt.is_relative_to(root_resolved) and (not must_exist or alt.exists()):
                candidate = alt
            elif not candidate.is_relative_to(root_resolved):
                raise ConfigError(f"--scope path is outside repository root: {raw!r}")
        if must_exist and not candidate.exists():
            raise ConfigError(f"--scope path does not exist: {raw!r}")
        rel = candidate.relative_to(root_resolved).as_posix()
        if rel and rel != ".":
            normalized.append(rel.rstrip("/"))
    return tuple(dict.fromkeys(normalized))


def select_checks(
    config: SweeperConfig,
    *,
    task: str | None,
    langs: Sequence[str],
    check_ids: Sequence[str],
    scopes: tuple[str, ...],
    fail_on_override: FailOn | None = None,
) -> tuple[Selection, list[CheckSpec]]:
    """Resolve the ordered list of CheckSpec objects for a `swep run` invocation."""
    norm_langs = tuple(dict.fromkeys(normalize_lang(x) for x in langs if x.strip()))
    req_checks = tuple(dict.fromkeys(x.strip() for x in check_ids if x.strip()))
    explicit = bool(norm_langs) or bool(req_checks)

    for cid in req_checks:
        if cid not in config.checks:
            raise ConfigError(f"Unknown check ID: {cid!r}")

    if task is None and not req_checks:
        task = "lint"

    if task is not None:
        if task not in config.tasks:
            raise ConfigError(f"Unknown task: {task!r}. Available: {sorted(config.tasks)}")
        task_spec = config.tasks[task]
        candidate_ids = task_spec.checks
        fail_on: FailOn = fail_on_override if fail_on_override is not None else task_spec.fail_on
        if req_checks:
            task_check_set = set(candidate_ids)
            missing_in_task = [cid for cid in req_checks if cid not in task_check_set]
            if missing_in_task:
                raise ConfigError(
                    f"Check(s) {missing_in_task} are not part of task {task!r} "
                    "(omit the task name to run arbitrary checks directly)"
                )
            allowed = set(req_checks)
            candidate_ids = tuple(cid for cid in candidate_ids if cid in allowed)
    else:
        candidate_ids = req_checks
        fail_on = fail_on_override if fail_on_override is not None else "warning"

    selected_specs: list[CheckSpec] = []
    for cid in candidate_ids:
        spec = config.checks[cid]
        if norm_langs and not (set(spec.langs) & set(norm_langs)):
            continue
        selected_specs.append(spec)

    selection = Selection(
        task=task,
        fail_on=fail_on,
        langs=norm_langs,
        requested_checks=req_checks,
        scopes=scopes,
        selected_checks=tuple(s.id for s in selected_specs),
        explicit=explicit,
    )
    return selection, selected_specs


def resolve_binary(
    bin_name: str,
    *,
    root: Path,
    check_cwd: Path,
    langs: Sequence[str] = (),
    allow_local_bin: bool = True,
    env_path: str | None = None,
) -> tuple[Path | None, str | None]:
    """Resolve executable path without dereferencing symlinks (preserves multi-call argv[0] like cargo/rustup).

    Repo-local `.venv/bin` is only searched for Python checks (`py`), and `node_modules/.bin` only
    for JS/TS checks (`ts`/`js`), and both are disabled when `allow_local_bin=False`.
    """
    if "/" in bin_name or "\\" in bin_name:
        p = Path(bin_name)
        candidate = p if p.is_absolute() else (check_cwd / p)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return Path(os.path.abspath(candidate)), "explicit"
        return None, None

    if allow_local_bin:
        lang_set = set(langs)
        search_candidates: list[tuple[Path, str]] = []
        if "py" in lang_set:
            search_candidates.extend(
                [
                    (check_cwd / ".venv" / "bin" / bin_name, "check_venv"),
                    (check_cwd / "venv" / "bin" / bin_name, "check_venv"),
                    (root / ".venv" / "bin" / bin_name, "root_venv"),
                    (root / "venv" / "bin" / bin_name, "root_venv"),
                ]
            )
        if "ts" in lang_set or "js" in lang_set:
            search_candidates.extend(
                [
                    (check_cwd / "node_modules" / ".bin" / bin_name, "check_node_modules"),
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
