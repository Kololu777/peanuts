"""Unit tests for all 18 built-in converters (happy paths + audit regression cases)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skills.sweeper.converters import ConverterContext, convert_output
from skills.sweeper.models import ConverterError, Severity


def _ctx(
    tmp_path: Path,
    check_id: str = "chk",
    tool: str = "tool",
    sub: str = ".",
    default_severity: Severity | None = None,
) -> ConverterContext:
    cwd = (tmp_path / sub).resolve()
    cwd.mkdir(parents=True, exist_ok=True)
    return ConverterContext(
        check_id=check_id,
        tool=tool,
        root=tmp_path.resolve(),
        check_cwd=cwd,
        default_severity=default_severity,
    )


def test_ruff_json_normal_syntax_error_and_invalid(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, "ruff-lint", "ruff")
    payload = [
        {
            "code": "F401",
            "filename": str(tmp_path / "src" / "app.py"),
            "location": {"row": 2, "column": 8},
            "end_location": {"row": 2, "column": 10},
            "message": "`os` imported but unused",
            "fix": {"applicability": "safe", "edits": []},
        },
        {
            "code": None,
            "filename": "src/broken.py",
            "location": {"row": 10, "column": 1},
            "end_location": {"row": 10, "column": 2},
            "message": "SyntaxError: Unexpected token",
            "fix": None,
        },
    ]
    findings = convert_output("ruff-json", json.dumps(payload), "", ctx)
    assert len(findings) == 2
    assert findings[0].path == "src/app.py"
    assert findings[0].severity == "warning"
    assert findings[0].fixable is True
    assert findings[1].rule == "syntax-error"
    assert findings[1].severity == "error"
    assert findings[1].fixable is False

    with pytest.raises(ConverterError):
        convert_output("ruff-json", "", "", ctx)
    with pytest.raises(ConverterError):
        convert_output("ruff-json", "{}", "", ctx)


def test_ruff_format_concise_would_diff_and_body_plus_guard(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, "ruff-fmt", "ruff")

    concise = f"{tmp_path / 'src/a.py'}:3:1: unformatted: File would be reformatted\n1 file would be reformatted\n"
    f1 = convert_output("ruff-format", concise, "", ctx)
    assert len(f1) == 1
    assert f1[0].path == "src/a.py" and f1[0].line == 3 and f1[0].fixable is True

    would = "Would reformat: src/b.py\n1 file would be reformatted\n"
    f2 = convert_output("ruff-format", would, "", ctx)
    assert len(f2) == 1
    assert f2[0].path == "src/b.py" and f2[0].line == 1

    # L-4: '+++ ' inside diff body (not preceded by '--- ') must NOT overwrite diff path
    diff = "--- a/src/c.py\n+++ b/src/c.py\n@@ -10,2 +12,3 @@\n-x=1\n+++ fake/path.py\n@@ -20,1 +22,1 @@\n+x = 1\n"
    f3 = convert_output("ruff-format", diff, "", ctx)
    assert len(f3) == 1
    assert f3[0].path == "src/c.py" and f3[0].line == 12

    assert convert_output("ruff-format", "2 files already formatted\n", "", ctx) == []


def test_gitlab_codequality_ty_fixture(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, "ty", "ty")
    payload = [
        {
            "check_name": "invalid-return-type",
            "description": "invalid-return-type: expected str, found int",
            "severity": "major",
            "location": {
                "path": "src/a.py",
                "positions": {"begin": {"line": 5, "column": 10}, "end": {"line": 5, "column": 11}},
            },
        },
        {
            "check_name": "unused-ignore",
            "description": "unused ignore",
            "severity": "minor",
            "location": {"path": "src/b.py", "lines": {"begin": 9}},
        },
        {
            "check_name": "note-rule",
            "description": "info msg",
            "severity": "info",
            "location": {"path": "src/c.py", "lines": {"begin": 1}},
        },
    ]
    findings = convert_output("gitlab-codequality", json.dumps(payload), "", ctx)
    assert [(f.rule, f.severity, f.line, f.col) for f in findings] == [
        ("invalid-return-type", "error", 5, 10),
        ("unused-ignore", "warning", 9, None),
        ("note-rule", "info", 1, None),
    ]

    with pytest.raises(ConverterError):
        convert_output("gitlab-codequality", json.dumps([{"description": "no path"}]), "", ctx)


def test_oxlint_json_preserves_warning_vs_error(tmp_path: Path) -> None:
    # M-8: oxlint-json preserves real warning vs error severity (unlike gitlab output)
    ctx = _ctx(tmp_path, "oxlint", "oxlint")
    payload = {
        "diagnostics": [
            {
                "message": "Variable 'x' is declared but never used.",
                "code": "eslint(no-unused-vars)",
                "severity": "warning",
                "filename": "src/a.ts",
                "labels": [{"span": {"offset": 12, "length": 1, "line": 2, "column": 7}}],
                "url": "https://oxc.rs/docs/guide/usage/linter/rules/eslint/no-unused-vars.html",
            },
            {
                "message": "Unexpected debugger statement.",
                "code": "eslint(no-debugger)",
                "severity": "error",
                "filename": "src/b.ts",
                "labels": [{"span": {"line": 5, "column": 3}}],
            },
        ]
    }
    findings = convert_output("oxlint-json", json.dumps(payload), "", ctx)
    assert [(f.path, f.rule, f.severity, f.line, f.col) for f in findings] == [
        ("src/a.ts", "eslint(no-unused-vars)", "warning", 2, 7),
        ("src/b.ts", "eslint(no-debugger)", "error", 5, 3),
    ]
    with pytest.raises(ConverterError):
        convert_output("oxlint-json", "[]", "", ctx)


def test_vulture_text_with_lines_and_unexpected_line(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, "vulture", "vulture")
    out = (
        "src/foo.py:12: unused function 'legacy' (90% confidence, 5 lines)\n"
        "src/bar.py:3:1: unused import 'os' (100% confidence)\n"
    )
    findings = convert_output("vulture-text", out, "", ctx)
    assert len(findings) == 2
    assert findings[0].rule == "unused-function"
    assert findings[0].extra == {"confidence": 90, "symbol": "legacy"}
    assert findings[1].rule == "unused-import" and findings[1].col == 1

    with pytest.raises(ConverterError):
        convert_output("vulture-text", "Traceback (most recent call last):\n", "", ctx)


def test_skylos_json_danger_type_and_unrecognized_dict(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, "skylos", "skylos")
    payload = {
        "unused_functions": [
            {"name": "old_fn", "file": "src/old.py", "line": 42, "confidence": 85},
        ],
        "danger": [
            {"rule_id": "SQL001", "path": "src/db.py", "lineno": 7, "severity": "high", "message": "raw SQL"},
            {"type": "sql_injection", "path": "src/db.py", "lineno": 9, "severity": "high", "message": "tainted"},
        ],
    }
    findings = convert_output("skylos-json", json.dumps(payload), "", ctx)
    assert len(findings) == 3
    assert findings[0].rule == "unused-function" and findings[0].extra["confidence"] == 85
    assert findings[1].rule == "SQL001" and findings[1].severity == "error"
    # L-4: danger/quality items without rule_id must NOT get prefixed with "unused-"
    assert findings[2].rule == "sql_injection"

    with pytest.raises(ConverterError):
        convert_output("skylos-json", json.dumps({"error": "internal failure"}), "", ctx)


def test_knip_json_all_shapes(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, "knip", "knip", sub="web")
    payload = {
        "files": ["src/dead.ts"],
        "issues": [
            {
                "file": "src/idx.ts",
                "unresolved": [{"name": "./missing", "line": 2, "col": 1}],
                "exports": [{"name": "unusedExport", "line": 5, "col": 14}],
                "enumMembers": {"Status": [{"name": "OLD", "line": 9, "col": 3}]},
                "classMembers": [{"parentSymbol": "Svc", "name": "noop", "line": 12, "col": 5}],
                "duplicates": [[{"name": "foo", "line": 20, "col": 1}, {"name": "bar", "line": 21, "col": 1}]],
            }
        ],
    }
    findings = convert_output("knip-json", json.dumps(payload), "", ctx)
    rules = [(f.path, f.rule, f.severity) for f in findings]
    assert ("web/src/dead.ts", "files", "warning") in rules
    assert ("web/src/idx.ts", "unresolved", "error") in rules
    assert ("web/src/idx.ts", "exports", "warning") in rules
    assert ("web/src/idx.ts", "enumMembers", "warning") in rules
    assert ("web/src/idx.ts", "classMembers", "warning") in rules
    assert ("web/src/idx.ts", "duplicates", "warning") in rules

    with pytest.raises(ConverterError):
        convert_output("knip-json", json.dumps({"unrelated": True}), "", ctx)

    # Knip v6 format: unused files inside issues[*].files
    v6_payload = {
        "issues": [
            {"file": "src/orphan.ts", "files": [{"name": "src/orphan.ts"}], "exports": []},
            {"file": "package.json", "files": [], "dependencies": [{"name": "left-pad", "line": 1, "col": 80}]},
        ]
    }
    v6_findings = convert_output("knip-json", json.dumps(v6_payload), "", ctx)
    assert [(f.path, f.rule) for f in v6_findings] == [
        ("web/src/orphan.ts", "files"),
        ("web/package.json", "dependencies"),
    ]


def test_cargo_json_ndjson_workspace_path_and_external_crates(tmp_path: Path) -> None:
    # M-9: Workspace-relative path emitted when check_cwd is a crate subdir should not double-prefix
    member_src = tmp_path / "crates" / "foo" / "src" / "lib.rs"
    member_src.parent.mkdir(parents=True)
    member_src.write_text("fn dead() {}\n", encoding="utf-8")

    ctx = _ctx(tmp_path, "cargo-clippy", "cargo", sub="crates/foo")
    lines = [
        json.dumps({"reason": "compiler-artifact", "target": {"name": "demo"}}),
        json.dumps(
            {
                "reason": "compiler-message",
                "message": {
                    "level": "warning",
                    "message": "function `dead` is never used",
                    "code": {"code": "dead_code"},
                    "spans": [
                        {"file_name": "crates/foo/src/lib.rs", "is_primary": True, "line_start": 4, "column_start": 4}
                    ],
                },
            }
        ),
        json.dumps(
            {
                "reason": "compiler-message",
                "message": {"level": "warning", "message": "1 warning emitted", "code": None, "spans": []},
            }
        ),
        json.dumps(
            {
                "reason": "compiler-message",
                "message": {
                    "level": "warning",
                    "message": "external crate warning",
                    "code": {"code": "unused"},
                    "spans": [{"file_name": "/elsewhere/.cargo/registry/foo.rs", "is_primary": True, "line_start": 1}],
                },
            }
        ),
        json.dumps(
            {
                "reason": "compiler-message",
                "message": {"level": "error", "message": "linking with `cc` failed", "code": None, "spans": []},
            }
        ),
    ]
    findings = convert_output("cargo-json", "\n".join(lines), "", ctx)
    assert [(f.path, f.rule, f.severity, f.line) for f in findings] == [
        ("crates/foo/src/lib.rs", "dead_code", "warning", 4),
        ("crates/foo/Cargo.toml", "compile-error", "error", None),
    ]

    with pytest.raises(ConverterError):
        convert_output("cargo-json", "{not-json}\n", "", ctx)


def test_sarif_hardening_default_severity_invocation_suppressions_and_uri(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, "gitleaks", "gitleaks", default_severity="error")
    uri = (tmp_path / ".github" / "workflows" / "ci.yml").resolve().as_uri()
    sarif = {
        "version": "2.1.0",
        "runs": [
            {
                "invocations": [{"executionSuccessful": True}],
                "tool": {
                    "driver": {
                        "name": "gitleaks",
                        "rules": [
                            {"id": "generic-api-key"},
                        ],
                    }
                },
                "results": [
                    {
                        "ruleId": "generic-api-key",
                        "message": {"text": "secret detected"},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": uri},
                                    "region": {"startLine": 15, "startColumn": 9},
                                }
                            }
                        ],
                    },
                    {
                        # M-9: underReview suppression must NOT hide finding; relative %20 URI decoded
                        "ruleId": "generic-api-key",
                        "suppressions": [{"kind": "external", "status": "underReview"}],
                        "message": {"text": "still pending review"},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": "docs/my%20file.txt"},
                                    "region": {"startLine": 2, "startColumn": 1},
                                }
                            }
                        ],
                    },
                    {
                        "ruleId": "generic-api-key",
                        "kind": "pass",
                        "message": {"text": "ignored pass"},
                    },
                    {
                        "ruleId": "generic-api-key",
                        "suppressions": [{"kind": "inSource", "status": "accepted"}],
                        "message": {"text": "accepted suppression"},
                    },
                ],
            }
        ],
    }
    findings = convert_output("sarif", json.dumps(sarif), "", ctx)
    assert [(f.path, f.severity, f.line) for f in findings] == [
        (".github/workflows/ci.yml", "error", 15),
        ("docs/my file.txt", "error", 2),
    ]

    # M-9: executionSuccessful=false MUST raise ConverterError
    failed_inv = {"version": "2.1.0", "runs": [{"invocations": [{"executionSuccessful": False}], "results": []}]}
    with pytest.raises(ConverterError, match="executionSuccessful=false"):
        convert_output("sarif", json.dumps(failed_inv), "", ctx)


def test_format_files_validates_repo_files_and_tsc_text(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.ts").write_text("const a=1\n", encoding="utf-8")
    (tmp_path / "src" / "b.ts").write_text("const b=2\n", encoding="utf-8")

    ctx_fmt = _ctx(tmp_path, "oxfmt", "oxfmt")
    out_fmt = f"src/a.ts\n{tmp_path / 'src/a.ts'}\nsrc/b.ts\n"
    f_fmt = convert_output("format-files", out_fmt, "", ctx_fmt)
    assert [(f.path, f.rule, f.fixable) for f in f_fmt] == [
        ("src/a.ts", "format", True),
        ("src/b.ts", "format", True),
    ]
    assert convert_output("format-files", "", "", ctx_fmt) == []

    # M-9: Tool error banners must NOT masquerade as format findings
    with pytest.raises(ConverterError, match="not an existing repository file"):
        convert_output("format-files", "error: invalid config syntax\n", "", ctx_fmt)

    ctx_tsc = _ctx(tmp_path, "tsc", "tsc")
    tsc_out = (
        "src/app.ts(12,7): error TS2322: Type 'string' is not assignable to type 'number'.\n"
        "  continued detail line\n"
        "error TS18003: No inputs were found in config file.\n"
    )
    f_tsc = convert_output("tsc-text", tsc_out, "", ctx_tsc)
    assert [(f.path, f.line, f.col, f.rule, f.severity) for f in f_tsc] == [
        ("src/app.ts", 12, 7, "TS2322", "error"),
        ("tsconfig.json", None, None, "TS18003", "error"),
    ]


def test_deptry_and_cargo_shear_json(tmp_path: Path) -> None:
    ctx_dep = _ctx(tmp_path, "deptry", "deptry")
    deptry_payload = [
        {
            "error": {"code": "DEP001", "message": "'yaml' missing"},
            "module": "yaml",
            "location": {"file": "app.py", "line": 1, "column": 8},
        },
        {
            "error": {"code": "DEP002", "message": "'requests' unused"},
            "module": "requests",
            "location": {"file": "pyproject.toml", "line": None, "column": None},
        },
    ]
    f_dep = convert_output("deptry-json", json.dumps(deptry_payload), "", ctx_dep)
    assert [(f.path, f.rule, f.severity, f.line) for f in f_dep] == [
        ("app.py", "DEP001", "error", 1),
        ("pyproject.toml", "DEP002", "warning", None),
    ]

    cargo_toml = tmp_path / "Cargo.toml"
    cargo_toml.write_text('[package]\nname = "demo"\n[dependencies]\nmydep = "1.0"\n', encoding="utf-8")
    offset = cargo_toml.read_text(encoding="utf-8").index("mydep")
    outside_file = tmp_path.parent / "outside-secret.txt"
    outside_file.write_text("secret\n", encoding="utf-8")

    ctx_sh = _ctx(tmp_path, "cargo-shear", "cargo-shear")
    shear_payload = {
        "summary": {"errors": 2},
        "findings": [
            {
                "code": "shear/unused_dependency",
                "severity": "error",
                "message": "unused dependency `mydep`",
                "file": "Cargo.toml",
                "location": {"offset": offset, "length": 5},
                "fixable": True,
            },
            {
                # M-9: string "false" must NOT evaluate to True; outside file must NOT be read for line/col
                "code": "shear/unused_dependency",
                "severity": "warning",
                "message": "external ref",
                "file": str(outside_file),
                "location": {"offset": 2, "length": 3},
                "fixable": "false",
            },
        ],
    }
    f_sh = convert_output("cargo-shear-json", json.dumps(shear_payload), "", ctx_sh)
    assert len(f_sh) == 2
    assert f_sh[0].path == "Cargo.toml" and f_sh[0].line == 4 and f_sh[0].col == 1 and f_sh[0].fixable is True
    assert f_sh[1].line is None and f_sh[1].col is None and f_sh[1].fixable is False


def test_actionlint_shellcheck_typos_lychee_taplo(tmp_path: Path) -> None:
    ctx_al = _ctx(tmp_path, "actionlint", "actionlint")
    al_payload = [
        {
            "filepath": ".github/workflows/ci.yml",
            "line": 5,
            "column": 14,
            "end_column": 23,
            "kind": "runner-label",
            "message": "unknown runner",
        }
    ]
    f_al = convert_output("actionlint-json", json.dumps(al_payload), "", ctx_al)
    assert [(f.path, f.line, f.col, f.rule, f.severity) for f in f_al] == [
        (".github/workflows/ci.yml", 5, 14, "runner-label", "error")
    ]

    ctx_sc = _ctx(tmp_path, "shellcheck", "shellcheck")
    sc_payload = {
        "comments": [
            {
                "file": "scripts/run.sh",
                "line": 2,
                "endLine": 2,
                "column": 6,
                "endColumn": 10,
                "level": "info",
                "code": 2086,
                "message": "Double quote",
                "fix": {"replacements": []},
            }
        ]
    }
    f_sc = convert_output("shellcheck-json", json.dumps(sc_payload), "", ctx_sc)
    assert [(f.path, f.rule, f.severity, f.fixable) for f in f_sc] == [("scripts/run.sh", "SC2086", "info", True)]

    ctx_tp = _ctx(tmp_path, "typos", "typos")
    tp_out = (
        json.dumps(
            {
                "type": "typo",
                "path": "./README.md",
                "line_num": 3,
                "byte_offset": 9,
                "typo": "teh",
                "corrections": ["the"],
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "typo",
                "path": "./README.md",
                "line_num": 4,
                "byte_offset": -1,
                "typo": "fooo",
                "corrections": ["foo"],
            }
        )
        + "\n"
    )
    f_tp = convert_output("typos-json", tp_out, "", ctx_tp)
    assert [(f.path, f.line, f.col, f.rule, f.fixable) for f in f_tp] == [
        ("README.md", 3, 10, "typo", True),
        ("README.md", 4, None, "typo", True),
    ]

    ctx_ly = _ctx(tmp_path, "lychee", "lychee")
    ly_payload = {
        "error_map": {
            "./docs/a.md": [
                {"url": "file:///missing.md", "status": {"text": "File not found"}, "span": {"line": 4, "column": 5}}
            ]
        }
    }
    f_ly = convert_output("lychee-json", json.dumps(ly_payload), "", ctx_ly)
    assert [(f.path, f.line, f.col, f.rule, f.severity) for f in f_ly] == [("docs/a.md", 4, 5, "broken-link", "error")]

    ctx_ta = _ctx(tmp_path, "taplo-lint", "taplo")
    ta_stderr = (
        f"error: invalid TOML\n"
        f"  ┌─ {tmp_path / 'bad.toml'}:1:9\n"
        f'ERROR taplo:lint_files: invalid file error=syntax errors found path="{tmp_path / "bad.toml"}"\n'
        f'ERROR taplo:format_files: the file is not properly formatted path="{tmp_path / "fmt.toml"}"\n'
    )
    f_ta = convert_output("taplo-text", "", ta_stderr, ctx_ta)
    assert [(f.path, f.line, f.col, f.rule, f.severity) for f in f_ta] == [
        ("bad.toml", 1, 9, "toml-syntax", "error"),
        ("fmt.toml", 1, 1, "toml-format", "warning"),
    ]
