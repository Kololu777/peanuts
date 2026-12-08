"""Guardrail test ensuring `src/skills/report_skill` has zero external or cross-package dependencies."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

SKILLS_ROOT = Path(__file__).resolve().parents[3] / "src" / "skills"


def _collect_imports(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                continue
            if node.module is not None:
                imported.add(node.module)
    return imported


def test_report_skill_has_zero_external_or_cross_package_dependencies() -> None:
    skill_dir = SKILLS_ROOT / "report_skill"
    py_files = sorted(skill_dir.rglob("*.py"))
    assert py_files, "Expected Python files under src/skills/report_skill"

    stdlib = sys.stdlib_module_names
    forbidden: list[tuple[str, str]] = []

    for py_file in py_files:
        for module_name in sorted(_collect_imports(py_file)):
            top_level = module_name.split(".", 1)[0]
            if top_level in stdlib:
                continue
            if module_name == "skills.report_skill" or module_name.startswith("skills.report_skill."):
                continue
            if module_name == "skills._common" or module_name.startswith("skills._common."):
                continue
            forbidden.append((str(py_file.relative_to(SKILLS_ROOT)), module_name))

    assert forbidden == [], f"Unexpected dependencies in report_skill: {forbidden}"
