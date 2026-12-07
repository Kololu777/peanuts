"""End-to-end tests for `pter pytest`, `pter coverage`, `--from`, `--diff`, baselines, cache, and sanitization."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from skills.tester.cli import main
from skills.tester.models import SuiteSpec, UnifiedTestReport
from skills.tester.runner import matches_scope, run_single_suite


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)


def _write_py_tool(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_pter_pytest_live_passthrough_failures_collection_error_and_subdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    (repo / "tests" / "sub").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "tests" / "test_sample.py").write_text(
        "def test_pass():\n    assert 2 + 2 == 4\n\ndef test_fail():\n    assert 10 == 20\n",
        encoding="utf-8",
    )
    (repo / "tests" / "sub" / "test_sub.py").write_text(
        "def test_inner():\n    assert True\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("PEANUTS_TESTER_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("PEANUTS_TESTER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PEANUTS_TESTER_CONFIG", "")

    # 1. Passing subset via direct `-k` passthrough
    rc_ok = main(["pytest", "tests/test_sample.py", "-k", "test_pass", "--root", str(repo), "--format", "compact"])
    assert rc_ok == 0
    out_ok = capsys.readouterr().out
    assert "tester: status=passed" in out_ok
    assert "tests=1(passed=1,failed=0,errors=0,skipped=0)" in out_ok

    # 2. Failing test -> exit 1 + exact file/line + traceback option + cache round-trip
    rc_fail = main(["pytest", "tests/test_sample.py", "--root", str(repo), "--format", "json"])
    assert rc_fail == 1
    rep = UnifiedTestReport.from_dict(json.loads(capsys.readouterr().out))
    assert rep.status == "failed"
    assert rep.tests_summary.tests_passed == 1 and rep.tests_summary.tests_failed == 1
    assert len(rep.failures) == 1
    assert rep.failures[0].id == "T001"
    assert rep.failures[0].path == "tests/test_sample.py"
    assert rep.failures[0].line == 5

    # 3. `pter format` from repo cache (compact + md) & cross-repo isolation check
    rc_fmt = main(["format", "--root", str(repo), "--to", "compact", "--tb"])
    assert rc_fmt == 0
    fmt_out = capsys.readouterr().out
    assert "tests/test_sample.py:5: failed [pytest]" in fmt_out
    assert "  | " in fmt_out

    other_repo = tmp_path / "other_repo"
    (other_repo / ".git").mkdir(parents=True)
    assert main(["format", "--root", str(other_repo)]) == 2
    capsys.readouterr()

    # 4. Invoking from a subdirectory with a relative path target (`test_sub.py::test_inner`)
    monkeypatch.chdir(repo / "tests" / "sub")
    rc_sub = main(["pytest", "test_sub.py::test_inner", "--format", "compact"])
    assert rc_sub == 0
    assert "status=passed" in capsys.readouterr().out

    # 5. 0 tests collected -> exit 2 by default, exit 0 with --allow-no-tests
    monkeypatch.chdir(repo)
    assert main(["pytest", "-k", "definitely_no_match_xyz", "--root", str(repo)]) == 2
    capsys.readouterr()
    assert main(["pytest", "-k", "definitely_no_match_xyz", "--allow-no-tests", "--root", str(repo)]) == 0
    capsys.readouterr()

    # 6. Collection syntax/import error -> exit 2 AND failure details still surfaced!
    (repo / "tests" / "test_bad_import.py").write_text("import nonexistent_pkg_xyz_999\n", encoding="utf-8")
    rc_coll = main(["pytest", "tests/test_bad_import.py", "--root", str(repo), "--format", "json"])
    assert rc_coll == 2
    rep_coll = UnifiedTestReport.from_dict(json.loads(capsys.readouterr().out))
    assert rep_coll.status == "error"
    assert len(rep_coll.failures) == 1
    assert "nonexistent_pkg_xyz_999" in rep_coll.failures[0].message


def test_coverage_ingest_git_diff_baseline_deltas_and_thresholds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "gitrepo"
    _init_git_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "calc.py").write_text(
        "def a():\n    return 1\n\ndef b():\n    return 2\n",
        encoding="utf-8",
    )
    (repo / "src" / "old.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "initial main"], cwd=repo, check=True, capture_output=True)

    monkeypatch.setenv("PEANUTS_TESTER_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("PEANUTS_TESTER_STATE_DIR", str(tmp_path / "state"))

    # Save `main` baseline at 75.0% (6/8 lines)
    main_cov_xml = tmp_path / "main-cov.xml"
    main_cov_xml.write_text(
        """<?xml version="1.0"?>
