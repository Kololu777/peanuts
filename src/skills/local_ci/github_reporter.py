"""GitHub Commit Status reporter & independent PR trigger verifier via `gh api` (trusted host only, stdlib only)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from skills.local_ci.coverage_parser import format_line_ranges
from skills.local_ci.models import VALID_FULL_SHA_RE, GitHubTriggerContext, RunSummary, is_valid_repo_slug

CommitState = Literal["pending", "success", "failure", "error"]
GHStatusRunner = Callable[[Sequence[str], float], tuple[int, str, str]]

MAX_DESCRIPTION_LEN = 140
MAX_PR_COMMENT_LEN = 60000
_STATUS_SHA_RE = VALID_FULL_SHA_RE
_TRUSTED_COMMENT_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


@dataclass(frozen=True)
class StatusReportOutcome:
    """Result of posting a single GitHub Commit Status."""

    ok: bool
    context: str
    state: CommitState
    detail: str


@dataclass(frozen=True)
class PRCommentOutcome:
    """Result of creating or updating a PR summary comment via `gh api`."""

    ok: bool
    action: Literal["created", "updated", "error"]
    comment_id: int | None
    url: str | None
    detail: str


@dataclass(frozen=True)
class TriggerVerificationOutcome:
    """Result of independently verifying a PR trigger against GitHub REST API."""

    ok: bool
    reason: str
    verified_context: GitHubTriggerContext | None = None


def _default_gh_runner(cmd: Sequence[str], timeout: float) -> tuple[int, str, str]:
    env = os.environ.copy()
    raw_path = env.get("PATH")
    if raw_path:
        clean = [seg for seg in raw_path.split(os.pathsep) if seg and os.path.isabs(seg)]
        env["PATH"] = os.pathsep.join(clean) if clean else "/usr/local/bin:/usr/bin:/bin"
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            list(cmd),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return 1, "", str(exc)


def truncate_description(text: str, *, limit: int = MAX_DESCRIPTION_LEN) -> str:
    """Keep Commit Status descriptions within GitHub's 140-character API limit."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 3)].rstrip() + "..."


def post_commit_status(
    *,
    repository: str,
    sha: str,
    context: str,
    state: CommitState,
    description: str,
    target_url: str | None = None,
    timeout: float = 20.0,
    runner: GHStatusRunner = _default_gh_runner,
) -> StatusReportOutcome:
    """Post a Commit Status to GitHub using the host's authenticated `gh` CLI."""
    if not repository or not is_valid_repo_slug(repository):
        return StatusReportOutcome(ok=False, context=context, state=state, detail=f"Invalid repository: {repository!r}")
    if not sha or not _STATUS_SHA_RE.match(sha):
        return StatusReportOutcome(ok=False, context=context, state=state, detail=f"Invalid commit SHA: {sha!r}")

    desc = truncate_description(description)
    cmd: list[str] = [
        "gh",
        "api",
        "--method",
        "POST",
        f"repos/{repository}/statuses/{sha}",
        "-f",
        f"state={state}",
        "-f",
        f"context={context}",
        "-f",
        f"description={desc}",
    ]
    if target_url:
        cmd.extend(["-f", f"target_url={target_url}"])

    rc, _stdout, stderr = runner(cmd, timeout)
    if rc != 0:
        return StatusReportOutcome(
            ok=False,
            context=context,
            state=state,
            detail=f"`gh api` failed (exit {rc}): {stderr.strip()}",
        )
    return StatusReportOutcome(ok=True, context=context, state=state, detail=f"Reported {state} for {context}")


