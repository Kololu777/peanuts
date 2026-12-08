"""Two-stage output renderers (json / compact / md) with terminal/Markdown sanitization and atomic cache I/O."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Literal

from skills._common.report_cache import (
    get_cache_dir as _get_cache_dir,
)
from skills._common.report_cache import (
    load_cache_report,
    render_doctor_json,
    save_cache_payload,
)
from skills._common.report_cache import (
    parse_report_json as _parse_report_json,
)
from skills._common.text_sanitize import (
    escape_md_cell as _escape_md_cell,
)
from skills._common.text_sanitize import (
    md_code_span as _md_code_span,
)
from skills._common.text_sanitize import (
    sanitize_text as _sanitize_text,
)

from .models import (
    ConfigError,
    DoctorEntry,
    FormatError,
    OutputFormat,
    SweeperConfig,
    UnifiedReport,
)


def apply_max_findings(report: UnifiedReport, max_findings: int | None) -> UnifiedReport:
    """Truncate displayed findings without mutating status, totals, or exit code."""
    if max_findings is None:
        return report
    if max_findings < 1:
        raise ConfigError("--max-findings must be >= 1")
    if len(report.findings) <= max_findings:
        return report
    shown = report.findings[:max_findings]
    new_summary = replace(
        report.summary,
        findings_shown=len(shown),
        findings_truncated=report.summary.findings_total - len(shown),
    )
    return replace(report, summary=new_summary, findings=shown)


def _display_check_rule(check_id: str, tool: str, rule: str) -> str:
    s_cid = _sanitize_text(check_id)
    s_tool = _sanitize_text(tool)
    s_rule = _sanitize_text(rule)
    for prefix in (f"{s_cid}/", f"{s_tool}/"):
        if s_rule.startswith(prefix) and len(s_rule) > len(prefix):
            return f"{s_cid}/{s_rule[len(prefix) :]}"
    return f"{s_cid}/{s_rule}"


def render_json(report: UnifiedReport) -> str:
    return json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n"


def render_compact(report: UnifiedReport, *, max_findings: int | None = None) -> str:
    """GCC-style plain text renderer optimized for AI agent edit loops and terminal humans."""
    lines: list[str] = []

    if report.error_message:
        lines.append(f"[sweeper-error] {_sanitize_text(report.error_message)}")

    for chk in report.checks:
        cid = _sanitize_text(chk.id)
        tool = _sanitize_text(chk.tool)
        if chk.status == "error":
            detail = _sanitize_text(chk.error_message or chk.reason)
            lines.append(f"[check-error] {cid} ({tool}) [{chk.reason}]: {detail}")
        elif chk.status == "missing":
            opt_tag = "optional" if chk.optional else "required"
            detail = _sanitize_text(chk.error_message or "binary not found")
            lines.append(f"[check-missing] {cid} ({tool}, {opt_tag}): {detail}")

    for f in report.findings:
        line_num = f.line if f.line is not None else 0
        col_num = f.col if f.col is not None else (1 if f.line is not None else 0)
        path_s = _sanitize_text(f.path)
        msg = _sanitize_text(f.message)
        fix_suffix = " (fixable)" if f.fixable else ""
        label = _display_check_rule(f.check_id, f.tool, f.rule)
        lines.append(f"{path_s}:{line_num}:{col_num}: {f.severity} [{label}] {msg}{fix_suffix}")

    s = report.summary
    if s.findings_truncated > 0:
        limit_note = f"; max_findings={max_findings}" if max_findings is not None else ""
        lines.append(
            f"... ({s.findings_truncated} more findings omitted{limit_note}; run `swep format` to inspect all)"
        )

    lines.append(
        f"sweeper: status={report.status} "
        f"checks={s.checks_total}"
        f"(passed={s.checks_passed},failed={s.checks_failed},skipped={s.checks_skipped},"
        f"missing={s.checks_missing},error={s.checks_error}) "
        f"findings={s.findings_shown}/{s.findings_total}"
        f"(error={s.by_severity['error']},warning={s.by_severity['warning']},info={s.by_severity['info']}) "
        f"duration_ms={s.duration_ms}"
    )
    return "\n".join(lines) + "\n"


def render_markdown(report: UnifiedReport, *, max_findings: int | None = None) -> str:
    s = report.summary
    task_label = _md_code_span(report.selection.task or "custom")
    lines: list[str] = [
        f"## Sweeper Report: `{report.status.upper()}`",
        "",
        (
            f"Task: {task_label} | "
            f"Checks: {s.checks_passed} passed, {s.checks_failed} failed, "
            f"{s.checks_skipped} skipped, {s.checks_missing} missing, {s.checks_error} error | "
            f"Findings: {s.findings_total} "
            f"({s.by_severity['error']} error, {s.by_severity['warning']} warning, {s.by_severity['info']} info) | "
            f"Duration: {s.duration_ms}ms"
        ),
        "",
    ]

    if report.error_message:
        lines.extend([f"> **Sweeper Error**: {_escape_md_cell(report.error_message)}", ""])

    lines.extend(
        [
            "| Check | Tool | Status | Reason | Exit | Findings | Duration | Note |",
            "| --- | --- | --- | --- | ---: | ---: | ---: | --- |",
        ]
    )
    for chk in report.checks:
        exit_str = "-" if chk.exit_code is None else str(chk.exit_code)
        note = _escape_md_cell(chk.error_message) if chk.error_message else "-"
        lines.append(
            f"| {_md_code_span(chk.id)} | {_md_code_span(chk.tool)} | `{chk.status}` | `{chk.reason}` | "
            f"{exit_str} | {chk.findings_count} | {chk.duration_ms}ms | {note} |"
        )

    if report.findings:
        lines.extend(
            [
                "",
                "### Findings",
                "",
                "| ID | Severity | Location | Check / Rule | Fixable | Message |",
                "| --- | --- | --- | --- | :---: | --- |",
            ]
        )
        for f in report.findings:
            loc = (
                f"{f.path}:{f.line}:{f.col}"
                if (f.line is not None and f.col is not None)
                else (f"{f.path}:{f.line}" if f.line is not None else f.path)
            )
            fix_str = "yes" if f.fixable else "-"
            label = _display_check_rule(f.check_id, f.tool, f.rule)
            lines.append(
                f"| {_md_code_span(f.id)} | `{f.severity}` | {_md_code_span(loc)} | {_md_code_span(label)} | "
                f"{fix_str} | {_escape_md_cell(f.message)} |"
            )

    if s.findings_truncated > 0:
        limit_str = f" (`--max-findings {max_findings}`)" if max_findings is not None else ""
        lines.extend(["", f"> Showing {s.findings_shown} of {s.findings_total} findings{limit_str}."])

    return "\n".join(lines) + "\n"


def render_report(
    report: UnifiedReport,
    *,
    fmt: OutputFormat,
    max_findings: int | None = None,
) -> str:
    """Render UnifiedReport into json / compact / md after applying optional truncation."""
    view = apply_max_findings(report, max_findings)
    if fmt == "json":
        return render_json(view)
    if fmt == "compact":
        return render_compact(view, max_findings=max_findings)
    return render_markdown(view, max_findings=max_findings)


# ---------------------------------------------------------------------------
# List & Doctor renderers
# ---------------------------------------------------------------------------


def render_list(config: SweeperConfig, *, fmt: Literal["json", "text"]) -> str:
    if fmt == "json":
        payload = {
            "sources": list(config.sources),
            "tasks": {
                name: {
                    "checks": list(spec.checks),
                    "fail_on": spec.fail_on,
                    "source": spec.source,
                }
                for name, spec in sorted(config.tasks.items())
            },
            "checks": {
                cid: {
                    "tool": spec.tool,
                    "langs": list(spec.langs),
                    "converter": spec.converter,
                    "cwd": spec.cwd,
                    "when_exists": list(spec.when_exists),
                    "ok_exit_codes": list(spec.ok_exit_codes),
                    "no_input_exit_codes": list(spec.no_input_exit_codes),
                    "timeout_s": spec.timeout_s,
                    "optional": spec.optional,
                    "default_severity": spec.default_severity,
                    "cmd": list(spec.cmd),
                    "source": spec.source,
                }
                for cid, spec in sorted(config.checks.items())
            },
        }
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    lines = ["Tasks:"]
    for name, task_spec in sorted(config.tasks.items()):
        checks_str = ", ".join(_sanitize_text(c) for c in task_spec.checks)
        lines.append(f"  {_sanitize_text(name):<14} fail_on={task_spec.fail_on:<7} [{checks_str}] ({task_spec.source})")
    lines.append("")
    lines.append("Checks:")
    for cid, chk_spec in sorted(config.checks.items()):
        langs_str = ",".join(_sanitize_text(lang) for lang in chk_spec.langs)
        opt_str = " optional" if chk_spec.optional else ""
        lines.append(
            f"  {_sanitize_text(cid):<14} tool={_sanitize_text(chk_spec.tool):<10} langs={langs_str:<8} "
            f"converter={_sanitize_text(chk_spec.converter):<18}{opt_str} ({chk_spec.source})"
        )
    return "\n".join(lines) + "\n"


def render_doctor(entries: Sequence[DoctorEntry], *, fmt: Literal["json", "text"]) -> str:
    if fmt == "json":
        return render_doctor_json(entries)

    lines: list[str] = []
    for e in entries:
        ver = f" ({_sanitize_text(e.version)})" if e.version else ""
        path_info = _sanitize_text(e.binary_path) if e.binary_path else "not found"
        lines.append(
            f"{e.status:<17} {_sanitize_text(e.check_id):<14} tool={_sanitize_text(e.tool):<10} bin={path_info}{ver}"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Atomic report cache I/O
# ---------------------------------------------------------------------------


def get_cache_dir() -> Path:
    return _get_cache_dir(env_var="PEANUTS_SWEEPER_CACHE_DIR", app_name="peanuts-sweeper", error_cls=FormatError)


def save_cache(report: UnifiedReport, *, cache_dir: Path | None = None) -> Path | None:
    """Atomically persist the full untruncated UnifiedReport to repo-scoped and latest caches."""
    try:
        base = cache_dir if cache_dir is not None else get_cache_dir()
    except Exception as exc:
        print(f"peanuts-sweeper: warning: failed to write cache: {exc}", file=sys.stderr)
        return None
    return save_cache_payload(
        render_json(report),
        root=Path(report.root),
        cache_dir=base,
        tool_label="peanuts-sweeper",
    )


def parse_report_json(raw: str, source_label: str) -> UnifiedReport:
    return _parse_report_json(raw, source_label, from_dict=UnifiedReport.from_dict, error_cls=FormatError)


def load_cache(
    *,
    root: Path | None = None,
    cache_dir: Path | None = None,
    allow_latest_fallback: bool = False,
) -> UnifiedReport:
    """Load cached UnifiedReport for `root` (or `latest.json` only when explicitly requested)."""
    base = cache_dir if cache_dir is not None else get_cache_dir()
    return load_cache_report(
        cache_dir=base,
        root=root,
        allow_latest_fallback=allow_latest_fallback,
        from_dict=UnifiedReport.from_dict,
        error_cls=FormatError,
        no_repo_cache_msg=(
            f"No cached sweeper report found for {root} under {base}. "
            "Run `swep run` first, pass a JSON file / `-`, or pass `--latest`."
        ),
        no_cache_msg=f"No cached sweeper report found under {base}. Run `swep run` first or pass a JSON file.",
    )
