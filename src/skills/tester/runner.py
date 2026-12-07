"""Subprocess execution, Python coverage fallback, artifact ingestion, filtering, and doctor diagnostics."""

from __future__ import annotations

import os
import re
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from . import SCHEMA_VERSION, TOOL_VERSION
from .config import resolve_binary, resolve_suite_cwd
from .converters import (
    ConverterContext,
    ParsedCoverage,
    ParsedTests,
    convert_coverage_output,
    convert_test_output,
    detect_coverage_converter,
    merge_parsed_coverages,
    read_safe_artifact_text,
    redact_secrets,
)
from .diff_baseline import (
    apply_diff_coverage,
    collect_git_diff_added_lines,
    compare_with_baseline,
    evaluate_coverage_thresholds,
    load_baseline,
    resolve_git_head_sha,
)
from .models import (
    ConverterError,
    CoverageReport,
    DoctorEntry,
    DoctorStatus,
    FileCoverageEntry,
    RunStatus,
    Selection,
    SuiteRun,
    SuiteSpec,
    SuiteStatus,
    TestCaseFailure,
    TesterConfig,
    TestsSummary,
    UnifiedTestReport,
    failure_sort_key,
)

_GLOB_CHARS = frozenset({"*", "?", "["})
_MAX_DETAIL_CHARS = 500

_ALWAYS_IGNORE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "node_modules",
        ".next",
        ".nuxt",
        ".turbo",
        ".tox",
    }
)
_ROOT_ONLY_IGNORE_DIRS: frozenset[str] = frozenset({"dist", "build", "target", "coverage"})


@lru_cache(maxsize=256)
def _compile_glob_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX path glob into an anchored regex where `*` does not cross `/`."""
    pat = pattern.replace("\\", "/")
    out: list[str] = ["^"]
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if ch == "*":
            if i + 1 < n and pat[i + 1] == "*":
                if i + 2 < n and pat[i + 2] == "/":
                    out.append("(?:.+/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                body = pat[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                if body.startswith("^"):
                    out.append(f"[{body}/]")
                else:
                    out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _is_safe_regular_file(path: Path, root_resolved: Path) -> bool:
    try:
        lst = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(lst.st_mode):
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(root_resolved):
                return False
            st = resolved.stat()
        except OSError:
            return False
        return stat.S_ISREG(st.st_mode)
    return stat.S_ISREG(lst.st_mode)


def _iter_glob_files(suite_cwd: Path, pattern: str, *, root: Path | None = None) -> list[str]:
    if not suite_cwd.is_dir():
        return []
    root_resolved = (root if root is not None else suite_cwd).resolve()
    matched: list[str] = []
    for dirpath, dirnames, filenames in os.walk(suite_cwd, followlinks=False):
        rel_dir = Path(dirpath).relative_to(suite_cwd)
        is_root_dir = rel_dir == Path(".")
        dirnames[:] = sorted(
            d for d in dirnames if d not in _ALWAYS_IGNORE_DIRS and (not is_root_dir or d not in _ROOT_ONLY_IGNORE_DIRS)
        )
        for fname in sorted(filenames):
            rel_posix = fname if is_root_dir else f"{rel_dir.as_posix()}/{fname}"
            if _compile_glob_regex(pattern).match(rel_posix) is not None:
                if _is_safe_regular_file(Path(dirpath) / fname, root_resolved):
                    matched.append(rel_posix)
    return matched


def matches_when_exists(patterns: Sequence[str], suite_cwd: Path, *, root: Path | None = None) -> bool:
    """Evaluate any-of `when_exists` patterns relative to `suite_cwd`."""
    if not patterns:
        return True
    if not suite_cwd.is_dir():
        return False
    root_resolved = (root if root is not None else suite_cwd).resolve()
    for pat in patterns:
        if any(ch in pat for ch in _GLOB_CHARS):
            if _iter_glob_files(suite_cwd, pat, root=root_resolved):
                return True
        else:
            candidate = suite_cwd / pat
            if candidate.exists():
                try:
                    if candidate.resolve().is_relative_to(root_resolved):
                        return True
                except OSError:
                    continue
    return False


def _strip_dot_slash(path_str: str) -> str:
    s = path_str.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.rstrip("/")


def matches_scope(path_str: str, scopes: Sequence[str]) -> bool:
    """Return True if `path_str` matches at least one normalized root-relative scope prefix."""
    if not scopes:
        return True
    if not path_str:
        return True
    norm = _strip_dot_slash(path_str)
    for scope in scopes:
        clean = _strip_dot_slash(scope)
        if not clean or clean == ".":
            return True
        if norm == clean or norm.startswith(clean + "/"):
            return True
    return False


def _tail_detail(stderr: str, stdout: str, fallback: str) -> str:
    text = stderr.strip() or stdout.strip()
    if not text:
        return fallback
    text = redact_secrets(text)
    if len(text) > _MAX_DETAIL_CHARS:
        return f"{fallback}: ...{text[-_MAX_DETAIL_CHARS:]}"
    return f"{fallback}: {text}"


def _build_env(spec: SuiteSpec) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("FORCE_COLOR", None)
    env.pop("CLICOLOR_FORCE", None)
    env.pop("PYTEST_ADDOPTS", None)
    env.update(spec.env)
    env["NO_COLOR"] = "1"
    return env


def _terminate_process_group(proc: subprocess.Popen[str]) -> tuple[str, str]:
    """Terminate the entire process group (POSIX) cleanly on timeout/interrupt and reap output."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass

    out = ""
    err = ""
    timed_out_grace = False
    try:
        out, err = proc.communicate(timeout=2.0)
    except subprocess.TimeoutExpired:
        timed_out_grace = True

    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass

    if timed_out_grace:
        try:
            out, err = proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            out, err = "", ""

    return out or "", err or ""


