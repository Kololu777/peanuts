"""TOML configuration loader and validator for the GitHub PR subscriber bot (stdlib only)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from bots.github_pr.events import COMMAND_PLACEHOLDER_TOKENS, SUPPORTED_GITHUB_EVENTS
from bots.github_pr.outputs import OutputConfig, OutputType, OutputWhen

ConcurrencyPolicy = Literal["per_pr_queue", "per_pr_skip", "allow"]
RelaySignaturePolicy = Literal["if_raw", "required", "disabled"]

_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_VALID_AUTHOR_ASSOCIATIONS = frozenset(
    {
        "OWNER",
        "MEMBER",
        "COLLABORATOR",
        "CONTRIBUTOR",
        "FIRST_TIME_CONTRIBUTOR",
        "FIRST_TIMER",
        "MANNEQUIN",
        "NONE",
    }
)
_VALID_TOP_KEYS = frozenset(
    {
        "log_level",
        "dedup_cache_size",
        "state_file",
        "required_checks",
        "allowed_authors",
        "allowed_senders",
        "allowed_author_associations",
        "ignore_forks",
        "server",
        "relay",
        "outputs",
        "rules",
    }
)
_VALID_SERVER_KEYS = frozenset({"enabled", "host", "port", "path", "health_path", "secret", "max_body_bytes"})
_VALID_RELAY_KEYS = frozenset(
    {
        "enabled",
        "url",
        "secret",
        "verify_signature",
        "headers",
        "reconnect_initial_seconds",
        "reconnect_max_seconds",
        "read_timeout_seconds",
    }
)
_VALID_RULE_KEYS = frozenset(
    {
        "name",
        "enabled",
        "repos",
        "events",
        "actions",
        "base_branches",
        "head_branches",
        "labels",
        "ignore_drafts",
        "ignore_forks",
        "authors",
        "ignore_authors",
        "senders",
        "ignore_senders",
        "author_associations",
        "review_states",
        "check_conclusions",
        "command",
        "cwd",
        "env",
        "timeout_seconds",
        "concurrency",
        "pass_event_stdin",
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
_RULE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ConfigError(ValueError):
    """Raised when a GitHub PR bot TOML configuration file is invalid."""


def _is_positive_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _is_non_negative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _resolve_path(raw: str, base_dir: Path | None) -> Path:
    expanded = Path(raw).expanduser()
    if base_dir is not None and not expanded.is_absolute():
        return (base_dir / expanded).resolve()
    return expanded


def _parse_command_field(
    raw_command: object,
    *,
    label: str,
    disallow_shell_placeholders: bool = False,
) -> str | tuple[str, ...]:
    if isinstance(raw_command, str):
        if not raw_command.strip():
            raise ConfigError(f"{label}: 'command' string cannot be empty")
        if disallow_shell_placeholders:
            found = sorted(tok for tok in COMMAND_PLACEHOLDER_TOKENS if tok in raw_command)
            if found:
                raise ConfigError(
                    f"{label}: shell string 'command' must not contain event placeholder(s) {found} "
                    "(shell injection risk); use array syntax e.g. command = ['cmd', '{pr_title}'] "
                    "or read GITHUB_PR_* env vars / stdin JSON instead"
                )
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


def _parse_str_list(
    raw: object,
    *,
    label: str,
    field_name: str,
    lowercase: bool = False,
    allow_empty: bool = True,
) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ConfigError(f"{label}: '{field_name}' must be a list of non-empty strings")
    items: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{label}: '{field_name}' must contain only non-empty strings")
        val = item.strip()
        items.append(val.lower() if lowercase else val)
    if not allow_empty and not items:
        raise ConfigError(f"{label}: '{field_name}' must not be empty")
    return tuple(items)


def _parse_associations(raw: object, *, label: str, field_name: str) -> tuple[str, ...]:
    items = _parse_str_list(raw, label=label, field_name=field_name)
    normalized: list[str] = []
    for item in items:
        upper = item.upper()
        if upper not in _VALID_AUTHOR_ASSOCIATIONS:
            raise ConfigError(
                f"{label}: invalid {field_name} entry {item!r}; valid values: {sorted(_VALID_AUTHOR_ASSOCIATIONS)}"
            )
        normalized.append(upper)
    return tuple(normalized)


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
class ServerConfig:
    """Configuration for the built-in HTTP webhook receiver."""

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8787
    path: str = "/webhook"
    health_path: str = "/healthz"
    secret: str | None = None
    max_body_bytes: int = 5_242_880


@dataclass(frozen=True)
class RelayConfig:
    """Configuration for the outbound SSE webhook relay subscriber (e.g. smee.io)."""

    enabled: bool = True
    url: str = ""
    secret: str | None = None
    verify_signature: RelaySignaturePolicy = "if_raw"
    headers: dict[str, str] = field(default_factory=dict)
    reconnect_initial_seconds: float = 1.0
    reconnect_max_seconds: float = 60.0
    read_timeout_seconds: float | None = None


@dataclass(frozen=True)
class RuleConfig:
    """Subscription rule filtering PR events and defining optional handler + outputs."""

    name: str
    repos: tuple[str, ...]
    events: tuple[str, ...] = ("pull_request",)
    actions: tuple[str, ...] = ()
    base_branches: tuple[str, ...] = ()
    head_branches: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    ignore_drafts: bool = False
    ignore_forks: bool = False
    authors: tuple[str, ...] = ()
    ignore_authors: tuple[str, ...] = ()
    senders: tuple[str, ...] = ()
    ignore_senders: tuple[str, ...] = ()
    author_associations: tuple[str, ...] = ()
    review_states: tuple[str, ...] = ()
    check_conclusions: tuple[str, ...] = ()
    enabled: bool = True
    command: str | tuple[str, ...] | None = None
    cwd: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float | None = None
    concurrency: ConcurrencyPolicy = "per_pr_queue"
    pass_event_stdin: bool = True
    outputs: tuple[OutputConfig, ...] = ()
    inherit_outputs: bool = True


@dataclass(frozen=True)
class GitHubPRBotConfig:
    """Top-level configuration for the GitHub PR subscriber bot."""

    rules: tuple[RuleConfig, ...]
    server: ServerConfig | None = None
    relay: RelayConfig | None = None
    outputs: tuple[OutputConfig, ...] = ()
    state_file: Path | None = None
    required_checks: dict[str, tuple[str, ...]] = field(default_factory=dict)
    allowed_authors: tuple[str, ...] = ()
    allowed_senders: tuple[str, ...] = ()
    allowed_author_associations: tuple[str, ...] = ()
    ignore_forks: bool = False
    log_level: str = "INFO"
    dedup_cache_size: int = 1000
    source_path: Path | None = None

    @property
    def has_active_subscriber(self) -> bool:
        return (self.server is not None and self.server.enabled) or (self.relay is not None and self.relay.enabled)


def _parse_server(raw: object) -> ServerConfig:
    if not isinstance(raw, dict):
        raise ConfigError("'server' must be a table ([server])")
    unknown = set(raw.keys()) - _VALID_SERVER_KEYS
    if unknown:
        raise ConfigError(f"[server] has unknown keys: {sorted(unknown)}")

    raw_enabled = raw.get("enabled", True)
    if not isinstance(raw_enabled, bool):
        raise ConfigError("[server].enabled must be a boolean")

    raw_host = raw.get("host", "127.0.0.1")
    if not isinstance(raw_host, str) or not raw_host.strip():
        raise ConfigError("[server].host must be a non-empty string")
    host = raw_host.strip()

    raw_port = raw.get("port", 8787)
    if not isinstance(raw_port, int) or isinstance(raw_port, bool) or not (0 <= raw_port <= 65535):
        raise ConfigError("[server].port must be an integer between 0 and 65535")

    raw_path = raw.get("path", "/webhook")
    if not isinstance(raw_path, str) or not raw_path.startswith("/"):
        raise ConfigError("[server].path must be a string starting with '/'")

    raw_health_path = raw.get("health_path", "/healthz")
    if not isinstance(raw_health_path, str) or not raw_health_path.startswith("/"):
        raise ConfigError("[server].health_path must be a string starting with '/'")

    raw_secret = raw.get("secret")
    secret: str | None = None
    if raw_secret is not None:
        if not isinstance(raw_secret, str) or not raw_secret.strip():
            raise ConfigError("[server].secret must be a non-empty string")
        secret = raw_secret.strip()

    raw_max_body = raw.get("max_body_bytes", 5_242_880)
    if not isinstance(raw_max_body, int) or isinstance(raw_max_body, bool) or raw_max_body <= 0:
        raise ConfigError("[server].max_body_bytes must be a positive integer")

    return ServerConfig(
        enabled=raw_enabled,
        host=host,
        port=raw_port,
        path=raw_path,
        health_path=raw_health_path,
        secret=secret,
        max_body_bytes=raw_max_body,
    )


def _parse_relay(raw: object) -> RelayConfig:
    if not isinstance(raw, dict):
        raise ConfigError("'relay' must be a table ([relay])")
    unknown = set(raw.keys()) - _VALID_RELAY_KEYS
    if unknown:
        raise ConfigError(f"[relay] has unknown keys: {sorted(unknown)}")

    raw_enabled = raw.get("enabled", True)
    if not isinstance(raw_enabled, bool):
        raise ConfigError("[relay].enabled must be a boolean")

    raw_url = raw.get("url", "")
    if not isinstance(raw_url, str):
        raise ConfigError("[relay].url must be a string")
    url = raw_url.strip()
    if raw_enabled:
        if not url:
            raise ConfigError("[relay].url is required when [relay].enabled is true")
        if not (url.startswith("http://") or url.startswith("https://") or "${" in url):
            raise ConfigError("[relay].url must start with http:// or https:// (or use ${ENV_VAR})")

    raw_secret = raw.get("secret")
    secret: str | None = None
    if raw_secret is not None:
        if not isinstance(raw_secret, str) or not raw_secret.strip():
            raise ConfigError("[relay].secret must be a non-empty string")
        secret = raw_secret.strip()

    raw_verify = raw.get("verify_signature", "if_raw")
    if raw_verify not in ("if_raw", "required", "disabled"):
        raise ConfigError(f"[relay].verify_signature must be 'if_raw', 'required', or 'disabled', got {raw_verify!r}")
    verify_signature: RelaySignaturePolicy = (
        "if_raw" if raw_verify == "if_raw" else ("required" if raw_verify == "required" else "disabled")
    )

    headers = _parse_str_table(raw.get("headers", {}), label="[relay]", field_name="headers")

    raw_initial = raw.get("reconnect_initial_seconds", 1.0)
    if not _is_positive_number(raw_initial):
        raise ConfigError("[relay].reconnect_initial_seconds must be a positive number")
    assert isinstance(raw_initial, (int, float))

    raw_max = raw.get("reconnect_max_seconds", 60.0)
    if not _is_positive_number(raw_max):
        raise ConfigError("[relay].reconnect_max_seconds must be a positive number")
    assert isinstance(raw_max, (int, float))
    if float(raw_max) < float(raw_initial):
        raise ConfigError("[relay].reconnect_max_seconds must be >= reconnect_initial_seconds")

    raw_read_timeout = raw.get("read_timeout_seconds")
    read_timeout: float | None = None
    if raw_read_timeout is not None:
        if not _is_positive_number(raw_read_timeout):
            raise ConfigError("[relay].read_timeout_seconds must be a positive number")
        assert isinstance(raw_read_timeout, (int, float))
        read_timeout = float(raw_read_timeout)

    return RelayConfig(
        enabled=raw_enabled,
        url=url,
        secret=secret,
        verify_signature=verify_signature,
        headers=headers,
        reconnect_initial_seconds=float(raw_initial),
        reconnect_max_seconds=float(raw_max),
        read_timeout_seconds=read_timeout,
    )


def _validate_repo_pattern(pattern: str, *, label: str) -> None:
    if "/" not in pattern:
        raise ConfigError(f"{label}: repo pattern {pattern!r} must be in 'owner/repo' format (globs allowed)")
    owner, repo = pattern.split("/", 1)
    if not owner or not repo or "/" in repo:
        raise ConfigError(f"{label}: repo pattern {pattern!r} must be in 'owner/repo' format")


def parse_config_dict(
    data: dict[str, object],
    *,
    base_dir: Path | None = None,
    source_path: Path | None = None,
) -> GitHubPRBotConfig:
    """Validate a raw parsed TOML dictionary into a `GitHubPRBotConfig`."""
    unknown_top = set(data.keys()) - _VALID_TOP_KEYS
    if unknown_top:
        raise ConfigError(f"Unknown top-level config keys: {sorted(unknown_top)}")

    raw_log_level = data.get("log_level", "INFO")
    if not isinstance(raw_log_level, str) or raw_log_level.upper() not in _VALID_LOG_LEVELS:
        raise ConfigError(f"'log_level' must be one of {sorted(_VALID_LOG_LEVELS)}, got {raw_log_level!r}")
    log_level = raw_log_level.upper()

    raw_dedup = data.get("dedup_cache_size", 1000)
    if not _is_non_negative_int(raw_dedup):
        raise ConfigError("'dedup_cache_size' must be a non-negative integer (0 disables deduplication)")
    assert isinstance(raw_dedup, int)

    raw_state_file = data.get("state_file")
    state_file: Path | None = None
    if raw_state_file is not None:
        if not isinstance(raw_state_file, str) or not raw_state_file.strip():
            raise ConfigError("'state_file' must be a non-empty string")
        state_file = _resolve_path(raw_state_file.strip(), base_dir)

    raw_required_checks = data.get("required_checks", {})
    if not isinstance(raw_required_checks, dict):
        raise ConfigError("'required_checks' must be a table mapping 'owner/repo' patterns to lists of check names")
    required_checks: dict[str, tuple[str, ...]] = {}
    for repo_pat, raw_check_list in raw_required_checks.items():
        if not isinstance(repo_pat, str) or not repo_pat.strip():
            raise ConfigError("required_checks keys must be non-empty 'owner/repo' strings")
        pat = repo_pat.strip()
        _validate_repo_pattern(pat, label="required_checks")
        required_checks[pat] = _parse_str_list(
            raw_check_list,
            label=f"required_checks[{pat!r}]",
            field_name="checks",
            allow_empty=False,
        )

    allowed_authors = _parse_str_list(
        data.get("allowed_authors", []), label="config", field_name="allowed_authors", lowercase=True
    )
    allowed_senders = _parse_str_list(
        data.get("allowed_senders", []), label="config", field_name="allowed_senders", lowercase=True
    )
    allowed_author_associations = _parse_associations(
        data.get("allowed_author_associations", []),
        label="config",
        field_name="allowed_author_associations",
    )
    raw_global_ignore_forks = data.get("ignore_forks", False)
    if not isinstance(raw_global_ignore_forks, bool):
        raise ConfigError("'ignore_forks' must be a boolean")

    server = _parse_server(data["server"]) if "server" in data else None
    relay = _parse_relay(data["relay"]) if "relay" in data else None
    default_outputs = _parse_outputs(data.get("outputs", []), base_dir=base_dir, owner_label="config")

    raw_rules = data.get("rules", [])
    if not isinstance(raw_rules, list):
        raise ConfigError("'rules' must be an array of tables ([[rules]])")

    rules: list[RuleConfig] = []
    seen_names: set[str] = set()

    for idx, entry in enumerate(raw_rules):
        if not isinstance(entry, dict):
            raise ConfigError(f"rules[{idx}] must be a table")
        unknown_rule = set(entry.keys()) - _VALID_RULE_KEYS
        if unknown_rule:
            raise ConfigError(f"rules[{idx}] has unknown keys: {sorted(unknown_rule)}")

        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ConfigError(f"rules[{idx}].name must be a non-empty string")
        name = raw_name.strip()
        if not _RULE_NAME_RE.match(name) or name in (".", ".."):
            raise ConfigError(f"rules[{idx}].name {name!r} must match [A-Za-z0-9][A-Za-z0-9._-]*")
        if name in seen_names:
            raise ConfigError(f"Duplicate rule name: {name!r}")
        seen_names.add(name)

        rule_label = f"rules[{idx}] ({name!r})"

        repos = _parse_str_list(entry.get("repos"), label=rule_label, field_name="repos", allow_empty=False)
        for repo_pat in repos:
            _validate_repo_pattern(repo_pat, label=rule_label)

        raw_events = entry.get("events", ["pull_request"])
        events = _parse_str_list(raw_events, label=rule_label, field_name="events", lowercase=True, allow_empty=False)
        for ev_name in events:
            if ev_name not in SUPPORTED_GITHUB_EVENTS:
                raise ConfigError(
                    f"{rule_label}: unsupported GitHub event {ev_name!r}; supported: {sorted(SUPPORTED_GITHUB_EVENTS)}"
                )

        actions = _parse_str_list(entry.get("actions", []), label=rule_label, field_name="actions", lowercase=True)
        base_branches = _parse_str_list(entry.get("base_branches", []), label=rule_label, field_name="base_branches")
        head_branches = _parse_str_list(entry.get("head_branches", []), label=rule_label, field_name="head_branches")
        labels = _parse_str_list(entry.get("labels", []), label=rule_label, field_name="labels", lowercase=True)

        raw_ignore_drafts = entry.get("ignore_drafts", False)
        if not isinstance(raw_ignore_drafts, bool):
            raise ConfigError(f"{rule_label}: 'ignore_drafts' must be a boolean")

        raw_ignore_forks = entry.get("ignore_forks", False)
        if not isinstance(raw_ignore_forks, bool):
            raise ConfigError(f"{rule_label}: 'ignore_forks' must be a boolean")

        authors = _parse_str_list(entry.get("authors", []), label=rule_label, field_name="authors", lowercase=True)
        ignore_authors = _parse_str_list(
            entry.get("ignore_authors", []), label=rule_label, field_name="ignore_authors", lowercase=True
        )
        senders = _parse_str_list(entry.get("senders", []), label=rule_label, field_name="senders", lowercase=True)
        ignore_senders = _parse_str_list(
            entry.get("ignore_senders", []), label=rule_label, field_name="ignore_senders", lowercase=True
        )
        author_associations = _parse_associations(
            entry.get("author_associations", []), label=rule_label, field_name="author_associations"
        )
        review_states = _parse_str_list(
            entry.get("review_states", []), label=rule_label, field_name="review_states", lowercase=True
        )
        check_conclusions = _parse_str_list(
            entry.get("check_conclusions", []), label=rule_label, field_name="check_conclusions", lowercase=True
        )

        raw_enabled = entry.get("enabled", True)
        if not isinstance(raw_enabled, bool):
            raise ConfigError(f"{rule_label}: 'enabled' must be a boolean")

        command: str | tuple[str, ...] | None = None
        if "command" in entry and entry["command"] is not None:
            command = _parse_command_field(entry["command"], label=rule_label, disallow_shell_placeholders=True)

        raw_cwd = entry.get("cwd")
        cwd: Path | None = None
        if raw_cwd is not None:
            if not isinstance(raw_cwd, str) or not raw_cwd.strip():
                raise ConfigError(f"{rule_label}: 'cwd' must be a non-empty string")
            cwd = _resolve_path(raw_cwd, base_dir)

        env = _parse_str_table(entry.get("env", {}), label=rule_label, field_name="env")

        raw_timeout = entry.get("timeout_seconds")
        timeout_seconds: float | None = None
        if raw_timeout is not None:
            if not _is_positive_number(raw_timeout):
                raise ConfigError(f"{rule_label}: 'timeout_seconds' must be a positive number")
            assert isinstance(raw_timeout, (int, float))
            timeout_seconds = float(raw_timeout)

        raw_concurrency = entry.get("concurrency", "per_pr_queue")
        if raw_concurrency not in ("per_pr_queue", "per_pr_skip", "allow"):
            raise ConfigError(
                f"{rule_label}: 'concurrency' must be 'per_pr_queue', 'per_pr_skip', or 'allow', got {raw_concurrency!r}"
            )
        concurrency: ConcurrencyPolicy = (
            "per_pr_queue"
            if raw_concurrency == "per_pr_queue"
            else ("per_pr_skip" if raw_concurrency == "per_pr_skip" else "allow")
        )

        raw_pass_stdin = entry.get("pass_event_stdin", True)
        if not isinstance(raw_pass_stdin, bool):
            raise ConfigError(f"{rule_label}: 'pass_event_stdin' must be a boolean")

        raw_inherit_outputs = entry.get("inherit_outputs", True)
        if not isinstance(raw_inherit_outputs, bool):
            raise ConfigError(f"{rule_label}: 'inherit_outputs' must be a boolean")

        rule_outputs = _parse_outputs(entry.get("outputs", []), base_dir=base_dir, owner_label=rule_label)

        rules.append(
            RuleConfig(
                name=name,
                repos=repos,
                events=events,
                actions=actions,
                base_branches=base_branches,
                head_branches=head_branches,
                labels=labels,
                ignore_drafts=raw_ignore_drafts,
                ignore_forks=raw_ignore_forks,
                authors=authors,
                ignore_authors=ignore_authors,
                senders=senders,
                ignore_senders=ignore_senders,
                author_associations=author_associations,
                review_states=review_states,
                check_conclusions=check_conclusions,
                enabled=raw_enabled,
                command=command,
                cwd=cwd,
                env=env,
                timeout_seconds=timeout_seconds,
                concurrency=concurrency,
                pass_event_stdin=raw_pass_stdin,
                outputs=rule_outputs,
                inherit_outputs=raw_inherit_outputs,
            )
        )

    cfg = GitHubPRBotConfig(
        rules=tuple(rules),
        server=server,
        relay=relay,
        outputs=default_outputs,
        state_file=state_file,
        required_checks=required_checks,
        allowed_authors=allowed_authors,
        allowed_senders=allowed_senders,
        allowed_author_associations=allowed_author_associations,
        ignore_forks=raw_global_ignore_forks,
        log_level=log_level,
        dedup_cache_size=raw_dedup,
        source_path=source_path,
    )
    if not cfg.has_active_subscriber:
        raise ConfigError("At least one subscriber ([server] or [relay]) must be configured and enabled")
    return cfg


def load_config(path: Path) -> GitHubPRBotConfig:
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
