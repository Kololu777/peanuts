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

from .converters import COVERAGE_CONVERTERS, TEST_CONVERTERS
from .models import (
    SUITE_KIND_VALUES,
    ConfigError,
    ConfigSource,
    Selection,
    SuiteKind,
    SuiteSpec,
    TaskSpec,
    TesterConfig,
)
from .presets import get_builtin_config, normalize_lang

REPO_CONFIG_NAME = ".peanuts-tester.toml"
REPO_CONFIG_NAMES: tuple[str, ...] = ("peanuts-tester.toml", ".peanuts-tester.toml")
_MAX_TIMEOUT_S = 86400
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_ALLOWED_TOP_KEYS: frozenset[str] = frozenset({"tasks", "suites"})
_ALLOWED_TASK_KEYS: frozenset[str] = frozenset({"suites", "fail_under", "diff_fail_under", "allow_no_tests"})
_ALLOWED_SUITE_KEYS: frozenset[str] = frozenset(
    {
        "tool",
        "kind",
        "langs",
        "cmd",
        "test_converter",
        "coverage_converter",
        "cwd",
        "when_exists",
        "ok_exit_codes",
        "no_tests_exit_codes",
        "collection_error_exit_codes",
        "timeout_s",
        "optional",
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
        return Path(xdg_cfg).expanduser() / "peanuts" / "tester.toml"
    home = _safe_home()
    if home is None:
        return None
    return home / ".config" / "peanuts" / "tester.toml"


def get_state_dir() -> Path:
    """Return state directory for trust store and coverage baselines."""
    override = os.environ.get("PEANUTS_TESTER_STATE_DIR")
    if override:
        return Path(override).expanduser()
    xdg_state = os.environ.get("XDG_STATE_HOME")
    if xdg_state:
        return Path(xdg_state).expanduser() / "peanuts-tester"
    home = _safe_home()
    if home is None:
        raise ConfigError("Cannot determine state directory: HOME and XDG_STATE_HOME are unset")
    return home / ".local" / "state" / "peanuts-tester"


def get_trust_store_path() -> Path:
    """Return path to the SHA-256 repository config trust store."""
    return get_state_dir() / "trusted.json"


def _read_trust_store(path: Path) -> dict[str, dict[str, str]]:
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, RecursionError) as exc:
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


def find_repo_config(directory: Path) -> Path | None:
    """Locate repository config (`peanuts-tester.toml` or `.peanuts-tester.toml`) in `directory`."""
    found = [directory / name for name in REPO_CONFIG_NAMES if (directory / name).is_file()]
    if len(found) > 1:
        names = ", ".join(p.name for p in found)
        raise ConfigError(f"Multiple repository configs found in {directory} ({names}); keep only one")
    return found[0] if found else None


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


def trust_repo_config(
    root: Path,
    *,
    trust_store_path: Path | None = None,
) -> tuple[Path, str]:
    """Validate `<root>/peanuts-tester.toml` (or `.peanuts-tester.toml`) and record its SHA-256."""
    repo_cfg = find_repo_config(root)
    if repo_cfg is None:
        expected = " or ".join(str(root / name) for name in REPO_CONFIG_NAMES)
        raise ConfigError(f"No repository config found at {expected}")
    raw = _read_regular_file_bytes(repo_cfg)
    data = _parse_toml_bytes(raw, repo_cfg)
    builtin = get_builtin_config()
    tasks = dict(builtin.tasks)
    suites = dict(builtin.suites)
    _apply_layer(tasks, suites, data, source="repo", origin_label=str(repo_cfg), root=root)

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
    """Remove `<root>/peanuts-tester.toml` / `.peanuts-tester.toml` from the trust store if present."""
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
    """Resolve repository root in a single upward walk: --root > nearest (repo config / .git) > cwd."""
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


def resolve_suite_cwd(root: Path, rel_cwd: str) -> Path:
    """Validate and resolve a suite's `cwd` relative to `root`, preventing path or symlink traversal."""
    if not isinstance(rel_cwd, str) or not rel_cwd.strip() or "\x00" in rel_cwd:
        raise ConfigError("suite.cwd must be a non-empty relative path string without NUL bytes")
    raw_path = Path(rel_cwd)
    if raw_path.is_absolute() or ".." in raw_path.parts:
        raise ConfigError(f"suite.cwd must stay inside root (got {rel_cwd!r})")

    root_resolved = root.resolve()
    candidate = (root_resolved / raw_path).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise ConfigError(f"suite.cwd escapes repository root via symlink: {rel_cwd!r}")
    return candidate


def validate_identifier(value: str, kind: str, origin_label: str) -> None:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ConfigError(f"Invalid {kind} {value!r} in {origin_label}; must match {_ID_RE.pattern!r}")


def _validate_when_exists_patterns(patterns: Sequence[str], suite_id: str) -> tuple[str, ...]:
    validated: list[str] = []
    for pat in patterns:
        if not isinstance(pat, str) or not pat.strip() or "\x00" in pat:
            raise ConfigError(f"suites.{suite_id}.when_exists entries must be non-empty strings without NUL bytes")
        p = Path(pat)
        if p.is_absolute() or ".." in p.parts:
            raise ConfigError(f"suites.{suite_id}.when_exists pattern escapes root: {pat!r}")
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


def validate_percentage(raw: Any, label: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigError(f"{label} must be a number between 0 and 100")
    val = float(raw)
    if val < 0.0 or val > 100.0:
        raise ConfigError(f"{label} must be between 0.0 and 100.0 (got {val})")
    return val


def _apply_layer(
    tasks: dict[str, TaskSpec],
    suites: dict[str, SuiteSpec],
    data: dict[str, Any],
    *,
    source: ConfigSource,
    origin_label: str,
    root: Path,
) -> None:
    unknown_top = set(data.keys()) - _ALLOWED_TOP_KEYS
    if unknown_top:
        raise ConfigError(f"Unknown top-level keys in {origin_label}: {sorted(unknown_top)}")

    raw_suites = data.get("suites", {})
    if not isinstance(raw_suites, dict):
        raise ConfigError(f"[suites] must be a table in {origin_label}")
    for suite_id, spec_raw in raw_suites.items():
        validate_identifier(suite_id, "suite ID", origin_label)
        if not isinstance(spec_raw, dict):
            raise ConfigError(f"[suites.{suite_id}] must be a table in {origin_label}")
        suites[suite_id] = _parse_suite_spec(suite_id, spec_raw, source=source, origin_label=origin_label, root=root)

    raw_tasks = data.get("tasks", {})
    if not isinstance(raw_tasks, dict):
        raise ConfigError(f"[tasks] must be a table in {origin_label}")
    for task_name, task_raw in raw_tasks.items():
        validate_identifier(task_name, "task name", origin_label)
        if not isinstance(task_raw, dict):
            raise ConfigError(f"[tasks.{task_name}] must be a table in {origin_label}")
        tasks[task_name] = _merge_task_spec(
            task_name,
            task_raw,
            existing=tasks.get(task_name),
            source=source,
            origin_label=origin_label,
        )


def _parse_suite_spec(
    suite_id: str,
    raw: dict[str, Any],
    *,
    source: ConfigSource,
    origin_label: str,
    root: Path,
) -> SuiteSpec:
    unknown = set(raw.keys()) - _ALLOWED_SUITE_KEYS
    if unknown:
        raise ConfigError(f"Unknown keys in [suites.{suite_id}] ({origin_label}): {sorted(unknown)}")

    for req in ("cmd", "langs"):
        if req not in raw:
            raise ConfigError(f"Missing required key {req!r} in [suites.{suite_id}] ({origin_label})")

    tool_raw = raw.get("tool", suite_id)
    if not isinstance(tool_raw, str) or not tool_raw.strip() or "\x00" in tool_raw:
        raise ConfigError(f"suites.{suite_id}.tool must be a non-empty string ({origin_label})")

    kind_raw = raw.get("kind", "test")
    if not isinstance(kind_raw, str) or kind_raw not in SUITE_KIND_VALUES:
        raise ConfigError(f"suites.{suite_id}.kind must be one of {sorted(SUITE_KIND_VALUES)} ({origin_label})")
    typed_kind: SuiteKind = "coverage" if kind_raw == "coverage" else ("both" if kind_raw == "both" else "test")

    langs_raw = raw["langs"]
    if (
        not isinstance(langs_raw, list)
        or not langs_raw
        or not all(isinstance(x, str) and x.strip() and "\x00" not in x for x in langs_raw)
    ):
        raise ConfigError(f"suites.{suite_id}.langs must be a non-empty list of strings ({origin_label})")
    langs = tuple(normalize_lang(x) for x in langs_raw)

    cmd_raw = raw["cmd"]
    if (
        not isinstance(cmd_raw, list)
        or not cmd_raw
        or not all(isinstance(x, str) and x != "" and "\x00" not in x for x in cmd_raw)
    ):
        raise ConfigError(f"suites.{suite_id}.cmd must be a non-empty list of strings ({origin_label})")
    cmd0 = cmd_raw[0]
    if ("/" in cmd0 or "\\" in cmd0) and not Path(cmd0).is_absolute() and ".." in Path(cmd0).parts:
        raise ConfigError(f"suites.{suite_id}.cmd[0] relative executable escapes root: {cmd0!r} ({origin_label})")

    test_conv = raw.get("test_converter")
    if test_conv is not None:
        if not isinstance(test_conv, str) or test_conv not in TEST_CONVERTERS:
            raise ConfigError(
                f"Unknown test_converter {test_conv!r} in [suites.{suite_id}] ({origin_label}). "
                f"Supported: {sorted(TEST_CONVERTERS)}"
            )

    cov_conv = raw.get("coverage_converter")
    if cov_conv is not None:
        if not isinstance(cov_conv, str) or cov_conv not in COVERAGE_CONVERTERS:
            raise ConfigError(
                f"Unknown coverage_converter {cov_conv!r} in [suites.{suite_id}] ({origin_label}). "
                f"Supported: {sorted(COVERAGE_CONVERTERS)}"
            )

    if test_conv is None and cov_conv is None:
        raise ConfigError(
            f"[suites.{suite_id}] must specify at least one of 'test_converter' or 'coverage_converter' ({origin_label})"
        )

    cwd_raw = raw.get("cwd", ".")
    if not isinstance(cwd_raw, str):
        raise ConfigError(f"suites.{suite_id}.cwd must be a string ({origin_label})")
    resolve_suite_cwd(root, cwd_raw)

    when_raw = raw.get("when_exists", [])
    if not isinstance(when_raw, list):
        raise ConfigError(f"suites.{suite_id}.when_exists must be a list of strings ({origin_label})")
    when_exists = _validate_when_exists_patterns(when_raw, suite_id)

    ok_codes = _parse_int_list(
        raw.get("ok_exit_codes", [0, 1]), f"suites.{suite_id}.ok_exit_codes", origin_label, non_empty=True
    )
    no_tests_codes = _parse_int_list(
        raw.get("no_tests_exit_codes", []), f"suites.{suite_id}.no_tests_exit_codes", origin_label, non_empty=False
    )
    coll_err_codes = _parse_int_list(
        raw.get("collection_error_exit_codes", []),
        f"suites.{suite_id}.collection_error_exit_codes",
        origin_label,
        non_empty=False,
    )

    timeout_raw = raw.get("timeout_s", 300)
    if (
        isinstance(timeout_raw, bool)
        or not isinstance(timeout_raw, int)
        or timeout_raw <= 0
        or timeout_raw > _MAX_TIMEOUT_S
    ):
        raise ConfigError(
            f"suites.{suite_id}.timeout_s must be an integer between 1 and {_MAX_TIMEOUT_S} ({origin_label})"
        )

    optional_raw = raw.get("optional", False)
    if not isinstance(optional_raw, bool):
        raise ConfigError(f"suites.{suite_id}.optional must be a boolean ({origin_label})")

    env_raw = raw.get("env", {})
    if not isinstance(env_raw, dict):
        raise ConfigError(f"suites.{suite_id}.env must be a table of string values ({origin_label})")
    env_dict: dict[str, str] = {}
    for k, v in env_raw.items():
        if not isinstance(k, str) or not k or "=" in k or "\x00" in k:
            raise ConfigError(f"suites.{suite_id}.env contains invalid key {k!r} ({origin_label})")
        if not isinstance(v, str) or "\x00" in v:
            raise ConfigError(f"suites.{suite_id}.env[{k!r}] must be a string without NUL bytes ({origin_label})")
        env_dict[k] = v

    return SuiteSpec(
        id=suite_id,
        tool=tool_raw,
        kind=typed_kind,
        langs=langs,
        cmd=tuple(cmd_raw),
        test_converter=test_conv,
        coverage_converter=cov_conv,
        cwd=cwd_raw,
        when_exists=when_exists,
        ok_exit_codes=ok_codes,
        no_tests_exit_codes=no_tests_codes,
        collection_error_exit_codes=coll_err_codes,
        timeout_s=timeout_raw,
        optional=optional_raw,
        env=env_dict,
        source=source,
    )


def _parse_int_list(raw: Any, label: str, origin_label: str, *, non_empty: bool) -> tuple[int, ...]:
    if not isinstance(raw, list) or (non_empty and not raw):
        req = "non-empty list" if non_empty else "list"
        raise ConfigError(f"{label} must be a {req} of integers ({origin_label})")
    out: list[int] = []
    for c in raw:
        if isinstance(c, bool) or not isinstance(c, int):
            req = "non-empty list" if non_empty else "list"
            raise ConfigError(f"{label} must be a {req} of integers ({origin_label})")
        out.append(c)
    return tuple(out)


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

    if "suites" in raw:
        suites_raw = raw["suites"]
        if (
            not isinstance(suites_raw, list)
            or not suites_raw
            or not all(isinstance(x, str) and x.strip() for x in suites_raw)
        ):
            raise ConfigError(f"tasks.{task_name}.suites must be a non-empty list of suite IDs ({origin_label})")
        if len(set(suites_raw)) != len(suites_raw):
            raise ConfigError(f"tasks.{task_name}.suites contains duplicate suite IDs ({origin_label})")
        suites = tuple(suites_raw)
    elif existing is not None:
        suites = existing.suites
    else:
        raise ConfigError(f"Missing required key 'suites' in new [tasks.{task_name}] ({origin_label})")

    if "fail_under" in raw:
        fail_under: float | None = validate_percentage(raw["fail_under"], f"tasks.{task_name}.fail_under")
    elif existing is not None:
        fail_under = existing.fail_under
    else:
        fail_under = None

    if "diff_fail_under" in raw:
        diff_fail_under: float | None = validate_percentage(
            raw["diff_fail_under"], f"tasks.{task_name}.diff_fail_under"
        )
    elif existing is not None:
        diff_fail_under = existing.diff_fail_under
    else:
        diff_fail_under = None

    if "allow_no_tests" in raw:
        if not isinstance(raw["allow_no_tests"], bool):
            raise ConfigError(f"tasks.{task_name}.allow_no_tests must be a boolean ({origin_label})")
        allow_no_tests = raw["allow_no_tests"]
    elif existing is not None:
        allow_no_tests = existing.allow_no_tests
    else:
        allow_no_tests = False

    return TaskSpec(
        name=task_name,
        suites=suites,
        fail_under=fail_under,
        diff_fail_under=diff_fail_under,
        allow_no_tests=allow_no_tests,
        source=source,
    )


def load_config(
    root: Path,
    *,
    global_config: Path | None = None,
    explicit_config: Path | None = None,
    no_repo_config: bool = False,
    trust_repo_config: bool = False,
    trust_store_path: Path | None = None,
) -> TesterConfig:
    """Load and validate config layers: Builtin < Global < Repo (SHA-256 trust-gated) < Explicit (-c)."""
    builtin = get_builtin_config()
    tasks = dict(builtin.tasks)
    suites = dict(builtin.suites)
    sources: list[str] = ["builtin"]

    # Layer 2: Global config
    env_cfg = os.environ.get("PEANUTS_TESTER_CONFIG")
    if global_config is not None:
        resolved_global: Path | None = global_config
        global_required = False
    elif env_cfg:
        resolved_global = Path(env_cfg).expanduser()
        global_required = True
    else:
        resolved_global = get_default_global_config()
        global_required = False

    if resolved_global is not None:
        if resolved_global.is_file():
            _apply_layer(
                tasks,
                suites,
                _read_toml_file(resolved_global),
                source="global",
                origin_label=str(resolved_global),
                root=root,
            )
            sources.append(f"global:{resolved_global}")
        elif global_required:
            raise ConfigError(f"PEANUTS_TESTER_CONFIG file not found: {resolved_global}")

    # Layer 3: Repo config (<root>/peanuts-tester.toml or .peanuts-tester.toml), SHA-256 trust-gated
    if not no_repo_config:
        repo_cfg = find_repo_config(root)
        if repo_cfg is not None:
            raw_bytes = _read_regular_file_bytes(repo_cfg)
            digest = compute_sha256(raw_bytes)
            if not trust_repo_config and not is_repo_config_trusted(
                repo_cfg,
                digest=digest,
                trust_store_path=trust_store_path,
            ):
                raise ConfigError(
                    f"Untrusted repository config {repo_cfg} (sha256:{digest[:12]}...). "
                    "Inspect the file and run `pter trust`, pass `--trust-repo-config`, or pass `--no-repo-config`."
                )
            _apply_layer(
                tasks,
                suites,
                _parse_toml_bytes(raw_bytes, repo_cfg),
                source="repo",
                origin_label=str(repo_cfg),
                root=root,
            )
            sources.append(f"repo:{repo_cfg}")

    # Layer 4: Explicit CLI config (-c <file>)
    if explicit_config is not None:
        if not explicit_config.is_file():
            raise ConfigError(f"Explicit config file not found: {explicit_config}")
        _apply_layer(
            tasks,
            suites,
            _read_toml_file(explicit_config),
            source="cli",
            origin_label=str(explicit_config),
            root=root,
        )
        sources.append(f"cli:{explicit_config}")

    for task_name, task_spec in tasks.items():
        for sid in task_spec.suites:
            if sid not in suites:
                raise ConfigError(f"Task {task_name!r} references undefined suite {sid!r}")

    return TesterConfig(tasks=tasks, suites=suites, sources=tuple(sources))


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
        if not candidate.is_relative_to(root_resolved):
            alt = (root_resolved / p).resolve()
            if alt.is_relative_to(root_resolved):
                candidate = alt
            else:
                raise ConfigError(f"--scope path is outside repository root: {raw!r}")
        elif not p.is_absolute() and not candidate.exists():
            alt = (root_resolved / p).resolve()
            if alt.is_relative_to(root_resolved) and alt.exists():
                candidate = alt
        if must_exist and not candidate.exists():
            raise ConfigError(f"--scope path does not exist: {raw!r}")
        rel = candidate.relative_to(root_resolved).as_posix()
        if rel and rel != ".":
            normalized.append(rel.rstrip("/"))
    return tuple(dict.fromkeys(normalized))


def select_suites(
    config: TesterConfig,
    *,
    task: str | None,
    langs: Sequence[str],
    suite_ids: Sequence[str],
    scopes: tuple[str, ...],
    extra_args: Sequence[str] = (),
    diff_base: str | None = None,
    baseline_name: str | None = None,
    fail_under_override: float | None = None,
    diff_fail_under_override: float | None = None,
    allow_no_tests_override: bool | None = None,
) -> tuple[Selection, list[SuiteSpec]]:
    """Resolve the ordered list of SuiteSpec objects for a `pter run` invocation."""
    norm_langs = tuple(dict.fromkeys(normalize_lang(x) for x in langs if x.strip()))
    req_suites = tuple(dict.fromkeys(x.strip() for x in suite_ids if x.strip()))
    explicit = bool(norm_langs) or bool(req_suites)

    for sid in req_suites:
        if sid not in config.suites:
            raise ConfigError(f"Unknown suite ID: {sid!r}. Available: {sorted(config.suites)}")

    if task is None and not req_suites:
        task = "test"

    if task is not None:
        if task not in config.tasks:
            raise ConfigError(f"Unknown task: {task!r}. Available: {sorted(config.tasks)}")
        task_spec = config.tasks[task]
        candidate_ids = task_spec.suites
        fail_under = fail_under_override if fail_under_override is not None else task_spec.fail_under
        diff_fail_under = (
            diff_fail_under_override if diff_fail_under_override is not None else task_spec.diff_fail_under
        )
        allow_no_tests = allow_no_tests_override if allow_no_tests_override is not None else task_spec.allow_no_tests
        if req_suites:
            missing_in_task = [sid for sid in req_suites if sid not in set(candidate_ids)]
            if missing_in_task:
                raise ConfigError(
                    f"--suite {missing_in_task!r} is not part of task {task!r} (suites: {list(candidate_ids)})"
                )
            allowed = set(req_suites)
            candidate_ids = tuple(sid for sid in candidate_ids if sid in allowed)
    else:
        candidate_ids = req_suites
        fail_under = fail_under_override
        diff_fail_under = diff_fail_under_override
        allow_no_tests = bool(allow_no_tests_override)

    selected_specs: list[SuiteSpec] = []
    for sid in candidate_ids:
        spec = config.suites[sid]
        if norm_langs and not (set(spec.langs) & set(norm_langs)):
            continue
        selected_specs.append(spec)

    selection = Selection(
        mode="task",
        task=task,
        langs=norm_langs,
        requested_suites=req_suites,
        selected_suites=tuple(s.id for s in selected_specs),
        scopes=scopes,
        extra_args=tuple(extra_args),
        diff_base=diff_base,
        baseline_name=baseline_name,
        fail_under=fail_under,
        diff_fail_under=diff_fail_under,
        allow_no_tests=allow_no_tests,
        explicit=explicit,
    )
    return selection, selected_specs


def resolve_binary(
    bin_name: str,
    *,
    root: Path,
    suite_cwd: Path,
    langs: Sequence[str] = (),
    allow_local_bin: bool = True,
    env_path: str | None = None,
) -> tuple[Path | None, str | None]:
    """Resolve executable path without dereferencing symlinks, restricting repo-local lookup by ecosystem."""
    if "/" in bin_name or "\\" in bin_name:
        p = Path(bin_name)
        if not p.is_absolute():
            if not allow_local_bin:
                return None, None
            candidate = suite_cwd / p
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
                    (suite_cwd / ".venv" / "bin" / bin_name, "suite_venv"),
                    (suite_cwd / "venv" / "bin" / bin_name, "suite_venv"),
                    (root / ".venv" / "bin" / bin_name, "root_venv"),
                    (root / "venv" / "bin" / bin_name, "root_venv"),
                ]
            )
        if "ts" in lang_set or "js" in lang_set:
            search_candidates.extend(
                [
                    (suite_cwd / "node_modules" / ".bin" / bin_name, "suite_node_modules"),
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
