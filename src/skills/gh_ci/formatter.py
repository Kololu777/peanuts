"""Markdown & concise terminal formatters for `skills.gh_ci` (stdlib only)."""

from __future__ import annotations

import urllib.parse

from skills.gh_ci.models import CheckBucket, CheckItem, CIReport, OverallCIStatus, PRListEntry, strip_ansi

_OVERALL_BADGE: dict[OverallCIStatus, str] = {
    "passing": "PASS",
    "failing": "FAIL",
    "pending": "PENDING",
    "none": "NONE",
}

_BUCKET_BADGE: dict[CheckBucket, str] = {
    "pass": "PASS",
    "fail": "FAIL",
    "pending": "RUN ",
    "skipping": "SKIP",
    "cancel": "CANC",
}


def _sanitize_inline(text: str) -> str:
    """Strip ANSI/control sequences and collapse newlines for single-line Markdown fields."""
    return " ".join(strip_ansi(text).splitlines()).strip()


def _safe_table_cell(text: str) -> str:
    """Strip ANSI/bidi/control chars and escape backslashes & pipes so untrusted values cannot break tables."""
    return _sanitize_inline(text).replace("\\", "\\\\").replace("|", "\\|")


def _safe_markdown_url(url: str | None) -> str | None:
    """Allow only http/https URLs and percent-encode characters that could break Markdown links/tables."""
    if not url:
        return None
    cleaned = _sanitize_inline(url)
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return (
        cleaned.replace(" ", "%20")
        .replace("(", "%28")
        .replace(")", "%29")
        .replace("<", "%3C")
        .replace(">", "%3E")
        .replace("|", "%7C")
    )


def _safe_code_fence(text: str) -> str:
    """Return a backtick fence strictly longer than any backtick run inside `text`."""
    longest = 0
    cur = 0
    for ch in text:
        if ch == "`":
            cur += 1
            if cur > longest:
                longest = cur
        else:
            cur = 0
    return "`" * max(3, longest + 1)


def _safe_inline_code(text: str) -> str:
    """Wrap sanitized inline text in CommonMark code span delimiters that cannot be broken by backticks."""
    cleaned = _sanitize_inline(text)
    if "`" not in cleaned:
        return f"`{cleaned}`"
    longest = 0
    cur = 0
    for ch in cleaned:
        if ch == "`":
            cur += 1
            if cur > longest:
                longest = cur
        else:
            cur = 0
    delim = "`" * (longest + 1)
    if cleaned.startswith("`") or cleaned.endswith("`") or (cleaned.startswith(" ") and cleaned.endswith(" ")):
        return f"{delim} {cleaned} {delim}"
    return f"{delim}{cleaned}{delim}"


def format_duration(seconds: float | None) -> str:
    """Format duration seconds compactly (e.g. `42s`, `3m12s`)."""
    if seconds is None:
        return "-"
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    mins, secs = divmod(total, 60)
    if mins < 60:
        return f"{mins}m{secs:02d}s"
    hours, mins = divmod(mins, 60)
    return f"{hours}h{mins:02d}m"


def _format_check_detail_block(chk: CheckItem) -> list[str]:
    lines: list[str] = []
    badge = _BUCKET_BADGE[chk.bucket]
    safe_name = _sanitize_inline(chk.name)
    wf_part = f" ({_sanitize_inline(chk.workflow_name)})" if chk.workflow_name else ""
    lines.append(f"### [{badge}] {safe_name}{wf_part}")
    meta_parts = [f"provider={_safe_inline_code(chk.provider)}", f"status={_safe_inline_code(chk.status)}"]
    if chk.conclusion:
        meta_parts.append(f"conclusion={_safe_inline_code(chk.conclusion)}")
    if chk.duration_seconds is not None:
        meta_parts.append(f"duration=`{format_duration(chk.duration_seconds)}`")
    if chk.workflow_path:
        meta_parts.append(f"workflow={_safe_inline_code(chk.workflow_path)}")
    lines.append("- " + " / ".join(meta_parts))
    safe_url = _safe_markdown_url(chk.url)
    if safe_url:
        lines.append(f"- URL: {safe_url}")
    if chk.description:
        lines.append(f"- Description: {_sanitize_inline(chk.description)}")
    if chk.external_hint:
        lines.append(f"- Hint: {_sanitize_inline(chk.external_hint)}")

    if chk.steps:
        lines.append("")
        lines.append("**Steps:**")
        for step in chk.steps:
            s_badge = _BUCKET_BADGE[step.bucket]
            num_prefix = f"{step.number}. " if step.number is not None else "- "
            dur = f" ({format_duration(step.duration_seconds)})" if step.duration_seconds is not None else ""
            lines.append(f"  {num_prefix}[{s_badge}] {_sanitize_inline(step.name)}{dur}")

    if chk.annotations:
        lines.append("")
        lines.append("**Annotations:**")
        for ann in chk.annotations:
            safe_path = _sanitize_inline(ann.path)
            loc = f"{safe_path}:{ann.start_line}" if ann.start_line is not None else safe_path
            title = f" ({_sanitize_inline(ann.title)})" if ann.title else ""
            msg = _sanitize_inline(ann.message)
            lines.append(
                f"- {_safe_inline_code(f'[{_sanitize_inline(ann.annotation_level).upper()}]')} {_safe_inline_code(loc)}{title}: {msg}"
            )

    if chk.log_excerpt:
        cleaned_excerpt = strip_ansi(chk.log_excerpt)
        fence = _safe_code_fence(cleaned_excerpt)
        lines.append("")
        lines.append("**Failed Log Excerpt (untrusted CI output):**")
        lines.append(f"{fence}text")
        lines.append(cleaned_excerpt)
        lines.append(fence)

    lines.append("")
    return lines


