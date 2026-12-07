"""Tests for `bots.github_pr.cli` (`init`, `validate`, `list`, `replay`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from bots.github_pr.cli import main


def test_cli_init_validate_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "github-pr.toml"

    assert main(["init", "-o", str(cfg_path)]) == 0
    assert cfg_path.is_file()

    # Refuses to overwrite without --force
    assert main(["init", "-o", str(cfg_path)]) == 1
    assert main(["init", "-o", str(cfg_path), "--force"]) == 0

    capsys.readouterr()
    assert main(["validate", "-c", str(cfg_path)]) == 0
    out = capsys.readouterr().out
    assert "OK: 1 rule(s) loaded" in out
    assert "webhook=http://127.0.0.1:8787/webhook" in out

    assert main(["list", "-c", str(cfg_path)]) == 0
    list_out = capsys.readouterr().out
    assert "watch-my-repo-prs" in list_out
    assert "repos=owner/repo" in list_out


def test_cli_validate_missing_config_returns_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["validate", "-c", str(tmp_path / "missing.toml")])
    assert rc == 2
    assert "Config error:" in capsys.readouterr().err


def test_cli_replay_executes_rule_and_respects_no_outputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    jsonl_path = tmp_path / "replayed.jsonl"
    cfg_path = tmp_path / "bot.toml"
    cfg_path.write_text(
        f"""
[server]
enabled = true
secret = "${{GITHUB_WEBHOOK_SECRET}}"

[[outputs]]
name = "audit"
type = "jsonl"
path = {str(jsonl_path)!r}

[[rules]]
name = "greet"
repos = ["Kololu777/peanuts"]
events = ["pull_request"]
actions = ["opened"]
senders = ["alice"]
ignore_forks = false
command = [{sys.executable!r}, "-c", "import sys; print('hello pr', sys.argv[1])", "{{pr_number}}"]
""",
        encoding="utf-8",
    )

    payload_path = tmp_path / "pr.json"
    payload_path.write_text(
        json.dumps(
            {
                "action": "opened",
                "repository": {"full_name": "Kololu777/peanuts"},
                "sender": {"login": "alice"},
                "pull_request": {
                    "number": 77,
                    "title": "Demo",
                    "html_url": "https://github.com/Kololu777/peanuts/pull/77",
                    "state": "open",
                    "user": {"login": "alice"},
                    "base": {"ref": "main"},
                    "head": {"ref": "feat/demo", "sha": "abc"},
                },
            }
        ),
        encoding="utf-8",
    )

    # With --no-outputs
    rc = main(
        ["replay", "-c", str(cfg_path), "--event", "pull_request", "--payload", str(payload_path), "--no-outputs"]
    )
    assert rc == 0
    assert "hello pr 77" in capsys.readouterr().out
    assert not jsonl_path.exists()

    # Without --no-outputs
    rc = main(["replay", "-c", str(cfg_path), "--event", "pull_request", "--payload", str(payload_path)])
    assert rc == 0
    assert jsonl_path.is_file()
    record = json.loads(jsonl_path.read_text(encoding="utf-8").splitlines()[0])
    assert record["source"] == "replay"
    assert record["pr_number"] == 77
