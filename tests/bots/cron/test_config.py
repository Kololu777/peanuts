"""Unit tests for `bots.cron.config`."""

from __future__ import annotations

from pathlib import Path

import pytest

from bots.cron.config import ConfigError, load_config, parse_config_dict


def test_load_example_config() -> None:
    example = Path(__file__).resolve().parents[3] / "src" / "bots" / "cron" / "cron.example.toml"
    cfg = load_config(example)
    assert cfg.timezone_name == "Asia/Tokyo"
    assert cfg.tick_seconds == 1.0
    assert cfg.log_level == "INFO"
    assert len(cfg.jobs) == 2
    assert cfg.jobs[0].name == "heartbeat"
    assert cfg.jobs[0].command == ("echo", "cron bot alive")
    assert cfg.jobs[0].enabled is True
    assert cfg.jobs[1].name == "hourly-shell-check"
    assert cfg.jobs[1].command == "date -Iseconds && uname -s"
    assert cfg.jobs[1].enabled is False


def test_relative_cwd_and_per_job_timezone(tmp_path: Path) -> None:
    cfg_file = tmp_path / "cron.toml"
    cfg_file.write_text(
        """
timezone = "UTC"

[[jobs]]
name = "tokyo-job"
schedule = "0 9 * * *"
command = ["echo", "hi"]
cwd = "./workdir"
timezone = "Asia/Tokyo"
overlap = "allow"
timeout_seconds = 12.5

[jobs.env]
APP_ENV = "prod"
""",
        encoding="utf-8",
    )

    cfg = load_config(cfg_file)
    assert cfg.timezone_name == "UTC"
    assert len(cfg.jobs) == 1
    job = cfg.jobs[0]
    assert job.timezone_name == "Asia/Tokyo"
    assert job.cwd == (tmp_path / "workdir").resolve()
    assert job.env == {"APP_ENV": "prod"}
    assert job.overlap == "allow"
    assert job.timeout_seconds == 12.5


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "does-not-exist.toml")


def test_invalid_toml_syntax_raises(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("timezone = [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="Failed to parse TOML"):
        load_config(bad)


@pytest.mark.parametrize(
    ("data", "match"),
    [
        ({"unknown_key": 1}, "Unknown top-level"),
        ({"timezone": "Not/A_Timezone"}, "Unknown timezone"),
        ({"tick_seconds": 0}, "tick_seconds"),
        ({"tick_seconds": True}, "tick_seconds"),
        ({"log_level": "VERBOSE"}, "log_level"),
        ({"jobs": [{"name": "a", "schedule": "* * * * *", "command": "echo", "bogus": 1}]}, "unknown keys"),
        (
            {
                "jobs": [
                    {"name": "dup", "schedule": "* * * * *", "command": "echo 1"},
                    {"name": "dup", "schedule": "* * * * *", "command": "echo 2"},
                ]
            },
            "Duplicate job name",
        ),
        ({"jobs": [{"name": "a", "schedule": "bad cron", "command": "echo"}]}, "invalid schedule"),
        ({"jobs": [{"name": "a", "schedule": "* * * * *", "command": []}]}, "command"),
        ({"jobs": [{"name": "a", "schedule": "* * * * *", "command": "   "}]}, "command"),
        ({"jobs": [{"name": "a", "schedule": "* * * * *", "command": "echo", "timeout_seconds": True}]}, "timeout"),
        ({"jobs": [{"name": "a", "schedule": "* * * * *", "command": "echo", "overlap": "queue"}]}, "overlap"),
        ({"jobs": [{"name": "a", "schedule": "* * * * *", "command": "echo", "env": {"K": 123}}]}, "env"),
        ({"memory_dir": ""}, "memory_dir"),
        ({"max_run_logs": -1}, "max_run_logs"),
        ({"max_run_logs": True}, "max_run_logs"),
        ({"clean_orphan_memory": "yes"}, "clean_orphan_memory"),
        ({"jobs": [{"name": "../escape", "schedule": "* * * * *", "command": "echo"}]}, "safe filesystem name"),
        ({"jobs": [{"name": "bad/name", "schedule": "* * * * *", "command": "echo"}]}, "safe filesystem name"),
        ({"outputs": [{"type": "email"}]}, "'type' must be one of"),
        ({"outputs": [{"type": "jsonl", "path": "a.jsonl", "when": "sometimes"}]}, "'when' must be one of"),
        ({"outputs": [{"type": "jsonl", "path": "a.jsonl", "url": "https://example.com"}]}, "unknown keys"),
        ({"outputs": [{"type": "webhook", "url": "file:///etc/passwd"}]}, "http:// or https://"),
        ({"outputs": [{"type": "command", "command": []}]}, "command"),
        (
            {"jobs": [{"name": "a", "schedule": "* * * * *", "command": "echo", "inherit_outputs": "no"}]},
            "inherit_outputs",
        ),
    ],
)
def test_validation_errors(data: dict[str, object], match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        parse_config_dict(data)