def verify_github_pr_trigger(
    trigger: GitHubTriggerContext,
    *,
    timeout: float = 20.0,
    runner: GHStatusRunner = _default_gh_runner,
) -> TriggerVerificationOutcome:
    """Independently verify PR author, head_sha, and fork status directly against GitHub REST API.

    Prevents spoofed/forged stdin JSON from bypassing both layers of the double allowlist.
    """
    if not is_valid_repo_slug(trigger.repository):
        return TriggerVerificationOutcome(ok=False, reason=f"Invalid repository slug: {trigger.repository!r}")
    if trigger.pr_number is None or trigger.pr_number <= 0:
        return TriggerVerificationOutcome(
            ok=False,
            reason="Independent GitHub verification requires a valid positive pr_number.",
        )

    cmd = ["gh", "api", f"repos/{trigger.repository}/pulls/{trigger.pr_number}"]
    rc, stdout, stderr = runner(cmd, timeout)
    if rc != 0:
        return TriggerVerificationOutcome(
            ok=False,
            reason=f"GitHub PR verification failed (`gh api` exit {rc}): {stderr.strip()}",
        )

    try:
        raw = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return TriggerVerificationOutcome(ok=False, reason=f"Invalid JSON from GitHub PR API: {exc}")
    if not isinstance(raw, dict):
        return TriggerVerificationOutcome(ok=False, reason="Unexpected GitHub PR API payload type.")

    pr_state = str(raw.get("state") or "").strip().lower()
    if pr_state != "open":
        return TriggerVerificationOutcome(
            ok=False,
            reason=f"GitHub PR #{trigger.pr_number} is not open (state={pr_state or '<missing>'}).",
        )

    head = raw.get("head") if isinstance(raw.get("head"), dict) else {}
    base = raw.get("base") if isinstance(raw.get("base"), dict) else {}
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}

    api_sha = str(head.get("sha") or "").strip()
    api_author = str(user.get("login") or "").strip()
    api_assoc_raw = raw.get("author_association")
    api_assoc = str(api_assoc_raw).strip().upper() if isinstance(api_assoc_raw, str) and api_assoc_raw.strip() else None

    base_repo_raw = base.get("repo")
    base_repo_obj = base_repo_raw if isinstance(base_repo_raw, dict) else {}
    head_repo_raw = head.get("repo")
    base_full = str(base_repo_obj.get("full_name") or "").strip()
    head_full = str(head_repo_raw.get("full_name") or "").strip() if isinstance(head_repo_raw, dict) else ""

    if base_full and base_full.lower() != trigger.repository.lower():
        return TriggerVerificationOutcome(
            ok=False,
            reason=(
                f"GitHub PR #{trigger.pr_number} base repository mismatch: "
                f"event={trigger.repository!r} vs api={base_full!r}"
            ),
        )

    api_is_fork: bool | None = None
    if base_full and head_full:
        api_is_fork = head_full.lower() != base_full.lower()
    elif "repo" in head and head_repo_raw is None:
        api_is_fork = True

    if not api_sha or api_sha.lower() != trigger.head_sha.lower():
        return TriggerVerificationOutcome(
            ok=False,
            reason=(
                f"GitHub PR #{trigger.pr_number} head SHA mismatch: "
                f"event={trigger.head_sha[:12]} vs api={api_sha[:12] or '<missing>'}"
            ),
        )

    raw_labels = raw.get("labels")
    api_labels_list: list[str] = []
    if isinstance(raw_labels, list):
        for item in raw_labels:
            if isinstance(item, dict):
                lbl_name = str(item.get("name") or "").strip()
                if lbl_name:
                    api_labels_list.append(lbl_name)
    # If GitHub API returned `labels`, treat it as authoritative; if omitted in minimal unit-test mocks,
    # only fall back when `labels` key is absent AND no approval_label spoofing is possible.
    if isinstance(raw_labels, list):
        verified_labels = tuple(api_labels_list)
    else:
        verified_labels = ()
    live_lower = {lbl.lower() for lbl in verified_labels}
    verified_added = (
        trigger.added_label if trigger.added_label is not None and trigger.added_label.lower() in live_lower else None
    )

    verified = GitHubTriggerContext(
        repository=base_full or trigger.repository,
        head_sha=api_sha,
        pr_number=trigger.pr_number,
        pr_author=api_author,
        sender=trigger.sender,
        author_association=api_assoc,
        pr_is_fork=api_is_fork,
        head_branch=str(head.get("ref") or trigger.head_branch).strip(),
        base_branch=str(base.get("ref") or trigger.base_branch).strip(),
        pr_url=str(raw.get("html_url") or trigger.pr_url).strip(),
        github_event=trigger.github_event,
        action=trigger.action,
        labels=verified_labels,
        added_label=verified_added,
    )
    return TriggerVerificationOutcome(
        ok=True, reason="Verified PR metadata against GitHub API.", verified_context=verified
    )


