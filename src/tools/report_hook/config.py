"""TOML configuration loader and validator for the report-hook tool (stdlib only)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

TriggerMode = Literal["any", "all"]
DiffScope = Literal["turn", "repo"]

DEFAULT_PROMPT_TEMPLATE = (
    "今回の作業が発火条件を満たしました（{matched_rules} / {summary}）。\n"
    "スキル `{skill_name}` に従って人間向けの作業報告書を作成し、完了したら報告してください。"
)

DEFAULT_STATE_DIR = "~/.cache/peanuts-report-hook"

_VALID_TOP_KEYS = frozenset({"enabled", "trigger", "prompt", "state"})
_VALID_TRIGGER_KEYS = frozenset(
    {
        "mode",
        "diff_scope",
        "min_duration_seconds",
        "min_tool_calls",
        "min_assistant_turns",
        "min_changed_files",
        "min_changed_lines",
        "respect_gitignore",
        "exclude_paths",
        "include_untracked",
        "cooldown_seconds",
    }
)
_VALID_PROMPT_KEYS = frozenset({"skill_name", "template"})
_VALID_STATE_KEYS = frozenset({"state_dir", "log_decisions", "max_log_entries"})


class ConfigError(ValueError):
    """Raised when a report-hook TOML configuration file is invalid."""


def _is_non_negative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_non_negative_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _resolve_path(raw: str, base_dir: Path | None) -> Path:
    expanded = Path(raw).expanduser()
    if base_dir is not None and not expanded.is_absolute():
        return (base_dir / expanded).resolve()
    return expanded


@dataclass(frozen=True)
class TriggerConfig:
    """Configurable threshold rules determining when the hook fires."""

    mode: TriggerMode = "any"
    diff_scope: DiffScope = "turn"
    min_duration_seconds: float = 300.0
    min_tool_calls: int = 15
    min_assistant_turns: int = 0
    min_changed_files: int = 4
    min_changed_lines: int = 150
    respect_gitignore: bool = True
    exclude_paths: tuple[str, ...] = ("*.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml")
    include_untracked: bool = True
    cooldown_seconds: float = 0.0

    def active_thresholds(self) -> dict[str, int | float]:
        """Return only thresholds that are enabled (> 0)."""
        active: dict[str, int | float] = {}
        if self.min_duration_seconds > 0:
            active["min_duration_seconds"] = self.min_duration_seconds
        if self.min_tool_calls > 0:
            active["min_tool_calls"] = self.min_tool_calls
        if self.min_assistant_turns > 0:
            active["min_assistant_turns"] = self.min_assistant_turns
        if self.min_changed_files > 0:
            active["min_changed_files"] = self.min_changed_files
        if self.min_changed_lines > 0:
            active["min_changed_lines"] = self.min_changed_lines
        return active


@dataclass(frozen=True)
class PromptConfig:
    """Guidance prompt injected when the hook fires."""

    skill_name: str = "report-skill"
    template: str = DEFAULT_PROMPT_TEMPLATE


@dataclass(frozen=True)
class StateConfig:
    """Local state directory for printer tests, cooldowns, and decision audit logs."""

    state_dir: Path
    log_decisions: bool = True
    max_log_entries: int = 200


@dataclass(frozen=True)
class ReportHookConfig:
    """Top-level configuration for `tools.report_hook`."""

    enabled: bool = True
    trigger: TriggerConfig = TriggerConfig()
    prompt: PromptConfig = PromptConfig()
    state: StateConfig = StateConfig(state_dir=Path(DEFAULT_STATE_DIR).expanduser())
    source_path: Path | None = None


def parse_config_dict(
    data: dict[str, object],
    *,
    base_dir: Path | None = None,
    source_path: Path | None = None,
) -> ReportHookConfig:
    """Validate a raw parsed TOML dictionary into a `ReportHookConfig`."""
    unknown_top = set(data.keys()) - _VALID_TOP_KEYS
    if unknown_top:
        raise ConfigError(f"Unknown top-level config keys: {sorted(unknown_top)}")

    raw_enabled = data.get("enabled", True)
    if not isinstance(raw_enabled, bool):
        raise ConfigError("'enabled' must be a boolean")

    # [trigger]
    raw_trigger = data.get("trigger", {})
    if not isinstance(raw_trigger, dict):
        raise ConfigError("'trigger' must be a table ([trigger])")
    unknown_trigger = set(raw_trigger.keys()) - _VALID_TRIGGER_KEYS
    if unknown_trigger:
        raise ConfigError(f"[trigger] has unknown keys: {sorted(unknown_trigger)}")

    raw_mode = raw_trigger.get("mode", "any")
    if raw_mode not in ("any", "all"):
        raise ConfigError(f"[trigger].mode must be 'any' or 'all', got {raw_mode!r}")
    mode: TriggerMode = "any" if raw_mode == "any" else "all"

    raw_diff_scope = raw_trigger.get("diff_scope", "turn")
    if raw_diff_scope not in ("turn", "repo"):
        raise ConfigError(f"[trigger].diff_scope must be 'turn' or 'repo', got {raw_diff_scope!r}")
    diff_scope: DiffScope = "turn" if raw_diff_scope == "turn" else "repo"

    raw_min_duration = raw_trigger.get("min_duration_seconds", 300.0)
    if not _is_non_negative_number(raw_min_duration):
        raise ConfigError("[trigger].min_duration_seconds must be a non-negative number")
    assert isinstance(raw_min_duration, (int, float))

    raw_min_tools = raw_trigger.get("min_tool_calls", 15)
    if not _is_non_negative_int(raw_min_tools):
        raise ConfigError("[trigger].min_tool_calls must be a non-negative integer")
    assert isinstance(raw_min_tools, int)

    raw_min_turns = raw_trigger.get("min_assistant_turns", 0)
    if not _is_non_negative_int(raw_min_turns):
        raise ConfigError("[trigger].min_assistant_turns must be a non-negative integer")
    assert isinstance(raw_min_turns, int)

    raw_min_files = raw_trigger.get("min_changed_files", 4)
    if not _is_non_negative_int(raw_min_files):
        raise ConfigError("[trigger].min_changed_files must be a non-negative integer")
    assert isinstance(raw_min_files, int)

    raw_min_lines = raw_trigger.get("min_changed_lines", 150)
    if not _is_non_negative_int(raw_min_lines):
        raise ConfigError("[trigger].min_changed_lines must be a non-negative integer")
    assert isinstance(raw_min_lines, int)

    raw_respect_gitignore = raw_trigger.get("respect_gitignore", True)
    if not isinstance(raw_respect_gitignore, bool):
        raise ConfigError("[trigger].respect_gitignore must be a boolean")

    raw_exclude = raw_trigger.get(
        "exclude_paths",
        ["*.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml"],
    )
    if not isinstance(raw_exclude, list) or not all(isinstance(item, str) and item.strip() for item in raw_exclude):
        raise ConfigError("[trigger].exclude_paths must be a list of non-empty glob/gitignore pattern strings")
    exclude_paths = tuple(item.strip() for item in raw_exclude)

    raw_include_untracked = raw_trigger.get("include_untracked", True)
    if not isinstance(raw_include_untracked, bool):
        raise ConfigError("[trigger].include_untracked must be a boolean")

    raw_cooldown = raw_trigger.get("cooldown_seconds", 0.0)
    if not _is_non_negative_number(raw_cooldown):
        raise ConfigError("[trigger].cooldown_seconds must be a non-negative number")
    assert isinstance(raw_cooldown, (int, float))

    trigger_cfg = TriggerConfig(
        mode=mode,
        diff_scope=diff_scope,
        min_duration_seconds=float(raw_min_duration),
        min_tool_calls=raw_min_tools,
        min_assistant_turns=raw_min_turns,
        min_changed_files=raw_min_files,
        min_changed_lines=raw_min_lines,
        respect_gitignore=raw_respect_gitignore,
        exclude_paths=exclude_paths,
        include_untracked=raw_include_untracked,
        cooldown_seconds=float(raw_cooldown),
    )

    # [prompt]
    raw_prompt = data.get("prompt", {})
    if not isinstance(raw_prompt, dict):
        raise ConfigError("'prompt' must be a table ([prompt])")
    unknown_prompt = set(raw_prompt.keys()) - _VALID_PROMPT_KEYS
    if unknown_prompt:
        raise ConfigError(f"[prompt] has unknown keys: {sorted(unknown_prompt)}")

    raw_skill = raw_prompt.get("skill_name", "report-skill")
    if not isinstance(raw_skill, str) or not raw_skill.strip():
        raise ConfigError("[prompt].skill_name must be a non-empty string")
    skill_name = raw_skill.strip()

    raw_template = raw_prompt.get("template", DEFAULT_PROMPT_TEMPLATE)
    if not isinstance(raw_template, str) or not raw_template.strip():
        raise ConfigError("[prompt].template must be a non-empty string")

    prompt_cfg = PromptConfig(skill_name=skill_name, template=raw_template)

    # [state]
    raw_state = data.get("state", {})
    if not isinstance(raw_state, dict):
        raise ConfigError("'state' must be a table ([state])")
    unknown_state = set(raw_state.keys()) - _VALID_STATE_KEYS
    if unknown_state:
        raise ConfigError(f"[state] has unknown keys: {sorted(unknown_state)}")

    raw_state_dir = raw_state.get("state_dir", DEFAULT_STATE_DIR)
    if not isinstance(raw_state_dir, str) or not raw_state_dir.strip():
        raise ConfigError("[state].state_dir must be a non-empty string")
    state_dir = _resolve_path(raw_state_dir.strip(), base_dir)

    raw_log_decisions = raw_state.get("log_decisions", True)
    if not isinstance(raw_log_decisions, bool):
        raise ConfigError("[state].log_decisions must be a boolean")

    raw_max_log = raw_state.get("max_log_entries", 200)
    if not _is_non_negative_int(raw_max_log):
        raise ConfigError("[state].max_log_entries must be a non-negative integer")
    assert isinstance(raw_max_log, int)

    state_cfg = StateConfig(
        state_dir=state_dir,
        log_decisions=raw_log_decisions,
        max_log_entries=raw_max_log,
    )

    return ReportHookConfig(
        enabled=raw_enabled,
        trigger=trigger_cfg,
        prompt=prompt_cfg,
        state=state_cfg,
        source_path=source_path,
    )


def _toml_quote(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\b", "\\b")
        .replace("\f", "\\f")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _toml_multiline(value: str) -> str:
    if "\n" not in value or '"""' in value:
        return _toml_quote(value)
    escaped = value.replace("\\", "\\\\")
    if escaped.endswith('"'):
        escaped = escaped[:-1] + '\\"'
    return f'"""{escaped}"""'


