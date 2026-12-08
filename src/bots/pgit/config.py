"""TOML configuration loader, 3-role presets, and future-proof LLM spec parser for `bots.pgit` (stdlib only)."""

from __future__ import annotations

import fnmatch
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypeVar

from bots.pgit.outputs import OutputConfig, OutputType, OutputWhen

_ChoiceT = TypeVar("_ChoiceT", bound=str)

RoleName = Literal["messenger", "copilot", "autopilot"]
ActionKind = Literal["report", "patch", "autofix"]
PRMode = Literal["auto", "draft", "none"]
ReviewSource = Literal["github", "local"]
ProviderName = Literal["agy", "claude", "codex"]
ProviderChoice = Literal["agy", "claude", "codex", "inherit", "auto"]
EffortLevel = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
CallerReturnMode = Literal["auto", "resume", "inbox"]
TaskKind = Literal["summary", "review", "fix"]

ALL_ROLES: tuple[RoleName, ...] = ("messenger", "copilot", "autopilot")
ALL_ACTIONS: tuple[ActionKind, ...] = ("report", "patch", "autofix")
ALL_PR_MODES: tuple[PRMode, ...] = ("auto", "draft", "none")
ALL_REVIEW_SOURCES: tuple[ReviewSource, ...] = ("github", "local")
ALL_PROVIDER_CHOICES: tuple[ProviderChoice, ...] = ("agy", "claude", "codex", "inherit", "auto")
ALL_EFFORTS: tuple[EffortLevel, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
ALL_CALLER_RETURN_MODES: tuple[CallerReturnMode, ...] = ("auto", "resume", "inbox")

_ROLE_DEFAULT_ACTION: dict[RoleName, ActionKind] = {
    "messenger": "report",
    "copilot": "patch",
    "autopilot": "autofix",
}

_VALID_TOP_KEYS = frozenset(
    {
        "enabled",
        "role",
        "llm",
        "llm_tasks",
        "pr",
        "review_by",
        "summon",
        "on_ci_fail",
        "on_review",
        "ignore_branches",
        "max_autofix_rounds",
        "caller_return",
        "desktop_notify",
        "state_dir",
        "ci_timeout_seconds",
        "ci_poll_interval_seconds",
        "bot_appear_timeout_seconds",
        "bot_complete_timeout_seconds",
        "agent_timeout_seconds",
        "repos",
        "outputs",
    }
)
_VALID_LLM_TABLE_KEYS = frozenset({"provider", "model", "effort", "extra_args"})
_VALID_LLM_TASKS_KEYS = frozenset({"summary", "review", "fix"})
_VALID_REPO_OVERRIDE_KEYS = frozenset(
    {
        "match",
        "enabled",
        "role",
        "llm",
        "llm_tasks",
        "pr",
        "review_by",
        "summon",
        "on_ci_fail",
        "on_review",
        "max_autofix_rounds",
    }
)
_OUTPUT_KEYS_BY_TYPE: dict[OutputType, frozenset[str]] = {
    "command": frozenset({"name", "type", "when", "command", "cwd", "env", "timeout_seconds"}),
    "webhook": frozenset({"name", "type", "when", "url", "headers", "payload", "timeout_seconds"}),
    "jsonl": frozenset({"name", "type", "when", "path"}),
}
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(ValueError):
    """Raised when `pgit.toml` or an inline CLI override is invalid."""


def _validate_choice(value: object, field_name: str, allowed: tuple[_ChoiceT, ...]) -> _ChoiceT:  # noqa: UP047
    if not isinstance(value, str):
        raise ConfigError(f"'{field_name}' must be a string (one of {', '.join(allowed)})")
    cleaned = value.strip().lower()
    for item in allowed:
        if cleaned == item:
            return item
    raise ConfigError(f"Invalid {field_name} {value!r}; expected one of: {', '.join(allowed)}")


def _validate_positive_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
        raise ConfigError(f"'{field_name}' must be a positive number")
    return float(value)


def _validate_non_negative_int(value: object, field_name: str, *, max_value: int = 10) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > max_value:
        raise ConfigError(f"'{field_name}' must be an integer between 0 and {max_value}")
    return value


def _validate_string_tuple(value: object, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"'{field_name}' must be an array of non-empty strings")
    items: list[str] = []
    for v in value:
        if not isinstance(v, str) or not v.strip():
            raise ConfigError(f"'{field_name}' must be an array of non-empty strings")
        items.append(v.strip())
    return tuple(items)


@dataclass(frozen=True)
class LLMSpec:
    """Unified provider + optional model + optional reasoning effort specification.

    Model names are never restricted to a hardcoded enum so new CLI models work
    without code changes. Omitting `model` delegates to the target CLI's own default.
    """

    provider: ProviderChoice = "auto"
    model: str | None = None
    effort: EffortLevel | None = None
    extra_args: tuple[str, ...] = ()

    def to_shorthand(self) -> str:
        base = self.provider if not self.model else f"{self.provider}/{self.model}"
        return f"{base}@{self.effort}" if self.effort else base


def parse_llm_spec(raw: object, field_name: str = "llm") -> LLMSpec:
    """Parse either shorthand `"<provider>[/<model>][@<effort>]"` or `{provider, model, effort, extra_args}`."""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ConfigError(f"'{field_name}' must not be empty")

        effort: EffortLevel | None = None
        head = text
        if "@" in text:
            left, right = text.rsplit("@", 1)
            if not left.strip() or not right.strip():
                raise ConfigError(f"Invalid LLM spec {raw!r} in '{field_name}'")
            effort = _validate_choice(right, f"{field_name}.effort", ALL_EFFORTS)
            head = left.strip()

        if "/" in head:
            prov_raw, model_raw = head.split("/", 1)
            provider = _validate_choice(prov_raw, f"{field_name}.provider", ALL_PROVIDER_CHOICES)
            model = model_raw.strip()
            if not model:
                raise ConfigError(f"Model name after '/' must not be empty in '{field_name}': {raw!r}")
        else:
            provider = _validate_choice(head, f"{field_name}.provider", ALL_PROVIDER_CHOICES)
            model = None

        return LLMSpec(provider=provider, model=model, effort=effort)

    if isinstance(raw, Mapping):
        unknown = set(raw.keys()) - _VALID_LLM_TABLE_KEYS
        if unknown:
            raise ConfigError(f"Unknown keys in '{field_name}': {', '.join(sorted(str(k) for k in unknown))}")
        provider = (
            _validate_choice(raw["provider"], f"{field_name}.provider", ALL_PROVIDER_CHOICES)
            if "provider" in raw
            else "auto"
        )
        model_val = raw.get("model")
        if model_val is not None:
            if not isinstance(model_val, str) or not model_val.strip():
                raise ConfigError(f"'{field_name}.model' must be a non-empty string when provided")
            model = model_val.strip()
        else:
            model = None

        effort_val = raw.get("effort")
        effort = _validate_choice(effort_val, f"{field_name}.effort", ALL_EFFORTS) if effort_val is not None else None
        extra_raw = raw.get("extra_args")
        extra_args = _validate_string_tuple(extra_raw, f"{field_name}.extra_args") if extra_raw is not None else ()
        return LLMSpec(provider=provider, model=model, effort=effort, extra_args=extra_args)

    raise ConfigError(f"'{field_name}' must be a shorthand string (e.g. 'agy@high') or inline table")


@dataclass(frozen=True)
class LLMTasksConfig:
    """Optional per-task LLM overrides (`summary`, `review`, `fix`)."""

    summary: LLMSpec | None = None
    review: LLMSpec | None = None
    fix: LLMSpec | None = None

    def resolve(self, task: TaskKind, fallback: LLMSpec) -> LLMSpec:
        if task == "summary" and self.summary is not None:
            return self.summary
        if task == "review" and self.review is not None:
            return self.review
        if task == "fix" and self.fix is not None:
            return self.fix
        return fallback

    def merge_with(self, override: LLMTasksConfig | None) -> LLMTasksConfig:
        if override is None:
            return self
        return LLMTasksConfig(
            summary=override.summary if override.summary is not None else self.summary,
            review=override.review if override.review is not None else self.review,
            fix=override.fix if override.fix is not None else self.fix,
        )


def _parse_llm_tasks(raw: object, field_name: str = "llm_tasks") -> LLMTasksConfig:
    if not isinstance(raw, Mapping):
        raise ConfigError(f"'{field_name}' must be a TOML table")
    unknown = set(raw.keys()) - _VALID_LLM_TASKS_KEYS
    if unknown:
        raise ConfigError(f"Unknown keys in '{field_name}': {', '.join(sorted(str(k) for k in unknown))}")
    return LLMTasksConfig(
        summary=parse_llm_spec(raw["summary"], f"{field_name}.summary") if "summary" in raw else None,
        review=parse_llm_spec(raw["review"], f"{field_name}.review") if "review" in raw else None,
        fix=parse_llm_spec(raw["fix"], f"{field_name}.fix") if "fix" in raw else None,
    )


def _parse_review_by(raw: object, field_name: str = "review_by") -> tuple[ReviewSource, ...]:
    if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
        raise ConfigError(f"'{field_name}' must be an array of review sources ('github', 'local')")
    seen: list[ReviewSource] = []
    for item in raw:
        src = _validate_choice(item, field_name, ALL_REVIEW_SOURCES)
        if src not in seen:
            seen.append(src)
    return tuple(seen)


@dataclass(frozen=True)
class RepoOverrideConfig:
    """Per-repository rule matched against `owner/repo` or local directory name."""

    match: str
    enabled: bool | None = None
    role: RoleName | None = None
    llm: LLMSpec | None = None
    llm_tasks: LLMTasksConfig | None = None
    pr: PRMode | None = None
    review_by: tuple[ReviewSource, ...] | None = None
    summon: tuple[str, ...] | None = None
    on_ci_fail: ActionKind | None = None
    on_review: ActionKind | None = None
    max_autofix_rounds: int | None = None


@dataclass(frozen=True)
class EffectivePolicy:
    """Resolved execution policy for a single push run after repo & CLI overrides."""

    enabled: bool
    role: RoleName
    llm: LLMSpec
    llm_tasks: LLMTasksConfig
    pr: PRMode
    review_by: tuple[ReviewSource, ...]
    summon: tuple[str, ...]
    on_ci_fail: ActionKind
    on_review: ActionKind
    max_autofix_rounds: int
    caller_return: CallerReturnMode
    desktop_notify: bool
    ci_timeout_seconds: float
    ci_poll_interval_seconds: float
    bot_appear_timeout_seconds: float
    bot_complete_timeout_seconds: float
    agent_timeout_seconds: float

    def llm_for(self, task: TaskKind) -> LLMSpec:
        return self.llm_tasks.resolve(task, self.llm)


@dataclass(frozen=True)
class PGitConfig:
    """Top-level configuration for `pgit` and `pgit-agent`."""

    enabled: bool = True
    role: RoleName = "messenger"
    llm: LLMSpec = field(default_factory=LLMSpec)
    llm_tasks: LLMTasksConfig = field(default_factory=LLMTasksConfig)
    pr: PRMode = "auto"
    review_by: tuple[ReviewSource, ...] = ("github", "local")
    summon: tuple[str, ...] = ()
    on_ci_fail: ActionKind | None = None
    on_review: ActionKind | None = None
    ignore_branches: tuple[str, ...] = ("main", "master")
    max_autofix_rounds: int = 2
    caller_return: CallerReturnMode = "auto"
    desktop_notify: bool = False
    state_dir: Path | None = None
    ci_timeout_seconds: float = 1800.0
    ci_poll_interval_seconds: float = 15.0
    bot_appear_timeout_seconds: float = 75.0
    bot_complete_timeout_seconds: float = 480.0
    agent_timeout_seconds: float = 600.0
    repos: tuple[RepoOverrideConfig, ...] = ()
    outputs: tuple[OutputConfig, ...] = ()
    source_path: Path | None = None

    def resolve_state_dir(self, environ: Mapping[str, str] | None = None) -> Path:
        env_map = os.environ if environ is None else environ
        env_override = env_map.get("PGIT_STATE_DIR", "").strip()
        if env_override:
            return Path(env_override).expanduser().resolve()
        if self.state_dir is not None:
            return self.state_dir
        xdg_state = env_map.get("XDG_STATE_HOME", "").strip()
        if xdg_state:
            return (Path(xdg_state).expanduser() / "peanuts-pgit").resolve()
        return (Path.home() / ".local" / "state" / "peanuts-pgit").resolve()

    def is_branch_ignored(self, branch: str) -> bool:
        return any(fnmatch.fnmatchcase(branch, pat) for pat in self.ignore_branches)

    def resolve_policy(
        self,
        *,
        github_repo: str = "",
        repo_name: str = "",
        cli_role: RoleName | None = None,
        cli_llm: LLMSpec | None = None,
    ) -> EffectivePolicy:
        enabled = self.enabled
        role = self.role
        llm = self.llm
        llm_tasks = self.llm_tasks
        pr = self.pr
        review_by = self.review_by
        summon = self.summon
        explicit_ci_action = self.on_ci_fail
        explicit_review_action = self.on_review
        max_rounds = self.max_autofix_rounds

        targets = [t for t in (github_repo.strip(), repo_name.strip()) if t]
        for rule in self.repos:
            if any(fnmatch.fnmatchcase(t, rule.match) for t in targets):
                if rule.enabled is not None:
                    enabled = rule.enabled
                if rule.role is not None:
                    role = rule.role
                    if rule.on_ci_fail is None:
                        explicit_ci_action = None
                    if rule.on_review is None:
                        explicit_review_action = None
                if rule.llm is not None:
                    llm = rule.llm
                if rule.llm_tasks is not None:
                    llm_tasks = llm_tasks.merge_with(rule.llm_tasks)
                if rule.pr is not None:
                    pr = rule.pr
                if rule.review_by is not None:
                    review_by = rule.review_by
                if rule.summon is not None:
                    summon = rule.summon
                if rule.on_ci_fail is not None:
                    explicit_ci_action = rule.on_ci_fail
                if rule.on_review is not None:
                    explicit_review_action = rule.on_review
                if rule.max_autofix_rounds is not None:
                    max_rounds = rule.max_autofix_rounds

        if cli_role is not None:
            role = cli_role
            explicit_ci_action = None
            explicit_review_action = None
        if cli_llm is not None:
            llm = cli_llm

        role_action = _ROLE_DEFAULT_ACTION[role]
        on_ci_fail = explicit_ci_action if explicit_ci_action is not None else role_action
        on_review = explicit_review_action if explicit_review_action is not None else role_action

        return EffectivePolicy(
            enabled=enabled,
            role=role,
            llm=llm,
            llm_tasks=llm_tasks,
            pr=pr,
            review_by=review_by,
            summon=summon,
            on_ci_fail=on_ci_fail,
            on_review=on_review,
            max_autofix_rounds=max_rounds,
            caller_return=self.caller_return,
            desktop_notify=self.desktop_notify,
            ci_timeout_seconds=self.ci_timeout_seconds,
            ci_poll_interval_seconds=self.ci_poll_interval_seconds,
            bot_appear_timeout_seconds=self.bot_appear_timeout_seconds,
            bot_complete_timeout_seconds=self.bot_complete_timeout_seconds,
            agent_timeout_seconds=self.agent_timeout_seconds,
        )


def _resolve_path(raw: str, base_dir: Path | None) -> Path:
    expanded = Path(raw).expanduser()
    if base_dir is not None and not expanded.is_absolute():
        return (base_dir / expanded).resolve()
    return expanded.resolve()


def _parse_output_item(raw: object, idx: int, base_dir: Path | None) -> OutputConfig:
    label = f"outputs[{idx}]"
    if not isinstance(raw, Mapping):
        raise ConfigError(f"'{label}' must be a TOML table")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ConfigError(f"'{label}.name' must match {_NAME_RE.pattern}")
    out_type = _validate_choice(raw.get("type"), f"{label}.type", ("command", "webhook", "jsonl"))
    allowed_keys = _OUTPUT_KEYS_BY_TYPE[out_type]
    unknown = set(raw.keys()) - allowed_keys
    if unknown:
        raise ConfigError(f"Unknown keys in '{label}' (type={out_type}): {', '.join(sorted(str(k) for k in unknown))}")
    when: OutputWhen = (
        _validate_choice(raw["when"], f"{label}.when", ("always", "on_success", "on_failure"))
        if "when" in raw
        else "always"
    )
    timeout = (
        _validate_positive_float(raw["timeout_seconds"], f"{label}.timeout_seconds")
        if "timeout_seconds" in raw
        else 30.0
    )

    if out_type == "jsonl":
        path_raw = raw.get("path")
        if not isinstance(path_raw, str) or not path_raw.strip():
            raise ConfigError(f"'{label}.path' is required for jsonl output")
        return OutputConfig(name=name, type="jsonl", when=when, path=_resolve_path(path_raw.strip(), base_dir))

    if out_type == "webhook":
        url_raw = raw.get("url")
        if not isinstance(url_raw, str) or not url_raw.strip():
            raise ConfigError(f"'{label}.url' is required for webhook output")
        headers_raw = raw.get("headers", {})
        if not isinstance(headers_raw, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in headers_raw.items()
        ):
            raise ConfigError(f"'{label}.headers' must be a string table")
        payload_raw = raw.get("payload")
        if payload_raw is not None and not isinstance(payload_raw, Mapping):
            raise ConfigError(f"'{label}.payload' must be a table when specified")
        return OutputConfig(
            name=name,
            type="webhook",
            when=when,
            url=url_raw.strip(),
            headers={str(k): str(v) for k, v in headers_raw.items()},
            payload={str(k): v for k, v in payload_raw.items()} if isinstance(payload_raw, Mapping) else None,
            timeout_seconds=timeout,
        )

    cmd_raw = raw.get("command")
    command = _validate_string_tuple(cmd_raw, f"{label}.command")
    if not command:
        raise ConfigError(f"'{label}.command' must not be empty")
    cwd_raw = raw.get("cwd")
    if cwd_raw is not None and (not isinstance(cwd_raw, str) or not cwd_raw.strip()):
        raise ConfigError(f"'{label}.cwd' must be a non-empty string")
    env_raw = raw.get("env", {})
    if not isinstance(env_raw, Mapping) or not all(
        isinstance(k, str) and _ENV_NAME_RE.match(k) and isinstance(v, str) for k, v in env_raw.items()
    ):
        raise ConfigError(f"'{label}.env' must map valid env var names to strings")
    return OutputConfig(
        name=name,
        type="command",
        when=when,
        command=command,
        cwd=_resolve_path(cwd_raw.strip(), base_dir) if isinstance(cwd_raw, str) else None,
        env={str(k): str(v) for k, v in env_raw.items()},
        timeout_seconds=timeout,
    )


def _parse_repo_override(raw: object, idx: int) -> RepoOverrideConfig:
    label = f"repos[{idx}]"
    if not isinstance(raw, Mapping):
        raise ConfigError(f"'{label}' must be a TOML table")
    unknown = set(raw.keys()) - _VALID_REPO_OVERRIDE_KEYS
    if unknown:
        raise ConfigError(f"Unknown keys in '{label}': {', '.join(sorted(str(k) for k in unknown))}")
    match = raw.get("match")
    if not isinstance(match, str) or not match.strip():
        raise ConfigError(f"'{label}.match' must be a non-empty string pattern (e.g. 'owner/repo*')")
    enabled = raw.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise ConfigError(f"'{label}.enabled' must be a boolean")
    return RepoOverrideConfig(
        match=match.strip(),
        enabled=enabled,
        role=_validate_choice(raw["role"], f"{label}.role", ALL_ROLES) if "role" in raw else None,
        llm=parse_llm_spec(raw["llm"], f"{label}.llm") if "llm" in raw else None,
        llm_tasks=_parse_llm_tasks(raw["llm_tasks"], f"{label}.llm_tasks") if "llm_tasks" in raw else None,
        pr=_validate_choice(raw["pr"], f"{label}.pr", ALL_PR_MODES) if "pr" in raw else None,
        review_by=_parse_review_by(raw["review_by"], f"{label}.review_by") if "review_by" in raw else None,
        summon=_validate_string_tuple(raw["summon"], f"{label}.summon") if "summon" in raw else None,
        on_ci_fail=_validate_choice(raw["on_ci_fail"], f"{label}.on_ci_fail", ALL_ACTIONS)
        if "on_ci_fail" in raw
        else None,
        on_review=_validate_choice(raw["on_review"], f"{label}.on_review", ALL_ACTIONS) if "on_review" in raw else None,
        max_autofix_rounds=_validate_non_negative_int(raw["max_autofix_rounds"], f"{label}.max_autofix_rounds")
        if "max_autofix_rounds" in raw
        else None,
    )


def parse_config_dict(
    data: Mapping[str, object],
    *,
    base_dir: Path | None = None,
    source_path: Path | None = None,
) -> PGitConfig:
    """Validate a raw parsed TOML dict into `PGitConfig`."""
    unknown = set(data.keys()) - _VALID_TOP_KEYS
    if unknown:
        raise ConfigError(f"Unknown keys in pgit config: {', '.join(sorted(str(k) for k in unknown))}")

    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("'enabled' must be a boolean")

    desktop_notify = data.get("desktop_notify", False)
    if not isinstance(desktop_notify, bool):
        raise ConfigError("'desktop_notify' must be a boolean")

    role = _validate_choice(data["role"], "role", ALL_ROLES) if "role" in data else "messenger"
    llm = parse_llm_spec(data["llm"], "llm") if "llm" in data else LLMSpec()
    llm_tasks = _parse_llm_tasks(data["llm_tasks"], "llm_tasks") if "llm_tasks" in data else LLMTasksConfig()
    pr = _validate_choice(data["pr"], "pr", ALL_PR_MODES) if "pr" in data else "auto"
    review_by: tuple[ReviewSource, ...] = (
        _parse_review_by(data["review_by"], "review_by") if "review_by" in data else ("github", "local")
    )
    summon = _validate_string_tuple(data["summon"], "summon") if "summon" in data else ()
    on_ci_fail = _validate_choice(data["on_ci_fail"], "on_ci_fail", ALL_ACTIONS) if "on_ci_fail" in data else None
    on_review = _validate_choice(data["on_review"], "on_review", ALL_ACTIONS) if "on_review" in data else None
    ignore_branches = (
        _validate_string_tuple(data["ignore_branches"], "ignore_branches")
        if "ignore_branches" in data
        else ("main", "master")
    )
    max_rounds = (
        _validate_non_negative_int(data["max_autofix_rounds"], "max_autofix_rounds")
        if "max_autofix_rounds" in data
        else 2
    )
    caller_return = (
        _validate_choice(data["caller_return"], "caller_return", ALL_CALLER_RETURN_MODES)
        if "caller_return" in data
        else "auto"
    )

    state_dir_raw = data.get("state_dir")
    if state_dir_raw is not None:
        if not isinstance(state_dir_raw, str) or not state_dir_raw.strip():
            raise ConfigError("'state_dir' must be a non-empty string")
        state_dir: Path | None = _resolve_path(state_dir_raw.strip(), base_dir)
    else:
        state_dir = None

    ci_timeout = (
        _validate_positive_float(data["ci_timeout_seconds"], "ci_timeout_seconds")
        if "ci_timeout_seconds" in data
        else 1800.0
    )
    ci_poll = (
        _validate_positive_float(data["ci_poll_interval_seconds"], "ci_poll_interval_seconds")
        if "ci_poll_interval_seconds" in data
        else 15.0
    )
    bot_appear = (
        _validate_positive_float(data["bot_appear_timeout_seconds"], "bot_appear_timeout_seconds")
        if "bot_appear_timeout_seconds" in data
        else 75.0
    )
    bot_complete = (
        _validate_positive_float(data["bot_complete_timeout_seconds"], "bot_complete_timeout_seconds")
        if "bot_complete_timeout_seconds" in data
        else 480.0
    )
    agent_timeout = (
        _validate_positive_float(data["agent_timeout_seconds"], "agent_timeout_seconds")
        if "agent_timeout_seconds" in data
        else 600.0
    )

    repos_raw = data.get("repos", [])
    if not isinstance(repos_raw, list):
        raise ConfigError("'repos' must be an array of [[repos]] tables")
    repos = tuple(_parse_repo_override(item, idx) for idx, item in enumerate(repos_raw))

    outputs_raw = data.get("outputs", [])
    if not isinstance(outputs_raw, list):
        raise ConfigError("'outputs' must be an array of [[outputs]] tables")
    outputs = tuple(_parse_output_item(item, idx, base_dir) for idx, item in enumerate(outputs_raw))
    seen_out_names: set[str] = set()
    for out in outputs:
        if out.name in seen_out_names:
            raise ConfigError(f"Duplicate output sink name: {out.name!r}")
        seen_out_names.add(out.name)

    return PGitConfig(
        enabled=enabled,
        role=role,
        llm=llm,
        llm_tasks=llm_tasks,
        pr=pr,
        review_by=review_by,
        summon=summon,
        on_ci_fail=on_ci_fail,
        on_review=on_review,
        ignore_branches=ignore_branches,
        max_autofix_rounds=max_rounds,
        caller_return=caller_return,
        desktop_notify=desktop_notify,
        state_dir=state_dir,
        ci_timeout_seconds=ci_timeout,
        ci_poll_interval_seconds=ci_poll,
        bot_appear_timeout_seconds=bot_appear,
        bot_complete_timeout_seconds=bot_complete,
        agent_timeout_seconds=agent_timeout,
        repos=repos,
        outputs=outputs,
        source_path=source_path,
    )


def default_config_path(environ: Mapping[str, str] | None = None) -> Path:
    """Return the XDG default path for `pgit.toml`."""
    env_map = os.environ if environ is None else environ
    xdg_cfg = env_map.get("XDG_CONFIG_HOME", "").strip()
    if xdg_cfg:
        return Path(xdg_cfg).expanduser() / "peanuts" / "pgit.toml"
    return Path.home() / ".config" / "peanuts" / "pgit.toml"


def load_config(path: Path) -> PGitConfig:
    """Load and strictly validate a `pgit.toml` file from disk."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ConfigError(f"pgit config file not found: {resolved}")
    try:
        raw_text = resolved.read_bytes().decode("utf-8")
        parsed = tomllib.loads(raw_text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse pgit config {resolved}: {exc}") from exc
    return parse_config_dict(parsed, base_dir=resolved.parent, source_path=resolved)


def load_or_default_config(
    explicit_path: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> PGitConfig:
    """Load `explicit_path` / `$PGIT_CONFIG` (must exist if specified), or XDG default if present, else zero-config defaults."""
    env_map = os.environ if environ is None else environ
    if explicit_path is not None:
        return load_config(Path(explicit_path))
    env_cfg = env_map.get("PGIT_CONFIG", "").strip()
    if env_cfg:
        return load_config(Path(env_cfg))
    candidate = default_config_path(env_map)
    if candidate.is_file():
        return load_config(candidate)
    return PGitConfig()


def render_starter_toml(role: RoleName = "messenger") -> str:
    """Render a concise, self-documenting starter `pgit.toml` for the chosen role."""
    llm_default = "agy@low" if role == "messenger" else "agy@high"
    return (
        "# Peanuts pgit (peanuts-git) configuration\n"
        "# Works zero-config too; place at ~/.config/peanuts/pgit.toml or set PGIT_CONFIG.\n"
        "# Note: Keep top-level keys above the first [table] header.\n\n"
        f'role = "{role}"              # "messenger" (summarize) | "copilot" (patch) | "autopilot" (autofix & push)\n'
        f'llm  = "{llm_default}"              # "<provider>[/<model>][@<effort>]" (omit model to auto-follow new CLI defaults)\n'
        '# pr = "auto"                # "auto" (Draft -> Ready on pass) | "draft" | "none"\n'
        '# review_by = ["github", "local"]\n'
        '# summon = []                # e.g. ["@codex review"]\n'
        '# ignore_branches = ["main", "master"]\n'
        "# max_autofix_rounds = 2\n\n"
        "# Optional: split light vs heavy tasks to save subscription quota & boost speed\n"
        "# [llm_tasks]\n"
        '# summary = "agy@low"        # CI/CodeRabbit summary & PR body generation\n'
        '# review  = "codex@high"     # Cross-model local code review\n'
        '# fix     = "agy@high"       # Isolated worktree patch / autofix\n\n'
        "# Per-repository overrides (optional):\n"
        "# [[repos]]\n"
        '# match = "owner/sandbox-*"\n'
        '# role = "autopilot"\n'
    )
