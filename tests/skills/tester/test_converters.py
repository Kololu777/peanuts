"""Unit tests for all 6 built-in test & coverage converters + XXE/symlink security guards."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skills.tester.converters import (
    ConverterContext,
    convert_coverage_output,
    convert_test_output,
    detect_coverage_converter,
    merge_parsed_coverages,
    read_safe_artifact_text,
)
from skills.tester.models import ConverterError, format_line_ranges


def _ctx(tmp_path: Path, suite_id: str = "s", tool: str = "t") -> ConverterContext:
    return ConverterContext(suite_id=suite_id, tool=tool, root=tmp_path.resolve(), suite_cwd=tmp_path.resolve())


def test_junit_xml_xunit2_traceback_inference_and_xxe_rejection(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_math.py").write_text("def test_add():\n    assert 1 == 2\n", encoding="utf-8")
    ctx = _ctx(tmp_path, "pytest", "pytest")

    junit = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" errors="1" failures="1" skipped="1" tests="4" time="0.125">
    <testcase classname="tests.test_math" name="test_ok" time="0.010"/>
    <testcase classname="tests.test_math" name="test_skip" time="0.001">
      <skipped type="pytest.skip" message="skipping"/>
    </testcase>
    <testcase classname="tests.test_math.TestCalc" name="test_add" time="0.025">
      <failure message="assert 1 == 2">def test_add():
&gt;       assert 1 == 2
E       AssertionError: assert 1 == 2 (token ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8)

tests/test_math.py:19: AssertionError</failure>
    </testcase>
    <testcase classname="" name="tests/test_broken.py" time="0.000">
      <error message="collection failure">ImportError while importing test module
tests/test_broken.py:4: in &lt;module&gt;
E   ModuleNotFoundError: No module named 'nope'</error>
    </testcase>
  </testsuite>
</testsuites>
"""
    parsed = convert_test_output("junit-xml", junit, "", ctx)
    assert (
        parsed.tests_total,
        parsed.tests_passed,
        parsed.tests_failed,
        parsed.tests_errors,
        parsed.tests_skipped,
    ) == (
        4,
        1,
        1,
        1,
        1,
    )
    assert len(parsed.failures) == 2

    fail_case = next(f for f in parsed.failures if f.kind == "failed")
    assert fail_case.path == "tests/test_math.py"
    assert fail_case.line == 19
    assert fail_case.nodeid == "tests/test_math.py::TestCalc::test_add"
    assert "[REDACTED_GH_TOKEN]" in fail_case.detail

    err_case = next(f for f in parsed.failures if f.kind == "error")
    assert err_case.message == "ModuleNotFoundError: No module named 'nope'"

    # XXE / Billion Laughs rejection
    xxe = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><testsuite/>'
    with pytest.raises(ConverterError, match="ENTITY or internal DOCTYPE"):
        convert_test_output("junit-xml", xxe, "", ctx)