def contract_home_path(path: Path) -> str:
    """Render a path under the user's home directory portably using `~/`."""
    resolved = path.expanduser().resolve()
    home = Path.home().resolve()
    try:
        rel = resolved.relative_to(home)
    except ValueError:
        return str(resolved)
    rel_posix = rel.as_posix()
    return "~" if rel_posix == "." else f"~/{rel_posix}"


def config_to_dict(cfg: ReportHookConfig) -> dict[str, object]:
    """Convert a `ReportHookConfig` into a JSON-serializable nested dictionary."""
    return {
        "enabled": cfg.enabled,
        "trigger": {
            "mode": cfg.trigger.mode,
            "diff_scope": cfg.trigger.diff_scope,
            "min_duration_seconds": cfg.trigger.min_duration_seconds,
            "min_tool_calls": cfg.trigger.min_tool_calls,
            "min_assistant_turns": cfg.trigger.min_assistant_turns,
            "min_changed_files": cfg.trigger.min_changed_files,
            "min_changed_lines": cfg.trigger.min_changed_lines,
            "respect_gitignore": cfg.trigger.respect_gitignore,
            "exclude_paths": list(cfg.trigger.exclude_paths),
            "include_untracked": cfg.trigger.include_untracked,
            "cooldown_seconds": cfg.trigger.cooldown_seconds,
        },
        "prompt": {
            "skill_name": cfg.prompt.skill_name,
            "template": cfg.prompt.template,
        },
        "state": {
            "state_dir": contract_home_path(cfg.state.state_dir),
            "log_decisions": cfg.state.log_decisions,
            "max_log_entries": cfg.state.max_log_entries,
        },
    }