<coverage lines-valid="8" lines-covered="6" branches-valid="2" branches-covered="2">
  <packages><package name="src"><classes>
    <class name="calc.py" filename="src/calc.py">
      <lines>
        <line number="1" hits="1"/><line number="2" hits="1"/>
        <line number="4" hits="1"/><line number="5" hits="0"/>
      </lines>
    </class>
    <class name="old.py" filename="src/old.py">
      <lines>
        <line number="1" hits="1"/><line number="2" hits="1"/>
        <line number="3" hits="1"/><line number="4" hits="0"/>
      </lines>
    </class>
  </classes></package></packages>
</coverage>
""",
        encoding="utf-8",
    )
    rc_base = main(
        ["coverage", "--from", str(main_cov_xml), "--root", str(repo), "--save-baseline", "main", "--format", "compact"]
    )
    assert rc_base == 0
    capsys.readouterr()

    # Create feature branch modifying lines 5..8 of src/calc.py
    subprocess.run(["git", "checkout", "-b", "feat"], cwd=repo, check=True, capture_output=True)
    (repo / "src" / "calc.py").write_text(
        "def a():\n    return 1\n\ndef b():\n    v = 2\n    if v < 0:\n        return -1\n    return v\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "branch edit"], cwd=repo, check=True, capture_output=True)

    pr_cov_xml = tmp_path / "pr-cov.xml"
    pr_cov_xml.write_text(
        """<?xml version="1.0"?>
<coverage>
  <packages><package name="src"><classes>
    <class name="calc.py" filename="/workspace/src/calc.py">
      <lines>
        <line number="1" hits="1"/><line number="2" hits="1"/>
        <line number="4" hits="1"/><line number="5" hits="1"/>
        <line number="6" hits="1" branch="true" condition-coverage="50% (1/2)"/>
        <line number="7" hits="0"/>
        <line number="8" hits="1"/>
      </lines>
    </class>
    <class name="old.py" filename="/workspace/src/old.py">
      <lines>
        <line number="1" hits="1"/><line number="2" hits="0"/>
        <line number="3" hits="0"/><line number="4" hits="0"/>
      </lines>
    </class>
  </classes></package></packages>
</coverage>
""",
        encoding="utf-8",
    )

    rc_pr = main(
        [
            "cov",
            "--from",
            str(pr_cov_xml),
            "--root",
            str(repo),
            "--diff",
            "main",
            "--compare-baseline",
            "main",
            "--format",
            "md",
        ]
    )
    assert rc_pr == 0
    md = capsys.readouterr().out
    # Total covered = 6 (calc) + 1 (old) = 7 / 11 = 63.64% vs 75.00% -> -11.36%
    # Changed executable lines in calc.py = 5, 6, 7, 8 -> 3/4 covered = 75.00%, missing line 7!
    assert "63.64%" in md
    assert "-11.36%" in md
    assert "75.00%" in md
    assert "Changed Files Coverage (1 file)" in md
    assert "`src/calc.py`" in md
    assert "Coverage Regressions vs Baseline" in md
    assert "`src/old.py`" in md

    # --diff-fail-under 80 must fail with exit 1!
    rc_gate = main(
        [
            "format",
            "--coverage-cache",
            "--root",
            str(repo),
            "--diff",
            "main",
            "--diff-fail-under",
            "80",
            "--exit-code",
            "--to",
            "compact",
        ]
    )
    assert rc_gate == 1
    assert "below --diff-fail-under 80.00%" in capsys.readouterr().out

    # Git flag injection in --diff must be rejected with exit 2!
    assert main(["format", "--coverage-cache", "--root", str(repo), "--diff", "--output=/tmp/evil"]) == 2
    capsys.readouterr()

    # Baseline list / show / delete
    assert main(["baseline", "list", "--root", str(repo)]) == 0
    assert "main" in capsys.readouterr().out
    assert main(["baseline", "show", "main", "--root", str(repo)]) == 0
    assert json.loads(capsys.readouterr().out)["name"] == "main"
    assert main(["baseline", "delete", "main", "--root", str(repo)]) == 0
    capsys.readouterr()


def test_security_sanitization_corrupt_json_dotfile_scope_and_timeout_killpg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Dotfile scope matching must NEVER confuse `.github` with `github`
    assert matches_scope(".github/workflows/ci.yml", ["github"]) is False
    assert matches_scope("github/foo.py", [".github"]) is False
    assert matches_scope(".github/workflows/ci.yml", [".github"]) is True

    # 2. Unhashable JSON (`"status": []`) must exit 2 cleanly (never TypeError exit 1)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"schema_version": "peanuts.tester.v1", "status": []}'))
    assert main(["format", "-"]) == 2
    assert "must be a string" in capsys.readouterr().err

    # 3. ANSI / OSC-52 / Markdown injection sanitization in compact & md output
    junit_evil = tmp_path / "evil.xml"
    junit_evil.write_text(
        """<?xml version="1.0"?>