def format_ci_report_markdown(report: CIReport) -> str:
    """Render a `CIReport` as scannable Markdown (Buildkite-style build overview + step/log details)."""
    pr = report.pr
    overall_badge = _OVERALL_BADGE[report.overall]
    short_sha = pr.head_sha[:7] if pr.head_sha else "-"
    draft_tag = " [DRAFT]" if pr.is_draft else ""
    safe_pr_title = _sanitize_inline(pr.title)
    safe_pr_url = _safe_markdown_url(pr.url) or "-"

    lines: list[str] = [
        f"# [{overall_badge}] PR #{pr.number}: {safe_pr_title}{draft_tag}",
        "",
        f"- **Repo**: {_safe_inline_code(pr.repository or '-')} | **Branch**: {_safe_inline_code(pr.head_ref)} -> {_safe_inline_code(pr.base_ref)} ({_safe_inline_code(short_sha)})",
        f"- **Author**: {_safe_inline_code(pr.author or '-')} | **State**: {_safe_inline_code(pr.state)} | **URL**: {safe_pr_url}",
        (
            f"- **Summary**: total={report.counts['total']} "
            f"(pass={report.counts['pass']}, fail={report.counts['fail']}, "
            f"pending={report.counts['pending']}, cancel={report.counts['cancel']}, "
            f"skip={report.counts['skipping']})"
        ),
    ]
    if report.workflow_paths:
        wf_list = ", ".join(_safe_inline_code(p) for p in report.workflow_paths)
        lines.append(f"- **Workflows**: {wf_list}")

    lines.append("")

    if not report.checks:
        lines.append("_No CI checks reported for this commit yet._")
        lines.append("")
    else:
        lines.extend(
            [
                "## Checks",
                "",
                "| Status | Provider | Workflow / Check | Duration | Link |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for chk in report.checks:
            badge = _BUCKET_BADGE[chk.bucket]
            raw_label = f"{chk.workflow_name} / {chk.name}" if chk.workflow_name else chk.name
            label = _safe_table_cell(raw_label)
            dur = format_duration(chk.duration_seconds)
            safe_chk_url = _safe_markdown_url(chk.url)
            link = f"[open]({safe_chk_url})" if safe_chk_url else "-"
            lines.append(f"| `{badge}` | `{chk.provider}` | {label} | {dur} | {link} |")
        lines.append("")

        detailed = [
            c
            for c in report.checks
            if c.bucket in ("fail", "cancel") or c.steps or c.annotations or c.log_excerpt or c.external_hint
        ]
        if detailed:
            lines.append("## Details (Failures & Steps)")
            lines.append("")
            for chk in detailed:
                lines.extend(_format_check_detail_block(chk))

    if report.warnings:
        lines.append("## Warnings")
        lines.append("")
        for warn in report.warnings:
            lines.append(f"- {_sanitize_inline(warn)}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def format_pr_list_markdown(entries: list[PRListEntry]) -> str:
    """Render open PR CI summaries as a Markdown table."""
    if not entries:
        return "No matching Pull Requests found.\n"
    lines: list[str] = [
        "| PR | CI | Counts (P/F/R) | Branch | Failing Checks | Title |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for e in entries:
        badge = _OVERALL_BADGE[e.overall]
        cnt = f"{e.counts.get('pass', 0)}/{e.counts.get('fail', 0) + e.counts.get('cancel', 0)}/{e.counts.get('pending', 0)}"
        failing = ", ".join(_safe_table_cell(name) for name in e.failing_checks[:3])
        if len(e.failing_checks) > 3:
            failing += f" (+{len(e.failing_checks) - 3})"
        failing_col = failing or "-"
        title_text = f"[DRAFT] {e.title}" if e.is_draft else e.title
        title = _safe_table_cell(title_text)
        head_ref = _safe_inline_code(_safe_table_cell(e.head_ref))
        safe_url = _safe_markdown_url(e.url)
        pr_col = f"[#{e.number}]({safe_url})" if safe_url else f"#{e.number}"
        lines.append(f"| {pr_col} | `{badge}` | `{cnt}` | {head_ref} | {failing_col} | {title} |")
    return "\n".join(lines) + "\n"