def _expand_suite_cmd(
    spec_cmd: Sequence[str],
    *,
    bin_path: Path,
    junit_path: Path,
    cov_path: Path,
    out_path: Path,
    cov_dir: Path,
    extra_args: Sequence[str],
) -> tuple[str, ...]:
    expanded: list[str] = []
    injected_extra = False
    mapping = {
        "{junit_file}": str(junit_path),
        "{cov_file}": str(cov_path),
        "{output_file}": str(out_path),
        "{cov_dir}": str(cov_dir),
    }
    for idx, tok in enumerate(spec_cmd):
        if idx == 0:
            expanded.append(str(bin_path))
            continue
        if tok == "{extra_args}":
            expanded.extend(extra_args)
            injected_extra = True
            continue
        replaced = tok
        for key, val in mapping.items():
            if key in replaced:
                replaced = replaced.replace(key, val)
        expanded.append(replaced)

    if extra_args and not injected_extra:
        expanded.extend(extra_args)
    return tuple(expanded)


def _execute_process(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_s: int,
) -> tuple[int | None, str, str, bool, str | None]:
    """Run subprocess safely in a new session with SIGKILL group cleanup on timeout/interrupt."""
    try:
        proc = subprocess.Popen(
            list(cmd),
            cwd=str(cwd),
            env=env,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        return None, "", "", False, str(exc)

    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        stdout, stderr = _terminate_process_group(proc)
        return None, stdout, stderr, True, None
    except BaseException:
        _terminate_process_group(proc)
        raise

    rc = proc.returncode
    assert isinstance(rc, int)
    return rc, stdout, stderr, False, None


def _run_standalone_coverage_py_fallback(
    *,
    cov_bin: Path,
    suite_cwd: Path,
    env: dict[str, str],
    timeout_s: int,
    tmpdir: Path,
    junit_path: Path,
    cov_path: Path,
    extra_args: Sequence[str],
) -> tuple[tuple[str, ...], int | None, str, str, bool, str | None]:
    """Fallback when `pytest-cov` is absent: `coverage run -m pytest --junitxml=...` + `coverage xml -o ...`."""
    data_file = tmpdir / ".coverage"
    run_cmd = (
        str(cov_bin),
        "run",
        f"--data-file={data_file}",
        "-m",
        "pytest",
        "-o",
        "junit_family=xunit2",
        f"--junitxml={junit_path}",
        *extra_args,
    )
    rc, stdout, stderr, timed_out, launch_err = _execute_process(
        run_cmd,
        cwd=suite_cwd,
        env=env,
        timeout_s=timeout_s,
    )
    if launch_err is not None or timed_out or rc is None:
        return run_cmd, rc, stdout, stderr, timed_out, launch_err

    if data_file.is_file():
        xml_cmd = (
            str(cov_bin),
            "xml",
            f"--data-file={data_file}",
            "-o",
            str(cov_path),
            "--ignore-errors",
        )
        _execute_process(xml_cmd, cwd=suite_cwd, env=env, timeout_s=min(timeout_s, 120))

    return run_cmd, rc, stdout, stderr, False, None


def run_single_suite(
    spec: SuiteSpec,
    *,
    root: Path,
    extra_args: Sequence[str] = (),
    allow_local_bin: bool = True,
    allow_no_tests: bool = False,
) -> tuple[SuiteRun, list[TestCaseFailure], ParsedCoverage | None]:
    """Execute a single test/coverage SuiteSpec and parse its outputs."""
    start = time.monotonic()
    suite_cwd = resolve_suite_cwd(root, spec.cwd)

    if not suite_cwd.is_dir():
        elapsed = int((time.monotonic() - start) * 1000)
        if spec.when_exists:
            return (
                SuiteRun(
                    id=spec.id,
                    tool=spec.tool,
                    kind=spec.kind,
                    status="skipped",
                    reason="when_exists_unmatched",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                ),
                [],
                None,
            )
        return (
            SuiteRun(
                id=spec.id,
                tool=spec.tool,
                kind=spec.kind,
                status="error",
                reason="unexpected_exit",
                optional=spec.optional,
                duration_ms=elapsed,
                cwd=spec.cwd,
                error_message=f"working directory does not exist: {spec.cwd}",
            ),
            [],
            None,
        )

    if not matches_when_exists(spec.when_exists, suite_cwd, root=root):
        elapsed = int((time.monotonic() - start) * 1000)
        return (
            SuiteRun(
                id=spec.id,
                tool=spec.tool,
                kind=spec.kind,
                status="skipped",
                reason="when_exists_unmatched",
                optional=spec.optional,
                duration_ms=elapsed,
                cwd=spec.cwd,
            ),
            [],
            None,
        )

    env = _build_env(spec)
    bin_path, bin_source = resolve_binary(
        spec.cmd[0],
        root=root,
        suite_cwd=suite_cwd,
        langs=spec.langs,
        allow_local_bin=allow_local_bin,
        env_path=env.get("PATH"),
    )
    if bin_path is None:
        elapsed = int((time.monotonic() - start) * 1000)
        return (
            SuiteRun(
                id=spec.id,
                tool=spec.tool,
                kind=spec.kind,
                status="missing",
                reason="not_installed",
                optional=spec.optional,
                duration_ms=elapsed,
                cwd=spec.cwd,
                error_message=f"binary not found: {spec.cmd[0]}",
            ),
            [],
            None,
        )

    with tempfile.TemporaryDirectory(prefix="peanuts-tester-") as tmp_str:
        tmpdir = Path(tmp_str)
        junit_path = tmpdir / "junit.xml"
        cov_path = tmpdir / "coverage.out"
        out_path = tmpdir / "output.json"
        cov_dir = tmpdir / "coverage_dir"
        cov_dir.mkdir(exist_ok=True)

        resolved_cmd = _expand_suite_cmd(
            spec.cmd,
            bin_path=bin_path,
            junit_path=junit_path,
            cov_path=cov_path,
            out_path=out_path,
            cov_dir=cov_dir,
            extra_args=extra_args,
        )
        uses_junit_file = any("{junit_file}" in tok for tok in spec.cmd)
        uses_cov_file = any("{cov_file}" in tok for tok in spec.cmd)
        uses_out_file = any("{output_file}" in tok for tok in spec.cmd)
        uses_cov_dir = any("{cov_dir}" in tok for tok in spec.cmd)

        exit_code, stdout, stderr, timed_out, launch_err = _execute_process(
            resolved_cmd,
            cwd=suite_cwd,
            env=env,
            timeout_s=spec.timeout_s,
        )

        # Smart fallback when `pytest --cov` is invoked without `pytest-cov` installed.
        if exit_code == 4 and "--cov" in spec.cmd and "unrecognized arguments: --cov" in f"{stderr}\n{stdout}":
            cov_bin, cov_src = resolve_binary(
                "coverage",
                root=root,
                suite_cwd=suite_cwd,
                langs=("py",),
                allow_local_bin=allow_local_bin,
                env_path=env.get("PATH"),
            )
            if cov_bin is None:
                elapsed = int((time.monotonic() - start) * 1000)
                return (
                    SuiteRun(
                        id=spec.id,
                        tool="pytest-cov",
                        kind=spec.kind,
                        status="missing",
                        reason="not_installed",
                        optional=spec.optional,
                        duration_ms=elapsed,
                        cwd=spec.cwd,
                        executable=str(bin_path),
                        binary_source=bin_source,
                        command=resolved_cmd,
                        exit_code=4,
                        error_message=(
                            "pytest-cov / coverage is not installed in Python environment "
                            "(install pytest-cov or pass --from coverage.xml)"
                        ),
                    ),
                    [],
                    None,
                )
            bin_path = cov_bin
            bin_source = cov_src
            resolved_cmd, exit_code, stdout, stderr, timed_out, launch_err = _run_standalone_coverage_py_fallback(
                cov_bin=cov_bin,
                suite_cwd=suite_cwd,
                env=env,
                timeout_s=spec.timeout_s,
                tmpdir=tmpdir,
                junit_path=junit_path,
                cov_path=cov_path,
                extra_args=extra_args,
            )

        elapsed = int((time.monotonic() - start) * 1000)

        if launch_err is not None:
            return (
                SuiteRun(
                    id=spec.id,
                    tool=spec.tool,
                    kind=spec.kind,
                    status="error",
                    reason="launch_failed",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                    executable=str(bin_path),
                    binary_source=bin_source,
                    command=resolved_cmd,
                    error_message=f"failed to launch binary: {launch_err}",
                ),
                [],
                None,
            )

        if timed_out or exit_code is None:
            return (
                SuiteRun(
                    id=spec.id,
                    tool=spec.tool,
                    kind=spec.kind,
                    status="error",
                    reason="timeout",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                    executable=str(bin_path),
                    binary_source=bin_source,
                    command=resolved_cmd,
                    timed_out=True,
                    error_message=f"timed out after {spec.timeout_s}s",
                ),
                [],
                None,
            )

        if exit_code in spec.no_tests_exit_codes:
            status_nt: SuiteStatus = "skipped" if allow_no_tests else "error"
            return (
                SuiteRun(
                    id=spec.id,
                    tool=spec.tool,
                    kind=spec.kind,
                    status=status_nt,
                    reason="no_tests_collected",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                    executable=str(bin_path),
                    binary_source=bin_source,
                    command=resolved_cmd,
                    exit_code=exit_code,
                    error_message=None if allow_no_tests else "no tests collected",
                ),
                [],
                None,
            )

        ctx = ConverterContext(suite_id=spec.id, tool=spec.tool, root=root, suite_cwd=suite_cwd)

        # Collection errors (e.g. pytest exit 2 on ImportError/SyntaxError) still write JUnit <error> details!
        if exit_code in spec.collection_error_exit_codes:
            coll_failures: list[TestCaseFailure] = []
            if spec.test_converter == "junit-xml" and uses_junit_file and junit_path.is_file():
                try:
                    parsed_coll = convert_test_output(
                        "junit-xml",
                        read_safe_artifact_text(junit_path),
                        stderr,
                        ctx,
                    )
                    coll_failures = parsed_coll.failures
                except ConverterError:
                    pass
            return (
                SuiteRun(
                    id=spec.id,
                    tool=spec.tool,
                    kind=spec.kind,
                    status="error",
                    reason="unexpected_exit",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                    executable=str(bin_path),
                    binary_source=bin_source,
                    command=resolved_cmd,
                    exit_code=exit_code,
                    tests_total=len(coll_failures),
                    tests_errors=len(coll_failures),
                    error_message=_tail_detail(stderr, stdout, f"collection/interrupted error (exit {exit_code})"),
                ),
                coll_failures,
                None,
            )

        if exit_code not in spec.ok_exit_codes:
            return (
                SuiteRun(
                    id=spec.id,
                    tool=spec.tool,
                    kind=spec.kind,
                    status="error",
                    reason="unexpected_exit",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                    executable=str(bin_path),
                    binary_source=bin_source,
                    command=resolved_cmd,
                    exit_code=exit_code,
                    error_message=_tail_detail(stderr, stdout, f"unexpected exit code {exit_code}"),
                ),
                [],
                None,
            )

        parsed_tests: ParsedTests | None = None
        if spec.test_converter is not None:
            try:
                if uses_junit_file:
                    if not junit_path.is_file():
                        raise ConverterError("junit_file was not created by test runner")
                    raw_test_out = read_safe_artifact_text(junit_path)
                elif uses_out_file:
                    if not out_path.is_file():
                        raise ConverterError("output_file was not created by test runner")
                    raw_test_out = read_safe_artifact_text(out_path)
                else:
                    raw_test_out = stdout
                parsed_tests = convert_test_output(spec.test_converter, raw_test_out, stderr, ctx)
            except ConverterError as exc:
                return (
                    SuiteRun(
                        id=spec.id,
                        tool=spec.tool,
                        kind=spec.kind,
                        status="error",
                        reason="parse_error",
                        optional=spec.optional,
                        duration_ms=elapsed,
                        cwd=spec.cwd,
                        executable=str(bin_path),
                        binary_source=bin_source,
                        command=resolved_cmd,
                        exit_code=exit_code,
                        error_message=str(exc),
                    ),
                    [],
                    None,
                )

        parsed_cov: ParsedCoverage | None = None
        if spec.coverage_converter is not None:
            try:
                if uses_cov_file:
                    if not cov_path.is_file():
                        raise ConverterError("coverage output file was not created by tool")
                    raw_cov_out = read_safe_artifact_text(cov_path)
                elif uses_cov_dir:
                    cand_cov = cov_dir / "cobertura-coverage.xml"
                    if not cand_cov.is_file():
                        xmls = sorted(cov_dir.glob("*.xml"))
                        if not xmls:
                            raise ConverterError("no Cobertura XML found in coverage directory")
                        cand_cov = xmls[0]
                    raw_cov_out = read_safe_artifact_text(cand_cov)
                else:
                    raw_cov_out = stdout
                parsed_cov = convert_coverage_output(spec.coverage_converter, raw_cov_out, ctx)
            except ConverterError as exc:
                return (
                    SuiteRun(
                        id=spec.id,
                        tool=spec.tool,
                        kind=spec.kind,
                        status="error",
                        reason="parse_error",
                        optional=spec.optional,
                        duration_ms=elapsed,
                        cwd=spec.cwd,
                        executable=str(bin_path),
                        binary_source=bin_source,
                        command=resolved_cmd,
                        exit_code=exit_code,
                        error_message=str(exc),
                    ),
                    [],
                    None,
                )

        t_total = parsed_tests.tests_total if parsed_tests is not None else 0
        t_passed = parsed_tests.tests_passed if parsed_tests is not None else 0
        t_failed = parsed_tests.tests_failed if parsed_tests is not None else 0
        t_errors = parsed_tests.tests_errors if parsed_tests is not None else 0
        t_skipped = parsed_tests.tests_skipped if parsed_tests is not None else 0
        failures = parsed_tests.failures if parsed_tests is not None else []

        # Guard against false green: non-zero exit with 0 parsed test failures/errors -> exit_mismatch!
        if exit_code != 0 and (t_failed + t_errors) == 0:
            return (
                SuiteRun(
                    id=spec.id,
                    tool=spec.tool,
                    kind=spec.kind,
                    status="error",
                    reason="exit_mismatch",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                    executable=str(bin_path),
                    binary_source=bin_source,
                    command=resolved_cmd,
                    exit_code=exit_code,
                    tests_total=t_total,
                    tests_passed=t_passed,
                    tests_skipped=t_skipped,
                    has_coverage=parsed_cov is not None,
                    error_message=_tail_detail(
                        stderr,
                        stdout,
                        f"exit code {exit_code} without any extracted test failures",
                    ),
                ),
                [],
                parsed_cov,
            )

        if spec.test_converter is not None and t_total == 0 and not allow_no_tests:
            return (
                SuiteRun(
                    id=spec.id,
                    tool=spec.tool,
                    kind=spec.kind,
                    status="error",
                    reason="no_tests_collected",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                    executable=str(bin_path),
                    binary_source=bin_source,
                    command=resolved_cmd,
                    exit_code=exit_code,
                    has_coverage=parsed_cov is not None,
                    error_message="0 tests collected",
                ),
                [],
                parsed_cov,
            )

        suite_status: SuiteStatus = "failed" if (t_failed + t_errors) > 0 else "passed"
        return (
            SuiteRun(
                id=spec.id,
                tool=spec.tool,
                kind=spec.kind,
                status=suite_status,
                reason="none",
                optional=spec.optional,
                duration_ms=elapsed,
                cwd=spec.cwd,
                executable=str(bin_path),
                binary_source=bin_source,
                command=resolved_cmd,
                exit_code=exit_code,
                tests_total=t_total,
                tests_passed=t_passed,
                tests_failed=t_failed,
                tests_errors=t_errors,
                tests_skipped=t_skipped,
                has_coverage=parsed_cov is not None,
            ),
            failures,
            parsed_cov,
        )


def scope_coverage_report(coverage: CoverageReport, scopes: Sequence[str]) -> CoverageReport:
    """Restrict `CoverageReport` files to `scopes` and recompute aggregate percentages."""
    if not scopes:
        return coverage
    kept = tuple(fc for fc in coverage.files if matches_scope(fc.path, scopes))
    lines_cov = sum(fc.lines_covered for fc in kept)
    lines_val = sum(fc.lines_valid for fc in kept)
    br_cov = sum(fc.branches_covered for fc in kept)
    br_val = sum(fc.branches_valid for fc in kept)
    line_rate = round((lines_cov / lines_val) * 100.0, 2) if lines_val > 0 else 100.0
    branch_rate = round((br_cov / br_val) * 100.0, 2) if br_val > 0 else None
    uncovered = sum(1 for fc in kept if fc.missing_lines)
    return replace(
        coverage,
        lines_covered=lines_cov,
        lines_valid=lines_val,
        line_rate=line_rate,
        branches_covered=br_cov,
        branches_valid=br_val,
        branch_rate=branch_rate,
        files_total=len(kept),
        files_uncovered=uncovered,
        files_shown=len(kept),
        files_truncated=0,
        files=kept,
    )


def enrich_coverage(
    coverage: CoverageReport | None,
    *,
    root: Path,
    scopes: Sequence[str],
    diff_base: str | None,
    baseline_name: str | None,
    fail_under: float | None,
    diff_fail_under: float | None,
    state_dir: Path | None = None,
) -> CoverageReport | None:
    """Apply scope filtering, git diff coverage, baseline comparison, and threshold gates."""
    if coverage is None:
        return None
    cov = scope_coverage_report(coverage, scopes)
    if diff_base is not None:
        diff_map = collect_git_diff_added_lines(root, diff_base)
        if scopes:
            diff_map = {p: lns for p, lns in diff_map.items() if matches_scope(p, scopes)}
        cov = apply_diff_coverage(cov, base_ref=diff_base, diff_lines_by_file=diff_map)
    if baseline_name is not None:
        snap = load_baseline(root=root, name=baseline_name, state_dir=state_dir)
        cov = compare_with_baseline(cov, snap)
    cov = evaluate_coverage_thresholds(cov, fail_under=fail_under, diff_fail_under=diff_fail_under)
    return cov


def build_tests_summary(
    suites: Sequence[SuiteRun],
    failures: Sequence[TestCaseFailure],
    *,
    duration_ms: int,
    failures_total_override: int | None = None,
    failures_shown: int | None = None,
) -> TestsSummary:
    s_passed = sum(1 for s in suites if s.status == "passed")
    s_failed = sum(1 for s in suites if s.status == "failed")
    s_skipped = sum(1 for s in suites if s.status == "skipped")
    s_missing = sum(1 for s in suites if s.status == "missing")
    s_error = sum(1 for s in suites if s.status == "error")

    t_total = sum(s.tests_total for s in suites)
    t_passed = sum(s.tests_passed for s in suites)
    t_failed = sum(s.tests_failed for s in suites)
    t_errors = sum(s.tests_errors for s in suites)
    t_skipped = sum(s.tests_skipped for s in suites)

    f_total = failures_total_override if failures_total_override is not None else len(failures)
    shown = len(failures) if failures_shown is None else min(len(failures), failures_shown)
    return TestsSummary(
        suites_total=len(suites),
        suites_passed=s_passed,
        suites_failed=s_failed,
        suites_skipped=s_skipped,
        suites_missing=s_missing,
        suites_error=s_error,
        tests_total=t_total,
        tests_passed=t_passed,
        tests_failed=t_failed,
        tests_errors=t_errors,
        tests_skipped=t_skipped,
        failures_total=max(f_total, shown),
        failures_shown=shown,
        failures_truncated=max(0, f_total - shown),
        duration_ms=duration_ms,
    )


def decide_overall_status(
    suites: Sequence[SuiteRun],
    failures: Sequence[TestCaseFailure],
    coverage: CoverageReport | None,
    *,
    selection: Selection,
    require_executed: bool = False,
) -> tuple[RunStatus, str | None]:
    """Pure decision function: error (2) > zero-executed gate > failed (1) > passed (0)."""
    if any(s.is_fatal() for s in suites):
        return "error", None

    executed = [s for s in suites if s.status in ("passed", "failed")]
    if not executed:
        if selection.allow_no_tests and any(s.reason == "no_tests_collected" for s in suites):
            return "skipped", None
        if selection.explicit or require_executed:
            return "error", "no test/coverage suites executed matching selection"
        return "skipped", None

    if any(s.status == "failed" for s in suites) or len(failures) > 0:
        return "failed", None

    if coverage is not None and coverage.threshold_failed:
        if coverage.fail_under is not None and coverage.line_rate + 1e-9 < coverage.fail_under:
            return "failed", f"line coverage {coverage.line_rate:.2f}% is below --fail-under {coverage.fail_under:.2f}%"
        if (
            coverage.diff_fail_under is not None
            and coverage.diff is not None
            and coverage.diff.line_rate + 1e-9 < coverage.diff_fail_under
        ):
            return (
                "failed",
                f"diff coverage {coverage.diff.line_rate:.2f}% is below --diff-fail-under {coverage.diff_fail_under:.2f}%",
            )
        return "failed", "coverage threshold not met"

    return "passed", None


def report_exit_code(report: UnifiedTestReport) -> int:
    if report.status == "error":
        return 2
    if report.status == "failed":
        return 1
    return 0


def run_tester(
    *,
    root: Path,
    selection: Selection,
    specs: Sequence[SuiteSpec],
    config_sources: tuple[str, ...] = ("builtin",),
    fail_fast: bool = False,
    allow_local_bin: bool = True,
    require_executed: bool = False,
    state_dir: Path | None = None,
) -> UnifiedTestReport:
    """Execute selected suites serially in deterministic order and produce a UnifiedTestReport."""
    total_start = time.monotonic()
    suites: list[SuiteRun] = []
    all_failures: list[TestCaseFailure] = []
    parsed_covs: list[ParsedCoverage] = []
    aborted = False

    for spec in specs:
        if aborted:
            suites.append(
                SuiteRun(
                    id=spec.id,
                    tool=spec.tool,
                    kind=spec.kind,
                    status="skipped",
                    reason="fail_fast_aborted",
                    optional=spec.optional,
                    duration_ms=0,
                    cwd=spec.cwd,
                )
            )
            continue

        s_run, s_failures, s_cov = run_single_suite(
            spec,
            root=root,
            extra_args=selection.extra_args,
            allow_local_bin=allow_local_bin,
            allow_no_tests=selection.allow_no_tests,
        )
        suites.append(s_run)
        all_failures.extend(s_failures)
        if s_cov is not None:
            parsed_covs.append(s_cov)
        if fail_fast and (s_run.is_fatal() or s_run.status == "failed"):
            aborted = True

    # Scope-filter failures only when failure has a known path; never silently hide collection/global errors.
    if selection.scopes:
        scoped_failures = [f for f in all_failures if not f.path or matches_scope(f.path, selection.scopes)]
    else:
        scoped_failures = all_failures

    sorted_failures = sorted(scoped_failures, key=failure_sort_key)
    numbered_failures = tuple(replace(f, id=f"T{idx:03d}") for idx, f in enumerate(sorted_failures, start=1))

    merged_cov = merge_parsed_coverages(parsed_covs)
    enriched_cov = enrich_coverage(
        merged_cov,
        root=root,
        scopes=selection.scopes,
        diff_base=selection.diff_base,
        baseline_name=selection.baseline_name,
        fail_under=selection.fail_under,
        diff_fail_under=selection.diff_fail_under,
        state_dir=state_dir,
    )

    total_ms = int((time.monotonic() - total_start) * 1000)
    overall_status, err_msg = decide_overall_status(
        suites,
        numbered_failures,
        enriched_cov,
        selection=selection,
        require_executed=require_executed,
    )
    summary = build_tests_summary(suites, numbered_failures, duration_ms=total_ms)

    return UnifiedTestReport(
        schema_version=SCHEMA_VERSION,
        tool_version=TOOL_VERSION,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        root=str(root.resolve()),
        commit_sha=resolve_git_head_sha(root),
        status=overall_status,
        config_sources=config_sources,
        error_message=err_msg,
        selection=selection,
        tests_summary=summary,
        suites=tuple(suites),
        failures=numbered_failures,
        coverage=enriched_cov,
    )


def ingest_artifacts(
    *,
    root: Path,
    junit_paths: Sequence[Path] = (),
    coverage_paths: Sequence[Path] = (),
    junit_names: Sequence[str] = (),
    coverage_names: Sequence[str] = (),
    scopes: tuple[str, ...] = (),
    diff_base: str | None = None,
    baseline_name: str | None = None,
    fail_under: float | None = None,
    diff_fail_under: float | None = None,
    allow_no_tests: bool = True,
    state_dir: Path | None = None,
    commit_sha: str | None = None,
) -> UnifiedTestReport:
    """Convert existing JUnit XML and/or Cobertura/LCOV/JSON files into a UnifiedTestReport without re-running tests."""
    start = time.monotonic()
    suites: list[SuiteRun] = []
    all_failures: list[TestCaseFailure] = []
    parsed_covs: list[ParsedCoverage] = []

    for idx, jpath in enumerate(junit_paths, start=1):
        inferred_jname = jpath.name.removesuffix(".junit.xml") if jpath.name.endswith(".junit.xml") else ""
        sid = (
            junit_names[idx - 1]
            if idx - 1 < len(junit_names) and junit_names[idx - 1]
            else (inferred_jname or ("junit" if len(junit_paths) == 1 else f"junit-{idx}"))
        )
        ctx = ConverterContext(suite_id=sid, tool="junit", root=root, suite_cwd=root)
        try:
            raw = read_safe_artifact_text(jpath)
            pt = convert_test_output("junit-xml", raw, "", ctx)
        except ConverterError as exc:
            suites.append(
                SuiteRun(
                    id=sid,
                    tool="junit",
                    kind="test",
                    status="error",
                    reason="parse_error",
                    duration_ms=0,
                    cwd=".",
                    command=(str(jpath),),
                    error_message=str(exc),
                )
            )
            continue

        if pt.tests_total == 0 and not allow_no_tests:
            st: SuiteStatus = "error"
            reason = "no_tests_collected"
        elif (pt.tests_failed + pt.tests_errors) > 0:
            st = "failed"
            reason = "none"
        else:
            st = "passed"
            reason = "none"
        suites.append(
            SuiteRun(
                id=sid,
                tool="junit",
                kind="test",
                status=st,
                reason=reason,
                duration_ms=pt.duration_ms,
                cwd=".",
                command=(str(jpath),),
                exit_code=1 if st == "failed" else 0,
                tests_total=pt.tests_total,
                tests_passed=pt.tests_passed,
                tests_failed=pt.tests_failed,
                tests_errors=pt.tests_errors,
                tests_skipped=pt.tests_skipped,
            )
        )
        all_failures.extend(pt.failures)

    for idx, cpath in enumerate(coverage_paths, start=1):
        inferred_cname = cpath.name.removesuffix(".coverage.xml") if cpath.name.endswith(".coverage.xml") else ""
        sid = (
            coverage_names[idx - 1]
            if idx - 1 < len(coverage_names) and coverage_names[idx - 1]
            else (inferred_cname or ("coverage" if len(coverage_paths) == 1 else f"coverage-{idx}"))
        )
        ctx = ConverterContext(suite_id=sid, tool="coverage", root=root, suite_cwd=root)
        try:
            raw = read_safe_artifact_text(cpath)
            conv_name = detect_coverage_converter(cpath, raw)
            pc = convert_coverage_output(conv_name, raw, ctx)
            parsed_covs.append(pc)
            suites.append(
                SuiteRun(
                    id=sid,
                    tool=conv_name,
                    kind="coverage",
                    status="passed",
                    reason="none",
                    duration_ms=0,
                    cwd=".",
                    command=(str(cpath),),
                    exit_code=0,
                    has_coverage=True,
                )
            )
        except ConverterError as exc:
            suites.append(
                SuiteRun(
                    id=sid,
                    tool="coverage",
                    kind="coverage",
                    status="error",
                    reason="parse_error",
                    duration_ms=0,
                    cwd=".",
                    command=(str(cpath),),
                    error_message=str(exc),
                )
            )

    if scopes:
        all_failures = [f for f in all_failures if not f.path or matches_scope(f.path, scopes)]
    sorted_failures = sorted(all_failures, key=failure_sort_key)
    numbered_failures = tuple(replace(f, id=f"T{idx:03d}") for idx, f in enumerate(sorted_failures, start=1))

    merged_cov = merge_parsed_coverages(parsed_covs)
    enriched_cov = enrich_coverage(
        merged_cov,
        root=root,
        scopes=scopes,
        diff_base=diff_base,
        baseline_name=baseline_name,
        fail_under=fail_under,
        diff_fail_under=diff_fail_under,
        state_dir=state_dir,
    )

    sel = Selection(
        mode="ingest",
        task=None,
        langs=(),
        requested_suites=tuple(s.id for s in suites),
        selected_suites=tuple(s.id for s in suites),
        scopes=scopes,
        diff_base=diff_base,
        baseline_name=baseline_name,
        fail_under=fail_under,
        diff_fail_under=diff_fail_under,
        allow_no_tests=allow_no_tests,
        explicit=True,
    )
    elapsed = int((time.monotonic() - start) * 1000)
    status, err_msg = decide_overall_status(suites, numbered_failures, enriched_cov, selection=sel)
    summary = build_tests_summary(suites, numbered_failures, duration_ms=elapsed)

    resolved_commit = commit_sha.strip() if commit_sha and commit_sha.strip() else resolve_git_head_sha(root)
    return UnifiedTestReport(
        schema_version=SCHEMA_VERSION,
        tool_version=TOOL_VERSION,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        root=str(root.resolve()),
        commit_sha=resolved_commit,
        status=status,
        config_sources=("ingest",),
        error_message=err_msg,
        selection=sel,
        tests_summary=summary,
        suites=tuple(suites),
        failures=numbered_failures,
        coverage=enriched_cov,
    )


def filter_report(
    report: UnifiedTestReport,
    *,
    suite_ids: Sequence[str] = (),
    scopes: Sequence[str] = (),
    diff_base: str | None = None,
    baseline_name: str | None = None,
    fail_under: float | None = None,
    diff_fail_under: float | None = None,
    state_dir: Path | None = None,
) -> UnifiedTestReport:
    """Slice or re-enrich an existing UnifiedTestReport without re-executing tests."""
    allowed_suites = set(suite_ids)
    filtered_failures: list[TestCaseFailure] = []
    for f in report.failures:
        if allowed_suites and f.suite_id not in allowed_suites:
            continue
        if scopes and f.path and not matches_scope(f.path, scopes):
            continue
        filtered_failures.append(f)

    sorted_filtered = tuple(sorted(filtered_failures, key=failure_sort_key))

    has_filter = bool(allowed_suites or scopes)
    orig_total = report.tests_summary.failures_total if not has_filter else len(sorted_filtered)
    new_summary = build_tests_summary(
        report.suites,
        sorted_filtered,
        duration_ms=report.tests_summary.duration_ms,
        failures_total_override=orig_total,
    )

    cov = report.coverage
    root_path = Path(report.root)
    eff_fail_under = fail_under if fail_under is not None else (cov.fail_under if cov is not None else None)
    eff_diff_fail_under = (
        diff_fail_under if diff_fail_under is not None else (cov.diff_fail_under if cov is not None else None)
    )
    if cov is not None and (
        scopes
        or diff_base is not None
        or baseline_name is not None
        or fail_under is not None
        or diff_fail_under is not None
    ):
        if scopes:
            cov = scope_coverage_report(cov, scopes)
        if diff_base is not None:
            diff_map = collect_git_diff_added_lines(root_path, diff_base)
            if scopes:
                diff_map = {p: lns for p, lns in diff_map.items() if matches_scope(p, scopes)}
            cov = apply_diff_coverage(cov, base_ref=diff_base, diff_lines_by_file=diff_map)
        if baseline_name is not None:
            snap = load_baseline(root=root_path, name=baseline_name, state_dir=state_dir)
            cov = compare_with_baseline(cov, snap)
        cov = evaluate_coverage_thresholds(cov, fail_under=eff_fail_under, diff_fail_under=eff_diff_fail_under)

    eff_sel = replace(
        report.selection,
        scopes=tuple(scopes) if scopes else report.selection.scopes,
        diff_base=diff_base if diff_base is not None else report.selection.diff_base,
        baseline_name=baseline_name if baseline_name is not None else report.selection.baseline_name,
        fail_under=eff_fail_under,
        diff_fail_under=eff_diff_fail_under,
    )
    new_status = report.status
    new_err = report.error_message
    if fail_under is not None or diff_fail_under is not None:
        new_status, new_err = decide_overall_status(report.suites, sorted_filtered, cov, selection=eff_sel)

    return replace(
        report,
        status=new_status,
        error_message=new_err,
        selection=eff_sel,
        tests_summary=new_summary,
        failures=sorted_filtered,
        coverage=cov,
    )


def _probe_version(bin_path: Path, env: dict[str, str]) -> str | None:
    """Safe version probe for `pter doctor` in an isolated empty temp directory (never passes `version` arg)."""
    with tempfile.TemporaryDirectory(prefix="peanuts-tester-probe-") as tmpdir:
        for flag in ("--version", "-V"):
            rc, out, err, timed_out, launch_err = _execute_process(
                [str(bin_path), flag],
                cwd=Path(tmpdir),
                env=env,
                timeout_s=5,
            )
            if launch_err is not None or timed_out:
                continue
            if rc == 0:
                text = (out or err or "").strip()
                if text:
                    return text.splitlines()[0].strip()[:120]
    return None


def run_doctor(
    config: TesterConfig,
    *,
    root: Path,
    allow_local_bin: bool = True,
) -> list[DoctorEntry]:
    """Inspect configured suites for cwd validity, when_exists, binary path, and version."""
    entries: list[DoctorEntry] = []
    for suite_id in sorted(config.suites):
        spec = config.suites[suite_id]
        suite_cwd = resolve_suite_cwd(root, spec.cwd)
        cwd_exists = suite_cwd.is_dir()
        when_matched = matches_when_exists(spec.when_exists, suite_cwd, root=root) if cwd_exists else False

        env = _build_env(spec)
        bin_path, bin_source = (
            resolve_binary(
                spec.cmd[0],
                root=root,
                suite_cwd=suite_cwd,
                langs=spec.langs,
                allow_local_bin=allow_local_bin,
                env_path=env.get("PATH"),
            )
            if (cwd_exists and when_matched)
            else (None, None)
        )
        version = _probe_version(bin_path, env) if (bin_path is not None and when_matched) else None

        status: DoctorStatus
        if not cwd_exists:
            status = "inactive" if spec.when_exists else "invalid_cwd"
        elif not when_matched:
            status = "inactive"
        elif bin_path is None:
            status = "missing_optional" if spec.optional else "missing_required"
        else:
            status = "ready"

        entries.append(
            DoctorEntry(
                suite_id=spec.id,
                tool=spec.tool,
                kind=spec.kind,
                langs=spec.langs,
                optional=spec.optional,
                cwd=spec.cwd,
                cwd_exists=cwd_exists,
                when_exists_matched=when_matched,
                binary_path=str(bin_path) if bin_path is not None else None,
                binary_source=bin_source,
                version=version,
                status=status,
            )
        )
    return entries


def sort_coverage_files_for_display(
    files: Sequence[FileCoverageEntry],
    *,
    has_diff: bool,
) -> tuple[FileCoverageEntry, ...]:
    """Sort files so the highest-priority uncovered/changed files appear first when truncated."""
    if has_diff:
        return tuple(
            sorted(
                files,
                key=lambda f: (
                    0 if f.diff_added_lines is not None else 1,
                    -len(f.diff_missing_lines),
                    f.diff_line_rate if f.diff_line_rate is not None else 101.0,
                    -len(f.missing_lines),
                    f.path,
                ),
            )
        )
    return tuple(
        sorted(
            files,
            key=lambda f: (
                -len(f.missing_lines),
                f.line_rate,
                f.path,
            ),
        )
    )
