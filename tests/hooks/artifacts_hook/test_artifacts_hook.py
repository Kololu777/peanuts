"""Tests for `hooks.artifacts_hook`."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from hooks.artifacts_hook.cli import format_session_start_response, main
from hooks.artifacts_hook.config import ConfigError, load_config, parse_config_dict, render_message


def test_load_flat_artifacts_toml(tmp_path: Path) -> None:
    cfg_file = tmp_path / "artifacts.toml"
    cfg_file.write_text('enabled = true\ndir = "./my-artifacts"\n', encoding="utf-8")

    cfg = load_config(cfg_file)
    assert cfg.enabled is True
    assert cfg.dir == (tmp_path / "my-artifacts").resolve()
    msg = render_message(cfg)
    assert msg is not None
    assert str(cfg.dir) in msg
    assert "React/Next/Vite" in msg


def test_load_nested_artifacts_table(tmp_path: Path) -> None:
    cfg_file = tmp_path / "artifacts.toml"
    cfg_file.write_text('[artifacts]\nenabled = true\ndir = "./nested"\n', encoding="utf-8")

    cfg = load_config(cfg_file)
    assert cfg.enabled is True
    assert cfg.dir == (tmp_path / "nested").resolve()


def test_disabled_returns_empty_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "artifacts.toml"
    cfg_file.write_text('enabled = false\ndir = "./out"\n', encoding="utf-8")
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))

    rc = main(["session-start", "-c", str(cfg_file), "--provider", "agy"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {}


@pytest.mark.parametrize("provider", ["agy", "claude", "codex"])
def test_session_start_cli_provider_contracts(
    provider: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_file = tmp_path / "artifacts.toml"
    cfg_file.write_text('enabled = true\ndir = "./html-out"\n', encoding="utf-8")
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))

    rc = main(["session-start", "-c", str(cfg_file), "--provider", provider])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    expected_dir = str((tmp_path / "html-out").resolve())
    if provider == "agy":
        assert expected_dir in payload["injectSteps"][0]["systemMessage"]["systemMessage"]
    else:
        assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        assert expected_dir in payload["hookSpecificOutput"]["additionalContext"]


def test_test_fire_cli_all_providers(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_file = tmp_path / "artifacts.toml"
    cfg_file.write_text('enabled = true\ndir = "./html-out"\n', encoding="utf-8")

    rc = main(["test-fire", "-c", str(cfg_file), "--provider", "all"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[PASS] agy" in out
    assert "[PASS] claude" in out
    assert "[PASS] codex" in out


def test_format_session_start_empty_message() -> None:
    assert format_session_start_response("agy", None) == {}
    assert format_session_start_response("claude", "") == {}


@pytest.mark.parametrize(
    "raw",
    [
        {"unknown": 1},
        {"enabled": "yes"},
        {"dir": 123},
        {"template": "   "},
        {"artifacts": "not-a-table"},
    ],
)
def test_invalid_artifacts_config_raises(raw: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        parse_config_dict(raw)
