"""Core immutable data models, exceptions, and serialization for peanuts-sweeper (stdlib only)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from . import SCHEMA_VERSION

Severity = Literal["error", "warning", "info"]
FailOn = Literal["never", "error", "warning", "info"]
CheckStatus = Literal["passed", "failed", "skipped", "missing", "error"]
CheckReason = Literal[
    "none",
    "when_exists_unmatched",
    "not_installed",
    "launch_failed",
    "unexpected_exit",
    "exit_mismatch",
    "parse_error",
    "timeout",
    "fail_fast_aborted",
]
RunStatus = Literal["passed", "failed", "skipped", "error"]
OutputFormat = Literal["json", "compact", "md"]
ConfigSource = Literal["builtin", "global", "repo", "cli"]
DoctorStatus = Literal["ready", "missing_required", "missing_optional", "inactive", "invalid_cwd"]

SEVERITY_VALUES: frozenset[str] = frozenset({"error", "warning", "info"})
FAIL_ON_VALUES: frozenset[str] = frozenset({"never", "error", "warning", "info"})
CHECK_STATUS_VALUES: frozenset[str] = frozenset({"passed", "failed", "skipped", "missing", "error"})
CHECK_REASON_VALUES: frozenset[str] = frozenset(
    {
        "none",
        "when_exists_unmatched",
        "not_installed",
        "launch_failed",
        "unexpected_exit",
        "exit_mismatch",
        "parse_error",
        "timeout",
        "fail_fast_aborted",
    }
)
RUN_STATUS_VALUES: frozenset[str] = frozenset({"passed", "failed", "skipped", "error"})

# Lower rank = higher severity (used for sorting so errors appear first when truncating).
SEVERITY_RANK: dict[Severity, int] = {"error": 0, "warning": 1, "info": 2}
# Numeric level matching spec/PeanutsSweeper.tla (0=none, 1=info, 2=warning, 3=error).
SEVERITY_LEVEL: dict[Severity, int] = {"info": 1, "warning": 2, "error": 3}


class SweeperError(Exception):
    """Base error for peanuts-sweeper (CLI catches and exits with code 2)."""


class ConfigError(SweeperError):
    """Configuration schema, merge, path traversal, or CLI option validation error."""


class ConverterError(SweeperError):
    """External tool output parsing error (causes CheckRun.status = 'error')."""


class FormatError(SweeperError):
    """Invalid UnifiedReport JSON or cache loading error during `swep format`."""


def meets_severity(severity: Severity, threshold: FailOn | Severity) -> bool:
    """Return True if `severity` meets or exceeds `threshold`."""
    if threshold == "never":
        return False
    return SEVERITY_RANK[severity] <= SEVERITY_RANK[threshold]


def severity_level(severity: Severity) -> int:
    """Return TLA+ numeric severity level (1=info, 2=warning, 3=error)."""
    return SEVERITY_LEVEL[severity]


def fail_on_threshold(fail_on: FailOn) -> int:
    """Return TLA+ numeric threshold (1=info, 2=warning, 3=error, 99=never)."""
    if fail_on == "never":
        return 99
    return SEVERITY_LEVEL[fail_on]


# ---------------------------------------------------------------------------
# Configuration models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TaskSpec:
    name: str
    checks: tuple[str, ...]
    fail_on: FailOn = "warning"
    source: ConfigSource = "builtin"


@dataclass(frozen=True, slots=True)
class CheckSpec:
    id: str
    tool: str
    langs: tuple[str, ...]
    cmd: tuple[str, ...]
    converter: str
    cwd: str = "."
    when_exists: tuple[str, ...] = ()
    ok_exit_codes: tuple[int, ...] = (0, 1)
    no_input_exit_codes: tuple[int, ...] = ()
    timeout_s: int = 120
    optional: bool = False
    default_severity: Severity | None = None
    env: dict[str, str] = field(default_factory=dict)
    source: ConfigSource = "builtin"


@dataclass(frozen=True, slots=True)
class SweeperConfig:
    tasks: dict[str, TaskSpec]
    checks: dict[str, CheckSpec]
    sources: tuple[str, ...] = ("builtin",)


# ---------------------------------------------------------------------------
# Unified Format (peanuts.sweeper.v1) models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Finding:
    check_id: str
    tool: str
    severity: Severity
    path: str
    rule: str
    message: str
    id: str = ""
    line: int | None = None
    col: int | None = None
    end_line: int | None = None
    end_col: int | None = None
    fixable: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "check_id": self.check_id,
            "tool": self.tool,
            "rule": self.rule,
            "severity": self.severity,
            "path": self.path,
            "line": self.line,
            "col": self.col,
            "end_line": self.end_line,
            "end_col": self.end_col,
            "message": self.message,
            "fixable": self.fixable,
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: Any) -> Finding:
        if not isinstance(data, dict):
            raise FormatError("Finding entry must be a JSON object")
        severity = data.get("severity")
        if not isinstance(severity, str) or severity not in SEVERITY_VALUES:
            raise FormatError(f"Invalid finding severity: {severity!r}")
        for req in ("check_id", "tool", "path", "rule", "message"):
            if not isinstance(data.get(req), str):
                raise FormatError(f"Finding field {req!r} must be a string")
        line = _opt_int(data.get("line"), "finding.line")
        col = _opt_int(data.get("col"), "finding.col")
        end_line = _opt_int(data.get("end_line"), "finding.end_line")
        end_col = _opt_int(data.get("end_col"), "finding.end_col")
        fixable_raw = data.get("fixable", False)
        if not isinstance(fixable_raw, bool):
            raise FormatError("Finding field 'fixable' must be a boolean")
        extra_raw = data.get("extra", {})
        if not isinstance(extra_raw, dict):
            raise FormatError("Finding field 'extra' must be an object")
        fid_raw = data.get("id", "")
        if not isinstance(fid_raw, str):
            raise FormatError("Finding field 'id' must be a string")
        return cls(
            id=fid_raw,
            check_id=data["check_id"],
            tool=data["tool"],
            severity=severity,
            path=data["path"],
            rule=data["rule"],
            message=data["message"],
            line=line,
            col=col,
            end_line=end_line,
            end_col=end_col,
            fixable=fixable_raw,
            extra=dict(extra_raw),
        )


def finding_sort_key(finding: Finding) -> tuple[int, str, int, int, str, str, str]:
    """Deterministic sort key placing errors first for safe truncation."""
    return (
        SEVERITY_RANK[finding.severity],
        finding.path,
        finding.line if finding.line is not None else 0,
        finding.col if finding.col is not None else 0,
        finding.check_id,
        finding.rule,
        finding.message,
    )


@dataclass(frozen=True, slots=True)
class CheckRun:
    id: str
    tool: str
    converter: str
    status: CheckStatus
    reason: CheckReason
    duration_ms: int
    cwd: str
    optional: bool = False
    executable: str | None = None
    binary_source: str | None = None
    command: tuple[str, ...] = ()
    exit_code: int | None = None
    timed_out: bool = False
    exit_mismatch: bool = False
    error_message: str | None = None
    raw_findings_count: int = 0
    findings_count: int = 0

    def is_fatal(self) -> bool:
        """Matches TLA+ `IsFatalCheck(st, isOpt)`."""
        return self.status == "error" or (self.status == "missing" and not self.optional)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tool": self.tool,
            "converter": self.converter,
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
            "exit_mismatch": self.exit_mismatch,
            "error_message": self.error_message,
            "raw_findings_count": self.raw_findings_count,
            "findings_count": self.findings_count,
        }

    @classmethod
    def from_dict(cls, data: Any) -> CheckRun:
        if not isinstance(data, dict):
            raise FormatError("CheckRun entry must be a JSON object")
        status = data.get("status")
        if not isinstance(status, str) or status not in CHECK_STATUS_VALUES:
            raise FormatError(f"Invalid check status: {status!r}")
        reason = data.get("reason", "none")
        if not isinstance(reason, str) or reason not in CHECK_REASON_VALUES:
            raise FormatError(f"Invalid check reason: {reason!r}")
        for req in ("id", "tool", "cwd"):
            if not isinstance(data.get(req), str):
                raise FormatError(f"CheckRun field {req!r} must be a string")
        converter = data.get("converter", "")
        if not isinstance(converter, str):
            raise FormatError("CheckRun field 'converter' must be a string")
        cmd_raw = data.get("command", [])
        if not isinstance(cmd_raw, list) or not all(isinstance(x, str) for x in cmd_raw):
            raise FormatError("CheckRun field 'command' must be a list of strings")
        executable = data.get("executable")
        if executable is not None and not isinstance(executable, str):
            raise FormatError("CheckRun field 'executable' must be a string or null")
        binary_source = data.get("binary_source")
        if binary_source is not None and not isinstance(binary_source, str):
            raise FormatError("CheckRun field 'binary_source' must be a string or null")
        error_message = data.get("error_message")
        if error_message is not None and not isinstance(error_message, str):
            raise FormatError("CheckRun field 'error_message' must be a string or null")
        return cls(
            id=data["id"],
            tool=data["tool"],
            converter=converter,
            status=status,
            reason=reason,
            optional=_req_bool(data.get("optional", False), "check.optional"),
            duration_ms=_req_int(data.get("duration_ms", 0), "check.duration_ms"),
            cwd=data["cwd"],
            executable=executable,
            binary_source=binary_source,
            command=tuple(cmd_raw),
            exit_code=_opt_int(data.get("exit_code"), "check.exit_code"),
            timed_out=_req_bool(data.get("timed_out", False), "check.timed_out"),
            exit_mismatch=_req_bool(data.get("exit_mismatch", False), "check.exit_mismatch"),
            error_message=error_message,
            raw_findings_count=_req_int(data.get("raw_findings_count", 0), "check.raw_findings_count"),
            findings_count=_req_int(data.get("findings_count", 0), "check.findings_count"),
        )


@dataclass(frozen=True, slots=True)
class Selection:
    task: str | None
    fail_on: FailOn
    langs: tuple[str, ...]
    requested_checks: tuple[str, ...]
    scopes: tuple[str, ...]
    selected_checks: tuple[str, ...]
    explicit: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "fail_on": self.fail_on,
            "langs": list(self.langs),
            "requested_checks": list(self.requested_checks),
            "scopes": list(self.scopes),
            "selected_checks": list(self.selected_checks),
            "explicit": self.explicit,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Selection:
        if not isinstance(data, dict):
            raise FormatError("Selection must be a JSON object")
        task = data.get("task")
        if task is not None and not isinstance(task, str):
            raise FormatError("Selection.task must be a string or null")
        fail_on = data.get("fail_on", "warning")
        if not isinstance(fail_on, str) or fail_on not in FAIL_ON_VALUES:
            raise FormatError(f"Invalid Selection.fail_on: {fail_on!r}")
        return cls(
            task=task,
            fail_on=fail_on,
            langs=_str_tuple(data.get("langs", []), "selection.langs"),
            requested_checks=_str_tuple(data.get("requested_checks", []), "selection.requested_checks"),
            scopes=_str_tuple(data.get("scopes", []), "selection.scopes"),
            selected_checks=_str_tuple(data.get("selected_checks", []), "selection.selected_checks"),
            explicit=_req_bool(data.get("explicit", False), "selection.explicit"),
        )


@dataclass(frozen=True, slots=True)
class Summary:
    checks_total: int
    checks_passed: int
    checks_failed: int
    checks_skipped: int
    checks_missing: int
    checks_error: int
    findings_total: int
    findings_shown: int
    findings_truncated: int
    by_severity: dict[Severity, int]
    by_check: dict[str, int]
    duration_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "checks_total": self.checks_total,
            "checks_passed": self.checks_passed,
            "checks_failed": self.checks_failed,
            "checks_skipped": self.checks_skipped,
            "checks_missing": self.checks_missing,
            "checks_error": self.checks_error,
            "findings_total": self.findings_total,
            "findings_shown": self.findings_shown,
            "findings_truncated": self.findings_truncated,
            "by_severity": {
                "error": self.by_severity.get("error", 0),
                "warning": self.by_severity.get("warning", 0),
                "info": self.by_severity.get("info", 0),
            },
            "by_check": dict(self.by_check),
            "duration_ms": self.duration_ms,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Summary:
        if not isinstance(data, dict):
            raise FormatError("Summary must be a JSON object")
        by_sev_raw = data.get("by_severity")
        if not isinstance(by_sev_raw, dict):
            raise FormatError("Summary.by_severity must be an object")
        by_severity: dict[Severity, int] = {
            "error": _req_int(by_sev_raw.get("error", 0), "summary.by_severity.error"),
            "warning": _req_int(by_sev_raw.get("warning", 0), "summary.by_severity.warning"),
            "info": _req_int(by_sev_raw.get("info", 0), "summary.by_severity.info"),
        }
        by_check_raw = data.get("by_check", {})
        if not isinstance(by_check_raw, dict):
            raise FormatError("Summary.by_check must be an object")
        by_check: dict[str, int] = {}
        for k, v in by_check_raw.items():
            if not isinstance(k, str):
                raise FormatError("Summary.by_check keys must be strings")
            by_check[k] = _req_int(v, f"summary.by_check.{k}")
        return cls(
            checks_total=_req_int(data.get("checks_total", 0), "summary.checks_total"),
            checks_passed=_req_int(data.get("checks_passed", 0), "summary.checks_passed"),
            checks_failed=_req_int(data.get("checks_failed", 0), "summary.checks_failed"),
            checks_skipped=_req_int(data.get("checks_skipped", 0), "summary.checks_skipped"),
            checks_missing=_req_int(data.get("checks_missing", 0), "summary.checks_missing"),
            checks_error=_req_int(data.get("checks_error", 0), "summary.checks_error"),
            findings_total=_req_int(data.get("findings_total", 0), "summary.findings_total"),
            findings_shown=_req_int(data.get("findings_shown", 0), "summary.findings_shown"),
            findings_truncated=_req_int(data.get("findings_truncated", 0), "summary.findings_truncated"),
            by_severity=by_severity,
            by_check=by_check,
            duration_ms=_req_int(data.get("duration_ms", 0), "summary.duration_ms"),
        )


@dataclass(frozen=True, slots=True)
class UnifiedReport:
    schema_version: str
    tool_version: str
    generated_at: str
    root: str
    status: RunStatus
    selection: Selection
    summary: Summary
    checks: tuple[CheckRun, ...]
    findings: tuple[Finding, ...]
    config_sources: tuple[str, ...] = ("builtin",)
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tool_version": self.tool_version,
            "generated_at": self.generated_at,
            "root": self.root,
            "status": self.status,
            "config_sources": list(self.config_sources),
            "error_message": self.error_message,
            "selection": self.selection.to_dict(),
            "summary": self.summary.to_dict(),
            "checks": [c.to_dict() for c in self.checks],
            "findings": [f.to_dict() for f in self.findings],
        }

    @classmethod
    def from_dict(cls, data: Any) -> UnifiedReport:
        if not isinstance(data, dict):
            raise FormatError("Report JSON root must be an object")
        schema_version = data.get("schema_version")
        if schema_version != SCHEMA_VERSION:
            raise FormatError(f"Unsupported schema_version: {schema_version!r} (expected {SCHEMA_VERSION!r})")
        status = data.get("status")
        if not isinstance(status, str) or status not in RUN_STATUS_VALUES:
            raise FormatError(f"Invalid report status: {status!r}")
        for req in ("tool_version", "generated_at", "root"):
            if not isinstance(data.get(req), str):
                raise FormatError(f"Report field {req!r} must be a string")
        checks_raw = data.get("checks")
        findings_raw = data.get("findings")
        if not isinstance(checks_raw, list) or not isinstance(findings_raw, list):
            raise FormatError("Report 'checks' and 'findings' must be lists")
        err_msg = data.get("error_message")
        if err_msg is not None and not isinstance(err_msg, str):
            raise FormatError("Report 'error_message' must be a string or null")
        return cls(
            schema_version=schema_version,
            tool_version=data["tool_version"],
            generated_at=data["generated_at"],
            root=data["root"],
            status=status,
            config_sources=_str_tuple(data.get("config_sources", ["builtin"]), "report.config_sources"),
            error_message=err_msg,
            selection=Selection.from_dict(data.get("selection")),
            summary=Summary.from_dict(data.get("summary")),
            checks=tuple(CheckRun.from_dict(c) for c in checks_raw),
            findings=tuple(Finding.from_dict(f) for f in findings_raw),
        )


@dataclass(frozen=True, slots=True)
class DoctorEntry:
    check_id: str
    tool: str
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
            "check_id": self.check_id,
            "tool": self.tool,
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
# Private deserialization helpers
# ---------------------------------------------------------------------------


def _req_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise FormatError(f"Field {field_name!r} must be an integer")
    return value


def _opt_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    return _req_int(value, field_name)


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
