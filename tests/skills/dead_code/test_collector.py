"""Unit tests for skills.dead_code collector and CLI."""

from __future__ import annotations

import json
from pathlib import Path

from skills.dead_code.cli import main
from skills.dead_code.collector import (
    Finding,
    collect_report,
    detect_languages,
    filter_and_sort,
    parse_cargo_json,
    parse_knip_json,
    parse_vulture_output,
    render_markdown,
)


def test_detect_languages(tmp_path: Path) -> None:
    assert detect_languages(tmp_path) == []
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    (tmp_path / "package.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "Cargo.toml").write_text("[package]\nname = 'x'\n", encoding="utf-8")
    assert detect_languages(tmp_path) == ["python", "js", "rust"]


def test_parse_vulture_output(tmp_path: Path) -> None:
    raw = (
        "src/pkg/mod.py:42: unused function 'legacy_fn' (80% confidence)\n"
        "src/pkg/mod.py:10: unused import 'os' (90% confidence)\n"
        "unrelated warning line\n"
    )
    parsed = parse_vulture_output(raw, tmp_path)
    assert ("src/pkg/mod.py", 42, "legacy_fn") in parsed
    assert parsed[("src/pkg/mod.py", 42, "legacy_fn")] == ("unused function 'legacy_fn'", 80)
    assert ("src/pkg/mod.py", 10, "os") in parsed


def test_parse_knip_json(tmp_path: Path) -> None:
    payload = {
        "files": ["src/orphan.ts"],
        "issues": [
            {
                "file": "src/utils.ts",
                "exports": [{"name": "unusedHelper", "line": 12}],
                "types": [{"name": "OldConfig", "line": 3}],
                "enumMembers": {"Status": [{"name": "Legacy", "line": 20}]},
            },
            {
                "file": "package.json",
                "dependencies": [{"name": "left-pad", "line": 8}],
            },
        ],
    }
    parsed = parse_knip_json(json.dumps(payload), tmp_path)
    assert ("unused_file", "src/orphan.ts", 1, "orphan.ts") in parsed
    assert ("unused_symbol", "src/utils.ts", 12, "unusedHelper") in parsed
    assert ("unused_symbol", "src/utils.ts", 3, "OldConfig") in parsed
    assert ("unused_symbol", "src/utils.ts", 20, "Status.Legacy") in parsed
    assert ("unused_dep", "package.json", 8, "left-pad") in parsed


def test_parse_cargo_json(tmp_path: Path) -> None:
    lines = [
        json.dumps(
            {
                "reason": "compiler-message",
                "message": {
                    "code": {"code": "dead_code"},
                    "message": "function `old_fn` is never used",
                    "spans": [{"file_name": "src/lib.rs", "line_start": 17, "is_primary": True}],
                },
            }
        ),
        json.dumps(
            {
                "reason": "compiler-message",
                "message": {
                    "code": {"code": "clippy::needless_return"},
                    "message": "unneeded `return` statement",
                    "spans": [{"file_name": "src/lib.rs", "line_start": 5, "is_primary": True}],
                },
            }
        ),
    ]
    parsed = parse_cargo_json("\n".join(lines), tmp_path)
    assert list(parsed.keys()) == [("src/lib.rs", 17, "old_fn")]


def test_filter_and_sort_preserves_dot_scope_and_orders_priority() -> None:
    findings = [
        Finding("", "python", "unused_symbol", ".hidden/a.py", 10, "foo", "msg", "vulture", 80, 10),
        Finding("", "python", "test_only", ".hidden/a.py", 20, "bar", "msg", "vulture(src-only)", 80, 5),
        Finding("", "python", "test_only", ".hidden/a.py", 20, "bar", "msg", "vulture(src-only)", 80, 5),
        Finding("", "python", "unused_symbol", "src/other.py", 1, "baz", "msg", "vulture", 80, 99),
    ]
    kept = filter_and_sort(findings, "./.hidden")
    assert len(kept) == 2
    assert kept[0].id == "F001"
    assert kept[0].kind == "test_only"
    assert kept[1].id == "F002"
    assert kept[1].kind == "unused_symbol"


def test_collect_report_and_cli_builtin_scans(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    src = tmp_path / "src" / "demo"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text(
        "import sys\n"
        "import warnings\n\n"
        "if sys.version_info < (3, 11):\n"
        "    pass\n\n"
        "def old() -> None:\n"
        "    warnings.warn('old', DeprecationWarning, stacklevel=2)\n",
        encoding="utf-8",
    )

    report = collect_report(tmp_path, languages=["python"], fast=True, use_git=False)
    kinds = {f["kind"] for f in report["findings"]}
    assert "deprecated" in kinds
    assert "version_guard" in kinds

    md = render_markdown(report)
    assert "# Dead Code Candidate Report" in md
    assert "`F001`" in md

    out_file = tmp_path / "report.json"
    code = main(["--root", str(tmp_path), "--lang", "python", "--fast", "--no-git", "--output", str(out_file)])
    assert code == 0
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded["summary"]["total"] == report["summary"]["total"]
