"""Tests for the bundled make-artifacts skill installer, guide generator, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.make_artifacts.cli import main
from tools.make_artifacts.config import resolve_config
from tools.make_artifacts.skill_bundle import (
    BUNDLED_SKILL_DIR,
    SKILL_NAME,
    generate_setup_guide,
    install_skill,
    list_bundled_skill_files,
)


def test_bundled_skill_has_valid_frontmatter_and_references() -> None:
    files = list_bundled_skill_files()
    assert "SKILL.md" in files
    assert "references/html-design-guide.md" in files

    skill_md = (BUNDLED_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert skill_md.startswith("---\n")
    assert f"name: {SKILL_NAME}" in skill_md
    assert "description:" in skill_md
    assert "peanuts-tool-make-artifacts add" in skill_md


def test_install_skill_global_and_project_modes(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    # Dry run creates nothing
    dry = install_skill(providers=("agy", "claude", "codex"), scope="global", home_dir=fake_home, dry_run=True)
    assert [r.status for r in dry] == ["would_install", "would_install", "would_install"]
    assert not (fake_home / ".gemini" / "config" / "skills" / SKILL_NAME).exists()

    # Real copy install
    installed = install_skill(providers=("agy", "claude", "codex"), scope="global", home_dir=fake_home)
    assert [r.status for r in installed] == ["installed", "installed", "installed"]
    assert (fake_home / ".gemini" / "config" / "skills" / SKILL_NAME / "SKILL.md").is_file()
    assert (fake_home / ".claude" / "skills" / SKILL_NAME / "SKILL.md").is_file()
    assert (fake_home / ".codex" / "skills" / SKILL_NAME / "SKILL.md").is_file()

    # Re-run without --force skips
    skipped = install_skill(providers=("agy",), scope="global", home_dir=fake_home)
    assert skipped[0].status == "skipped"

    # Re-run with --force and --symlink replaces with symlink
    updated = install_skill(providers=("agy",), scope="global", home_dir=fake_home, symlink=True, force=True)
    assert updated[0].status == "updated"
    assert updated[0].target_dir.is_symlink()
    assert (updated[0].target_dir / "SKILL.md").is_file()

    # Project scope installs into .agents/skills and .claude/skills (deduplicating agy+codex)
    proj = tmp_path / "repo"
    proj.mkdir()
    proj_results = install_skill(providers=("agy", "claude", "codex"), scope="project", project_root=proj)
    assert (proj / ".agents" / "skills" / SKILL_NAME / "SKILL.md").is_file()
    assert (proj / ".claude" / "skills" / SKILL_NAME / "SKILL.md").is_file()
    statuses = {r.provider: r.status for r in proj_results}
    assert statuses["agy"] == "installed"
    assert statuses["claude"] == "installed"
    assert statuses["codex"] == "skipped"


def test_generate_setup_guide_includes_scope_report_hook_and_s3(tmp_path: Path) -> None:
    cfg = resolve_config(artifacts_dir=tmp_path / "artifacts")
    guide = generate_setup_guide(
        cfg,
        providers=("agy", "claude", "codex"),
        scope="global",
        repo_url="https://github.com/Kololu777/peanuts",
        ref="deadbeef",
    )
    assert "uvx --from git+https://github.com/Kololu777/peanuts@deadbeef peanuts-tool-make-artifacts" in guide
    assert "install-skill" in guide
    assert "Scope" in guide
    assert "report-hook" in guide
    assert "aws s3 sync" in guide


def test_cli_end_to_end_workflow(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    hub_dir = tmp_path / "hub"
    html_src = tmp_path / "sample.html"
    html_src.write_text(
        "<!DOCTYPE html><html><head><title>CLI Demo</title></head><body><h1>Demo</h1></body></html>",
        encoding="utf-8",
    )

    # init
    rc = main(["init", "--dir", str(hub_dir), "--write-config", str(tmp_path / "make-artifacts.toml")])
    assert rc == 0
    assert (tmp_path / "make-artifacts.toml").is_file()
    capsys.readouterr()

    # add
    rc = main(
        [
            "add",
            "--dir",
            str(hub_dir),
            "--file",
            str(html_src),
            "--kind",
            "explain",
            "--project",
            "peanuts",
            "--tags",
            "cli,test",
            "--slug",
            "cli-demo",
            "--json",
        ]
    )
    assert rc == 0
    added = json.loads(capsys.readouterr().out)
    assert added["artifact"]["id"] == "cli-demo"
    assert added["direct_url"].endswith("/artifacts/cli-demo.html")

    # list
    rc = main(["list", "--dir", str(hub_dir), "--kind", "explain", "--json"])
    assert rc == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["count"] == 1

    # show
    rc = main(["show", "cli-demo", "--dir", str(hub_dir), "--json"])
    assert rc == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["artifact"]["title"] == "CLI Demo"

    # build
    rc = main(["build", "--dir", str(hub_dir), "--json"])
    assert rc == 0
    built = json.loads(capsys.readouterr().out)
    assert built["count"] == 1

    # guide
    guide_out = tmp_path / "guide.md"
    rc = main(["guide", "--dir", str(hub_dir), "--output", str(guide_out)])
    assert rc == 0
    assert guide_out.is_file()
    capsys.readouterr()

    # remove
    rc = main(["remove", "cli-demo", "--dir", str(hub_dir), "--json"])
    assert rc == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed["deleted"]["id"] == "cli-demo"
