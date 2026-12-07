"""TOML configuration loader and validator for the GitHub PR subscriber bot (stdlib only)."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from bots.github_pr.events import COMMAND_PLACEHOLDER_TOKENS, SUPPORTED_GITHUB_EVENTS
from bots.github_pr.outputs import OutputConfig, OutputType, OutputWhen

ConcurrencyPolicy = Literal["per_pr_queue", "per_pr_skip", "allow"]

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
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
        "outputs",
        "rules",
    }
)
_VALID_SERVER_KEYS = frozenset(
    {
        "enabled",
        "host",
        "port",
        "path",
        "health_path",
        "secret",
        "allow_unsigned",
        "max_body_bytes",
        "max_concurrent_connections",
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
        "pass_env",
        "timeout_seconds",
        "kill_grace_seconds",
        "concurrency",
        "pass_event_stdin",
        "outputs",
        "inherit_outputs",
    }
)
_VALID_OUTPUT_TYPES: frozenset[str] = frozenset({"command", "webhook", "jsonl"})
_VALID_OUTPUT_WHEN: frozenset[str] = frozenset({"always", "on_success", "on_failure"})
_OUTPUT_KEYS_BY_TYPE: dict[OutputType, frozenset[str]] = {
    "command": frozenset({"name", "type", "when", "command", "cwd", "env", "pass_env", "timeout_seconds"}),
    "webhook": frozenset({"name", "type", "when", "url", "headers", "payload", "timeout_seconds"}),
    "jsonl": frozenset({"name", "type", "when", "path"}),
}
_RULE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PYTHON_BIN_RE = re.compile(r"^(?:python|pypy)(?:\d+(?:\.\d+)*)?$")
_SHELL_BINARIES = frozenset(
    {"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "csh", "tcsh", "fish", "pwsh", "powershell", "cmd"}
)
_INTERPRETER_BINARIES = frozenset(
    {"node", "nodejs", "deno", "bun", "perl", "ruby", "php", "lua", "awk", "gawk", "osascript"}
)
_REMOTE_SHELL_BINARIES = frozenset({"ssh", "slogin", "mosh", "rsh"})
_COMMAND_WRAPPER_BINARIES = frozenset(
    {
        "env",
        "timeout",
        "nice",
        "ionice",
        "flock",
        "nohup",
        "stdbuf",
        "sudo",
        "su",
        "doas",
        "xargs",
        "setsid",
        "chroot",
        "taskset",
        "time",
        "watch",
        "strace",
        "ltrace",
        "exec",
    }
)


def _exe_basename(token: str) -> str:
    return Path(token).name.lower().removesuffix(".exe")


def _is_shell_or_interpreter(exe_name: str) -> tuple[bool, bool]:
    is_shell = exe_name in _SHELL_BINARIES
    is_interp = bool(_PYTHON_BIN_RE.match(exe_name)) or exe_name in _INTERPRETER_BINARIES
    return is_shell, is_interp


class ConfigError(ValueError):
    """Raised when a GitHub PR bot TOML configuration file is invalid."""


def validate_array_command_placeholders(parts: Sequence[str], *, label: str) -> None:
    """Reject event placeholders where an array command invokes a shell/interpreter `-c`, wrapper, or `ssh` (F-10 / HIGH-01)."""
    if not parts:
        return
    found_exe = sorted(tok for tok in COMMAND_PLACEHOLDER_TOKENS if tok in parts[0])
    if found_exe:
        raise ConfigError(f"{label}: 'command[0]' executable path must not contain event placeholder(s) {found_exe}")

    # HIGH-01: Unwrap leading generic wrappers (`env`, `timeout`, `nice`, `flock`, `sudo`, `xargs`, etc.)
    # and reject placeholders in any wrapper-invoked target executable, `env -S` split string, remote shell,
    # or shell/interpreter inline code argument (even after multi-token flags like `bash -euo pipefail -c`).
    used_wrapper = False
    idx = 0
    while idx < len(parts):
        exe_name = _exe_basename(parts[idx])
        if exe_name == "env":
            used_wrapper = True
            idx += 1
            while idx < len(parts):
                tok = parts[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-S", "--split-string"):
                    if idx + 1 < len(parts):
                        found_split = sorted(p for p in COMMAND_PLACEHOLDER_TOKENS if p in parts[idx + 1])
                        if found_split:
                            raise ConfigError(
                                f"{label}: 'env -S' split string must not contain event placeholder(s) {found_split}"
                            )
                        idx += 2
                        continue
                if tok.startswith("--split-string="):
                    found_split = sorted(p for p in COMMAND_PLACEHOLDER_TOKENS if p in tok.split("=", 1)[1])
                    if found_split:
                        raise ConfigError(
                            f"{label}: 'env --split-string' must not contain event placeholder(s) {found_split}"
                        )
                    idx += 1
                    continue
                if tok.startswith("-") or "=" in tok:
                    idx += 1
                    continue
                break
            continue

        if exe_name in _COMMAND_WRAPPER_BINARIES:
            used_wrapper = True
            # For generic wrappers (`timeout 10 bash -c ...`, `sudo -u ci ...`, `xargs sh -c ...`),
            # reject placeholders anywhere if a shell/interpreter/remote shell appears in the command,
            # or if the wrapper itself spawns a shell (`watch`, `su`, `xargs`).
            if exe_name in ("watch", "su", "xargs"):
                found_wrap = sorted({p for arg in parts[idx + 1 :] for p in COMMAND_PLACEHOLDER_TOKENS if p in arg})
                if found_wrap:
                    raise ConfigError(
                        f"{label}: wrapper command ({exe_name!r}) must not interpolate event placeholder(s) "
                        f"{found_wrap}; read GITHUB_PR_* env vars or stdin JSON instead"
                    )
            idx += 1
            # Advance past wrapper flags (and 1-token duration/priority/lock arguments) to find nested binary.
            while idx < len(parts):
                tok = parts[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok.startswith("-"):
                    idx += 1
                    continue
                # Look ahead: if current token is a pure number/duration (e.g., `timeout 10`, `nice 5`)
                # or a lockfile path before an executable, keep advancing only if a later shell/remote/wrapper exists.
                if exe_name == "timeout" and re.match(r"^\d+(?:\.\d+)?[smhd]?$", tok):
                    idx += 1
                    continue
                if exe_name in ("nice", "ionice", "taskset") and re.match(r"^[0-9a-fx,+-]+$", tok.lower()):
                    idx += 1
                    continue
                break
            continue
        break

    # Check if ANY token after a wrapper is a shell, interpreter, or remote shell (handles arbitrary wrapper flags
    # like `flock /tmp/l bash -c ...` or `sudo -u runner python3 -c ...`).
    if used_wrapper:
        if idx < len(parts):
            found_nested_exe = sorted(tok for tok in COMMAND_PLACEHOLDER_TOKENS if tok in parts[idx])
            if found_nested_exe:
                raise ConfigError(
                    f"{label}: wrapped executable token must not contain event placeholder(s) {found_nested_exe}"
                )
        for scan_i in range(idx, len(parts)):
            scan_exe = _exe_basename(parts[scan_i])
            s_shell, s_interp = _is_shell_or_interpreter(scan_exe)
            s_remote = (
                scan_exe in _REMOTE_SHELL_BINARIES
                or (scan_exe == "gcloud" and "ssh" in [p.lower() for p in parts[scan_i + 1 : scan_i + 5]])
                or (scan_exe == "tailscale" and scan_i + 1 < len(parts) and parts[scan_i + 1].lower() == "ssh")
            )
            if s_shell or s_interp or s_remote:
                found_all = sorted({tok for arg in parts[scan_i:] for tok in COMMAND_PLACEHOLDER_TOKENS if tok in arg})
                if found_all:
                    raise ConfigError(
                        f"{label}: wrapped {scan_exe!r} command must not interpolate event placeholder(s) "
                        f"{found_all}; read GITHUB_PR_* env vars or stdin JSON instead"
                    )
                return

    if idx >= len(parts):
        return

    target_exe = _exe_basename(parts[idx])
    rest = parts[idx + 1 :]

    is_remote_shell = (
        target_exe in _REMOTE_SHELL_BINARIES
        or (target_exe == "gcloud" and "ssh" in [p.lower() for p in rest[:4]])
        or (target_exe == "tailscale" and bool(rest) and rest[0].lower() == "ssh")
    )
    if is_remote_shell:
        found_remote = sorted({tok for arg in rest for tok in COMMAND_PLACEHOLDER_TOKENS if tok in arg})
        if found_remote:
            raise ConfigError(
                f"{label}: remote shell command ({target_exe!r}) concatenates arguments on the remote shell and "
                f"must not interpolate event placeholder(s) {found_remote}; pass stdin JSON instead"
            )
        return

    is_shell, is_interp = _is_shell_or_interpreter(target_exe)
    if not (is_shell or is_interp):
        return

    # Scan options without being fooled by option-taking flags (`bash -euo pipefail -c ...`, `python3 -W ignore -c ...`).
    _SHELL_OPTS_WITH_ARG = frozenset({"-o", "+o", "-O", "+O"})
    _INTERP_OPTS_WITH_ARG = frozenset({"-w", "-x", "-m", "-q", "-r", "--require", "--import", "--loader"})
    j = 0
    while j < len(rest):
        arg = rest[j]
        low = arg.lower()
        if arg == "--":
            break
        code_arg: str | None = None
        if low in ("-c", "-e", "--eval", "--command", "-command", "/c", "/k"):
            if j + 1 < len(rest):
                code_arg = rest[j + 1]
        elif low.startswith(("--eval=", "--command=")):
            code_arg = arg.split("=", 1)[1]
        elif is_shell and (arg.startswith("-") or arg.startswith("+")) and not arg.startswith("--") and len(arg) > 1:
            # Check bundled shell flags like `-lc`, `-ic`, `-xc`, `-euoc`, or attached `-cecho {pr_title}`
            c_pos = arg.find("c", 1) if arg.startswith("-") else -1
            if c_pos != -1:
                suffix = arg[c_pos + 1 :]
                if suffix:
                    code_arg = suffix
                elif j + 1 < len(rest):
                    code_arg = rest[j + 1]
            elif arg in _SHELL_OPTS_WITH_ARG or (arg.startswith("-") and arg.endswith(("o", "O"))):
                # e.g., `bash -euo pipefail -c ...` -> skip `pipefail` option value and keep scanning!
                j += 2
                continue
        elif is_interp and low in _INTERP_OPTS_WITH_ARG:
            # e.g., `python3 -W ignore -c ...` -> skip `ignore` option value and keep scanning!
            j += 2
            continue
        elif not arg.startswith("-"):
            # Reached script file path (e.g., `python script.py {pr_title}`) -> subsequent args are argv data, not code.
            break

        if code_arg is not None:
            found_code = sorted(tok for tok in COMMAND_PLACEHOLDER_TOKENS if tok in code_arg)
            if found_code:
                raise ConfigError(
                    f"{label}: {target_exe!r} inline code argument must not contain event placeholder(s) {found_code} "
                    "(code injection risk); pass '{...}' as a separate positional argv after the code string "
                    "or read GITHUB_PR_* env vars / stdin JSON"
                )
            return
        j += 1


def _is_positive_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value > 0
        and value == value  # reject NaN
        and value != float("inf")
    )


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
                    "(shell injection risk); use array syntax e.g. command = ['cmd', '--', '{pr_title}'] "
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
        if disallow_shell_placeholders:
            validate_array_command_placeholders(parts, label=label)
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
            pass_env = _parse_str_list(entry.get("pass_env", []), label=label, field_name="pass_env")
            for ev_var in pass_env:
                if not _ENV_NAME_RE.match(ev_var):
                    raise ConfigError(f"{label}: invalid pass_env variable name {ev_var!r}")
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
                    pass_env=pass_env,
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
    allow_unsigned: bool = False
    max_body_bytes: int = 5_242_880
    max_concurrent_connections: int = 64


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
    ignore_forks: bool | None = None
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
    pass_env: tuple[str, ...] = ()
    timeout_seconds: float | None = 300.0
    kill_grace_seconds: float = 30.0
    concurrency: ConcurrencyPolicy = "per_pr_queue"
    pass_event_stdin: bool = True
    outputs: tuple[OutputConfig, ...] = ()
    inherit_outputs: bool = True


@dataclass(frozen=True)
class GitHubPRBotConfig:
    """Top-level configuration for the GitHub PR subscriber bot (direct HTTP webhook only)."""

    rules: tuple[RuleConfig, ...]
    server: ServerConfig | None = None
    outputs: tuple[OutputConfig, ...] = ()
    state_file: Path | None = None
    required_checks: dict[str, tuple[str, ...]] = field(default_factory=dict)
    allowed_authors: tuple[str, ...] = ()
    allowed_senders: tuple[str, ...] = ()
    allowed_author_associations: tuple[str, ...] = ()
    ignore_forks: bool | None = None
    log_level: str = "INFO"
    dedup_cache_size: int = 1000
    source_path: Path | None = None

    @property
    def has_active_subscriber(self) -> bool:
        return self.server is not None and self.server.enabled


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

    raw_allow_unsigned = raw.get("allow_unsigned", False)
    if not isinstance(raw_allow_unsigned, bool):
        raise ConfigError("[server].allow_unsigned must be a boolean")

    raw_max_body = raw.get("max_body_bytes", 5_242_880)
    if not isinstance(raw_max_body, int) or isinstance(raw_max_body, bool) or raw_max_body <= 0:
        raise ConfigError("[server].max_body_bytes must be a positive integer")

    raw_max_conn = raw.get("max_concurrent_connections", 64)
    if not isinstance(raw_max_conn, int) or isinstance(raw_max_conn, bool) or raw_max_conn <= 0:
        raise ConfigError("[server].max_concurrent_connections must be a positive integer")

    return ServerConfig(
        enabled=raw_enabled,
        host=host,
        port=raw_port,
        path=raw_path,
        health_path=raw_health_path,
        secret=secret,
        allow_unsigned=raw_allow_unsigned,
        max_body_bytes=raw_max_body,
        max_concurrent_connections=raw_max_conn,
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
    if "relay" in data:
        raise ConfigError(
            "[relay] (SSE relay) has been removed for security reasons; use [server] with HMAC-SHA256 "
            "(and `gh webhook forward`, Tailscale Funnel, or Cloudflare Tunnel for NAT traversal)."
        )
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
    raw_global_ignore_forks: bool | None = None
    if "ignore_forks" in data:
        val_gif = data["ignore_forks"]
        if not isinstance(val_gif, bool):
            raise ConfigError("'ignore_forks' must be a boolean")
        raw_global_ignore_forks = val_gif

    server = _parse_server(data["server"]) if "server" in data else None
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

        raw_ignore_forks: bool | None = None
        if "ignore_forks" in entry:
            val_if = entry["ignore_forks"]
            if not isinstance(val_if, bool):
                raise ConfigError(f"{rule_label}: 'ignore_forks' must be a boolean")
            raw_ignore_forks = val_if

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
        pass_env = _parse_str_list(entry.get("pass_env", []), label=rule_label, field_name="pass_env")
        for ev_var in pass_env:
            if not _ENV_NAME_RE.match(ev_var):
                raise ConfigError(f"{rule_label}: invalid pass_env variable name {ev_var!r}")

        raw_timeout = entry.get("timeout_seconds", 300.0)
        timeout_seconds: float | None = None
        if raw_timeout is not None:
            if not _is_positive_number(raw_timeout):
                raise ConfigError(f"{rule_label}: 'timeout_seconds' must be a positive number")
            assert isinstance(raw_timeout, (int, float))
            timeout_seconds = float(raw_timeout)

        raw_kill_grace = entry.get("kill_grace_seconds", 30.0)
        if not _is_positive_number(raw_kill_grace):
            raise ConfigError(f"{rule_label}: 'kill_grace_seconds' must be a positive number")
        assert isinstance(raw_kill_grace, (int, float))
        kill_grace_seconds = float(raw_kill_grace)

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
                pass_env=pass_env,
                timeout_seconds=timeout_seconds,
                kill_grace_seconds=kill_grace_seconds,
                concurrency=concurrency,
                pass_event_stdin=raw_pass_stdin,
                outputs=rule_outputs,
                inherit_outputs=raw_inherit_outputs,
            )
        )

    cfg = GitHubPRBotConfig(
        rules=tuple(rules),
        server=server,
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
        raise ConfigError("[server] must be configured and enabled (SSE [relay] is disabled)")

    assert cfg.server is not None
    if cfg.server.host.lower() not in _LOOPBACK_HOSTS and cfg.server.secret is None:
        raise ConfigError(
            f"[server].secret is required when binding non-loopback host {cfg.server.host!r} "
            "(allow_unsigned is only permitted on loopback hosts)"
        )
    # GITHUB_PR-06: Always require [server].secret by default (even for loopback jsonl/state_file/webhook
    # deployments) unless `allow_unsigned = true` is explicitly opted into on loopback.
    if cfg.server.secret is None and not cfg.server.allow_unsigned:
        raise ConfigError(
            "[server].secret is required (set secret = '${GITHUB_WEBHOOK_SECRET}' or explicitly opt in with "
            "allow_unsigned = true on loopback for local routing-only testing)"
        )
    has_any_command = (
        any(r.enabled and r.command is not None for r in cfg.rules)
        or any(o.type == "command" for o in cfg.outputs)
        or any(r.enabled and any(o.type == "command" for o in r.outputs) for r in cfg.rules)
    )
    if cfg.server.allow_unsigned and has_any_command:
        raise ConfigError(
            "[server].allow_unsigned = true is prohibited when any rule or output executes a host command; "
            "configure [server].secret = '${GITHUB_WEBHOOK_SECRET}' instead"
        )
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
