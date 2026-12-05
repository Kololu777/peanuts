"""Guardrail test ensuring `src/bots/github_pr` has zero external or cross-package dependencies."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

BOTS_ROOT = Path(__file__).resolve().parents[3] / "src" / "bots"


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


def test_github_pr_bot_has_zero_external_or_cross_bot_dependencies() -> None:
    bot_dir = BOTS_ROOT / "github_pr"
    py_files = sorted(bot_dir.rglob("*.py"))
    assert py_files, "Expected Python files under src/bots/github_pr"

    stdlib = sys.stdlib_module_names
    forbidden: list[tuple[str, str]] = []

    for py_file in py_files:
        for module_name in sorted(_collect_imports(py_file)):
            top_level = module_name.split(".", 1)[0]
            if top_level in stdlib:
                continue
            if module_name == "bots.github_pr" or module_name.startswith("bots.github_pr."):
                continue
            forbidden.append((str(py_file.relative_to(BOTS_ROOT)), module_name))

    assert forbidden == [], f"Unexpected dependencies in github_pr bot: {forbidden}"
