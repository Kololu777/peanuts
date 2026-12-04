"""Tests for CLI subcommands (`init`, `validate`, `guide`, `run`, `test-*`, `history`)."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from tools.report_hook.cli import main
from tools.report_hook.printer_test import run_live_printer_test


def test_cli_init_validate_guide_and_test_fire(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "report-hook.toml"

    # init
    assert main(["init", "-o", str(cfg_path)]) == 0
    assert cfg_path.is_file()
    capsys.readouterr()

    # validate
    assert main(["validate", "-c", str(cfg_path)]) == 0
    val_out = capsys.readouterr().out
    assert "OK (enabled)" in val_out
    assert "skill=report-skill" in val_out

    # guide (uvx hash-pinned output for agy, claude, codex + embedded TOML + printer test steps)
    assert main(["guide", "-c", str(cfg_path), "--ref", "deadbeef1234"]) == 0
    guide_md = capsys.readouterr().out
    assert "~/.gemini/config/hooks.json" in guide_md
    assert "~/.claude/settings.json" in guide_md
    assert "~/.codex/hooks.json" in guide_md
    assert (
        "uvx --from git+https://github.com/Kololu777/peanuts@deadbeef1234 peanuts-tool-report-hook run -c" in guide_md
    )
    assert "```toml" in guide_md
    assert "test-fire" in guide_md
    assert "test-live" in guide_md
    assert "--provider agy" in guide_md
    assert "--provider claude" in guide_md
    assert "--provider codex" in guide_md

    # test-fire
    assert main(["test-fire", "-c", str(cfg_path), "--provider", "all"]) == 0
    tf_out = capsys.readouterr().out
    assert "[PASS]" in tf_out
    assert "[FAIL]" not in tf_out


def test_guide_is_portable_and_does_not_leak_home_username(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "alice_home"
    cfg_path = fake_home / ".config" / "peanuts" / "report-hook.toml"
    cfg_path.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    assert main(["init", "-o", str(cfg_path)]) == 0
    capsys.readouterr()

    assert main(["guide", "-c", str(cfg_path)]) == 0
    guide_md = capsys.readouterr().out

    assert "~/.config/peanuts/report-hook.toml" in guide_md
    assert "$HOME/.config/peanuts/report-hook.toml" in guide_md
    assert "~/.cache/peanuts-report-hook" in guide_md
    assert "uvx --from git+https://github.com/Kololu777/peanuts@" in guide_md
    assert "peanuts-tool-report-hook" in guide_md
    assert "alice_home" not in guide_md
    assert "PYTHONPATH=" not in guide_md


def test_cli_arm_run_status_and_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "report-hook.toml"
    state_dir = tmp_path / "state"
    cfg_path.write_text(
        f"""
[trigger]
min_duration_seconds = 600
min_tool_calls = 20
min_changed_files = 0
min_changed_lines = 0

[prompt]
skill_name = "report-skill"

[state]
state_dir = "{state_dir}"
log_decisions = true
""",
        encoding="utf-8",
    )

    # 1. Arm one-shot printer test
    assert main(["test-arm", "-c", str(cfg_path), "--provider", "agy", "--ttl", "60"]) == 0
    arm_out = capsys.readouterr().out
    assert "ARMED printer test" in arm_out

    # 2. Pending before hook fires
    assert main(["test-status", "-c", str(cfg_path)]) == 2
    assert "[PENDING]" in capsys.readouterr().out

    # 3. Simulate agy invoking `run` via stdin JSON
    stdin_payload = json.dumps(
        {
            "conversationId": "conv-live-sim",
            "cwd": str(tmp_path),
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        }
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin_payload))
    assert main(["run", "-c", str(cfg_path), "--provider", "auto"]) == 0
    run_stdout = capsys.readouterr().out
    parsed = json.loads(run_stdout)
    assert parsed["decision"] == "continue"
    assert "PRINTER TEST OK" in parsed["reason"]

    # 4. test-status now passes!
    assert main(["test-status", "-c", str(cfg_path)]) == 0
    status_out = capsys.readouterr().out
    assert "PRINTER TEST PASSED" in status_out
    assert "provider=agy" in status_out

    # 5. history shows the printer_test entry
    assert main(["history", "-c", str(cfg_path)]) == 0
    hist_out = capsys.readouterr().out
    assert "printer_test" in hist_out
    assert "FIRE" in hist_out


def test_run_live_printer_test_with_mocked_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.report_hook.config import PromptConfig, ReportHookConfig, StateConfig, TriggerConfig
    from tools.report_hook.printer_test import run_hook_pipeline

    state_dir = tmp_path / "state"
    cfg = ReportHookConfig(
        enabled=True,
        trigger=TriggerConfig(min_duration_seconds=9999.0),
        prompt=PromptConfig(skill_name="report-skill"),
        state=StateConfig(state_dir=state_dir),
    )

    monkeypatch.setattr("shutil.which", lambda _bin: "/usr/bin/fake-agy")

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        # Simulate the CLI firing our Stop hook during execution
        out = run_hook_pipeline(
            cfg,
            {
                "conversationId": "conv-mock-live",
                "cwd": str(tmp_path),
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
            },
            provider="agy",
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=str(out.get("reason", "")), stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)

    result = run_live_printer_test(cfg, provider="agy", timeout_seconds=10.0, cwd=tmp_path)
    assert result.passed is True
    assert result.echoed_ack is True
    assert result.receipt is not None
    assert result.receipt.test_id == result.test_id
