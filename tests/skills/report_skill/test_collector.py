"""Tests for the git workspace facts collector."""

from __future__ import annotations

import subprocess
from pathlib import Path

from skills.report_skill.collector import choose_depth_tier, collect_workspace_facts, format_facts_markdown


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def test_choose_depth_tier_boundaries() -> None:
    assert choose_depth_tier(changed_files=2, total_lines=80) == "compact"
    assert choose_depth_tier(changed_files=3, total_lines=120) == "compact"
    assert choose_depth_tier(changed_files=4, total_lines=100) == "standard"
    assert choose_depth_tier(changed_files=2, total_lines=200) == "standard"
    assert choose_depth_tier(changed_files=13, total_lines=50) == "deep"
    assert choose_depth_tier(changed_files=2, total_lines=801) == "deep"


def test_collect_workspace_facts_non_git_directory(tmp_path: Path) -> None:
    facts = collect_workspace_facts(cwd=tmp_path)
    assert facts.is_git_repo is False
    assert facts.changed_files == 0
    assert facts.depth_tier == "compact"


def test_collect_workspace_facts_in_real_git_repo(tmp_path: Path) -> None:
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")

    src_dir = repo / "src" / "app"
    src_dir.mkdir(parents=True)
    tracked = src_dir / "main.py"
    tracked.write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")

    # Modify tracked file + add untracked file
    tracked.write_text("print('v2')\nprint('line2')\n", encoding="utf-8")
    untracked = repo / "tests" / "test_main.py"
    untracked.parent.mkdir(parents=True)
    untracked.write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    facts = collect_workspace_facts(cwd=repo)
    assert facts.is_git_repo is True
    assert facts.project == "demo-repo"
    assert facts.changed_files == 2
    assert facts.added_lines == 4  # 2 added in tracked + 2 in untracked
    assert facts.deleted_lines == 1
    assert facts.depth_tier == "compact"
    assert "src/app" in facts.areas
    assert "tests" in facts.areas
    assert len(facts.recent_commits) == 1

    md = format_facts_markdown(facts)
    assert "demo-repo" in md
    assert "src/app" in md
