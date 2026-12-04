"""TOML configuration loader and validator for the cron bot (stdlib only)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bots.cron.outputs import OutputConfig, OutputType, OutputWhen
from bots.cron.schedule import CronExpression, CronParseError

OverlapPolicy = Literal["skip", "allow"]

_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_VALID_TOP_KEYS = frozenset(
    {"timezone", "tick_seconds", "log_level", "memory_dir", "max_run_logs", "clean_orphan_memory", "outputs", "jobs"}
)
_VALID_JOB_KEYS = frozenset(
    {
        "name",
        "schedule",
        "command",
        "enabled",
        "cwd",
        "env",
        "timeout_seconds",
        "overlap",
        "timezone",
        "outputs",
        "inherit_outputs",
    }
)
_VALID_OUTPUT_TYPES: frozenset[str] = frozenset({"command", "webhook", "jsonl"})
_VALID_OUTPUT_WHEN: frozenset[str] = frozenset({"always", "on_success", "on_failure"})
_OUTPUT_KEYS_BY_TYPE: dict[OutputType, frozenset[str]] = {
    "command": frozenset({"name", "type", "when", "command", "cwd", "env", "timeout_seconds"}),
    "webhook": frozenset({"name", "type", "when", "url", "headers", "payload", "timeout_seconds"}),
    "jsonl": frozenset({"name", "type", "when", "path"}),
}
_JOB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ConfigError(ValueError):
    """Raised when a cron bot TOML configuration file is invalid."""


def _resolve_timezone(name: str | None) -> tuple[tzinfo, str]:
    if name is None or name.strip() == "" or name.strip().lower() == "local":
        local_tz = datetime.now().astimezone().tzinfo
        if local_tz is None:
            return ZoneInfo("UTC"), "UTC"
        return local_tz, str(local_tz)
    tz_name = name.strip()
    try:
        return ZoneInfo(tz_name), tz_name
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Unknown timezone: {tz_name!r}") from exc


def _is_positive_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _resolve_path(raw: str, base_dir: Path | None) -> Path:
    expanded = Path(raw).expanduser()
    if base_dir is not None and not expanded.is_absolute():
        return (base_dir / expanded).resolve()
    return expanded


def _parse_command_field(raw_command: object, *, label: str) -> str | tuple[str, ...]:
    if isinstance(raw_command, str):
        if not raw_command.strip():
            raise ConfigError(f"{label}: 'command' string cannot be empty")
        return raw_command
    if isinstance(raw_command, list):
        parts: list[str] = []
        for part in raw_command:
            if not isinstance(part, str):
                raise ConfigError(f"{label}: 'command' list must be a non-empty list of strings")
            parts.append(part)
        if not parts:
            raise ConfigError(f"{label}: 'command' list must be a non-empty list of strings")
        if not parts[0].strip():
            raise ConfigError(f"{label}: 'command[0]' cannot be empty")
        return tuple(parts)
    raise ConfigError(f"{label}: 'command' must be a string or list of strings")


def _parse_str_table(raw: object, *, label: str, field_name: str) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{label}: '{field_name}' must be a table of string key-value pairs")
    result: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ConfigError(f"{label}: '{field_name}' entries must have string keys and values")
        result[k] = v
    return result


def _parse_outputs(raw_outputs: object, *, base_dir: Path | None, owner_label: str) -> tuple[OutputConfig, ...]:
    if not isinstance(raw_outputs, list):
        raise ConfigError(f"{owner_label}: 'outputs' must be an array of tables")

    parsed: list[OutputConfig] = []
    for idx, entry in enumerate(raw_outputs):
        label = f"{owner_label}.outputs[{idx}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{label} must be a table")

        raw_type = entry.get("type")
        if not isinstance(raw_type, str) or raw_type not in _VALID_OUTPUT_TYPES:
            raise ConfigError(f"{label}: 'type' must be one of {sorted(_VALID_OUTPUT_TYPES)}, got {raw_type!r}")
        out_type: OutputType = "command" if raw_type == "command" else ("webhook" if raw_type == "webhook" else "jsonl")

        unknown = set(entry.keys()) - _OUTPUT_KEYS_BY_TYPE[out_type]
        if unknown:
            raise ConfigError(f"{label} (type={out_type!r}) has unknown keys: {sorted(unknown)}")

        raw_name = entry.get("name")
        if raw_name is None:
            name = f"{out_type}#{idx + 1}"
        else:
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise ConfigError(f"{label}: 'name' must be a non-empty string")
            name = raw_name.strip()

        raw_when = entry.get("when", "always")
        if not isinstance(raw_when, str) or raw_when not in _VALID_OUTPUT_WHEN:
            raise ConfigError(f"{label}: 'when' must be one of {sorted(_VALID_OUTPUT_WHEN)}, got {raw_when!r}")
        when: OutputWhen = (
            "always" if raw_when == "always" else ("on_success" if raw_when == "on_success" else "on_failure")
        )

        if out_type == "command":
            command = _parse_command_field(entry.get("command"), label=label)
            raw_cwd = entry.get("cwd")
            cwd: Path | None = None
            if raw_cwd is not None:
                if not isinstance(raw_cwd, str) or not raw_cwd.strip():
                    raise ConfigError(f"{label}: 'cwd' must be a non-empty string")
                cwd = _resolve_path(raw_cwd, base_dir)
            env = _parse_str_table(entry.get("env", {}), label=label, field_name="env")
            raw_timeout = entry.get("timeout_seconds", 30.0)
            if not _is_positive_number(raw_timeout):
                raise ConfigError(f"{label}: 'timeout_seconds' must be a positive number")
            assert isinstance(raw_timeout, (int, float))
            parsed.append(
                OutputConfig(
                    name=name,
                    type="command",
                    when=when,
                    command=command,
                    cwd=cwd,
                    env=env,
                    timeout_seconds=float(raw_timeout),
                )
            )
        elif out_type == "webhook":
            raw_url = entry.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                raise ConfigError(f"{label}: 'url' must be a non-empty string")
            url = raw_url.strip()
            if not (url.startswith("http://") or url.startswith("https://") or "${" in url):
                raise ConfigError(f"{label}: 'url' must start with http:// or https:// (or use ${{ENV_VAR}})")
            headers = _parse_str_table(entry.get("headers", {}), label=label, field_name="headers")
            raw_payload = entry.get("payload")
            payload: dict[str, object] | None = None
            if raw_payload is not None:
                if not isinstance(raw_payload, dict):
                    raise ConfigError(f"{label}: 'payload' must be a TOML table")
                payload = dict(raw_payload)
            raw_timeout = entry.get("timeout_seconds", 30.0)
            if not _is_positive_number(raw_timeout):
                raise ConfigError(f"{label}: 'timeout_seconds' must be a positive number")
            assert isinstance(raw_timeout, (int, float))
            parsed.append(
                OutputConfig(
                    name=name,
                    type="webhook",
                    when=when,
                    url=url,
                    headers=headers,
                    payload=payload,
                    timeout_seconds=float(raw_timeout),
                )
            )
        else:
            raw_path = entry.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise ConfigError(f"{label}: 'path' must be a non-empty string")
            parsed.append(
                OutputConfig(
                    name=name,
                    type="jsonl",
                    when=when,
                    path=_resolve_path(raw_path, base_dir),
                )
            )

    return tuple(parsed)


@dataclass(frozen=True)
class JobConfig:
    """Configuration for a single scheduled job."""

    name: str
    schedule: CronExpression
    command: str | tuple[str, ...]
    timezone: tzinfo
    timezone_name: str
    enabled: bool = True
    cwd: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float | None = None
    overlap: OverlapPolicy = "skip"
    outputs: tuple[OutputConfig, ...] = ()
    inherit_outputs: bool = True


@dataclass(frozen=True)
class CronBotConfig:
    """Top-level configuration for the cron bot."""

    jobs: tuple[JobConfig, ...]
    timezone: tzinfo
    timezone_name: str
    tick_seconds: float = 1.0
    log_level: str = "INFO"
    memory_dir: Path | None = None
    max_run_logs: int = 30
    clean_orphan_memory: bool = False
    outputs: tuple[OutputConfig, ...] = ()
    source_path: Path | None = None


def parse_config_dict(
    data: dict[str, object],
    *,
    base_dir: Path | None = None,
    source_path: Path | None = None,
) -> CronBotConfig:
    """Validate a raw parsed TOML dictionary into a `CronBotConfig`."""
    unknown_top = set(data.keys()) - _VALID_TOP_KEYS
    if unknown_top:
        raise ConfigError(f"Unknown top-level config keys: {sorted(unknown_top)}")

    raw_tz = data.get("timezone")
    if raw_tz is not None and not isinstance(raw_tz, str):
        raise ConfigError("'timezone' must be a string")
    default_tz, default_tz_name = _resolve_timezone(raw_tz)

    raw_tick = data.get("tick_seconds", 1.0)
    if not _is_positive_number(raw_tick):
        raise ConfigError("'tick_seconds' must be a positive number")
    assert isinstance(raw_tick, (int, float))
    tick_seconds = float(raw_tick)

    raw_log_level = data.get("log_level", "INFO")
    if not isinstance(raw_log_level, str) or raw_log_level.upper() not in _VALID_LOG_LEVELS:
        raise ConfigError(f"'log_level' must be one of {sorted(_VALID_LOG_LEVELS)}, got {raw_log_level!r}")
    log_level = raw_log_level.upper()

    raw_memory_dir = data.get("memory_dir")
    memory_dir: Path | None = None
    if raw_memory_dir is not None:
        if not isinstance(raw_memory_dir, str) or not raw_memory_dir.strip():
            raise ConfigError("'memory_dir' must be a non-empty string")
        memory_dir = _resolve_path(raw_memory_dir, base_dir)

    raw_max_run_logs = data.get("max_run_logs", 30)
    if not isinstance(raw_max_run_logs, int) or isinstance(raw_max_run_logs, bool) or raw_max_run_logs < 0:
        raise ConfigError("'max_run_logs' must be a non-negative integer (0 disables rotation)")
    max_run_logs = raw_max_run_logs

    raw_clean_orphans = data.get("clean_orphan_memory", False)
    if not isinstance(raw_clean_orphans, bool):
        raise ConfigError("'clean_orphan_memory' must be a boolean")
    clean_orphan_memory = raw_clean_orphans

    default_outputs = _parse_outputs(data.get("outputs", []), base_dir=base_dir, owner_label="config")

    raw_jobs = data.get("jobs", [])
    if not isinstance(raw_jobs, list):
        raise ConfigError("'jobs' must be an array of tables ([[jobs]])")

    jobs: list[JobConfig] = []
    seen_names: set[str] = set()

    for idx, entry in enumerate(raw_jobs):
        if not isinstance(entry, dict):
            raise ConfigError(f"jobs[{idx}] must be a table")
        unknown_job = set(entry.keys()) - _VALID_JOB_KEYS
        if unknown_job:
            raise ConfigError(f"jobs[{idx}] has unknown keys: {sorted(unknown_job)}")

        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ConfigError(f"jobs[{idx}].name must be a non-empty string")
        name = raw_name.strip()
        if not _JOB_NAME_RE.match(name) or name in (".", ".."):
            raise ConfigError(f"jobs[{idx}].name {name!r} must match [A-Za-z0-9][A-Za-z0-9._-]* (safe filesystem name)")
        if name in seen_names:
            raise ConfigError(f"Duplicate job name: {name!r}")
        seen_names.add(name)

        job_label = f"jobs[{idx}] ({name!r})"

        raw_schedule = entry.get("schedule")
        if not isinstance(raw_schedule, str) or not raw_schedule.strip():
            raise ConfigError(f"{job_label}: 'schedule' must be a non-empty string")
        try:
            schedule = CronExpression.parse(raw_schedule)
        except CronParseError as exc:
            raise ConfigError(f"{job_label}: invalid schedule: {exc}") from exc

        command = _parse_command_field(entry.get("command"), label=job_label)

        raw_enabled = entry.get("enabled", True)
        if not isinstance(raw_enabled, bool):
            raise ConfigError(f"{job_label}: 'enabled' must be a boolean")

        raw_cwd = entry.get("cwd")
        cwd: Path | None = None
        if raw_cwd is not None:
            if not isinstance(raw_cwd, str) or not raw_cwd.strip():
                raise ConfigError(f"{job_label}: 'cwd' must be a non-empty string")
            cwd = _resolve_path(raw_cwd, base_dir)

        env = _parse_str_table(entry.get("env", {}), label=job_label, field_name="env")

        raw_timeout = entry.get("timeout_seconds")
        timeout_seconds: float | None = None
        if raw_timeout is not None:
            if not _is_positive_number(raw_timeout):
                raise ConfigError(f"{job_label}: 'timeout_seconds' must be a positive number")
            assert isinstance(raw_timeout, (int, float))
            timeout_seconds = float(raw_timeout)

        raw_overlap = entry.get("overlap", "skip")
        if raw_overlap not in ("skip", "allow"):
            raise ConfigError(f"{job_label}: 'overlap' must be 'skip' or 'allow', got {raw_overlap!r}")
        overlap: OverlapPolicy = "skip" if raw_overlap == "skip" else "allow"

        raw_job_tz = entry.get("timezone")
        if raw_job_tz is None:
            job_tz, job_tz_name = default_tz, default_tz_name
        else:
            if not isinstance(raw_job_tz, str):
                raise ConfigError(f"{job_label}: 'timezone' must be a string")
            job_tz, job_tz_name = _resolve_timezone(raw_job_tz)

        raw_inherit_outputs = entry.get("inherit_outputs", True)
        if not isinstance(raw_inherit_outputs, bool):
            raise ConfigError(f"{job_label}: 'inherit_outputs' must be a boolean")

        job_outputs = _parse_outputs(entry.get("outputs", []), base_dir=base_dir, owner_label=job_label)

        jobs.append(
            JobConfig(
                name=name,
                schedule=schedule,
                command=command,
                timezone=job_tz,
                timezone_name=job_tz_name,
                enabled=raw_enabled,
                cwd=cwd,
                env=env,
                timeout_seconds=timeout_seconds,
                overlap=overlap,
                outputs=job_outputs,
                inherit_outputs=raw_inherit_outputs,
            )
        )

    return CronBotConfig(
        jobs=tuple(jobs),
        timezone=default_tz,
        timezone_name=default_tz_name,
        tick_seconds=tick_seconds,
        log_level=log_level,
        memory_dir=memory_dir,
        max_run_logs=max_run_logs,
        clean_orphan_memory=clean_orphan_memory,
        outputs=default_outputs,
        source_path=source_path,
    )


def load_config(path: Path) -> CronBotConfig:
    """Load and validate a TOML configuration file from disk."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ConfigError(f"Config file not found: {resolved}")
    try:
        raw_bytes = resolved.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse TOML config {resolved}: {exc}") from exc
    return parse_config_dict(data, base_dir=resolved.parent, source_path=resolved)