def test_vitest_json_and_cargo_test_text(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.test.ts").write_text("", encoding="utf-8")
    (tmp_path / "src" / "lib.rs").write_text("", encoding="utf-8")
    ctx_vt = _ctx(tmp_path, "vitest", "vitest")

    vt_payload = {
        "testResults": [
            {
                "name": str(tmp_path / "src" / "app.test.ts"),
                "status": "failed",
                "assertionResults": [
                    {"fullName": "math adds", "status": "passed", "duration": 2.4},
                    {"fullName": "math todo", "status": "todo", "duration": 0},
                    {
                        "fullName": "math fails",
                        "status": "failed",
                        "duration": 5.1,
                        "location": {"line": 28, "column": 5},
                        "failureMessages": ["AssertionError: expected 2 to be 3\n    at src/app.test.ts:28:5"],
                    },
                ],
            },
            {
                "name": "src/syntax.test.ts",
                "status": "failed",
                "message": "Transform failed at (src/syntax.test.ts:9:2)",
                "assertionResults": [],
            },
        ]
    }
    pt_vt = convert_test_output("vitest-json", json.dumps(vt_payload), "", ctx_vt)
    assert (pt_vt.tests_total, pt_vt.tests_passed, pt_vt.tests_failed, pt_vt.tests_errors, pt_vt.tests_skipped) == (
        4,
        1,
        1,
        1,
        1,
    )
    assert pt_vt.failures[0].path == "src/app.test.ts" and pt_vt.failures[0].line == 28
    assert pt_vt.failures[1].kind == "error" and pt_vt.failures[1].line == 9

    ctx_rs = _ctx(tmp_path, "cargo-test", "cargo")
    cargo_stderr = "     Running unittests src/lib.rs (target/debug/deps/demo-123)\n"
    cargo_stdout = """
running 3 tests
test tests::it_works ... ok
test tests::ignored_case ... ignored
test tests::boom ... FAILED

failures:

---- tests::boom stdout ----
thread 'tests::boom' panicked at src/lib.rs:44:9:
assertion `left == right` failed
  left: 1
 right: 2

failures:
    tests::boom

test result: FAILED. 1 passed; 1 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.01s
"""
    pt_rs = convert_test_output("cargo-test-text", cargo_stdout, cargo_stderr, ctx_rs)
    assert (pt_rs.tests_total, pt_rs.tests_passed, pt_rs.tests_failed, pt_rs.tests_skipped) == (3, 1, 1, 1)
    assert len(pt_rs.failures) == 1
    assert pt_rs.failures[0].path == "src/lib.rs"
    assert pt_rs.failures[0].line == 44
    assert "assertion `left == right` failed" in pt_rs.failures[0].message


def test_cobertura_lcov_and_coverage_py_json_and_merge(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x=1\n" * 10, encoding="utf-8")
    (tmp_path / "src" / "b.rs").write_text("fn f(){}\n" * 6, encoding="utf-8")
    ctx = _ctx(tmp_path, "cov", "coverage")

    # Standard coverage.py external DOCTYPE header MUST succeed, while <!ENTITY must fail!
    cobertura = f"""<?xml version="1.0" ?>
<!DOCTYPE coverage SYSTEM "https://raw.githubusercontent.com/cobertura/web/master/htdocs/xml/coverage-04.dtd">
<coverage lines-valid="4" lines-covered="2" line-rate="0.5" branches-valid="2" branches-covered="1" branch-rate="0.5">
  <sources><source>{tmp_path / "src"}</source></sources>
  <packages>
    <package name=".">
      <classes>
        <class name="a.py" filename="a.py">
          <lines>
            <line number="1" hits="1"/>
            <line number="2" hits="0" branch="true" condition-coverage="50% (1/2)"/>
            <line number="3" hits="0"/>
            <line number="4" hits="2"/>
          </lines>
        </class>
      </classes>
    </package>
  </packages>
</coverage>
"""
    pc_xml = convert_coverage_output("cobertura-xml", cobertura, ctx)
    assert pc_xml.lines_covered == 2 and pc_xml.lines_valid == 4
    assert pc_xml.branches_covered == 1 and pc_xml.branches_valid == 2
    assert pc_xml.files[0].path == "src/a.py"
    assert pc_xml.files[0].missing_ranges == "2-3"

    lcov = """TN:
SF:/workspace/src/b.rs
DA:1,3
DA:2,0
DA:3,1
BRDA:1,0,0,2
BRDA:1,0,1,-
end_of_record
"""
    assert detect_coverage_converter(Path("lcov.info"), lcov) == "lcov"
    pc_lcov = convert_coverage_output("lcov", lcov, ctx)
    assert pc_lcov.lines_covered == 2 and pc_lcov.lines_valid == 3
    assert pc_lcov.branches_covered == 1 and pc_lcov.branches_valid == 2
    assert pc_lcov.files[0].path == "src/b.rs"

    cov_json = json.dumps(
        {
            "files": {
                "src/a.py": {
                    "executed_lines": [1, 3, 4],
                    "missing_lines": [2],
                    "summary": {"covered_branches": 2, "num_branches": 2},
                }
            }
        }
    )
    pc_json = convert_coverage_output("coverage-py-json", cov_json, ctx)
    assert pc_json.lines_covered == 3 and pc_json.lines_valid == 4

    merged = merge_parsed_coverages([pc_xml, pc_lcov, pc_json])
    assert merged is not None
    # Line 3 in src/a.py was covered in pc_json -> union covered = {1, 3, 4} (3/4) + src/b.rs (2/3) = 5/7
    assert merged.lines_covered == 5 and merged.lines_valid == 7
    assert format_line_ranges([1, 2, 3, 8, 10, 11]) == "1-3, 8, 10-11"

    # Symlink artifact escape check
    outside = tmp_path.parent / f"{tmp_path.name}_outside.xml"
    outside.write_text("<coverage/>", encoding="utf-8")
    link = tmp_path / "escape.xml"
    link.symlink_to(outside)
    with pytest.raises(ConverterError, match="escapes repository root|Refusing symlink"):
        read_safe_artifact_text(link, allowed_root=tmp_path)


def test_junit_xml_nested_testsuite_preserves_failures_without_double_counting(tmp_path: Path) -> None:
    from skills.tester.runner import ingest_artifacts

    ctx = _ctx(tmp_path, "nested-junit", "junit")

    nested_root_suite = """<?xml version="1.0" encoding="utf-8"?>
<testsuite name="root" tests="1" failures="1">
  <testsuite name="inner" tests="1" failures="1">
    <testcase classname="pkg.test_nested" name="test_boom" time="0.01">
      <failure message="boom">AssertionError: boom</failure>
    </testcase>
  </testsuite>
</testsuite>
"""
    parsed = convert_test_output("junit-xml", nested_root_suite, "", ctx)
    assert (parsed.tests_total, parsed.tests_passed, parsed.tests_failed, parsed.tests_errors) == (1, 0, 1, 0)
    assert len(parsed.failures) == 1
    assert parsed.failures[0].name == "test_boom"

    xml_path = tmp_path / "nested.xml"
    xml_path.write_text(nested_root_suite, encoding="utf-8")
    report = ingest_artifacts(root=tmp_path, junit_paths=[xml_path], allow_no_tests=True)
    assert report.status == "failed"
    assert report.tests_summary.tests_total == 1
    assert report.tests_summary.tests_failed == 1
    assert len(report.failures) == 1

    # Also verify <testsuites> containing nested <testsuite> counts each testcase exactly once.
    nested_under_testsuites = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="outer" tests="2" failures="1">
    <testcase classname="pkg.test_outer" name="test_ok" time="0.005"/>
    <testsuite name="inner" tests="1" failures="1">
      <testcase classname="pkg.test_inner" name="test_fail" time="0.010">
        <failure message="failed inside nested">AssertionError: inner</failure>
      </testcase>
    </testsuite>
  </testsuite>
</testsuites>
"""
    parsed_multi = convert_test_output("junit-xml", nested_under_testsuites, "", ctx)
    assert (parsed_multi.tests_total, parsed_multi.tests_passed, parsed_multi.tests_failed) == (2, 1, 1)
    assert len(parsed_multi.failures) == 1
    assert parsed_multi.failures[0].name == "test_fail"
