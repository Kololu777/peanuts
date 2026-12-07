"""Verify `src/hooks/artifacts_hook` stays 100% stdlib-only and independent."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ARTIFACTS_HOOK_DIR = Path(__file__).resolve().parents[3] / "src" / "hooks" / "artifacts_hook"
ALLOWED_ROOTS = frozenset({"hooks"} | set(sys.stdlib_module_names))


def test_artifacts_hook_has_zero_external_or_peanuts_dependencies() -> None:
    violations: list[str] = []
    for py_file in sorted(ARTIFACTS_HOOK_DIR.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    if root not in ALLOWED_ROOTS:
                        violations.append(f"{py_file.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                root = node.module.split(".", 1)[0]
                if root not in ALLOWED_ROOTS or (
                    root == "hooks" and not node.module.startswith("hooks.artifacts_hook")
                ):
                    violations.append(f"{py_file.name}: from {node.module} import ...")
    assert not violations, f"Disallowed imports in artifacts_hook: {violations}"
