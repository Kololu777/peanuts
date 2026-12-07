"""Tests for `hooks.report_hook.config`."""

from __future__ import annotations

from pathlib import Path

import pytest

from hooks.report_hook.config import ConfigError, load_config, parse_config_dict


def test_parse_defaults() -> None:
    cfg = parse_config_dict({})
    assert cfg.enabled is True
    assert cfg.trigger.mode == "any"
    assert cfg.trigger.min_duration_seconds == 300.0
    assert cfg.trigger.min_tool_calls == 15
    assert cfg.trigger.min_changed_files == 4
    assert cfg.trigger.min_changed_lines == 150
    assert cfg.trigger.skip_subagents is True
    assert cfg.trigger.require_changes is False
    assert cfg.prompt.skill_name == "report-skill"
    assert cfg.state.log_decisions is True


def test_load_example_toml() -> None:
    example = Path(__file__).resolve().parents[3] / "src" / "hooks" / "report_hook" / "report-hook.example.toml"
    cfg = load_config(example)
    assert cfg.enabled is True
    assert cfg.prompt.skill_name == "report-skill"
    assert cfg.source_path == example.resolve()


def test_relative_state_dir_resolves_against_config_dir(tmp_path: Path) -> None:
    cfg_file = tmp_path / "report-hook.toml"
    cfg_file.write_text(
        """
[trigger]
mode = "all"
min_duration_seconds = 60
min_tool_calls = 5
min_changed_files = 0
min_changed_lines = 0

[prompt]
skill_name = "my-custom-report"

[state]
state_dir = "./local-state"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.trigger.mode == "all"
    assert cfg.trigger.active_thresholds() == {"min_duration_seconds": 60.0, "min_tool_calls": 5}
    assert cfg.prompt.skill_name == "my-custom-report"
    assert cfg.state.state_dir == (tmp_path / "local-state").resolve()


@pytest.mark.parametrize(
    "raw_dict",
    [
        {"unknown_key": 1},
        {"enabled": "yes"},
        {"trigger": {"mode": "xor"}},
        {"trigger": {"min_duration_seconds": -1}},
        {"trigger": {"min_tool_calls": True}},
        {"trigger": {"unknown_rule": 5}},
        {"trigger": {"skip_subagents": "yes"}},
        {"trigger": {"require_changes": 1}},
        {"prompt": {"skill_name": "   "}},
        {"state": {"max_log_entries": -5}},
        {"artifacts": {"config": 123}},
    ],
)
def test_invalid_configs_raise_config_error(raw_dict: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        parse_config_dict(raw_dict)


def test_sibling_artifacts_toml_is_not_implicitly_loaded(tmp_path: Path) -> None:
    """Without explicit `[artifacts]` in report-hook.toml, output path is left to Agent defaults."""
    (tmp_path / "artifacts.toml").write_text(
        'enabled = true\ndir = "./shared-artifacts"\n',
        encoding="utf-8",
    )
    cfg_file = tmp_path / "report-hook.toml"
    cfg_file.write_text("enabled = true\n", encoding="utf-8")

    cfg = load_config(cfg_file)
    assert cfg.artifacts.dir is None
    assert cfg.artifacts.inject_on_session_start is True


def test_report_hook_artifacts_override_shared_artifacts_toml(tmp_path: Path) -> None:
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    (shared_dir / "artifacts.toml").write_text(
        '[artifacts]\ndir = "./from-shared"\ninject_on_session_start = false\n',
        encoding="utf-8",
    )
    cfg_dir = tmp_path / "hooks"
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "report-hook.toml"
    cfg_file.write_text(
        """
[artifacts]
config = "../shared/artifacts.toml"
dir = "./override-dir"
""",
        encoding="utf-8",
    )

    cfg = load_config(cfg_file)
    assert cfg.artifacts.dir == (cfg_dir / "override-dir").resolve()
    assert cfg.artifacts.inject_on_session_start is False


def test_missing_explicit_artifacts_config_raises(tmp_path: Path) -> None:
    cfg_file = tmp_path / "report-hook.toml"
    cfg_file.write_text('[artifacts]\nconfig = "./nonexistent.toml"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="Shared artifacts config file not found"):
        load_config(cfg_file)