def dump_config_toml(cfg: ReportHookConfig) -> str:
    """Serialize a `ReportHookConfig` to clean, readable TOML."""
    t = cfg.trigger
    p = cfg.prompt
    s = cfg.state
    exclude_rendered = ", ".join(_toml_quote(item) for item in t.exclude_paths)
    dur_val = int(t.min_duration_seconds) if float(t.min_duration_seconds).is_integer() else t.min_duration_seconds
    cd_val = int(t.cooldown_seconds) if float(t.cooldown_seconds).is_integer() else t.cooldown_seconds

    lines = [
        "# Peanuts standalone report-hook configuration",
        "# Generated / edited by peanuts-tool-report-hook",
        "",
        f"enabled = {'true' if cfg.enabled else 'false'}",
        "",
        "[trigger]",
        f"mode = {_toml_quote(t.mode)}",
        f"diff_scope = {_toml_quote(t.diff_scope)}",
        f"min_duration_seconds = {dur_val}",
        f"min_tool_calls = {t.min_tool_calls}",
        f"min_assistant_turns = {t.min_assistant_turns}",
        f"min_changed_files = {t.min_changed_files}",
        f"min_changed_lines = {t.min_changed_lines}",
        f"respect_gitignore = {'true' if t.respect_gitignore else 'false'}",
        f"exclude_paths = [{exclude_rendered}]",
        f"include_untracked = {'true' if t.include_untracked else 'false'}",
        f"cooldown_seconds = {cd_val}",
        "",
        "[prompt]",
        f"skill_name = {_toml_quote(p.skill_name)}",
        f"template = {_toml_multiline(p.template)}",
        "",
        "[state]",
        f"state_dir = {_toml_quote(contract_home_path(s.state_dir))}",
        f"log_decisions = {'true' if s.log_decisions else 'false'}",
        f"max_log_entries = {s.max_log_entries}",
        "",
    ]
    return "\n".join(lines)


def load_config(path: Path) -> ReportHookConfig:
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
