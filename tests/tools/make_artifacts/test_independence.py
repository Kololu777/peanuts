"""Guardrail test ensuring `src/tools/make_artifacts` has zero external or cross-package dependencies."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

TOOLS_ROOT = Path(__file__).resolve().parents[3] / "src" / "tools"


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


def test_make_artifacts_tool_has_zero_external_or_cross_package_dependencies() -> None:
    tool_dir = TOOLS_ROOT / "make_artifacts"
    py_files = sorted(tool_dir.rglob("*.py"))
    assert py_files, "Expected Python files under src/tools/make_artifacts"

    stdlib = sys.stdlib_module_names
    forbidden: list[tuple[str, str]] = []

    for py_file in py_files:
        for module_name in sorted(_collect_imports(py_file)):
            top_level = module_name.split(".", 1)[0]
            if top_level in stdlib:
                continue
            if module_name == "tools.make_artifacts" or module_name.startswith("tools.make_artifacts."):
                continue
            forbidden.append((str(py_file.relative_to(TOOLS_ROOT)), module_name))

    assert forbidden == [], f"Unexpected dependencies in make_artifacts tool: {forbidden}"