<testsuite tests="1" failures="1">
  <testcase classname="t" name="test_`pipe|&lt;script&gt;">
    <failure message="\x1b]52;c;YWJj\x07\x1b[31mboom | `code` &lt;img&gt;">trace</failure>
  </testcase>
</testsuite>
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("PEANUTS_TESTER_CACHE_DIR", str(tmp_path / "cache"))
    rc = main(["pytest", "--from", str(junit_evil), "--root", str(tmp_path), "--format", "md"])
    assert rc == 1
    md_out = capsys.readouterr().out
    assert "\x1b" not in md_out
    assert "YWJj" not in md_out
    assert "``t::test_`pipe\\|<script>``" in md_out
    assert "<img>" not in md_out
    assert "&lt;img&gt;" in md_out

    # 4. Timeout terminates process group including SIGTERM-ignoring grandchild!
    pid_file = tmp_path / "grandchild.pid"
    hang_bin = _write_py_tool(
        tmp_path / ".venv" / "bin" / "hang-pytest",
        f"""
import pathlib, signal, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))
sys.stdout.flush()
time.sleep(60)
""",
    )
    spec = SuiteSpec(
        id="hang",
        tool="pytest",
        kind="test",
        langs=("py",),
        cmd=(hang_bin.name,),
        test_converter="junit-xml",
        timeout_s=1,
    )
    s_run, _, _ = run_single_suite(spec, root=tmp_path)
    assert s_run.status == "error" and s_run.reason == "timeout" and s_run.timed_out is True
    assert pid_file.is_file(), "Grandchild PID file must have been written before timeout"
    gpid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(gpid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert alive is False


def test_standalone_coverage_py_fallback_and_trust_list_doctor_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "m.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname = "m"\nversion = "0.1.0"\n', encoding="utf-8")

    monkeypatch.setenv("PEANUTS_TESTER_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("PEANUTS_TESTER_STATE_DIR", str(tmp_path / "state"))

    # Fake pytest without pytest-cov (exits 4 on `--cov`), paired with fake standalone `coverage` CLI
    _write_py_tool(
        repo / ".venv" / "bin" / "pytest",
        """
import sys
if "--cov" in sys.argv:
    sys.stderr.write("pytest: error: unrecognized arguments: --cov\\n")
    sys.exit(4)
for arg in sys.argv[1:]:
    if arg.startswith("--junitxml="):
        p = arg.split("=", 1)[1]
        open(p, "w").write('<testsuite tests="1"><testcase classname="t" name="test_ok"/></testsuite>')
sys.exit(0)
""",
    )
    _write_py_tool(
        repo / ".venv" / "bin" / "coverage",
        """
import pathlib, subprocess, sys
if sys.argv[1] == "run":
    for arg in sys.argv[2:]:
        if arg.startswith("--data-file="):
            pathlib.Path(arg.split("=", 1)[1]).write_text("covdata")
    m_idx = sys.argv.index("-m")
    pytest_bin = pathlib.Path(sys.argv[0]).parent / "pytest"
    rc = subprocess.call([str(pytest_bin), *sys.argv[m_idx + 2:]])
    sys.exit(rc)
if sys.argv[1] == "xml":
    out = sys.argv[sys.argv.index("-o") + 1]
    pathlib.Path(out).write_text(
        '<coverage lines-valid="2" lines-covered="1"><packages><package name="src"><classes>'
        '<class name="m.py" filename="src/m.py"><lines><line number="1" hits="1"/><line number="2" hits="0"/></lines></class>'
        '</classes></package></packages></coverage>'
    )
    sys.exit(0)
""",
    )

    rc_cov = main(["coverage", "--root", str(repo), "--format", "json"])
    assert rc_cov == 0
    rep_cov = UnifiedTestReport.from_dict(json.loads(capsys.readouterr().out))
    assert rep_cov.status == "passed"
    assert rep_cov.tests_summary.tests_passed == 1
    assert rep_cov.coverage is not None and rep_cov.coverage.line_rate == 50.0

    # Repo config trust / list / doctor / run / untrust lifecycle
    (repo / "peanuts-tester.toml").write_text("[tasks.coverage]\nfail_under = 40.0\n", encoding="utf-8")
    assert main(["run", "coverage", "--py", "--root", str(repo)]) == 2  # untrusted!
    capsys.readouterr()

    assert main(["trust", "--root", str(repo)]) == 0
    capsys.readouterr()
    assert main(["list", "--root", str(repo), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["tasks"]["coverage"]["fail_under"] == 40.0

    assert main(["doctor", "--root", str(repo), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["ready"] >= 1

    assert main(["run", "coverage", "--py", "--root", str(repo), "--format", "compact"]) == 0
    assert "status=passed" in capsys.readouterr().out

    assert main(["untrust", "--root", str(repo)]) == 0
    capsys.readouterr()


def test_rich_markdown_coverage_directory_breakdown_lowest_files_short_sha_and_junit_duration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "rich_cov_repo"
    _init_git_repo(repo)
    (repo / "pkg" / "nn").mkdir(parents=True)
    (repo / "pkg" / "ops").mkdir(parents=True)
    (repo / "pkg" / "nn" / "layer.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\n", encoding="utf-8")
    (repo / "pkg" / "ops" / "math.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Non-Python commit (like CI workflow PR): 0 Python files changed, full 40-char SHA diff!
    (repo / "README.md").write_text("docs update\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "docs"], cwd=repo, check=True, capture_output=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    junit_xml = tmp_path / "test-gpu-py314.junit.xml"
    junit_xml.write_text(
        '<?xml version="1.0"?><testsuites><testsuite name="pytest" tests="2" time="235.9">'
        '<testcase classname="t" name="test_a" time="1.0"/>'
        '<testcase classname="t" name="test_b" time="2.0"/>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    cov_xml = tmp_path / "coverage-cpu-py314.coverage.xml"
    cov_xml.write_text(
        """<?xml version="1.0"?>
<coverage lines-valid="6" lines-covered="4" branches-valid="4" branches-covered="3">
  <packages>
    <package name="pkg">
      <classes>
        <class name="layer.py" filename="pkg/nn/layer.py">
          <lines>
            <line number="1" hits="1"/>
            <line number="2" hits="1" branch="true" condition-coverage="50% (1/2)"/>
            <line number="3" hits="0"/>
            <line number="4" hits="0"/>
          </lines>
        </class>
        <class name="math.py" filename="pkg/ops/math.py">
          <lines>
            <line number="1" hits="1" branch="true" condition-coverage="100% (2/2)"/>
            <line number="2" hits="1"/>
          </lines>
        </class>
      </classes>
    </package>
  </packages>
</coverage>
""",
        encoding="utf-8",
    )

    monkeypatch.setenv("PEANUTS_TESTER_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("PEANUTS_TESTER_STATE_DIR", str(tmp_path / "state"))

    rc = main(
        [
            "coverage",
            "--from",
            str(cov_xml),
            "--junit",
            str(junit_xml),
            "--root",
            str(repo),
            "--diff",
            f"HEAD~1...{head_sha}",
            "--changed-only",
            "--format",
            "md",
        ]
    )
    assert rc == 0
    md = capsys.readouterr().out
    # 1. Suite duration extracted from JUnit `<testsuite time="235.9">` (not 0ms!)
    assert "`235.9s`" in md
    # 2. Visual summary table with badges, progress bars, and shortened 7-char SHA
    assert "| Metric | Coverage | Covered / Total | Progress |" in md
    assert f"`HEAD~1...{head_sha[:7]}`" in md
    assert head_sha not in md
    assert "⚪ `N/A`" in md
    # 3. Collapsible Directory Breakdown & Lowest-Coverage Files still present even when 0 Python files changed!
    assert "<summary>📁 Coverage by Directory (2 directories)</summary>" in md
    assert "`pkg/nn`" in md
    assert "`pkg/ops`" in md
    assert "<summary>📉 Lowest-Coverage Files (1 uncovered file)</summary>" in md
    assert "`pkg/nn/layer.py`" in md
