"""Tests for report-skill bundle, installer, flow checker, guide, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.report_skill.cli import main
from tools.report_skill.skill_bundle import (
    BUNDLED_SKILL_DIR,
    SKILL_NAME,
    check_end_to_end_flow,
    generate_setup_guide,
    install_skill,
    list_bundled_skill_files,
)


def test_bundled_report_skill_structure_and_anchors() -> None:
    files = list_bundled_skill_files()
    assert "SKILL.md" in files
    assert "references/rubric.md" in files
    assert "references/report-template.html" in files

    skill_md = (BUNDLED_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert skill_md.startswith("---\n")
    assert f"name: {SKILL_NAME}" in skill_md
    assert "peanuts-tool-make-artifacts add" in skill_md
    assert "#sec-hotspots" in skill_md
    assert "#sec-verification" in skill_md

    template_html = (BUNDLED_SKILL_DIR / "references" / "report-template.html").read_text(encoding="utf-8")
    for anchor in (
        "sec-summary",
        "sec-hotspots",
        "sec-decisions",
        "sec-changes",
        "sec-verification",
        "sec-checklist",
        "sec-next",
    ):
        assert f'id="{anchor}"' in template_html


def test_install_skill_and_check_end_to_end_flow(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    hub_dir = tmp_path / "hub"

    # Before installation, flow reports missing items
    before = check_end_to_end_flow(
        providers=("agy", "claude"), scope="global", home_dir=fake_home, artifacts_dir=hub_dir
    )
    statuses_before = {c.name: c.status for c in before}
    assert statuses_before["report-skill (agy)"] == "missing"
    assert statuses_before["report-skill (claude)"] == "missing"
    assert statuses_before["artifacts hub"] == "missing"

    # Install report-skill globally
    res = install_skill(providers=("agy", "claude", "codex"), scope="global", home_dir=fake_home)
    assert [r.status for r in res] == ["installed", "installed", "installed"]
    assert (fake_home / ".gemini" / "config" / "skills" / SKILL_NAME / "SKILL.md").is_file()
    assert (fake_home / ".claude" / "skills" / SKILL_NAME / "SKILL.md").is_file()
    assert (fake_home / ".codex" / "skills" / SKILL_NAME / "SKILL.md").is_file()

    # Initialize hub files
    hub_dir.mkdir(parents=True)
    (hub_dir / "manifest.json").write_text('{"version":1,"artifacts":[]}', encoding="utf-8")
    (hub_dir / "index.html").write_text("<html></html>", encoding="utf-8")

    after = check_end_to_end_flow(
        providers=("agy", "claude"), scope="global", home_dir=fake_home, artifacts_dir=hub_dir
    )
    statuses_after = {c.name: c.status for c in after}
    assert statuses_after["report-skill (agy)"] == "ok"
    assert statuses_after["report-skill (claude)"] == "ok"
    assert statuses_after["artifacts hub"] == "ok"


def test_guide_and_cli_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    guide = generate_setup_guide(
        providers=("agy", "claude"),
        scope="global",
        repo_url="https://github.com/Kololu777/peanuts",
        ref="cafebabe",
    )
    assert "peanuts-tool-report-skill" in guide
    assert "peanuts-tool-make-artifacts" in guide
    assert 'skill_name = "report-skill"' in guide

    # CLI collect JSON on non-git tmp dir
    rc = main(["collect", "--cwd", str(tmp_path), "--json"])
    assert rc == 0
    collected = json.loads(capsys.readouterr().out)
    assert collected["is_git_repo"] is False
    assert collected["depth_tier"] == "compact"

    # CLI project install + check-flow
    proj = tmp_path / "proj"
    proj.mkdir()
    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "manifest.json").write_text("{}", encoding="utf-8")
    (hub / "index.html").write_text("<html></html>", encoding="utf-8")

    rc = main(
        ["install-skill", "--providers", "agy,claude", "--scope", "project", "--project-root", str(proj), "--json"]
    )
    assert rc == 0
    inst_data = json.loads(capsys.readouterr().out)
    assert [r["status"] for r in inst_data["results"]] == ["installed", "installed"]

    rc = main(
        [
            "check-flow",
            "--providers",
            "agy,claude",
            "--scope",
            "project",
            "--project-root",
            str(proj),
            "--artifacts-dir",
            str(hub),
            "--json",
        ]
    )
    assert rc == 0
    flow_data = json.loads(capsys.readouterr().out)
    assert flow_data["ready"] is True
