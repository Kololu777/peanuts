"""TOML configuration loader and validator for the RSS & Cloud Watch Bot (stdlib only)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import TypeGuard, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bots.rss.models import (
    CloudProvider,
    InitialMode,
    OutputConfig,
    OutputMode,
    OutputType,
    OutputWhen,
    PrState,
    SourceConfig,
    SourceKind,
    TagRule,
)
from bots.rss.security import SecurityError, validate_output_file_path

_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_VALID_INITIAL_MODES = frozenset({"seed", "emit"})
_VALID_SOURCE_TYPES = frozenset({"feed", "cloud_watch"})
_VALID_CLOUD_PROVIDERS = frozenset({"codex_cloud", "claude_cloud", "github_pr"})
_VALID_PR_STATES = frozenset({"open", "closed", "all"})
_VALID_OUTPUT_TYPES: frozenset[str] = frozenset({"command", "webhook", "jsonl"})
_VALID_OUTPUT_WHEN: frozenset[str] = frozenset({"always", "on_new", "on_error"})
_VALID_OUTPUT_MODES: frozenset[str] = frozenset({"per_item", "digest"})

_VALID_TOP_KEYS = frozenset(
    {
        "timezone",
        "db_path",
        "initial_mode",
        "log_level",
        "user_agent",
        "request_timeout_seconds",
        "max_response_bytes",
        "allow_private_urls",
        "tag_rules",
        "outputs",
        "sources",
    }
)
_COMMON_SOURCE_KEYS = frozenset(
    {
        "name",
        "type",
        "enabled",
        "tags",
        "include_keywords",
        "exclude_keywords",
        "initial_mode",
        "outputs",
        "inherit_outputs",
        "timeout_seconds",
        "cron_hint",
        "icon_url",
    }
)
_FEED_SOURCE_KEYS = _COMMON_SOURCE_KEYS | frozenset({"url", "headers"})
_CLOUD_SOURCE_KEYS = _COMMON_SOURCE_KEYS | frozenset(
    {
        "provider",
        "targets",
        "topic",
        "prompt",
        "output_file",
        "github_repo",
        "github_token_env",
        "pr_branch_prefix",
        "pr_label",
        "pr_state",
        "env_id",
        "codex_branch",
        "trigger_url",
        "auth_token",
        "result_feed_url",
        "headers",
    }
)
_OUTPUT_KEYS_BY_TYPE: dict[OutputType, frozenset[str]] = {
    "command": frozenset({"name", "type", "when", "mode", "command", "cwd", "env", "timeout_seconds"}),
    "webhook": frozenset({"name", "type", "when", "mode", "url", "headers", "payload", "timeout_seconds"}),
    "jsonl": frozenset({"name", "type", "when", "mode", "path"}),
}

_SOURCE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ENV_PLACEHOLDER_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")

DEFAULT_DB_PATH = Path("~/.local/share/peanuts-rss/rss.db")


class ConfigError(ValueError):
    """Raised when an RSS bot TOML configuration file is invalid."""


@dataclass(frozen=True)
class RssBotConfig:
    """Validated top-level configuration for `peanuts-bot-rss`."""

    timezone: tzinfo
    timezone_name: str
    db_path: Path
    initial_mode: InitialMode = "seed"
    log_level: str = "INFO"
    user_agent: str = "peanuts-bot-rss/0.1"
    request_timeout_seconds: float = 20.0
    max_response_bytes: int = 5 * 1024 * 1024
    allow_private_urls: bool = False
    tag_rules: tuple[TagRule, ...] = ()
    outputs: tuple[OutputConfig, ...] = ()
    sources: tuple[SourceConfig, ...] = field(default_factory=tuple)

    def effective_outputs_for(self, source: SourceConfig) -> tuple[OutputConfig, ...]:
        if source.inherit_outputs:
            return (*self.outputs, *source.outputs)
        return source.outputs

    def initial_mode_for(self, source: SourceConfig) -> InitialMode:
        return source.initial_mode if source.initial_mode is not None else self.initial_mode

    def timeout_for(self, source: SourceConfig) -> float:
        return source.timeout_seconds if source.timeout_seconds is not None else self.request_timeout_seconds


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


def _resolve_path(raw: str, base_dir: Path | None) -> Path:
    expanded = Path(raw).expanduser()
    if base_dir is not None and not expanded.is_absolute():
        return (base_dir / expanded).resolve()
    return expanded


def _is_positive_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _validate_url_or_env(value: object, *, label: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label}: '{field_name}' must be a non-empty URL string")
    cleaned = value.strip()
    if _ENV_PLACEHOLDER_RE.match(cleaned):
        return cleaned
    if not cleaned.startswith(("http://", "https://")):
        raise ConfigError(
            f"{label}: '{field_name}' must start with http://, https://, or be ${{ENV_VAR}}, got {cleaned!r}"
        )
    return cleaned


def _parse_str_list(raw: object, *, label: str, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"{label}: '{field_name}' must be a list of strings")
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{label}: '{field_name}' items must be non-empty strings")
        result.append(item.strip())
    return tuple(result)


def _parse_str_table(raw: object, *, label: str, field_name: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{label}: '{field_name}' must be a table of string key-value pairs")
    result: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ConfigError(f"{label}: '{field_name}' entries must have string keys and values")
        result[k] = v
    return result


def _parse_tag_rules(raw: object) -> tuple[TagRule, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError("'tag_rules' must be an array of tables")
    rules: list[TagRule] = []
    for idx, entry in enumerate(raw):
        label = f"tag_rules[{idx}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{label} must be a table")
        unknown = set(entry.keys()) - {"tag", "keywords"}
        if unknown:
            raise ConfigError(f"{label}: unknown key(s): {sorted(unknown)}")
        tag_raw = entry.get("tag")
        if not isinstance(tag_raw, str) or not tag_raw.strip():
            raise ConfigError(f"{label}: 'tag' must be a non-empty string")
        keywords = _parse_str_list(entry.get("keywords"), label=label, field_name="keywords")
        if not keywords:
            raise ConfigError(f"{label}: 'keywords' must be a non-empty list of strings")
        rules.append(TagRule(tag=tag_raw.strip(), keywords=keywords))
    return tuple(rules)


def _parse_outputs(raw_outputs: object, *, base_dir: Path | None, owner_label: str) -> tuple[OutputConfig, ...]:
    if raw_outputs is None:
        return ()
    if not isinstance(raw_outputs, list):
        raise ConfigError(f"{owner_label}: 'outputs' must be an array of tables")

    parsed: list[OutputConfig] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(raw_outputs):
        label = f"{owner_label}.outputs[{idx}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{label} must be a table")

        raw_type = entry.get("type")
        if not isinstance(raw_type, str) or raw_type not in _VALID_OUTPUT_TYPES:
            raise ConfigError(f"{label}: 'type' must be one of {sorted(_VALID_OUTPUT_TYPES)}, got {raw_type!r}")
        out_type = cast(OutputType, raw_type)

        unknown = set(entry.keys()) - _OUTPUT_KEYS_BY_TYPE[out_type]
        if unknown:
            raise ConfigError(f"{label}: unknown key(s) for type={out_type!r}: {sorted(unknown)}")

        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not _SOURCE_NAME_RE.match(raw_name):
            raise ConfigError(f"{label}: 'name' must match {_SOURCE_NAME_RE.pattern!r}")
        if raw_name in seen_names:
            raise ConfigError(f"{label}: duplicate output name {raw_name!r}")
        seen_names.add(raw_name)

        raw_when = entry.get("when", "on_new")
        if not isinstance(raw_when, str) or raw_when not in _VALID_OUTPUT_WHEN:
            raise ConfigError(f"{label}: 'when' must be one of {sorted(_VALID_OUTPUT_WHEN)}")
        when = cast(OutputWhen, raw_when)

        raw_mode = entry.get("mode", "per_item")
        if not isinstance(raw_mode, str) or raw_mode not in _VALID_OUTPUT_MODES:
            raise ConfigError(f"{label}: 'mode' must be one of {sorted(_VALID_OUTPUT_MODES)}")
        mode = cast(OutputMode, raw_mode)

        timeout_raw = entry.get("timeout_seconds", 30.0)
        if not _is_positive_number(timeout_raw):
            raise ConfigError(f"{label}: 'timeout_seconds' must be a positive number")
        timeout_seconds = float(timeout_raw)

        if out_type == "command":
            raw_cmd = entry.get("command")
            if not isinstance(raw_cmd, list) or not raw_cmd or not all(isinstance(p, str) and p for p in raw_cmd):
                raise ConfigError(
                    f"{label}: 'command' must be a non-empty array of strings (shell strings are disallowed for safety)"
                )
            cwd_raw = entry.get("cwd")
            if cwd_raw is not None and not isinstance(cwd_raw, str):
                raise ConfigError(f"{label}: 'cwd' must be a string")
            cwd = _resolve_path(cwd_raw, base_dir) if isinstance(cwd_raw, str) else None
            env = _parse_str_table(entry.get("env"), label=label, field_name="env")
            parsed.append(
                OutputConfig(
                    name=raw_name,
                    type="command",
                    when=when,
                    mode=mode,
                    command=tuple(raw_cmd),
                    cwd=cwd,
                    env=env,
                    timeout_seconds=timeout_seconds,
                )
            )
        elif out_type == "webhook":
            url = _validate_url_or_env(entry.get("url"), label=label, field_name="url")
            headers = _parse_str_table(entry.get("headers"), label=label, field_name="headers")
            payload_raw = entry.get("payload")
            if payload_raw is not None and not isinstance(payload_raw, dict):
                raise ConfigError(f"{label}: 'payload' must be a table")
            parsed.append(
                OutputConfig(
                    name=raw_name,
                    type="webhook",
                    when=when,
                    mode=mode,
                    url=url,
                    headers=headers,
                    payload=cast(dict[str, object], payload_raw) if isinstance(payload_raw, dict) else None,
                    timeout_seconds=timeout_seconds,
                )
            )
        else:
            path_raw = entry.get("path")
            if not isinstance(path_raw, str) or not path_raw.strip():
                raise ConfigError(f"{label}: 'path' must be a non-empty string")
            parsed.append(
                OutputConfig(
                    name=raw_name,
                    type="jsonl",
                    when=when,
                    mode=mode,
                    path=_resolve_path(path_raw, base_dir),
                )
            )

    return tuple(parsed)


def _parse_source(entry: object, *, idx: int, base_dir: Path | None) -> SourceConfig:
    label = f"sources[{idx}]"
    if not isinstance(entry, dict):
        raise ConfigError(f"{label} must be a table")

    raw_type = entry.get("type", "feed")
    if not isinstance(raw_type, str) or raw_type not in _VALID_SOURCE_TYPES:
        raise ConfigError(f"{label}: 'type' must be one of {sorted(_VALID_SOURCE_TYPES)}, got {raw_type!r}")
    source_type = cast(SourceKind, raw_type)

    allowed_keys = _FEED_SOURCE_KEYS if source_type == "feed" else _CLOUD_SOURCE_KEYS
    unknown = set(entry.keys()) - allowed_keys
    if unknown:
        raise ConfigError(f"{label}: unknown key(s) for type={source_type!r}: {sorted(unknown)}")

    raw_name = entry.get("name")
    if not isinstance(raw_name, str) or not _SOURCE_NAME_RE.match(raw_name):
        raise ConfigError(f"{label}: 'name' must match {_SOURCE_NAME_RE.pattern!r}")

    enabled = entry.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{label}: 'enabled' must be a boolean")

    tags = _parse_str_list(entry.get("tags"), label=label, field_name="tags")
    include_keywords = _parse_str_list(entry.get("include_keywords"), label=label, field_name="include_keywords")
    exclude_keywords = _parse_str_list(entry.get("exclude_keywords"), label=label, field_name="exclude_keywords")

    raw_init_mode = entry.get("initial_mode")
    init_mode: InitialMode | None = None
    if raw_init_mode is not None:
        if not isinstance(raw_init_mode, str) or raw_init_mode not in _VALID_INITIAL_MODES:
            raise ConfigError(f"{label}: 'initial_mode' must be one of {sorted(_VALID_INITIAL_MODES)}")
        init_mode = cast(InitialMode, raw_init_mode)

    inherit_outputs = entry.get("inherit_outputs", True)
    if not isinstance(inherit_outputs, bool):
        raise ConfigError(f"{label}: 'inherit_outputs' must be a boolean")

    outputs = _parse_outputs(entry.get("outputs"), base_dir=base_dir, owner_label=label)

    timeout_raw = entry.get("timeout_seconds")
    timeout_seconds: float | None = None
    if timeout_raw is not None:
        if not _is_positive_number(timeout_raw):
            raise ConfigError(f"{label}: 'timeout_seconds' must be a positive number")
        timeout_seconds = float(timeout_raw)

    cron_hint_raw = entry.get("cron_hint")
    cron_hint: str | None = None
    if cron_hint_raw is not None:
        if not isinstance(cron_hint_raw, str) or not cron_hint_raw.strip():
            raise ConfigError(f"{label}: 'cron_hint' must be a non-empty string")
        cron_hint = cron_hint_raw.strip()

    icon_url_raw = entry.get("icon_url")
    icon_url = (
        _validate_url_or_env(icon_url_raw, label=label, field_name="icon_url") if icon_url_raw is not None else None
    )

    headers = _parse_str_table(entry.get("headers"), label=label, field_name="headers")

    if source_type == "feed":
        url = _validate_url_or_env(entry.get("url"), label=label, field_name="url")
        return SourceConfig(
            name=raw_name,
            type="feed",
            enabled=enabled,
            tags=tags,
            include_keywords=include_keywords,
            exclude_keywords=exclude_keywords,
            initial_mode=init_mode,
            outputs=outputs,
            inherit_outputs=inherit_outputs,
            timeout_seconds=timeout_seconds,
            cron_hint=cron_hint,
            icon_url=icon_url,
            url=url,
            headers=headers,
        )

    # Cloud watch source
    raw_provider = entry.get("provider")
    if not isinstance(raw_provider, str) or raw_provider not in _VALID_CLOUD_PROVIDERS:
        raise ConfigError(f"{label}: 'provider' must be one of {sorted(_VALID_CLOUD_PROVIDERS)}, got {raw_provider!r}")
    provider = cast(CloudProvider, raw_provider)

    targets = _parse_str_list(entry.get("targets"), label=label, field_name="targets")
    for target in targets:
        _validate_url_or_env(target, label=label, field_name="targets")

    topic_raw = entry.get("topic")
    if topic_raw is not None and (not isinstance(topic_raw, str) or not topic_raw.strip()):
        raise ConfigError(f"{label}: 'topic' must be a non-empty string")
    topic = topic_raw.strip() if isinstance(topic_raw, str) else None

    prompt_raw = entry.get("prompt")
    if prompt_raw is not None and (not isinstance(prompt_raw, str) or not prompt_raw.strip()):
        raise ConfigError(f"{label}: 'prompt' must be a non-empty string")
    prompt = prompt_raw.strip() if isinstance(prompt_raw, str) else None

    raw_output_file = entry.get("output_file", f"feeds/{raw_name}.json")
    if not isinstance(raw_output_file, str):
        raise ConfigError(f"{label}: 'output_file' must be a string")
    try:
        output_file = validate_output_file_path(raw_output_file)
    except SecurityError as exc:
        raise ConfigError(f"{label}: {exc}") from exc

    github_repo_raw = entry.get("github_repo")
    github_repo: str | None = None
    if github_repo_raw is not None:
        if not isinstance(github_repo_raw, str) or not _GITHUB_REPO_RE.match(github_repo_raw.strip()):
            raise ConfigError(f"{label}: 'github_repo' must match 'owner/repo', got {github_repo_raw!r}")
        github_repo = github_repo_raw.strip()

    github_token_env_raw = entry.get("github_token_env")
    github_token_env: str | None = None
    if github_token_env_raw is not None:
        if not isinstance(github_token_env_raw, str) or not github_token_env_raw.strip():
            raise ConfigError(f"{label}: 'github_token_env' must be a non-empty string")
        github_token_env = github_token_env_raw.strip()

    pr_branch_prefix_raw = entry.get("pr_branch_prefix")
    pr_branch_prefix: str | None = None
    if pr_branch_prefix_raw is not None:
        if not isinstance(pr_branch_prefix_raw, str) or not pr_branch_prefix_raw.strip():
            raise ConfigError(f"{label}: 'pr_branch_prefix' must be a non-empty string")
        pr_branch_prefix = pr_branch_prefix_raw.strip()

    pr_label_raw = entry.get("pr_label")
    pr_label: str | None = None
    if pr_label_raw is not None:
        if not isinstance(pr_label_raw, str) or not pr_label_raw.strip():
            raise ConfigError(f"{label}: 'pr_label' must be a non-empty string")
        pr_label = pr_label_raw.strip()

    pr_state_raw = entry.get("pr_state", "open")
    if not isinstance(pr_state_raw, str) or pr_state_raw not in _VALID_PR_STATES:
        raise ConfigError(f"{label}: 'pr_state' must be one of {sorted(_VALID_PR_STATES)}")
    pr_state = cast(PrState, pr_state_raw)

    env_id_raw = entry.get("env_id")
    env_id: str | None = None
    if env_id_raw is not None:
        if not isinstance(env_id_raw, str) or not env_id_raw.strip():
            raise ConfigError(f"{label}: 'env_id' must be a non-empty string")
        env_id = env_id_raw.strip()

    codex_branch_raw = entry.get("codex_branch")
    codex_branch: str | None = None
    if codex_branch_raw is not None:
        if not isinstance(codex_branch_raw, str) or not codex_branch_raw.strip():
            raise ConfigError(f"{label}: 'codex_branch' must be a non-empty string")
        codex_branch = codex_branch_raw.strip()

    trigger_url_raw = entry.get("trigger_url")
    trigger_url = (
        _validate_url_or_env(trigger_url_raw, label=label, field_name="trigger_url")
        if trigger_url_raw is not None
        else None
    )

    auth_token_raw = entry.get("auth_token")
    auth_token: str | None = None
    if auth_token_raw is not None:
        if not isinstance(auth_token_raw, str) or not auth_token_raw.strip():
            raise ConfigError(f"{label}: 'auth_token' must be a non-empty string")
        auth_token = auth_token_raw.strip()

    result_feed_url_raw = entry.get("result_feed_url")
    result_feed_url = (
        _validate_url_or_env(result_feed_url_raw, label=label, field_name="result_feed_url")
        if result_feed_url_raw is not None
        else None
    )

    # Provider-specific validation
    if provider == "codex_cloud":
        if env_id is None:
            raise ConfigError(f"{label}: provider='codex_cloud' requires 'env_id'")
        if not targets and not topic and not prompt:
            raise ConfigError(f"{label}: provider='codex_cloud' requires at least one of 'targets', 'topic', 'prompt'")
    elif provider == "claude_cloud":
        if github_repo is None and result_feed_url is None:
            raise ConfigError(f"{label}: provider='claude_cloud' requires 'github_repo' or 'result_feed_url'")
    elif provider == "github_pr":
        if github_repo is None:
            raise ConfigError(f"{label}: provider='github_pr' requires 'github_repo'")

    return SourceConfig(
        name=raw_name,
        type="cloud_watch",
        enabled=enabled,
        tags=tags,
        include_keywords=include_keywords,
        exclude_keywords=exclude_keywords,
        initial_mode=init_mode,
        outputs=outputs,
        inherit_outputs=inherit_outputs,
        timeout_seconds=timeout_seconds,
        cron_hint=cron_hint,
        icon_url=icon_url,
        headers=headers,
        provider=provider,
        targets=targets,
        topic=topic,
        prompt=prompt,
        output_file=output_file,
        github_repo=github_repo,
        github_token_env=github_token_env,
        pr_branch_prefix=pr_branch_prefix,
        pr_label=pr_label,
        pr_state=pr_state,
        env_id=env_id,
        codex_branch=codex_branch,
        trigger_url=trigger_url,
        auth_token=auth_token,
        result_feed_url=result_feed_url,
    )


def parse_config_dict(raw: dict[str, object], *, base_dir: Path | None = None) -> RssBotConfig:
    """Validate and convert a parsed TOML dict into an `RssBotConfig`."""
    unknown = set(raw.keys()) - _VALID_TOP_KEYS
    if unknown:
        raise ConfigError(f"Unknown top-level key(s): {sorted(unknown)}")

    tz_raw = raw.get("timezone")
    if tz_raw is not None and not isinstance(tz_raw, str):
        raise ConfigError("'timezone' must be a string")
    tz, tz_name = _resolve_timezone(tz_raw)

    db_raw = raw.get("db_path")
    if db_raw is None:
        db_path = DEFAULT_DB_PATH.expanduser()
    elif isinstance(db_raw, str) and db_raw.strip():
        db_path = _resolve_path(db_raw.strip(), base_dir)
    else:
        raise ConfigError("'db_path' must be a non-empty string")

    raw_init_mode = raw.get("initial_mode", "seed")
    if not isinstance(raw_init_mode, str) or raw_init_mode not in _VALID_INITIAL_MODES:
        raise ConfigError(f"'initial_mode' must be one of {sorted(_VALID_INITIAL_MODES)}")
    initial_mode = cast(InitialMode, raw_init_mode)

    log_level_raw = raw.get("log_level", "INFO")
    if not isinstance(log_level_raw, str) or log_level_raw.upper() not in _VALID_LOG_LEVELS:
        raise ConfigError(f"'log_level' must be one of {sorted(_VALID_LOG_LEVELS)}")
    log_level = log_level_raw.upper()

    user_agent_raw = raw.get("user_agent", "peanuts-bot-rss/0.1")
    if not isinstance(user_agent_raw, str) or not user_agent_raw.strip():
        raise ConfigError("'user_agent' must be a non-empty string")

    req_timeout_raw = raw.get("request_timeout_seconds", 20.0)
    if not _is_positive_number(req_timeout_raw):
        raise ConfigError("'request_timeout_seconds' must be a positive number")

    max_bytes_raw = raw.get("max_response_bytes", 5 * 1024 * 1024)
    if not isinstance(max_bytes_raw, int) or isinstance(max_bytes_raw, bool) or max_bytes_raw <= 0:
        raise ConfigError("'max_response_bytes' must be a positive integer")

    allow_private_raw = raw.get("allow_private_urls", False)
    if not isinstance(allow_private_raw, bool):
        raise ConfigError("'allow_private_urls' must be a boolean")

    tag_rules = _parse_tag_rules(raw.get("tag_rules"))
    outputs = _parse_outputs(raw.get("outputs"), base_dir=base_dir, owner_label="root")

    raw_sources = raw.get("sources")
    if raw_sources is None:
        sources_list: list[SourceConfig] = []
    elif isinstance(raw_sources, list):
        sources_list = []
        seen_names: set[str] = set()
        for idx, entry in enumerate(raw_sources):
            src = _parse_source(entry, idx=idx, base_dir=base_dir)
            if src.name in seen_names:
                raise ConfigError(f"Duplicate source name: {src.name!r}")
            seen_names.add(src.name)
            sources_list.append(src)
    else:
        raise ConfigError("'sources' must be an array of tables")

    return RssBotConfig(
        timezone=tz,
        timezone_name=tz_name,
        db_path=db_path,
        initial_mode=initial_mode,
        log_level=log_level,
        user_agent=user_agent_raw.strip(),
        request_timeout_seconds=float(req_timeout_raw),
        max_response_bytes=max_bytes_raw,
        allow_private_urls=allow_private_raw,
        tag_rules=tag_rules,
        outputs=outputs,
        sources=tuple(sources_list),
    )


def load_config(path: Path) -> RssBotConfig:
    """Load and validate an RSS bot TOML configuration file."""
    resolved = path.expanduser().resolve()
    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        raise ConfigError(f"Could not read config file {resolved}: {exc}") from exc
    try:
        raw_dict = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Invalid TOML in {resolved}: {exc}") from exc
    if not isinstance(raw_dict, dict):
        raise ConfigError(f"Config root must be a TOML table: {resolved}")
    return parse_config_dict(cast(dict[str, object], raw_dict), base_dir=resolved.parent)
