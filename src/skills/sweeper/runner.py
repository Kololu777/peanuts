"""Subprocess execution, state machine matching spec/PeanutsSweeper.tla, and doctor diagnostics."""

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
from .config import resolve_binary, resolve_check_cwd
from .converters import ConverterContext, convert_output
from .models import (
    CheckRun,
    CheckSpec,
    CheckStatus,
    ConverterError,
    DoctorEntry,
    DoctorStatus,
    Finding,
    RunStatus,
    Selection,
    Severity,
    Summary,
    SweeperConfig,
    UnifiedReport,
    finding_sort_key,
    meets_severity,
)

_GLOB_CHARS = frozenset({"*", "?", "["})
_MAX_DETAIL_CHARS = 500
_MAX_OUTPUT_BYTES = 32 * 1024 * 1024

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

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]{16,}=*"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
)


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
                    # Negated character class must not match path separator '/'.
                    out.append(f"[{body}/]")
                else:
                    out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _matches_rel_pattern(rel_posix: str, pattern: str) -> bool:
    return _compile_glob_regex(pattern).match(rel_posix) is not None


def _is_safe_regular_file(path: Path, root_resolved: Path) -> bool:
    """Return True iff `path` is a regular file (or symlink to a regular file inside `root_resolved`)."""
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


def _iter_glob_files(check_cwd: Path, pattern: str, *, root: Path | None = None) -> list[str]:
    """Return sorted relative POSIX paths matching `pattern`, skipping unsafe symlinks/special files."""
    if not check_cwd.is_dir():
        return []
    root_resolved = (root if root is not None else check_cwd).resolve()
    matched: list[str] = []
    for dirpath, dirnames, filenames in os.walk(check_cwd, followlinks=False):
        rel_dir = Path(dirpath).relative_to(check_cwd)
        is_root_dir = rel_dir == Path(".")
        dirnames[:] = sorted(
            d for d in dirnames if d not in _ALWAYS_IGNORE_DIRS and (not is_root_dir or d not in _ROOT_ONLY_IGNORE_DIRS)
        )
        for fname in sorted(filenames):
            rel_posix = fname if is_root_dir else f"{rel_dir.as_posix()}/{fname}"
            if _matches_rel_pattern(rel_posix, pattern):
                if _is_safe_regular_file(Path(dirpath) / fname, root_resolved):
                    matched.append(rel_posix)
    return matched


def _expand_cmd_tokens(
    spec_cmd: Sequence[str],
    *,
    bin_path: Path,
    out_path: Path,
    check_cwd: Path,
    root: Path,
) -> tuple[tuple[str, ...], bool, int]:
    expanded: list[str] = []
    had_glob = False
    glob_count = 0
    for idx, tok in enumerate(spec_cmd):
        if idx == 0:
            expanded.append(str(bin_path))
        elif tok == "{output_file}":
            expanded.append(str(out_path))
        elif tok.startswith("{glob:") and tok.endswith("}") and len(tok) > 7:
            had_glob = True
            pattern = tok[6:-1]
            files = _iter_glob_files(check_cwd, pattern, root=root)
            glob_count += len(files)
            # Prefix with './' so filenames starting with '-' are never parsed as flags.
            expanded.extend(f"./{rel}" for rel in files)
        else:
            expanded.append(tok)
    return tuple(expanded), had_glob, glob_count


def matches_when_exists(patterns: Sequence[str], check_cwd: Path, *, root: Path | None = None) -> bool:
    """Evaluate any-of `when_exists` patterns relative to `check_cwd` (pruning ignored dirs)."""
    if not patterns:
        return True
    if not check_cwd.is_dir():
        return False
    root_resolved = (root if root is not None else check_cwd).resolve()
    for pat in patterns:
        if any(ch in pat for ch in _GLOB_CHARS):
            if _iter_glob_files(check_cwd, pat, root=root_resolved):
                return True
        else:
            candidate = check_cwd / pat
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


def matches_scope(finding_path: str, scopes: Sequence[str]) -> bool:
    """Return True if `finding_path` matches at least one normalized root-relative scope prefix."""
    if not scopes:
        return True
    norm = _strip_dot_slash(finding_path)
    for scope in scopes:
        clean = _strip_dot_slash(scope)
        if not clean or clean == ".":
            return True
        if norm == clean or norm.startswith(clean + "/"):
            return True
    return False


