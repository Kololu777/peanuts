"""CLI tests for `bots.cron.cli`."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from bots.cron.cli import main


def test_init_validate_and_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "cron.toml"

    assert main(["init", "-o", str(cfg_path)]) == 0
    assert cfg_path.is_file()
    assert "Wrote starter config" in capsys.readouterr().out

    # Second init without --force fails
    assert main(["init", "-o", str(cfg_path)]) == 1
    assert "already exists" in capsys.readouterr().err

    # With --force succeeds
    assert main(["init", "-o", str(cfg_path), "--force"]) == 0
    capsys.readouterr()

    assert main(["validate", "-c", str(cfg_path)]) == 0
    assert "OK: 1 job(s) loaded" in capsys.readouterr().out

    assert main(["list", "-c", str(cfg_path)]) == 0
    out = capsys.readouterr().out
    assert "heartbeat" in out
    assert "*/5 * * * *" in out


def test_validate_via_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = tmp_path / "cron.toml"
    cfg_path.write_text(
        """
[[jobs]]
name = "ping"
schedule = "@daily"
command = ["echo", "pong"]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("CRON_BOT_CONFIG", str(cfg_path))
    assert main(["validate"]) == 0
    assert "OK: 1 job(s) loaded" in capsys.readouterr().out


def test_run_once_success_and_missing_job(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "cron.toml"
    cfg_path.write_text(
        f"""
[[jobs]]
name = "greet"
schedule = "@daily"
command = ["{sys.executable}", "-c", "print('hello from cron cli')"]
""",
        encoding="utf-8",
    )

    assert main(["run-once", "-c", str(cfg_path), "greet"]) == 0
    assert capsys.readouterr().out.strip() == "hello from cron cli"

    assert main(["run-once", "-c", str(cfg_path), "unknown"]) == 1
    assert "not found" in capsys.readouterr().err


def test_missing_config_returns_exit_code_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CRON_BOT_CONFIG", raising=False)
    assert main(["validate"]) == 2
    assert "Config error" in capsys.readouterr().err


def test_clean_cli_orphans_and_specific_job(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "cron.toml"
    mem_dir = tmp_path / "memory"
    cfg_path.write_text(
        f"""
memory_dir = "{mem_dir}"

[[jobs]]
name = "keep"
schedule = "@daily"
command = ["echo", "ok"]
""",
        encoding="utf-8",
    )

    (mem_dir / "keep").mkdir(parents=True)
    (mem_dir / "orphan").mkdir(parents=True)

    # Dry-run shows orphan without removing it
    assert main(["clean", "-c", str(cfg_path), "--dry-run"]) == 0
    assert "Would remove" in capsys.readouterr().out
    assert (mem_dir / "orphan").is_dir()

    # Actual clean removes orphan and leaves keep
    assert main(["clean", "-c", str(cfg_path)]) == 0
    assert "Removed" in capsys.readouterr().out
    assert not (mem_dir / "orphan").exists()
    assert (mem_dir / "keep").is_dir()

    # Clean specific job resets its memory; running again is still a clean 0
    assert main(["clean", "-c", str(cfg_path), "--job", "keep"]) == 0
    assert "Removed" in capsys.readouterr().out
    assert not (mem_dir / "keep").exists()

    assert main(["clean", "-c", str(cfg_path), "--job", "keep"]) == 0
    assert "Already clean" in capsys.readouterr().out