def _status_badge(status: str) -> str:
    return {
        "passed": "✅ passed",
        "failed": "❌ failed",
        "timed_out": "⏱️ timed_out",
        "skipped": "⏭️ skipped",
        "error": "⚠️ error",
        "dry_run": "🧪 dry_run",
    }.get(status, status)


def _escape_md_code(value: str) -> str:
    return value.replace("`", "'").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


_SECRET_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{10,}\b"), "***REDACTED_GH_TOKEN***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"), "***REDACTED_GH_PAT***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "***REDACTED_AWS_KEY***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "***REDACTED_API_KEY***"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1***REDACTED***"),
    (re.compile(r"(?i)(x-access-token:)[^\s@\"']+"), r"\1***REDACTED***"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "***REDACTED_JWT***"),
)
_ANSI_STRIP_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _redact_secrets_for_pr_comment(text: str) -> str:
    """Strip ANSI codes and redact common credential patterns (tokens, x-access-token URLs, JWTs)."""
    cleaned = _ANSI_STRIP_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    for pat, repl in _SECRET_REDACTION_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


def _redact_log_for_pr_comment(text: str, *, max_chars: int) -> str:
    """Strip ANSI codes, redact common credential patterns, and bound excerpt size safely."""
    cleaned = _redact_secrets_for_pr_comment(text).strip("\n")
    if len(cleaned) > max_chars:
        cleaned = "... (truncated) ...\n" + cleaned[-(max_chars - 24) :].lstrip("\n")
    return cleaned


def _safe_fence(content: str) -> str:
    longest = 0
    for m in re.finditer(r"`+", content):
        longest = max(longest, len(m.group(0)))
    return "`" * max(3, longest + 1)


