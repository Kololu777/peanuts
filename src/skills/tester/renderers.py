"""Two-stage output renderers (json / compact / md) with terminal/Markdown sanitization and atomic cache I/O."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Literal

from .models import (
    BaselineSnapshot,
    ConfigError,
    DoctorEntry,
    FormatError,
    OutputFormat,
    TesterConfig,
    UnifiedTestReport,
)
from .runner import sort_coverage_files_for_display

_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
_CONTROL_AND_BIDI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_BACKTICK_RUN_RE = re.compile(r"`+")


def _sanitize_text(text: str) -> str:
    """Strip terminal escape sequences, C0/C1/bidi control chars, and collapse whitespace to single line."""
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = _CONTROL_AND_BIDI_RE.sub("", cleaned)
    return " ".join(cleaned.replace("\r", "\n").replace("\t", " ").splitlines()).strip()


def _sanitize_multiline(text: str) -> str:
    """Strip terminal escape sequences and control/bidi chars while preserving newlines for tracebacks."""
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = _CONTROL_AND_BIDI_RE.sub("", cleaned)
    return "\n".join(line.rstrip() for line in cleaned.replace("\r", "\n").splitlines()).strip()


def _md_code_span(text: str) -> str:
    sanitized = _sanitize_text(text).replace("|", "\\|")
    runs = [len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(sanitized)]
    fence = "`" * (max(runs, default=0) + 1)
    if sanitized.startswith("`") or sanitized.endswith("`"):
        return f"{fence} {sanitized} {fence}"
    return f"{fence}{sanitized}{fence}"


def _escape_md_cell(text: str) -> str:
    sanitized = _sanitize_text(text)
    return sanitized.replace("\\", "\\\\").replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")


def _format_signed_delta(delta: float) -> str:
    sign = "+" if delta >= 0.0 else ""
    return f"{sign}{delta:.2f}%"


def apply_view_limits(
    report: UnifiedTestReport,
    *,
    max_failures: int | None = None,
    max_files: int | None = None,
    only_uncovered: bool = False,
    changed_only: bool = False,
) -> UnifiedTestReport:
    """Create a display view applying failure/file truncation without mutating overall status or exit code."""
    if max_failures is not None and max_failures < 1:
        raise ConfigError("--max-failures must be >= 1")
    if max_files is not None and max_files < 1:
        raise ConfigError("--max-files must be >= 1")

    view = report
    if max_failures is not None and len(view.failures) > max_failures:
        shown_f = view.failures[:max_failures]
        new_ts = replace(
            view.tests_summary,
            failures_shown=len(shown_f),
            failures_truncated=max(0, view.tests_summary.failures_total - len(shown_f)),
        )
        view = replace(view, tests_summary=new_ts, failures=shown_f)

    if view.coverage is not None:
        cov = view.coverage
        files = sort_coverage_files_for_display(cov.files, has_diff=cov.diff is not None)
        if changed_only and cov.diff is not None:
            files = tuple(f for f in files if f.diff_added_lines is not None)
        if only_uncovered:
            if cov.diff is not None and changed_only:
                files = tuple(f for f in files if f.diff_missing_lines)
            else:
                files = tuple(f for f in files if f.missing_lines)
        candidate_total = len(files)
        if max_files is not None and len(files) > max_files:
            files = files[:max_files]
        new_cov = replace(
            cov,
            files_shown=len(files),
            files_truncated=max(0, candidate_total - len(files)),
            files=files,
        )
        view = replace(view, coverage=new_cov)

    return view


def render_json(report: UnifiedTestReport) -> str:
    return json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n"


def render_compact(
    report: UnifiedTestReport,
    *,
    show_tracebacks: bool = False,
) -> str:
    """Token-efficient GCC-style plain text renderer for AI agent edit/test loops and CLI terminals."""
    lines: list[str] = []

    if report.error_message:
        lines.append(f"[tester-error] {_sanitize_text(report.error_message)}")

    for s in report.suites:
        sid = _sanitize_text(s.id)
        tool = _sanitize_text(s.tool)
        if s.status == "error":
            detail = _sanitize_text(s.error_message or s.reason)
            lines.append(f"[suite-error] {sid} ({tool}) [{s.reason}]: {detail}")
        elif s.status == "missing":
            opt_tag = "optional" if s.optional else "required"
            detail = _sanitize_text(s.error_message or "binary not found")
            lines.append(f"[suite-missing] {sid} ({tool}, {opt_tag}): {detail}")

    for f in report.failures:
        loc_path = _sanitize_text(f.path) if f.path else _sanitize_text(f.nodeid)
        line_num = f.line if f.line is not None else 0
        node_s = _sanitize_text(f.nodeid)
        suite_s = _sanitize_text(f.suite_id)
        msg_s = _sanitize_text(f.message)
        lines.append(f"{loc_path}:{line_num}: {f.kind} [{suite_s}] {node_s} - {msg_s}")
        if show_tracebacks and f.detail:
            for tb_line in _sanitize_multiline(f.detail).splitlines()[-12:]:
                lines.append(f"  | {tb_line}")

    ts = report.tests_summary
    if ts.failures_truncated > 0:
        lines.append(f"... ({ts.failures_truncated} more test failures omitted; run `pter format` to inspect all)")

    cov = report.coverage
    if cov is not None:
        base_note = ""
        if cov.baseline is not None:
            b = cov.baseline
            base_note = f" ({_format_signed_delta(b.line_rate_delta)} vs {_sanitize_text(b.name)})"
        br_note = (
            f" branch={cov.branch_rate:.2f}%({cov.branches_covered}/{cov.branches_valid})"
            if cov.branch_rate is not None
            else ""
        )
        diff_note = ""
        if cov.diff is not None:
            d = cov.diff
            diff_note = (
                f" diff[{_sanitize_text(d.base_ref)}]={d.line_rate:.2f}%"
                f"({d.lines_covered}/{d.lines_valid},files={d.measured_files})"
            )
        lines.append(
            f"[coverage] line={cov.line_rate:.2f}%({cov.lines_covered}/{cov.lines_valid}){base_note}{br_note}{diff_note}"
        )

        for fc in cov.files:
            p_s = _sanitize_text(fc.path)
            if fc.diff_added_lines is not None:
                if fc.diff_added_lines == 0 and not fc.missing_lines:
                    continue
                d_rate_s = f"{fc.diff_line_rate:.1f}%" if fc.diff_line_rate is not None else "-"
                d_miss_s = _sanitize_text(fc.diff_missing_ranges or "-")
                lines.append(
                    f"cov {p_s}: diff={d_rate_s} ({fc.diff_covered_lines}/{fc.diff_added_lines}) "
                    f"diff_missing={d_miss_s} | total={fc.line_rate:.1f}% ({fc.lines_covered}/{fc.lines_valid}) "
                    f"missing={_sanitize_text(fc.missing_ranges)}"
                )
            elif fc.missing_lines:
                lines.append(
                    f"cov {p_s}: {fc.line_rate:.1f}% ({fc.lines_covered}/{fc.lines_valid}) "
                    f"missing={_sanitize_text(fc.missing_ranges)}"
                )

        if cov.files_truncated > 0:
            lines.append(f"... ({cov.files_truncated} more coverage files omitted; run `pter format` to inspect all)")

    cov_footer = ""
    if cov is not None:
        delta_s = f"({_format_signed_delta(cov.baseline.line_rate_delta)})" if cov.baseline is not None else ""
        cov_footer = f" cov={cov.line_rate:.2f}%{delta_s}"
        if cov.diff is not None:
            cov_footer += f" diff_cov={cov.diff.line_rate:.2f}%"

    lines.append(
        f"tester: status={report.status} "
        f"suites={ts.suites_total}"
        f"(passed={ts.suites_passed},failed={ts.suites_failed},skipped={ts.suites_skipped},"
        f"missing={ts.suites_missing},error={ts.suites_error}) "
        f"tests={ts.tests_total}"
        f"(passed={ts.tests_passed},failed={ts.tests_failed},errors={ts.tests_errors},skipped={ts.tests_skipped})"
        f"{cov_footer} duration_ms={ts.duration_ms}"
    )
    return "\n".join(lines) + "\n"


def render_markdown(report: UnifiedTestReport) -> str:
    """PR-comment-ready Markdown renderer with full table/code-span escaping."""
    ts = report.tests_summary
    icon = "✅" if report.status == "passed" else ("⏭️" if report.status == "skipped" else "❌")
    mode_label = _md_code_span(report.selection.task or report.selection.mode)

    lines: list[str] = [
        f"## {icon} Peanuts Tester Report: `{report.status.upper()}`",
        "",
        (
            f"Mode: {mode_label} | "
            f"Tests: **{ts.tests_passed}** passed, **{ts.tests_failed}** failed, "
            f"**{ts.tests_errors}** error, {ts.tests_skipped} skipped (total {ts.tests_total}) | "
            f"Duration: `{ts.duration_ms}ms`"
        ),
        "",
    ]

    if report.error_message:
        lines.extend([f"> **Tester Notice**: {_escape_md_cell(report.error_message)}", ""])

    lines.extend(
        [
            "| Suite | Tool | Status | Reason | Exit | Tests (P/F/E/S) | Duration | Note |",
            "| --- | --- | --- | --- | ---: | ---: | ---: | --- |",
        ]
    )
    for s in report.suites:
        exit_str = "-" if s.exit_code is None else str(s.exit_code)
        counts = (
            f"{s.tests_passed}/{s.tests_failed}/{s.tests_errors}/{s.tests_skipped}"
            if s.tests_total or s.kind != "coverage"
            else "-"
        )
        note = _escape_md_cell(s.error_message) if s.error_message else "-"
        lines.append(
            f"| {_md_code_span(s.id)} | {_md_code_span(s.tool)} | `{s.status}` | `{s.reason}` | "
            f"{exit_str} | {counts} | {s.duration_ms}ms | {note} |"
        )

    if report.failures:
        lines.extend(
            [
                "",
                "### Failed & Errored Tests",
                "",
                "| ID | Kind | Location | Test | Message |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for f in report.failures:
            loc = f"{f.path}:{f.line}" if (f.path and f.line is not None) else (f.path or "-")
            lines.append(
                f"| {_md_code_span(f.id)} | `{f.kind}` | {_md_code_span(loc)} | "
                f"{_md_code_span(f.nodeid)} | {_escape_md_cell(f.message)} |"
            )
        if ts.failures_truncated > 0:
            lines.extend(["", f"> Showing {ts.failures_shown} of {ts.failures_total} test failures."])

    cov = report.coverage
    if cov is not None:
        lines.extend(["", "### Coverage Summary", ""])
        line_part = f"**Line**: `{cov.line_rate:.2f}%` ({cov.lines_covered:,} / {cov.lines_valid:,})"
        if cov.baseline is not None:
            b = cov.baseline
            line_part += f" (`{_format_signed_delta(b.line_rate_delta)}` vs {_md_code_span(b.name)})"
        parts = [line_part]
        if cov.branch_rate is not None:
            br_part = f"**Branch**: `{cov.branch_rate:.2f}%` ({cov.branches_covered:,} / {cov.branches_valid:,})"
            if cov.baseline is not None and cov.baseline.branch_rate_delta is not None:
                br_part += f" (`{_format_signed_delta(cov.baseline.branch_rate_delta)}`)"
            parts.append(br_part)
        if cov.diff is not None:
            d = cov.diff
            parts.append(
                f"**Diff** ({_md_code_span(d.base_ref)}): `{d.line_rate:.2f}%` "
                f"({d.lines_covered:,} / {d.lines_valid:,} across {d.measured_files} file{'s' if d.measured_files != 1 else ''})"
            )
        lines.append("- " + " | ".join(parts))

        if cov.diff is not None:
            diff_files = [fc for fc in cov.files if fc.diff_added_lines is not None]
            if diff_files:
                lines.extend(
                    [
                        "",
                        f"#### Changed Files Coverage ({len(diff_files)} file{'s' if len(diff_files) != 1 else ''})",
                        "",
                        "| File | Diff Covered | Diff % | Diff Missing | File % | File Missing |",
                        "| --- | ---: | ---: | --- | ---: | --- |",
                    ]
                )
                for fc in diff_files:
                    d_cov_str = f"{fc.diff_covered_lines} / {fc.diff_added_lines}"
                    d_rate_str = f"`{fc.diff_line_rate:.1f}%`" if fc.diff_line_rate is not None else "-"
                    lines.append(
                        f"| {_md_code_span(fc.path)} | {d_cov_str} | {d_rate_str} | "
                        f"{_md_code_span(fc.diff_missing_ranges or '-')} | `{fc.line_rate:.1f}%` | "
                        f"{_md_code_span(fc.missing_ranges)} |"
                    )
        else:
            uncov_files = [fc for fc in cov.files if fc.missing_lines]
            if uncov_files:
                lines.extend(
                    [
                        "",
                        f"#### Uncovered Lines ({len(uncov_files)} file{'s' if len(uncov_files) != 1 else ''} shown)",
                        "",
                        "| File | Covered / Total | Coverage | Missing Lines |",
                        "| --- | ---: | ---: | --- |",
                    ]
                )
                for fc in uncov_files:
                    lines.append(
                        f"| {_md_code_span(fc.path)} | {fc.lines_covered} / {fc.lines_valid} | "
                        f"`{fc.line_rate:.1f}%` | {_md_code_span(fc.missing_ranges)} |"
                    )

        if cov.baseline is not None and cov.baseline.regressed_files:
            lines.extend(
                [
                    "",
                    "#### Coverage Regressions vs Baseline",
                    "",
                    "| File | Baseline | Current | Delta |",
                    "| --- | ---: | ---: | ---: |",
                ]
            )
            for reg in cov.baseline.regressed_files:
                lines.append(
                    f"| {_md_code_span(reg.path)} | `{reg.base_line_rate:.2f}%` | "
                    f"`{reg.current_line_rate:.2f}%` | `{_format_signed_delta(reg.delta)}` |"
                )

        if cov.files_truncated > 0:
            lines.extend(["", f"> Showing {cov.files_shown} of {cov.files_total} coverage files."])

    return "\n".join(lines) + "\n"


def render_report(
    report: UnifiedTestReport,
    *,
    fmt: OutputFormat,
    max_failures: int | None = None,
    max_files: int | None = None,
    only_uncovered: bool = False,
    changed_only: bool = False,
    show_tracebacks: bool = False,
) -> str:
    view = apply_view_limits(
        report,
        max_failures=max_failures,
        max_files=max_files,
        only_uncovered=only_uncovered,
        changed_only=changed_only,
    )
    if fmt == "json":
        return render_json(view)
    if fmt == "compact":
        return render_compact(view, show_tracebacks=show_tracebacks)
    return render_markdown(view)


def render_list(config: TesterConfig, *, fmt: Literal["json", "text"]) -> str:
    if fmt == "json":
        payload = {
            "sources": list(config.sources),
            "tasks": {
                name: {
                    "suites": list(spec.suites),
                    "fail_under": spec.fail_under,
                    "diff_fail_under": spec.diff_fail_under,
                    "allow_no_tests": spec.allow_no_tests,
                    "source": spec.source,
                }
                for name, spec in sorted(config.tasks.items())
            },
            "suites": {
                sid: {
                    "tool": spec.tool,
                    "kind": spec.kind,
                    "langs": list(spec.langs),
                    "test_converter": spec.test_converter,
                    "coverage_converter": spec.coverage_converter,
                    "cwd": spec.cwd,
                    "when_exists": list(spec.when_exists),
                    "ok_exit_codes": list(spec.ok_exit_codes),
                    "timeout_s": spec.timeout_s,
                    "optional": spec.optional,
                    "cmd": list(spec.cmd),
                    "source": spec.source,
                }
                for sid, spec in sorted(config.suites.items())
            },
        }
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    lines = ["Tasks:"]
    for name, tspec in sorted(config.tasks.items()):
        suites_str = ", ".join(_sanitize_text(s) for s in tspec.suites)
        gate = f" fail_under={tspec.fail_under}%" if tspec.fail_under is not None else ""
        lines.append(f"  {_sanitize_text(name):<14} [{suites_str}]{gate} ({tspec.source})")
    lines.append("")
    lines.append("Suites:")
    for sid, sspec in sorted(config.suites.items()):
        langs_str = ",".join(_sanitize_text(lg) for lg in sspec.langs)
        convs = "/".join(c for c in (sspec.test_converter, sspec.coverage_converter) if c)
        opt_str = " optional" if sspec.optional else ""
        lines.append(
            f"  {_sanitize_text(sid):<16} kind={sspec.kind:<8} langs={langs_str:<6} "
            f"converters={_sanitize_text(convs):<24}{opt_str} ({sspec.source})"
        )
    return "\n".join(lines) + "\n"


def render_doctor(entries: Sequence[DoctorEntry], *, fmt: Literal["json", "text"]) -> str:
    if fmt == "json":
        payload = {
            "entries": [e.to_dict() for e in entries],
            "summary": {
                "total": len(entries),
                "ready": sum(1 for e in entries if e.status == "ready"),
                "missing_required": sum(1 for e in entries if e.status == "missing_required"),
                "missing_optional": sum(1 for e in entries if e.status == "missing_optional"),
                "inactive": sum(1 for e in entries if e.status == "inactive"),
                "invalid_cwd": sum(1 for e in entries if e.status == "invalid_cwd"),
            },
        }
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    lines: list[str] = []
    for e in entries:
        ver = f" ({_sanitize_text(e.version)})" if e.version else ""
        path_info = _sanitize_text(e.binary_path) if e.binary_path else "not found"
        lines.append(
            f"{e.status:<17} {_sanitize_text(e.suite_id):<16} kind={e.kind:<8} "
            f"tool={_sanitize_text(e.tool):<14} bin={path_info}{ver}"
        )
    return "\n".join(lines) + "\n"


def render_baselines(snapshots: Sequence[BaselineSnapshot], *, fmt: Literal["json", "text"]) -> str:
    if fmt == "json":
        return json.dumps({"baselines": [s.to_dict() for s in snapshots]}, ensure_ascii=False, indent=2) + "\n"
    if not snapshots:
        return "No saved coverage baselines for this repository.\n"
    lines: list[str] = []
    for s in snapshots:
        sha = s.commit_sha[:7] if s.commit_sha else "-"
        br = f" branch={s.branch_rate:.2f}%" if s.branch_rate is not None else ""
        lines.append(
            f"{_sanitize_text(s.name):<16} line={s.line_rate:.2f}% ({s.lines_covered}/{s.lines_valid}){br} "
            f"commit={_sanitize_text(sha)} saved={_sanitize_text(s.created_at)}"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Atomic report cache I/O (repo-isolated by default)
# ---------------------------------------------------------------------------


def get_cache_dir() -> Path:
    override = os.environ.get("PEANUTS_TESTER_CACHE_DIR")
    if override:
        return Path(override).expanduser()
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        return Path(xdg_cache).expanduser() / "peanuts-tester"
    try:
        home = Path.home()
    except RuntimeError as exc:
        raise FormatError("Cannot determine cache directory: HOME and XDG_CACHE_HOME are unset") from exc
    return home / ".cache" / "peanuts-tester"


def _repo_cache_filename(root: Path, slot: str = "latest") -> str:
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return f"{digest}.json" if slot == "latest" else f"{digest}-{slot}.json"


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(target.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_cache(report: UnifiedTestReport, *, cache_dir: Path | None = None) -> Path | None:
    """Atomically persist the full untruncated UnifiedTestReport to repo-scoped and latest caches."""
    try:
        base = cache_dir if cache_dir is not None else get_cache_dir()
        payload = render_json(report)
        root_path = Path(report.root)
        repo_target = base / "reports" / _repo_cache_filename(root_path)
        _atomic_write_text(repo_target, payload)
        if report.coverage is not None:
            cov_target = base / "reports" / _repo_cache_filename(root_path, slot="coverage")
            _atomic_write_text(cov_target, payload)
        _atomic_write_text(base / "latest.json", payload)
        return repo_target
    except Exception as exc:
        print(f"peanuts-tester: warning: failed to write cache: {exc}", file=sys.stderr)
        return None


def parse_report_json(raw: str, source_label: str) -> UnifiedTestReport:
    if not raw.strip():
        raise FormatError(f"Empty JSON input from {source_label}")
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise FormatError(f"Invalid JSON from {source_label}: {exc}") from exc
    return UnifiedTestReport.from_dict(data)


def load_cache(
    *,
    root: Path | None = None,
    cache_dir: Path | None = None,
    slot: str = "latest",
    allow_latest_fallback: bool = False,
) -> UnifiedTestReport:
    """Load cached UnifiedTestReport for `root` (refusing cross-repo fallback unless `--latest`)."""
    base = cache_dir if cache_dir is not None else get_cache_dir()

    if root is not None:
        repo_path = base / "reports" / _repo_cache_filename(root, slot=slot)
        if repo_path.is_file():
            try:
                raw = repo_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise FormatError(f"Failed to read cached report {repo_path}: {exc}") from exc
            report = parse_report_json(raw, str(repo_path))
            if Path(report.root).resolve() == root.resolve():
                return report
        if not allow_latest_fallback:
            raise FormatError(
                f"No cached tester report found for {root} under {base}. "
                "Run `pter pytest` / `pter coverage` / `pter run` first, pass a JSON file / `-`, or pass `--latest`."
            )

    latest_path = base / "latest.json"
    if latest_path.is_file():
        try:
            raw = latest_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise FormatError(f"Failed to read cached report {latest_path}: {exc}") from exc
        return parse_report_json(raw, str(latest_path))

    raise FormatError(f"No cached tester report found under {base}.")
