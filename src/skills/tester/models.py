"""Core immutable data models, exceptions, and strict serialization for peanuts-tester (stdlib only)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from . import BASELINE_SCHEMA_VERSION, SCHEMA_VERSION

SuiteKind = Literal["test", "coverage", "both"]
SuiteStatus = Literal["passed", "failed", "skipped", "missing", "error"]
SuiteReason = Literal[
    "none",
    "when_exists_unmatched",
    "not_installed",
    "launch_failed",
    "unexpected_exit",
    "exit_mismatch",
    "parse_error",
    "timeout",
    "no_tests_collected",
    "coverage_below_threshold",
    "fail_fast_aborted",
]
RunStatus = Literal["passed", "failed", "skipped", "error"]
FailureKind = Literal["failed", "error"]
OutputFormat = Literal["json", "compact", "md"]
ConfigSource = Literal["builtin", "global", "repo", "cli", "adhoc"]
SelectionMode = Literal["pytest", "coverage", "task", "ingest"]
DoctorStatus = Literal["ready", "missing_required", "missing_optional", "inactive", "invalid_cwd"]

SUITE_KIND_VALUES: frozenset[str] = frozenset({"test", "coverage", "both"})
SUITE_STATUS_VALUES: frozenset[str] = frozenset({"passed", "failed", "skipped", "missing", "error"})
SUITE_REASON_VALUES: frozenset[str] = frozenset(
    {
        "none",
        "when_exists_unmatched",
        "not_installed",
        "launch_failed",
        "unexpected_exit",
        "exit_mismatch",
        "parse_error",
        "timeout",
        "no_tests_collected",
        "coverage_below_threshold",
        "fail_fast_aborted",
    }
)
RUN_STATUS_VALUES: frozenset[str] = frozenset({"passed", "failed", "skipped", "error"})
FAILURE_KIND_VALUES: frozenset[str] = frozenset({"failed", "error"})
SELECTION_MODE_VALUES: frozenset[str] = frozenset({"pytest", "coverage", "task", "ingest"})
FAILURE_KIND_RANK: dict[FailureKind, int] = {"error": 0, "failed": 1}


class TesterError(Exception):
    """Base error for peanuts-tester (CLI catches and exits with code 2)."""


class ConfigError(TesterError):
    """Configuration schema, trust store, path traversal, or CLI option validation error."""


class ConverterError(TesterError):
    """External test/coverage output parsing error (causes SuiteRun.status = 'error')."""


class FormatError(TesterError):
    """Invalid UnifiedTestReport JSON, baseline, or cache loading error."""


def format_line_ranges(lines: Sequence[int], *, max_ranges: int = 10) -> str:
    """Compress line numbers into compact ranges such as `12-15, 42`."""
    unique = sorted({n for n in lines if n > 0})
    if not unique:
        return "-"
    ranges: list[str] = []
    start = prev = unique[0]
    for num in unique[1:]:
        if num == prev + 1:
            prev = num
            continue
        ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
        start = prev = num
    ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
    if max_ranges > 0 and len(ranges) > max_ranges:
        return ", ".join(ranges[:max_ranges]) + f", ... (+{len(ranges) - max_ranges})"
    return ", ".join(ranges)


# ---------------------------------------------------------------------------
# Configuration models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TaskSpec:
    name: str
    suites: tuple[str, ...]
    fail_under: float | None = None
    diff_fail_under: float | None = None
    allow_no_tests: bool = False
    source: ConfigSource = "builtin"


@dataclass(frozen=True, slots=True)
class SuiteSpec:
    id: str
    tool: str
    kind: SuiteKind
    langs: tuple[str, ...]
    cmd: tuple[str, ...]
    test_converter: str | None = None
    coverage_converter: str | None = None
    cwd: str = "."
    when_exists: tuple[str, ...] = ()
    ok_exit_codes: tuple[int, ...] = (0, 1)
    no_tests_exit_codes: tuple[int, ...] = ()
    collection_error_exit_codes: tuple[int, ...] = ()
    timeout_s: int = 300
    optional: bool = False
    env: dict[str, str] = field(default_factory=dict)
    source: ConfigSource = "builtin"


@dataclass(frozen=True, slots=True)
class TesterConfig:
    tasks: dict[str, TaskSpec]
    suites: dict[str, SuiteSpec]
    sources: tuple[str, ...] = ("builtin",)


# ---------------------------------------------------------------------------
# Unified Test & Coverage Report (peanuts.tester.v1) models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TestCaseFailure:
    suite_id: str
    tool: str
    kind: FailureKind
    nodeid: str
    name: str
    message: str
    id: str = ""
    classname: str = ""
    path: str = ""
    line: int | None = None
    duration_ms: int = 0
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "suite_id": self.suite_id,
            "tool": self.tool,
            "kind": self.kind,
            "nodeid": self.nodeid,
            "name": self.name,
            "classname": self.classname,
            "path": self.path,
            "line": self.line,
            "duration_ms": self.duration_ms,
            "message": self.message,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: Any) -> TestCaseFailure:
        if not isinstance(data, dict):
            raise FormatError("TestCaseFailure entry must be a JSON object")
        kind = _req_str(data.get("kind"), "failure.kind")
        if kind not in FAILURE_KIND_VALUES:
            raise FormatError(f"Invalid failure kind: {kind!r}")
        typed_kind: FailureKind = "error" if kind == "error" else "failed"
        return cls(
            id=_req_str(data.get("id", ""), "failure.id"),
            suite_id=_req_str(data.get("suite_id"), "failure.suite_id"),
            tool=_req_str(data.get("tool"), "failure.tool"),
            kind=typed_kind,
            nodeid=_req_str(data.get("nodeid"), "failure.nodeid"),
            name=_req_str(data.get("name"), "failure.name"),
            classname=_req_str(data.get("classname", ""), "failure.classname"),
            path=_req_str(data.get("path", ""), "failure.path"),
            line=_opt_int(data.get("line"), "failure.line"),
            duration_ms=_req_int(data.get("duration_ms", 0), "failure.duration_ms"),
            message=_req_str(data.get("message"), "failure.message"),
            detail=_req_str(data.get("detail", ""), "failure.detail"),
        )


def failure_sort_key(item: TestCaseFailure) -> tuple[int, str, int, str, str]:
    """Deterministic sort placing collection/fixture errors first, then by path/line/nodeid."""
    return (
        FAILURE_KIND_RANK[item.kind],
        item.path,
        item.line if item.line is not None else 0,
        item.suite_id,
        item.nodeid,
    )


@dataclass(frozen=True, slots=True)
class SuiteRun:
    id: str
    tool: str
    kind: SuiteKind
    status: SuiteStatus
    reason: SuiteReason
    duration_ms: int
    cwd: str
    optional: bool = False
    executable: str | None = None
    binary_source: str | None = None
    command: tuple[str, ...] = ()
    exit_code: int | None = None
    timed_out: bool = False
    error_message: str | None = None
    tests_total: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    tests_errors: int = 0
    tests_skipped: int = 0
    has_coverage: bool = False

    def is_fatal(self) -> bool:
        return self.status == "error" or (self.status == "missing" and not self.optional)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tool": self.tool,
            "kind": self.kind,
            "status": self.status,
            "reason": self.reason,
            "optional": self.optional,
            "duration_ms": self.duration_ms,
            "cwd": self.cwd,
            "executable": self.executable,
            "binary_source": self.binary_source,
            "command": list(self.command),
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "error_message": self.error_message,
            "tests_total": self.tests_total,
            "tests_passed": self.tests_passed,
            "tests_failed": self.tests_failed,
            "tests_errors": self.tests_errors,
            "tests_skipped": self.tests_skipped,
            "has_coverage": self.has_coverage,
        }

    @classmethod
    def from_dict(cls, data: Any) -> SuiteRun:
        if not isinstance(data, dict):
            raise FormatError("SuiteRun entry must be a JSON object")
        kind_raw = _req_str(data.get("kind", "test"), "suite.kind")
        if kind_raw not in SUITE_KIND_VALUES:
            raise FormatError(f"Invalid suite kind: {kind_raw!r}")
        status_raw = _req_str(data.get("status"), "suite.status")
        if status_raw not in SUITE_STATUS_VALUES:
            raise FormatError(f"Invalid suite status: {status_raw!r}")
        reason_raw = _req_str(data.get("reason", "none"), "suite.reason")
        if reason_raw not in SUITE_REASON_VALUES:
            raise FormatError(f"Invalid suite reason: {reason_raw!r}")
        typed_kind = _parse_suite_kind(kind_raw)
        typed_status = _parse_suite_status(status_raw)
        typed_reason = _parse_suite_reason(reason_raw)
        return cls(
            id=_req_str(data.get("id"), "suite.id"),
            tool=_req_str(data.get("tool"), "suite.tool"),
            kind=typed_kind,
            status=typed_status,
            reason=typed_reason,
            optional=_req_bool(data.get("optional", False), "suite.optional"),
            duration_ms=_req_int(data.get("duration_ms", 0), "suite.duration_ms"),
            cwd=_req_str(data.get("cwd"), "suite.cwd"),
            executable=_opt_str(data.get("executable"), "suite.executable"),
            binary_source=_opt_str(data.get("binary_source"), "suite.binary_source"),
            command=_str_tuple(data.get("command", []), "suite.command"),
            exit_code=_opt_int(data.get("exit_code"), "suite.exit_code"),
            timed_out=_req_bool(data.get("timed_out", False), "suite.timed_out"),
            error_message=_opt_str(data.get("error_message"), "suite.error_message"),
            tests_total=_req_int(data.get("tests_total", 0), "suite.tests_total"),
            tests_passed=_req_int(data.get("tests_passed", 0), "suite.tests_passed"),
            tests_failed=_req_int(data.get("tests_failed", 0), "suite.tests_failed"),
            tests_errors=_req_int(data.get("tests_errors", 0), "suite.tests_errors"),
            tests_skipped=_req_int(data.get("tests_skipped", 0), "suite.tests_skipped"),
            has_coverage=_req_bool(data.get("has_coverage", False), "suite.has_coverage"),
        )


@dataclass(frozen=True, slots=True)
class TestsSummary:
    suites_total: int
    suites_passed: int
    suites_failed: int
    suites_skipped: int
    suites_missing: int
    suites_error: int
    tests_total: int
    tests_passed: int
    tests_failed: int
    tests_errors: int
    tests_skipped: int
    failures_total: int
    failures_shown: int
    failures_truncated: int
    duration_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "suites_total": self.suites_total,
            "suites_passed": self.suites_passed,
            "suites_failed": self.suites_failed,
            "suites_skipped": self.suites_skipped,
            "suites_missing": self.suites_missing,
            "suites_error": self.suites_error,
            "tests_total": self.tests_total,
            "tests_passed": self.tests_passed,
            "tests_failed": self.tests_failed,
            "tests_errors": self.tests_errors,
            "tests_skipped": self.tests_skipped,
            "failures_total": self.failures_total,
            "failures_shown": self.failures_shown,
            "failures_truncated": self.failures_truncated,
            "duration_ms": self.duration_ms,
        }

    @classmethod
    def from_dict(cls, data: Any) -> TestsSummary:
        if not isinstance(data, dict):
            raise FormatError("TestsSummary must be a JSON object")
        return cls(
            suites_total=_req_int(data.get("suites_total", 0), "tests_summary.suites_total"),
            suites_passed=_req_int(data.get("suites_passed", 0), "tests_summary.suites_passed"),
            suites_failed=_req_int(data.get("suites_failed", 0), "tests_summary.suites_failed"),
            suites_skipped=_req_int(data.get("suites_skipped", 0), "tests_summary.suites_skipped"),
            suites_missing=_req_int(data.get("suites_missing", 0), "tests_summary.suites_missing"),
            suites_error=_req_int(data.get("suites_error", 0), "tests_summary.suites_error"),
            tests_total=_req_int(data.get("tests_total", 0), "tests_summary.tests_total"),
            tests_passed=_req_int(data.get("tests_passed", 0), "tests_summary.tests_passed"),
            tests_failed=_req_int(data.get("tests_failed", 0), "tests_summary.tests_failed"),
            tests_errors=_req_int(data.get("tests_errors", 0), "tests_summary.tests_errors"),
            tests_skipped=_req_int(data.get("tests_skipped", 0), "tests_summary.tests_skipped"),
            failures_total=_req_int(data.get("failures_total", 0), "tests_summary.failures_total"),
            failures_shown=_req_int(data.get("failures_shown", 0), "tests_summary.failures_shown"),
            failures_truncated=_req_int(data.get("failures_truncated", 0), "tests_summary.failures_truncated"),
            duration_ms=_req_int(data.get("duration_ms", 0), "tests_summary.duration_ms"),
        )


@dataclass(frozen=True, slots=True)
class FileCoverageEntry:
    path: str
    lines_covered: int
    lines_valid: int
    line_rate: float
    branches_covered: int = 0
    branches_valid: int = 0
    branch_rate: float | None = None
    covered_lines: tuple[int, ...] = ()
    missing_lines: tuple[int, ...] = ()
    missing_ranges: str = "-"
    diff_added_lines: int | None = None
    diff_covered_lines: int | None = None
    diff_missing_lines: tuple[int, ...] = ()
    diff_missing_ranges: str | None = None
    diff_line_rate: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "lines_covered": self.lines_covered,
            "lines_valid": self.lines_valid,
            "line_rate": self.line_rate,
            "branches_covered": self.branches_covered,
            "branches_valid": self.branches_valid,
            "branch_rate": self.branch_rate,
            "covered_lines": list(self.covered_lines),
            "missing_lines": list(self.missing_lines),
            "missing_ranges": self.missing_ranges,
            "diff_added_lines": self.diff_added_lines,
            "diff_covered_lines": self.diff_covered_lines,
            "diff_missing_lines": list(self.diff_missing_lines),
            "diff_missing_ranges": self.diff_missing_ranges,
            "diff_line_rate": self.diff_line_rate,
        }

    @classmethod
    def from_dict(cls, data: Any) -> FileCoverageEntry:
        if not isinstance(data, dict):
            raise FormatError("FileCoverageEntry must be a JSON object")
        missing = _int_tuple(data.get("missing_lines", []), "file_coverage.missing_lines")
        covered = _int_tuple(data.get("covered_lines", []), "file_coverage.covered_lines")
        diff_missing = _int_tuple(data.get("diff_missing_lines", []), "file_coverage.diff_missing_lines")
        missing_ranges_raw = data.get("missing_ranges")
        missing_ranges = missing_ranges_raw if isinstance(missing_ranges_raw, str) else format_line_ranges(missing)
        return cls(
            path=_req_str(data.get("path"), "file_coverage.path"),
            lines_covered=_req_int(data.get("lines_covered", 0), "file_coverage.lines_covered"),
            lines_valid=_req_int(data.get("lines_valid", 0), "file_coverage.lines_valid"),
            line_rate=_req_float(data.get("line_rate", 0.0), "file_coverage.line_rate"),
            branches_covered=_req_int(data.get("branches_covered", 0), "file_coverage.branches_covered"),
            branches_valid=_req_int(data.get("branches_valid", 0), "file_coverage.branches_valid"),
            branch_rate=_opt_float(data.get("branch_rate"), "file_coverage.branch_rate"),
            covered_lines=covered,
            missing_lines=missing,
            missing_ranges=missing_ranges,
            diff_added_lines=_opt_int(data.get("diff_added_lines"), "file_coverage.diff_added_lines"),
            diff_covered_lines=_opt_int(data.get("diff_covered_lines"), "file_coverage.diff_covered_lines"),
            diff_missing_lines=diff_missing,
            diff_missing_ranges=_opt_str(data.get("diff_missing_ranges"), "file_coverage.diff_missing_ranges"),
            diff_line_rate=_opt_float(data.get("diff_line_rate"), "file_coverage.diff_line_rate"),
        )


@dataclass(frozen=True, slots=True)
class DiffCoverageSummary:
    base_ref: str
    changed_files_total: int
    measured_files: int
    lines_covered: int
    lines_valid: int
    line_rate: float
    files_with_missing: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_ref": self.base_ref,
            "changed_files_total": self.changed_files_total,
            "measured_files": self.measured_files,
            "lines_covered": self.lines_covered,
            "lines_valid": self.lines_valid,
            "line_rate": self.line_rate,
            "files_with_missing": self.files_with_missing,
        }

    @classmethod
    def from_dict(cls, data: Any) -> DiffCoverageSummary:
        if not isinstance(data, dict):
            raise FormatError("DiffCoverageSummary must be a JSON object")
        return cls(
            base_ref=_req_str(data.get("base_ref"), "diff.base_ref"),
            changed_files_total=_req_int(data.get("changed_files_total", 0), "diff.changed_files_total"),
            measured_files=_req_int(data.get("measured_files", 0), "diff.measured_files"),
            lines_covered=_req_int(data.get("lines_covered", 0), "diff.lines_covered"),
            lines_valid=_req_int(data.get("lines_valid", 0), "diff.lines_valid"),
            line_rate=_req_float(data.get("line_rate", 100.0), "diff.line_rate"),
            files_with_missing=_req_int(data.get("files_with_missing", 0), "diff.files_with_missing"),
        )


@dataclass(frozen=True, slots=True)
class BaselineSnapshot:
    schema_version: str
    name: str
    root: str
    commit_sha: str | None
    created_at: str
    lines_covered: int
    lines_valid: int
    line_rate: float
    branches_covered: int
    branches_valid: int
    branch_rate: float | None
    files: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "name": self.name,
            "root": self.root,
            "commit_sha": self.commit_sha,
            "created_at": self.created_at,
            "lines_covered": self.lines_covered,
            "lines_valid": self.lines_valid,
            "line_rate": self.line_rate,
            "branches_covered": self.branches_covered,
            "branches_valid": self.branches_valid,
            "branch_rate": self.branch_rate,
            "files": dict(sorted(self.files.items())),
        }

    @classmethod
    def from_dict(cls, data: Any) -> BaselineSnapshot:
        if not isinstance(data, dict):
            raise FormatError("Baseline JSON root must be an object")
        schema = _req_str(data.get("schema_version"), "baseline.schema_version")
        if schema != BASELINE_SCHEMA_VERSION:
            raise FormatError(f"Unsupported baseline schema_version: {schema!r}")
        raw_files = data.get("files", {})
        if not isinstance(raw_files, dict):
            raise FormatError("baseline.files must be an object")
        files_map: dict[str, float] = {}
        for k, v in raw_files.items():
            if not isinstance(k, str):
                raise FormatError("baseline.files keys must be strings")
            files_map[k] = _req_float(v, f"baseline.files.{k}")
        return cls(
            schema_version=schema,
            name=_req_str(data.get("name"), "baseline.name"),
            root=_req_str(data.get("root"), "baseline.root"),
            commit_sha=_opt_str(data.get("commit_sha"), "baseline.commit_sha"),
            created_at=_req_str(data.get("created_at"), "baseline.created_at"),
            lines_covered=_req_int(data.get("lines_covered", 0), "baseline.lines_covered"),
            lines_valid=_req_int(data.get("lines_valid", 0), "baseline.lines_valid"),
            line_rate=_req_float(data.get("line_rate", 0.0), "baseline.line_rate"),
            branches_covered=_req_int(data.get("branches_covered", 0), "baseline.branches_covered"),
            branches_valid=_req_int(data.get("branches_valid", 0), "baseline.branches_valid"),
            branch_rate=_opt_float(data.get("branch_rate"), "baseline.branch_rate"),
            files=files_map,
        )


@dataclass(frozen=True, slots=True)
class FileRegression:
    path: str
    base_line_rate: float
    current_line_rate: float
    delta: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "base_line_rate": self.base_line_rate,
            "current_line_rate": self.current_line_rate,
            "delta": self.delta,
        }

    @classmethod
    def from_dict(cls, data: Any) -> FileRegression:
        if not isinstance(data, dict):
            raise FormatError("FileRegression must be a JSON object")
        return cls(
            path=_req_str(data.get("path"), "regression.path"),
            base_line_rate=_req_float(data.get("base_line_rate", 0.0), "regression.base_line_rate"),
            current_line_rate=_req_float(data.get("current_line_rate", 0.0), "regression.current_line_rate"),
            delta=_req_float(data.get("delta", 0.0), "regression.delta"),
        )


@dataclass(frozen=True, slots=True)
class BaselineComparison:
    name: str
    base_commit: str | None
    base_created_at: str
    base_line_rate: float
    line_rate_delta: float
    base_branch_rate: float | None = None
    branch_rate_delta: float | None = None
    regressed_files: tuple[FileRegression, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "base_commit": self.base_commit,
            "base_created_at": self.base_created_at,
            "base_line_rate": self.base_line_rate,
            "line_rate_delta": self.line_rate_delta,
            "base_branch_rate": self.base_branch_rate,
            "branch_rate_delta": self.branch_rate_delta,
            "regressed_files": [r.to_dict() for r in self.regressed_files],
        }

    @classmethod
    def from_dict(cls, data: Any) -> BaselineComparison:
        if not isinstance(data, dict):
            raise FormatError("BaselineComparison must be a JSON object")
        regs_raw = data.get("regressed_files", [])
        if not isinstance(regs_raw, list):
            raise FormatError("baseline.regressed_files must be a list")
        return cls(
            name=_req_str(data.get("name"), "baseline_cmp.name"),
            base_commit=_opt_str(data.get("base_commit"), "baseline_cmp.base_commit"),
            base_created_at=_req_str(data.get("base_created_at", ""), "baseline_cmp.base_created_at"),
            base_line_rate=_req_float(data.get("base_line_rate", 0.0), "baseline_cmp.base_line_rate"),
            line_rate_delta=_req_float(data.get("line_rate_delta", 0.0), "baseline_cmp.line_rate_delta"),
            base_branch_rate=_opt_float(data.get("base_branch_rate"), "baseline_cmp.base_branch_rate"),
            branch_rate_delta=_opt_float(data.get("branch_rate_delta"), "baseline_cmp.branch_rate_delta"),
            regressed_files=tuple(FileRegression.from_dict(r) for r in regs_raw),
        )


@dataclass(frozen=True, slots=True)
class CoverageReport:
    lines_covered: int
    lines_valid: int
    line_rate: float
    branches_covered: int
    branches_valid: int
    branch_rate: float | None
    files_total: int
    files_uncovered: int
    files_shown: int
    files_truncated: int
    files: tuple[FileCoverageEntry, ...]
    fail_under: float | None = None
    diff_fail_under: float | None = None
    threshold_failed: bool = False
    diff: DiffCoverageSummary | None = None
    baseline: BaselineComparison | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lines_covered": self.lines_covered,
            "lines_valid": self.lines_valid,
            "line_rate": self.line_rate,
            "branches_covered": self.branches_covered,
            "branches_valid": self.branches_valid,
            "branch_rate": self.branch_rate,
            "files_total": self.files_total,
            "files_uncovered": self.files_uncovered,
            "files_shown": self.files_shown,
            "files_truncated": self.files_truncated,
            "fail_under": self.fail_under,
            "diff_fail_under": self.diff_fail_under,
            "threshold_failed": self.threshold_failed,
            "diff": self.diff.to_dict() if self.diff is not None else None,
            "baseline": self.baseline.to_dict() if self.baseline is not None else None,
            "files": [f.to_dict() for f in self.files],
        }

    @classmethod
    def from_dict(cls, data: Any) -> CoverageReport:
        if not isinstance(data, dict):
            raise FormatError("CoverageReport must be a JSON object")
        files_raw = data.get("files", [])
        if not isinstance(files_raw, list):
            raise FormatError("coverage.files must be a list")
        diff_raw = data.get("diff")
        base_raw = data.get("baseline")
        return cls(
            lines_covered=_req_int(data.get("lines_covered", 0), "coverage.lines_covered"),
            lines_valid=_req_int(data.get("lines_valid", 0), "coverage.lines_valid"),
            line_rate=_req_float(data.get("line_rate", 0.0), "coverage.line_rate"),
            branches_covered=_req_int(data.get("branches_covered", 0), "coverage.branches_covered"),
            branches_valid=_req_int(data.get("branches_valid", 0), "coverage.branches_valid"),
            branch_rate=_opt_float(data.get("branch_rate"), "coverage.branch_rate"),
            files_total=_req_int(data.get("files_total", 0), "coverage.files_total"),
            files_uncovered=_req_int(data.get("files_uncovered", 0), "coverage.files_uncovered"),
            files_shown=_req_int(data.get("files_shown", 0), "coverage.files_shown"),
            files_truncated=_req_int(data.get("files_truncated", 0), "coverage.files_truncated"),
            fail_under=_opt_float(data.get("fail_under"), "coverage.fail_under"),
            diff_fail_under=_opt_float(data.get("diff_fail_under"), "coverage.diff_fail_under"),
            threshold_failed=_req_bool(data.get("threshold_failed", False), "coverage.threshold_failed"),
            diff=DiffCoverageSummary.from_dict(diff_raw) if diff_raw is not None else None,
            baseline=BaselineComparison.from_dict(base_raw) if base_raw is not None else None,
            files=tuple(FileCoverageEntry.from_dict(f) for f in files_raw),
        )


@dataclass(frozen=True, slots=True)
class Selection:
    mode: SelectionMode
    task: str | None
    langs: tuple[str, ...]
    requested_suites: tuple[str, ...]
    selected_suites: tuple[str, ...]
    scopes: tuple[str, ...]
    extra_args: tuple[str, ...] = ()
    diff_base: str | None = None
    baseline_name: str | None = None
    fail_under: float | None = None
    diff_fail_under: float | None = None
    allow_no_tests: bool = False
    explicit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "task": self.task,
            "langs": list(self.langs),
            "requested_suites": list(self.requested_suites),
            "selected_suites": list(self.selected_suites),
            "scopes": list(self.scopes),
            "extra_args": list(self.extra_args),
            "diff_base": self.diff_base,
            "baseline_name": self.baseline_name,
            "fail_under": self.fail_under,
            "diff_fail_under": self.diff_fail_under,
            "allow_no_tests": self.allow_no_tests,
            "explicit": self.explicit,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Selection:
        if not isinstance(data, dict):
            raise FormatError("Selection must be a JSON object")
        mode_raw = _req_str(data.get("mode", "task"), "selection.mode")
        if mode_raw not in SELECTION_MODE_VALUES:
            raise FormatError(f"Invalid selection.mode: {mode_raw!r}")
        typed_mode = _parse_selection_mode(mode_raw)
        return cls(
            mode=typed_mode,
            task=_opt_str(data.get("task"), "selection.task"),
            langs=_str_tuple(data.get("langs", []), "selection.langs"),
            requested_suites=_str_tuple(data.get("requested_suites", []), "selection.requested_suites"),
            selected_suites=_str_tuple(data.get("selected_suites", []), "selection.selected_suites"),
            scopes=_str_tuple(data.get("scopes", []), "selection.scopes"),
            extra_args=_str_tuple(data.get("extra_args", []), "selection.extra_args"),
            diff_base=_opt_str(data.get("diff_base"), "selection.diff_base"),
            baseline_name=_opt_str(data.get("baseline_name"), "selection.baseline_name"),
            fail_under=_opt_float(data.get("fail_under"), "selection.fail_under"),
            diff_fail_under=_opt_float(data.get("diff_fail_under"), "selection.diff_fail_under"),
            allow_no_tests=_req_bool(data.get("allow_no_tests", False), "selection.allow_no_tests"),
            explicit=_req_bool(data.get("explicit", False), "selection.explicit"),
        )


@dataclass(frozen=True, slots=True)
class UnifiedTestReport:
    schema_version: str
    tool_version: str
    generated_at: str
    root: str
    status: RunStatus
    selection: Selection
    tests_summary: TestsSummary
    suites: tuple[SuiteRun, ...]
    failures: tuple[TestCaseFailure, ...]
    coverage: CoverageReport | None = None
    commit_sha: str | None = None
    config_sources: tuple[str, ...] = ("builtin",)
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tool_version": self.tool_version,
            "generated_at": self.generated_at,
            "root": self.root,
            "commit_sha": self.commit_sha,
            "status": self.status,
            "config_sources": list(self.config_sources),
            "error_message": self.error_message,
            "selection": self.selection.to_dict(),
            "tests_summary": self.tests_summary.to_dict(),
            "suites": [s.to_dict() for s in self.suites],
            "failures": [f.to_dict() for f in self.failures],
            "coverage": self.coverage.to_dict() if self.coverage is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Any) -> UnifiedTestReport:
        if not isinstance(data, dict):
            raise FormatError("Report JSON root must be an object")
        schema_version = _opt_str(data.get("schema_version"), "report.schema_version")
        if schema_version != SCHEMA_VERSION:
            raise FormatError(f"Unsupported schema_version: {schema_version!r} (expected {SCHEMA_VERSION!r})")
        status_raw = _req_str(data.get("status"), "report.status")
        if status_raw not in RUN_STATUS_VALUES:
            raise FormatError(f"Invalid report status: {status_raw!r}")
        typed_status = _parse_run_status(status_raw)
        suites_raw = data.get("suites")
        failures_raw = data.get("failures")
        if not isinstance(suites_raw, list) or not isinstance(failures_raw, list):
            raise FormatError("Report 'suites' and 'failures' must be lists")
        cov_raw = data.get("coverage")
        return cls(
            schema_version=schema_version,
            tool_version=_req_str(data.get("tool_version"), "report.tool_version"),
            generated_at=_req_str(data.get("generated_at"), "report.generated_at"),
            root=_req_str(data.get("root"), "report.root"),
            commit_sha=_opt_str(data.get("commit_sha"), "report.commit_sha"),
            status=typed_status,
            config_sources=_str_tuple(data.get("config_sources", ["builtin"]), "report.config_sources"),
            error_message=_opt_str(data.get("error_message"), "report.error_message"),
            selection=Selection.from_dict(data.get("selection")),
            tests_summary=TestsSummary.from_dict(data.get("tests_summary")),
            suites=tuple(SuiteRun.from_dict(s) for s in suites_raw),
            failures=tuple(TestCaseFailure.from_dict(f) for f in failures_raw),
            coverage=CoverageReport.from_dict(cov_raw) if cov_raw is not None else None,
        )


@dataclass(frozen=True, slots=True)
class DoctorEntry:
    suite_id: str
    tool: str
    kind: SuiteKind
    langs: tuple[str, ...]
    optional: bool
    cwd: str
    cwd_exists: bool
    when_exists_matched: bool
    binary_path: str | None
    binary_source: str | None
    version: str | None
    status: DoctorStatus

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "tool": self.tool,
            "kind": self.kind,
            "langs": list(self.langs),
            "optional": self.optional,
            "cwd": self.cwd,
            "cwd_exists": self.cwd_exists,
            "when_exists_matched": self.when_exists_matched,
            "binary_path": self.binary_path,
            "binary_source": self.binary_source,
            "version": self.version,
            "status": self.status,
        }


# ---------------------------------------------------------------------------
# Strict deserialization helpers (immune to unhashable list/dict TypeError)
# ---------------------------------------------------------------------------


def _req_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise FormatError(f"Field {field_name!r} must be a string")
    return value


def _parse_suite_kind(raw: str) -> SuiteKind:
    if raw == "test":
        return "test"
    if raw == "coverage":
        return "coverage"
    if raw == "both":
        return "both"
    raise FormatError(f"Invalid suite kind: {raw!r}")


def _parse_suite_status(raw: str) -> SuiteStatus:
    if raw == "passed":
        return "passed"
    if raw == "failed":
        return "failed"
    if raw == "skipped":
        return "skipped"
    if raw == "missing":
        return "missing"
    if raw == "error":
        return "error"
    raise FormatError(f"Invalid suite status: {raw!r}")


def _parse_suite_reason(raw: str) -> SuiteReason:
    if raw == "none":
        return "none"
    if raw == "when_exists_unmatched":
        return "when_exists_unmatched"
    if raw == "not_installed":
        return "not_installed"
    if raw == "launch_failed":
        return "launch_failed"
    if raw == "unexpected_exit":
        return "unexpected_exit"
    if raw == "exit_mismatch":
        return "exit_mismatch"
    if raw == "parse_error":
        return "parse_error"
    if raw == "timeout":
        return "timeout"
    if raw == "no_tests_collected":
        return "no_tests_collected"
    if raw == "coverage_below_threshold":
        return "coverage_below_threshold"
    if raw == "fail_fast_aborted":
        return "fail_fast_aborted"
    raise FormatError(f"Invalid suite reason: {raw!r}")


def _parse_selection_mode(raw: str) -> SelectionMode:
    if raw == "pytest":
        return "pytest"
    if raw == "coverage":
        return "coverage"
    if raw == "task":
        return "task"
    if raw == "ingest":
        return "ingest"
    raise FormatError(f"Invalid selection.mode: {raw!r}")


def _parse_run_status(raw: str) -> RunStatus:
    if raw == "passed":
        return "passed"
    if raw == "failed":
        return "failed"
    if raw == "skipped":
        return "skipped"
    if raw == "error":
        return "error"
    raise FormatError(f"Invalid report status: {raw!r}")


def _opt_str(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    return _req_str(value, field_name)


def _req_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise FormatError(f"Field {field_name!r} must be an integer")
    return value


def _opt_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    return _req_int(value, field_name)


def _req_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FormatError(f"Field {field_name!r} must be a number")
    return float(value)


def _opt_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    return _req_float(value, field_name)


def _req_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise FormatError(f"Field {field_name!r} must be a boolean")
    return value


def _str_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise FormatError(f"Field {field_name!r} must be a list of strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise FormatError(f"Field {field_name!r} must be a list of strings")
        result.append(item)
    return tuple(result)


def _int_tuple(value: Any, field_name: str) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise FormatError(f"Field {field_name!r} must be a list of integers")
    result: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise FormatError(f"Field {field_name!r} must be a list of integers")
        result.append(item)
    return tuple(result)
