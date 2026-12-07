"""Guardrail test ensuring each hook under `src/hooks/<name>` has zero external or cross-package dependencies."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

HOOKS_ROOT = Path(__file__).resolve().parents[3] / "src" / "hooks"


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


def test_report_hook_has_zero_external_or_cross_package_dependencies() -> None:
    hook_dir = HOOKS_ROOT / "report_hook"
    py_files = sorted(hook_dir.rglob("*.py"))
    assert py_files, "Expected Python files under src/hooks/report_hook"

    stdlib = sys.stdlib_module_names
    forbidden: list[tuple[str, str]] = []

    for py_file in py_files:
        for module_name in sorted(_collect_imports(py_file)):
            top_level = module_name.split(".", 1)[0]
            if top_level in stdlib:
                continue
            if module_name == "hooks.report_hook" or module_name.startswith("hooks.report_hook."):
                continue
            forbidden.append((str(py_file.relative_to(HOOKS_ROOT)), module_name))

    assert forbidden == [], f"Unexpected dependencies in report_hook: {forbidden}"