def format_pr_comment_markdown(
    summary: RunSummary,
    *,
    marker: str = "peanuts-local-ci-summary",
    changed_files: Sequence[str] = (),
    include_failure_logs: bool = False,
    max_log_chars: int = 4000,
    tester_markdown: str | None = None,
    junit_covered_jobs: Sequence[str] = (),
) -> str:
    """Render a fixed-schema, injection-safe GitHub PR summary & coverage comment.

    When `tester_markdown` (rendered by `skills.tester` / `pter` from JUnit & Cobertura XML) is
    provided, it supplies structured failed-test tables and line-level diff/baseline coverage.
    When `include_failure_logs=True`, failed jobs without structured JUnit coverage also include
    redacted, dynamically fenced `<details>` failure excerpts.
    """
    overall_icon = "✅" if summary.overall == "passed" else "❌"
    overall_title = "Passed" if summary.overall == "passed" else "Failed"
    short_sha = summary.commit_sha[:7] if summary.commit_sha else "-"

    lines: list[str] = [
        f"<!-- {marker} -->",
        f"### {overall_icon} Self-Hosted CI {overall_title}",
        "",
        f"- **Commit**: `{_escape_md_code(short_sha)}` | **Duration**: `{summary.duration_seconds:.1f}s` | **Run**: `{_escape_md_code(summary.run_id)}`",
        "",
        "| Job | Status | Duration | Exit |",
        "| --- | --- | ---: | ---: |",
    ]
    for j in summary.jobs:
        rc = str(j.returncode) if j.returncode is not None else "-"
        lines.append(
            f"| `{_escape_md_code(j.name)}` | {_status_badge(j.status)} | `{j.duration_seconds:.1f}s` | `{rc}` |"
        )

    if tester_markdown and tester_markdown.strip():
        lines.extend(["", "---", "", _redact_secrets_for_pr_comment(tester_markdown.strip())])
    else:
        cov = summary.coverage
        if cov is not None:
            lines.extend(["", "#### Coverage Summary", ""])
            parts = [f"**Line**: `{cov.line_rate:.2f}%` ({cov.lines_covered:,} / {cov.lines_valid:,})"]
            if cov.branch_rate is not None:
                parts.append(
                    f"**Branch**: `{cov.branch_rate:.2f}%` ({cov.branches_covered:,} / {cov.branches_valid:,})"
                )
            parts.append(f"source: `{_escape_md_code(cov.job_name)}`")
            lines.append("- " + " | ".join(parts))

            if changed_files and cov.files:
                changed_norm = {p.strip().replace("\\", "/").lstrip("./") for p in changed_files if p.strip()}
                matched = []
                for fc in cov.files:
                    fpath = fc.path.replace("\\", "/").lstrip("./")
                    if fpath in changed_norm or any(c.endswith(f"/{fpath}") for c in changed_norm):
                        matched.append(fc)

                if matched:
                    lines.extend(
                        [
                            "",
                            "<details open>",
                            f"<summary>Changed Files Coverage ({len(matched)} file{'s' if len(matched) != 1 else ''})</summary>",
                            "",
                            "| File | Covered / Total | Coverage | Missing Lines |",
                            "| --- | ---: | ---: | --- |",
                        ]
                    )
                    max_rows = 25
                    for fc in matched[:max_rows]:
                        missing_str = format_line_ranges(fc.missing_lines)
                        lines.append(
                            f"| `{_escape_md_code(fc.path)}` | {fc.lines_covered} / {fc.lines_valid} | "
                            f"`{fc.line_rate:.1f}%` | `{_escape_md_code(missing_str)}` |"
                        )
                    if len(matched) > max_rows:
                        lines.append(f"| _... (+{len(matched) - max_rows} more files)_ | | | |")
                    lines.extend(["", "</details>"])

    if include_failure_logs:
        structured_set = set(junit_covered_jobs)
        failed_jobs = [
            j
            for j in summary.jobs
            if j.status in ("timed_out", "error") or (j.status == "failed" and j.name not in structured_set)
        ]
        if failed_jobs:
            lines.extend(["", "#### Failure Logs", ""])
            for j in failed_jobs:
                raw_excerpt = j.log_excerpt.strip() if j.log_excerpt else ""
                if not raw_excerpt and j.error:
                    raw_excerpt = j.error
                if not raw_excerpt:
                    continue
                redacted = _redact_log_for_pr_comment(raw_excerpt, max_chars=max_log_chars)
                fence = _safe_fence(redacted)
                lines.extend(
                    [
                        "<details>",
                        f"<summary>{_status_badge(j.status)} <code>{_escape_md_code(j.name)}</code> (exit {j.returncode if j.returncode is not None else '-'})</summary>",
                        "",
                        f"{fence}text",
                        redacted,
                        fence,
                        "",
                        "</details>",
                        "",
                    ]
                )

    body = "\n".join(lines).rstrip() + "\n"
    if len(body) > MAX_PR_COMMENT_LEN:
        body = body[: MAX_PR_COMMENT_LEN - 40].rstrip() + "\n\n_(truncated to fit GitHub limit)_\n"
    return body


def _parse_json_comment_list(stdout: str) -> list[dict[str, object]]:
    """Parse one or more JSON arrays emitted by `gh api` (`--paginate` concatenates arrays)."""
    decoder = json.JSONDecoder()
    idx = 0
    n = len(stdout)
    items: list[dict[str, object]] = []
    while idx < n:
        while idx < n and stdout[idx].isspace():
            idx += 1
        if idx >= n:
            break
        obj, end = decoder.raw_decode(stdout, idx)
        idx = end
        if isinstance(obj, list):
            for el in obj:
                if isinstance(el, dict):
                    items.append(el)
    return items


