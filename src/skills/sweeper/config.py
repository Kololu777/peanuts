"""Root resolution, 4-layer TOML configuration loading, SHA-256 trust store, and binary discovery."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from skills._common.byot_config import (
    ConfigLayout,
    compute_sha256,
    parse_env_table,
    parse_int_list,
    parse_timeout_s,
    parse_toml_bytes,
    read_regular_file_bytes,
    read_toml_file,
    resolve_scoped_cwd,
    validate_identifier,
    validate_when_exists_patterns,
)
from skills._common.byot_config import find_repo_config as _find_repo_config
from skills._common.byot_config import get_default_global_config as _get_default_global_config
from skills._common.byot_config import get_trust_store_path as _get_trust_store_path
from skills._common.byot_config import is_repo_config_trusted as _is_repo_config_trusted
from skills._common.byot_config import normalize_scopes as _normalize_scopes
from skills._common.byot_config import resolve_binary as _resolve_binary
from skills._common.byot_config import resolve_root as _resolve_root
from skills._common.byot_config import trust_repo_config as _trust_repo_config
from skills._common.byot_config import untrust_repo_config as _untrust_repo_config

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

REPO_CONFIG_NAMES: tuple[str, ...] = ("peanuts-sweeper.toml", ".peanuts-sweeper.toml")

_LAYOUT = ConfigLayout(
    repo_config_names=REPO_CONFIG_NAMES,
    global_config_name="sweeper.toml",
    state_dir_env_var="PEANUTS_SWEEPER_STATE_DIR",
    state_app_name="peanuts-sweeper",
)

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


def get_default_global_config() -> Path | None:
    """Return default global config path lazily without failing if HOME is unset."""
    return _get_default_global_config(_LAYOUT)


def get_trust_store_path() -> Path:
    """Return path to the SHA-256 repository config trust store."""
    return _get_trust_store_path(_LAYOUT, error_cls=ConfigError)


def is_repo_config_trusted(
    repo_cfg: Path,
    *,
    digest: str | None = None,
    trust_store_path: Path | None = None,
) -> bool:
    """Check whether `repo_cfg`'s SHA-256 matches an entry in the local trust store."""
    return _is_repo_config_trusted(
        repo_cfg,
        layout=_LAYOUT,
        error_cls=ConfigError,
        digest=digest,
        trust_store_path=trust_store_path,
    )


def find_repo_config(directory: Path) -> Path | None:
    """Locate repository config (`peanuts-sweeper.toml` or `.peanuts-sweeper.toml`) in `directory`."""
    return _find_repo_config(directory, _LAYOUT, error_cls=ConfigError)


def trust_repo_config(
    root: Path,
    *,
    trust_store_path: Path | None = None,
) -> tuple[Path, str]:
    """Validate `<root>/peanuts-sweeper.toml` (or `.peanuts-sweeper.toml`) and record its SHA-256."""

    def _validate(data: dict[str, Any], repo_cfg: Path) -> None:
        # Validate syntax & schema before trusting so broken configs are rejected early.
        builtin = get_builtin_config()
        tasks = dict(builtin.tasks)
        checks = dict(builtin.checks)
        _apply_layer(tasks, checks, data, source="repo", origin_label=str(repo_cfg), root=root)

    return _trust_repo_config(
        root,
        layout=_LAYOUT,
        validate_fn=_validate,
        error_cls=ConfigError,
        trust_store_path=trust_store_path,
    )


def untrust_repo_config(
    root: Path,
    *,
    trust_store_path: Path | None = None,
) -> tuple[Path, bool]:
    """Remove `<root>/peanuts-sweeper.toml` / `.peanuts-sweeper.toml` from the trust store if present."""
    return _untrust_repo_config(
        root,
        layout=_LAYOUT,
        error_cls=ConfigError,
        trust_store_path=trust_store_path,
    )


def resolve_root(explicit_root: Path | None, cwd: Path | None = None) -> Path:
    """Resolve repository root in a single upward walk: --root > nearest (peanuts-sweeper.toml / .peanuts-sweeper.toml / .git) > cwd."""
    return _resolve_root(explicit_root, layout=_LAYOUT, error_cls=ConfigError, cwd=cwd)


def resolve_check_cwd(root: Path, rel_cwd: str) -> Path:
    """Validate and resolve a check's `cwd` relative to `root`, preventing path traversal."""
    return resolve_scoped_cwd(root, rel_cwd, field_label="check.cwd", error_cls=ConfigError)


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
        validate_identifier(check_id, "check ID", origin_label, error_cls=ConfigError)
        if not isinstance(spec_raw, dict):
            raise ConfigError(f"[checks.{check_id}] must be a table in {origin_label}")
        checks[check_id] = _parse_check_spec(check_id, spec_raw, source=source, origin_label=origin_label, root=root)

    raw_tasks = data.get("tasks", {})
    if not isinstance(raw_tasks, dict):
        raise ConfigError(f"[tasks] must be a table in {origin_label}")
    for task_name, task_raw in raw_tasks.items():
        validate_identifier(task_name, "task name", origin_label, error_cls=ConfigError)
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

    when_exists = validate_when_exists_patterns(
        raw.get("when_exists", []),
        label=f"checks.{check_id}.when_exists",
        origin_label=origin_label,
        error_cls=ConfigError,
    )

    ok_codes = parse_int_list(
        raw.get("ok_exit_codes", [0, 1]),
        f"checks.{check_id}.ok_exit_codes",
        origin_label,
        non_empty=True,
        error_cls=ConfigError,
    )
    no_input_codes = parse_int_list(
        raw.get("no_input_exit_codes", []),
        f"checks.{check_id}.no_input_exit_codes",
        origin_label,
        non_empty=False,
        error_cls=ConfigError,
    )
    timeout_raw = parse_timeout_s(
        raw.get("timeout_s", 120),
        f"checks.{check_id}.timeout_s",
        origin_label,
        error_cls=ConfigError,
    )

    optional_raw = raw.get("optional", False)
    if not isinstance(optional_raw, bool):
        raise ConfigError(f"checks.{check_id}.optional must be a boolean ({origin_label})")

    default_severity: Severity | None = None
    if "default_severity" in raw:
        default_severity = _parse_severity(raw["default_severity"], origin_label, f"checks.{check_id}.default_severity")

    env_dict = parse_env_table(
        raw.get("env", {}),
        f"checks.{check_id}.env",
        origin_label,
        error_cls=ConfigError,
    )

    return CheckSpec(
        id=check_id,
        tool=tool_raw,
        langs=langs,
        cmd=tuple(cmd_raw),
        converter=converter,
        cwd=cwd_raw,
        when_exists=when_exists,
        ok_exit_codes=ok_codes,
        no_input_exit_codes=no_input_codes,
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
                read_toml_file(resolved_global, error_cls=ConfigError),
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
            raw_bytes = read_regular_file_bytes(repo_cfg, error_cls=ConfigError)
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
                parse_toml_bytes(raw_bytes, repo_cfg, error_cls=ConfigError),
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
            read_toml_file(explicit_config, error_cls=ConfigError),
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
    return _normalize_scopes(scopes, root=root, cwd=cwd, must_exist=must_exist, error_cls=ConfigError)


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
    return _resolve_binary(
        bin_name,
        root=root,
        scoped_cwd=check_cwd,
        langs=langs,
        allow_local_bin=allow_local_bin,
        env_path=env_path,
        local_scope_prefix="check",
    )