def _redact_secrets(text: str) -> str:
    redacted = text
    for pattern, repl in _SECRET_PATTERNS:
        redacted = pattern.sub(repl, redacted)
    return redacted


def _tail_detail(stderr: str, stdout: str, fallback: str) -> str:
    text = stderr.strip() or stdout.strip()
    if not text:
        return fallback
    text = _redact_secrets(text)
    if len(text) > _MAX_DETAIL_CHARS:
        return f"{fallback}: ...{text[-_MAX_DETAIL_CHARS:]}"
    return f"{fallback}: {text}"


def _build_env(spec: CheckSpec) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("FORCE_COLOR", None)
    env.pop("CLICOLOR_FORCE", None)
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

    # Always SIGKILL the process group so detached grandchildren cannot survive even if leader exited.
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


def _read_output_file_bounded(out_path: Path) -> str:
    st = out_path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise OSError("output_file is not a regular file")
    if st.st_size > _MAX_OUTPUT_BYTES:
        raise OSError(f"output_file exceeds {_MAX_OUTPUT_BYTES} byte safety limit ({st.st_size} bytes)")
    return out_path.read_text(encoding="utf-8", errors="replace")


def run_single_check(
    spec: CheckSpec,
    *,
    root: Path,
    scopes: Sequence[str],
    allow_local_bin: bool = True,
) -> tuple[CheckRun, list[Finding]]:
    """Execute a single CheckSpec following spec/PeanutsSweeper.tla transitions."""
    start = time.monotonic()
    check_cwd = resolve_check_cwd(root, spec.cwd)

    if not check_cwd.is_dir():
        elapsed = int((time.monotonic() - start) * 1000)
        if spec.when_exists:
            return (
                CheckRun(
                    id=spec.id,
                    tool=spec.tool,
                    converter=spec.converter,
                    status="skipped",
                    reason="when_exists_unmatched",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                ),
                [],
            )
        return (
            CheckRun(
                id=spec.id,
                tool=spec.tool,
                converter=spec.converter,
                status="error",
                reason="unexpected_exit",
                optional=spec.optional,
                duration_ms=elapsed,
                cwd=spec.cwd,
                error_message=f"working directory does not exist: {spec.cwd}",
            ),
            [],
        )

    if not matches_when_exists(spec.when_exists, check_cwd, root=root):
        elapsed = int((time.monotonic() - start) * 1000)
        return (
            CheckRun(
                id=spec.id,
                tool=spec.tool,
                converter=spec.converter,
                status="skipped",
                reason="when_exists_unmatched",
                optional=spec.optional,
                duration_ms=elapsed,
                cwd=spec.cwd,
            ),
            [],
        )

    env = _build_env(spec)
    bin_path, bin_source = resolve_binary(
        spec.cmd[0],
        root=root,
        check_cwd=check_cwd,
        langs=spec.langs,
        allow_local_bin=allow_local_bin,
        env_path=env.get("PATH"),
    )
    if bin_path is None:
        elapsed = int((time.monotonic() - start) * 1000)
        return (
            CheckRun(
                id=spec.id,
                tool=spec.tool,
                converter=spec.converter,
                status="missing",
                reason="not_installed",
                optional=spec.optional,
                duration_ms=elapsed,
                cwd=spec.cwd,
                error_message=f"binary not found: {spec.cmd[0]}",
            ),
            [],
        )

    uses_output_file = "{output_file}" in spec.cmd
    with tempfile.TemporaryDirectory(prefix="peanuts-sweeper-") as tmpdir:
        out_path = Path(tmpdir) / "output"
        resolved_cmd, had_glob, glob_count = _expand_cmd_tokens(
            spec.cmd,
            bin_path=bin_path,
            out_path=out_path,
            check_cwd=check_cwd,
            root=root,
        )
        if had_glob and glob_count == 0:
            elapsed = int((time.monotonic() - start) * 1000)
            return (
                CheckRun(
                    id=spec.id,
                    tool=spec.tool,
                    converter=spec.converter,
                    status="skipped",
                    reason="when_exists_unmatched",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                    executable=str(bin_path),
                    binary_source=bin_source,
                ),
                [],
            )

        try:
            proc = subprocess.Popen(
                list(resolved_cmd),
                cwd=str(check_cwd),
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
            # Binary was discovered by resolve_binary (binPresent=TRUE), so launch failure is a fatal error.
            elapsed = int((time.monotonic() - start) * 1000)
            return (
                CheckRun(
                    id=spec.id,
                    tool=spec.tool,
                    converter=spec.converter,
                    status="error",
                    reason="launch_failed",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                    executable=str(bin_path),
                    binary_source=bin_source,
                    command=resolved_cmd,
                    error_message=f"failed to launch binary: {exc}",
                ),
                [],
            )

        try:
            stdout, stderr = proc.communicate(timeout=spec.timeout_s)
        except subprocess.TimeoutExpired:
            _terminate_process_group(proc)
            elapsed = int((time.monotonic() - start) * 1000)
            return (
                CheckRun(
                    id=spec.id,
                    tool=spec.tool,
                    converter=spec.converter,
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
            )
        except BaseException:
            _terminate_process_group(proc)
            raise

        exit_code = proc.returncode
        elapsed = int((time.monotonic() - start) * 1000)

        if exit_code in spec.no_input_exit_codes and not stdout.strip():
            return (
                CheckRun(
                    id=spec.id,
                    tool=spec.tool,
                    converter=spec.converter,
                    status="skipped",
                    reason="when_exists_unmatched",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                    executable=str(bin_path),
                    binary_source=bin_source,
                    command=resolved_cmd,
                    exit_code=exit_code,
                ),
                [],
            )

        if exit_code not in spec.ok_exit_codes:
            return (
                CheckRun(
                    id=spec.id,
                    tool=spec.tool,
                    converter=spec.converter,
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
            )

        if uses_output_file:
            if not out_path.exists():
                return (
                    CheckRun(
                        id=spec.id,
                        tool=spec.tool,
                        converter=spec.converter,
                        status="error",
                        reason="parse_error",
                        optional=spec.optional,
                        duration_ms=elapsed,
                        cwd=spec.cwd,
                        executable=str(bin_path),
                        binary_source=bin_source,
                        command=resolved_cmd,
                        exit_code=exit_code,
                        error_message="output_file was not created by tool",
                    ),
                    [],
                )
            try:
                raw_output = _read_output_file_bounded(out_path)
            except OSError as exc:
                return (
                    CheckRun(
                        id=spec.id,
                        tool=spec.tool,
                        converter=spec.converter,
                        status="error",
                        reason="parse_error",
                        optional=spec.optional,
                        duration_ms=elapsed,
                        cwd=spec.cwd,
                        executable=str(bin_path),
                        binary_source=bin_source,
                        command=resolved_cmd,
                        exit_code=exit_code,
                        error_message=f"failed to read output_file: {exc}",
                    ),
                    [],
                )
        else:
            raw_output = stdout

        ctx = ConverterContext(
            check_id=spec.id,
            tool=spec.tool,
            root=root,
            check_cwd=check_cwd,
            default_severity=spec.default_severity,
        )
        try:
            raw_findings = convert_output(spec.converter, raw_output, stderr, ctx)
        except ConverterError as exc:
            return (
                CheckRun(
                    id=spec.id,
                    tool=spec.tool,
                    converter=spec.converter,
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
            )

        # TLA+ NoFalseGreenOnExitMismatch: non-zero exit with 0 raw findings -> error(exit_mismatch)
        if exit_code != 0 and len(raw_findings) == 0:
            return (
                CheckRun(
                    id=spec.id,
                    tool=spec.tool,
                    converter=spec.converter,
                    status="error",
                    reason="exit_mismatch",
                    optional=spec.optional,
                    duration_ms=elapsed,
                    cwd=spec.cwd,
                    executable=str(bin_path),
                    binary_source=bin_source,
                    command=resolved_cmd,
                    exit_code=exit_code,
                    exit_mismatch=True,
                    error_message=_tail_detail(
                        stderr,
                        stdout,
                        f"exit code {exit_code} but converter extracted 0 findings",
                    ),
                ),
                [],
            )

        scoped_findings = [f for f in raw_findings if matches_scope(f.path, scopes)]
        status: CheckStatus = "failed" if scoped_findings else "passed"
        return (
            CheckRun(
                id=spec.id,
                tool=spec.tool,
                converter=spec.converter,
                status=status,
                reason="none",
                optional=spec.optional,
                duration_ms=elapsed,
                cwd=spec.cwd,
                executable=str(bin_path),
                binary_source=bin_source,
                command=resolved_cmd,
                exit_code=exit_code,
                raw_findings_count=len(raw_findings),
                findings_count=len(scoped_findings),
            ),
            scoped_findings,
        )


def decide_overall_status(
    runs: Sequence[CheckRun],
    findings: Sequence[Finding],
    *,
    selection: Selection,
    require_executed: bool = False,
) -> tuple[RunStatus, str | None]:
    """Pure decision function matching `DecideOverallStatus` in `spec/PeanutsSweeper.tla`."""
    if any(r.is_fatal() for r in runs):
        return "error", None

    executed = [r for r in runs if r.status in ("passed", "failed")]
    if not executed:
        if selection.explicit or require_executed:
            return "error", "no checks executed matching filter"
        return "skipped", None

    if selection.fail_on != "never" and any(meets_severity(f.severity, selection.fail_on) for f in findings):
        return "failed", None

    return "passed", None


def report_exit_code(report: UnifiedReport) -> int:
    """Map report status to exit code matching `ExitCodeConsistentWithStatus` in TLA+."""
    if report.status == "error":
        return 2
    if report.status == "failed":
        return 1
    return 0


def build_summary(
    runs: Sequence[CheckRun],
    findings: Sequence[Finding],
    *,
    duration_ms: int,
    findings_shown: int | None = None,
) -> Summary:
    """Compute Summary preserving conservation invariants."""
    passed = sum(1 for r in runs if r.status == "passed")
    failed = sum(1 for r in runs if r.status == "failed")
    skipped = sum(1 for r in runs if r.status == "skipped")
    missing = sum(1 for r in runs if r.status == "missing")
    error = sum(1 for r in runs if r.status == "error")

    by_severity: dict[Severity, int] = {"error": 0, "warning": 0, "info": 0}
    by_check: dict[str, int] = {}
    for f in findings:
        by_severity[f.severity] += 1
        by_check[f.check_id] = by_check.get(f.check_id, 0) + 1

    total = len(findings)
    shown = total if findings_shown is None else min(total, findings_shown)
    return Summary(
        checks_total=len(runs),
        checks_passed=passed,
        checks_failed=failed,
        checks_skipped=skipped,
        checks_missing=missing,
        checks_error=error,
        findings_total=total,
        findings_shown=shown,
        findings_truncated=total - shown,
        by_severity=by_severity,
        by_check=by_check,
        duration_ms=duration_ms,
    )


def run_sweeper(
    config: SweeperConfig,
    *,
    root: Path,
    selection: Selection,
    specs: Sequence[CheckSpec],
    fail_fast: bool = False,
    allow_local_bin: bool = True,
    require_executed: bool = False,
) -> UnifiedReport:
    """Execute selected checks serially in deterministic order and produce a UnifiedReport."""
    total_start = time.monotonic()
    runs: list[CheckRun] = []
    all_findings: list[Finding] = []
    aborted = False

    for spec in specs:
        if aborted:
            runs.append(
                CheckRun(
                    id=spec.id,
                    tool=spec.tool,
                    converter=spec.converter,
                    status="skipped",
                    reason="fail_fast_aborted",
                    optional=spec.optional,
                    duration_ms=0,
                    cwd=spec.cwd,
                )
            )
            continue

        check_run, check_findings = run_single_check(
            spec,
            root=root,
            scopes=selection.scopes,
            allow_local_bin=allow_local_bin,
        )
        runs.append(check_run)
        all_findings.extend(check_findings)
        if fail_fast and check_run.is_fatal():
            aborted = True

    sorted_findings = sorted(all_findings, key=finding_sort_key)
    numbered_findings = tuple(replace(f, id=f"F{idx:03d}") for idx, f in enumerate(sorted_findings, start=1))

    total_ms = int((time.monotonic() - total_start) * 1000)
    overall_status, error_message = decide_overall_status(
        runs,
        numbered_findings,
        selection=selection,
        require_executed=require_executed,
    )
    summary = build_summary(runs, numbered_findings, duration_ms=total_ms)

    return UnifiedReport(
        schema_version=SCHEMA_VERSION,
        tool_version=TOOL_VERSION,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        root=str(root.resolve()),
        status=overall_status,
        config_sources=config.sources,
        error_message=error_message,
        selection=selection,
        summary=summary,
        checks=tuple(runs),
        findings=numbered_findings,
    )


def filter_report(
    report: UnifiedReport,
    *,
    check_ids: Sequence[str] = (),
    scopes: Sequence[str] = (),
    min_severity: Severity | None = None,
) -> UnifiedReport:
    """Return a filtered view of an existing UnifiedReport (used by `swep format`)."""
    has_filters = bool(check_ids) or bool(scopes) or min_severity is not None
    allowed_checks = set(check_ids)
    filtered: list[Finding] = []
    for f in report.findings:
        if allowed_checks and f.check_id not in allowed_checks:
            continue
        if scopes and not matches_scope(f.path, scopes):
            continue
        if min_severity is not None and not meets_severity(f.severity, min_severity):
            continue
        filtered.append(f)

    sorted_filtered = tuple(sorted(filtered, key=finding_sort_key))
    summary = build_summary(report.checks, sorted_filtered, duration_ms=report.summary.duration_ms)
    if not has_filters and report.summary.findings_truncated > 0:
        # Preserve upstream truncation metadata when rendering an already-truncated report unfiltered.
        summary = replace(
            summary,
            findings_total=report.summary.findings_total,
            findings_shown=len(sorted_filtered),
            findings_truncated=max(0, report.summary.findings_total - len(sorted_filtered)),
        )
    return replace(report, summary=summary, findings=sorted_filtered)


def _probe_version(bin_path: Path) -> str | None:
    """Best-effort version probe for `swep doctor` executed in an isolated empty dir (never raises)."""
    with tempfile.TemporaryDirectory(prefix="peanuts-sweeper-probe-") as empty_dir:
        for flag in ("--version", "-V"):
            try:
                proc = subprocess.run(
                    [str(bin_path), flag],
                    cwd=empty_dir,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                continue
            except OSError:
                return None
            if proc.returncode == 0:
                text = (proc.stdout or proc.stderr or "").strip()
                if text:
                    return text.splitlines()[0].strip()[:120]
    return None


def run_doctor(
    config: SweeperConfig,
    *,
    root: Path,
    allow_local_bin: bool = True,
) -> list[DoctorEntry]:
    """Inspect all configured checks for cwd validity, when_exists, binary path, and version."""
    entries: list[DoctorEntry] = []
    for check_id in sorted(config.checks):
        spec = config.checks[check_id]
        check_cwd = resolve_check_cwd(root, spec.cwd)
        cwd_exists = check_cwd.is_dir()
        when_matched = matches_when_exists(spec.when_exists, check_cwd, root=root) if cwd_exists else False

        env = _build_env(spec)
        bin_path, bin_source = (
            resolve_binary(
                spec.cmd[0],
                root=root,
                check_cwd=check_cwd,
                langs=spec.langs,
                allow_local_bin=allow_local_bin,
                env_path=env.get("PATH"),
            )
            if cwd_exists
            else (None, None)
        )

        status: DoctorStatus
        if not cwd_exists:
            status = "inactive" if spec.when_exists else "invalid_cwd"
        elif not when_matched:
            status = "inactive"
        elif bin_path is None:
            status = "missing_optional" if spec.optional else "missing_required"
        else:
            status = "ready"

        # Only invoke `--version` for active checks whose binary is ready (never execute inactive binaries).
        version = _probe_version(bin_path) if (status == "ready" and bin_path is not None) else None

        entries.append(
            DoctorEntry(
                check_id=spec.id,
                tool=spec.tool,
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