def upsert_pr_comment(
    *,
    repository: str,
    pr_number: int,
    body: str,
    marker: str = "peanuts-local-ci-summary",
    timeout: float = 20.0,
    runner: GHStatusRunner = _default_gh_runner,
) -> PRCommentOutcome:
    """Create or update a single marker-tagged summary comment on a GitHub PR via `gh api`."""
    if not repository or not is_valid_repo_slug(repository):
        return PRCommentOutcome(
            ok=False, action="error", comment_id=None, url=None, detail=f"Invalid repository: {repository!r}"
        )
    if pr_number <= 0:
        return PRCommentOutcome(
            ok=False, action="error", comment_id=None, url=None, detail=f"Invalid PR number: {pr_number!r}"
        )

    marker_tag = f"<!-- {marker} -->"
    existing_id: int | None = None

    list_cmd = ["gh", "api", f"repos/{repository}/issues/{pr_number}/comments?per_page=100"]
    rc_list, stdout_list, _stderr_list = runner(list_cmd, timeout)
    if rc_list == 0 and stdout_list.strip():
        try:
            comments = _parse_json_comment_list(stdout_list)
        except json.JSONDecodeError:
            comments = []
        for item in reversed(comments):
            c_body = item.get("body")
            c_id = item.get("id")
            if not isinstance(c_body, str) or not isinstance(c_id, int) or isinstance(c_id, bool):
                continue
            if not c_body.lstrip().startswith(marker_tag):
                continue
            # Prevent untrusted external PR commenters from hijacking the updated comment slot.
            raw_assoc = item.get("author_association")
            user_obj = item.get("user")
            user_type = str(user_obj.get("type") or "").strip() if isinstance(user_obj, dict) else ""
            if isinstance(raw_assoc, str) and raw_assoc.strip():
                if raw_assoc.strip().upper() not in _TRUSTED_COMMENT_ASSOCIATIONS and user_type != "Bot":
                    continue
            existing_id = c_id
            break

    if existing_id is not None:
        patch_cmd = [
            "gh",
            "api",
            "--method",
            "PATCH",
            f"repos/{repository}/issues/comments/{existing_id}",
            "-f",
            f"body={body}",
        ]
        rc_p, stdout_p, _stderr_p = runner(patch_cmd, timeout)
        if rc_p == 0:
            url: str | None = None
            try:
                parsed = json.loads(stdout_p) if stdout_p.strip() else {}
                if isinstance(parsed, dict) and isinstance(parsed.get("html_url"), str):
                    url = parsed["html_url"]
            except json.JSONDecodeError:
                pass
            return PRCommentOutcome(
                ok=True,
                action="updated",
                comment_id=existing_id,
                url=url,
                detail=f"Updated PR #{pr_number} comment {existing_id}",
            )

    post_cmd = [
        "gh",
        "api",
        "--method",
        "POST",
        f"repos/{repository}/issues/{pr_number}/comments",
        "-f",
        f"body={body}",
    ]
    rc_c, stdout_c, stderr_c = runner(post_cmd, timeout)
    if rc_c != 0:
        return PRCommentOutcome(
            ok=False,
            action="error",
            comment_id=None,
            url=None,
            detail=f"`gh api` PR comment failed (exit {rc_c}): {stderr_c.strip()}",
        )

    new_id: int | None = None
    new_url: str | None = None
    try:
        parsed_c = json.loads(stdout_c) if stdout_c.strip() else {}
        if isinstance(parsed_c, dict):
            raw_id = parsed_c.get("id")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                new_id = raw_id
            raw_url = parsed_c.get("html_url")
            if isinstance(raw_url, str):
                new_url = raw_url
    except json.JSONDecodeError:
        pass
    return PRCommentOutcome(
        ok=True,
        action="created",
        comment_id=new_id,
        url=new_url,
        detail=f"Created PR #{pr_number} comment" + (f" {new_id}" if new_id else ""),
    )
