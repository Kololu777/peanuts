"""Tests for `skills.gh_ci` CLI subcommands, Markdown/JSON formatting, and skill bundle installer."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from skills.gh_ci.cli import main
from skills.gh_ci.gh_client import CommandResult
from skills.gh_ci.skill_bundle import (
    BUNDLED_SKILL_DIR,
    SKILL_NAME,
    install_skill,
    list_bundled_skill_files,
)


def _sample_pr_runner(cmd: Sequence[str], cwd: Path | None, timeout: float) -> CommandResult:
    del cwd, timeout
    if cmd[:3] == ["gh", "pr", "view"]:
        return CommandResult(
            0,
            json.dumps(
                {
                    "number": 15,
                    "title": "Fix flaky test",
                    "url": "https://github.com/Kololu777/peanuts/pull/15",
                    "state": "OPEN",
                    "isDraft": False,
                    "baseRefName": "main",
                    "headRefName": "fix/flaky",
                    "headRefOid": "deadbeef1234",
                    "author": {"login": "ko"},
                    "statusCheckRollup": [
                        {
                            "__typename": "CheckRun",
                            "name": "pytest",
                            "workflowName": "CI",
                            "status": "COMPLETED",
                            "conclusion": "FAILURE",
                            "detailsUrl": "https://github.com/Kololu777/peanuts/actions/runs/500/job/600",
                            "startedAt": "2026-12-05T10:00:00Z",
                            "completedAt": "2026-12-05T10:00:30Z",
                        }
                    ],
                }
            ),
            "",
        )
    if cmd[:4] == ["gh", "run", "view", "500"] and "--json" in cmd:
        return CommandResult(
            0,
            json.dumps(
                {
                    "workflowName": "CI",
                    "headSha": "deadbeef1234",
                    "jobs": [
                        {
                            "databaseId": 600,
                            "name": "pytest",
                            "steps": [
                                {"name": "Run tests", "number": 1, "status": "completed", "conclusion": "failure"}
                            ],
                        }
                    ],
                }
            ),
            "",
        )
    if cmd[:3] == ["gh", "api", "repos/Kololu777/peanuts/actions/runs/500"]:
        return CommandResult(0, ".github/workflows/ci.yml\n", "")
    if cmd[:3] == ["gh", "api", "repos/Kololu777/peanuts/check-runs/600/annotations"]:
        return CommandResult(0, "[]", "")
    if cmd[:4] == ["gh", "run", "view", "500"] and "--log-failed" in cmd:
        return CommandResult(0, "E   AssertionError: boom\n", "")
    if cmd[:3] == ["gh", "pr", "list"]:
        return CommandResult(
            0,
            json.dumps(
                [
                    {
                        "number": 15,
                        "title": "Fix flaky test",
                        "url": "https://github.com/Kololu777/peanuts/pull/15",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "fix/flaky",
                        "headRefOid": "deadbeef1234",
                        "author": {"login": "ko"},
                        "statusCheckRollup": [
                            {"__typename": "CheckRun", "name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}
                        ],
                    }
                ]
            ),
            "",
        )
    raise AssertionError(f"Unexpected cmd: {cmd}")


def test_bundled_skill_files() -> None:
    files = list_bundled_skill_files()
    assert "SKILL.md" in files
    skill_md = (BUNDLED_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert skill_md.startswith("---\n")
    assert f"name: {SKILL_NAME}" in skill_md
    assert "peanuts-skill-gh-ci status" in skill_md


def test_install_skill_global_and_project(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    res = install_skill(providers=("agy", "claude", "codex"), scope="global", home_dir=fake_home)
    assert [r.status for r in res] == ["installed", "installed", "installed"]
    assert (fake_home / ".gemini" / "config" / "skills" / SKILL_NAME / "SKILL.md").is_file()
    assert (fake_home / ".claude" / "skills" / SKILL_NAME / "SKILL.md").is_file()
    assert (fake_home / ".codex" / "skills" / SKILL_NAME / "SKILL.md").is_file()

    # Re-running without --force skips
    res2 = install_skill(providers=("agy",), scope="global", home_dir=fake_home)
    assert res2[0].status == "skipped"


def test_cli_status_markdown_and_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["status", "15", "--fail-on-error"], runner=_sample_pr_runner)
    assert rc == 1
    out = capsys.readouterr().out
    assert "# [FAIL] PR #15: Fix flaky test" in out
    assert ".github/workflows/ci.yml" in out
    assert "Run tests" in out
    assert "AssertionError: boom" in out

    rc_json = main(["status", "15", "--format", "json"], runner=_sample_pr_runner)
    assert rc_json == 0
    data = json.loads(capsys.readouterr().out)
    assert data["overall"] == "failing"
    assert data["pr"]["number"] == 15
    assert data["workflow_paths"] == [".github/workflows/ci.yml"]


def test_cli_list_and_logs(capsys: pytest.CaptureFixture[str]) -> None:
    rc_list = main(["list", "--only", "failing"], runner=_sample_pr_runner)
    assert rc_list == 0
    list_out = capsys.readouterr().out
    assert "#15" in list_out
    assert "FAIL" in list_out
    assert "pytest" in list_out

    rc_logs = main(["logs", "15", "--check", "pytest", "--json"], runner=_sample_pr_runner)
    assert rc_logs == 0
    logs_data = json.loads(capsys.readouterr().out)
    assert len(logs_data["logs"]) == 1
    assert "AssertionError: boom" in logs_data["logs"][0]["log_excerpt"]


def test_cli_install_skill_project(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    rc = main(
        ["install-skill", "--providers", "agy,claude", "--scope", "project", "--project-root", str(proj), "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert [r["status"] for r in payload["results"]] == ["installed", "installed"]
    assert (proj / ".agents" / "skills" / SKILL_NAME / "SKILL.md").is_file()
    assert (proj / ".claude" / "skills" / SKILL_NAME / "SKILL.md").is_file()
