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
    ConfigError,
    DoctorEntry,
    FormatError,
    OutputFormat,
    SweeperConfig,
    UnifiedReport,
)

# Strip ANSI CSI, OSC, and 2-byte ESC sequences.
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
# Strip C0/C1 control chars (except \r/\n/\t handled separately) and Unicode bidirectional override chars.
_CONTROL_AND_BIDI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_BACKTICK_RUN_RE = re.compile(r"`+")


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


def _sanitize_text(text: str) -> str:
    """Remove terminal escape sequences, control/bidi chars, and collapse newlines to single spaces."""
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = _CONTROL_AND_BIDI_RE.sub("", cleaned)
    return " ".join(cleaned.replace("\r", "\n").replace("\t", " ").splitlines()).strip()


def _display_check_rule(check_id: str, tool: str, rule: str) -> str:
    s_cid = _sanitize_text(check_id)
    s_tool = _sanitize_text(tool)
    s_rule = _sanitize_text(rule)
    for prefix in (f"{s_cid}/", f"{s_tool}/"):
        if s_rule.startswith(prefix) and len(s_rule) > len(prefix):
            return f"{s_cid}/{s_rule[len(prefix) :]}"
    return f"{s_cid}/{s_rule}"


def _md_code_span(text: str) -> str:
    """Safely wrap arbitrary sanitized text in a Markdown inline code span inside a table cell."""
    sanitized = _sanitize_text(text).replace("|", "\\|")
    runs = [len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(sanitized)]
    fence = "`" * (max(runs, default=0) + 1)
    if sanitized.startswith("`") or sanitized.endswith("`"):
        return f"{fence} {sanitized} {fence}"
    return f"{fence}{sanitized}{fence}"


def _escape_md_cell(text: str) -> str:
    sanitized = _sanitize_text(text)
    return sanitized.replace("\\", "\\\\").replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")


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
            f"{e.status:<17} {_sanitize_text(e.check_id):<14} tool={_sanitize_text(e.tool):<10} bin={path_info}{ver}"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Atomic report cache I/O
# ---------------------------------------------------------------------------


def get_cache_dir() -> Path:
    override = os.environ.get("PEANUTS_SWEEPER_CACHE_DIR")
    if override:
        return Path(override).expanduser()
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        return Path(xdg_cache).expanduser() / "peanuts-sweeper"
    try:
        home = Path.home()
    except RuntimeError as exc:
        raise FormatError("Cannot determine cache directory: HOME and XDG_CACHE_HOME are unset") from exc
    return home / ".cache" / "peanuts-sweeper"


def _repo_cache_filename(root: Path) -> str:
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return f"{digest}.json"


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_cache(report: UnifiedReport, *, cache_dir: Path | None = None) -> Path | None:
    """Atomically persist the full untruncated UnifiedReport to repo-scoped and latest caches."""
    try:
        base = cache_dir if cache_dir is not None else get_cache_dir()
        payload = render_json(report)
        repo_target = base / "reports" / _repo_cache_filename(Path(report.root))
        latest_target = base / "latest.json"
        _atomic_write_text(repo_target, payload)
        _atomic_write_text(latest_target, payload)
        return repo_target
    except Exception as exc:
        print(f"peanuts-sweeper: warning: failed to write cache: {exc}", file=sys.stderr)
        return None


def parse_report_json(raw: str, source_label: str) -> UnifiedReport:
    if not raw.strip():
        raise FormatError(f"Empty JSON input from {source_label}")
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise FormatError(f"Invalid JSON from {source_label}: {exc}") from exc
    return UnifiedReport.from_dict(data)


def load_cache(
    *,
    root: Path | None = None,
    cache_dir: Path | None = None,
    allow_latest_fallback: bool = False,
) -> UnifiedReport:
    """Load cached UnifiedReport for `root` (or `latest.json` only when explicitly requested)."""
    base = cache_dir if cache_dir is not None else get_cache_dir()

    if root is not None:
        repo_path = base / "reports" / _repo_cache_filename(root)
        if repo_path.is_file():
            try:
                raw = repo_path.read_text(encoding="utf-8")
            except OSError as exc:
                raise FormatError(f"Failed to read cached report {repo_path}: {exc}") from exc
            report = parse_report_json(raw, str(repo_path))
            if Path(report.root).resolve() == root.resolve():
                return report
        if not allow_latest_fallback:
            raise FormatError(
                f"No cached sweeper report found for {root} under {base}. "
                "Run `swep run` first, pass a JSON file / `-`, or pass `--latest`."
            )

    latest_path = base / "latest.json"
    if latest_path.is_file():
        try:
            raw = latest_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise FormatError(f"Failed to read cached report {latest_path}: {exc}") from exc
        return parse_report_json(raw, str(latest_path))

    raise FormatError(f"No cached sweeper report found under {base}. Run `swep run` first or pass a JSON file.")
