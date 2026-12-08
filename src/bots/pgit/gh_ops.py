"""GitHub PR, CI check-run/status polling, and AI Review Bot (CodeRabbit / GitHub Codex) collector via `gh` CLI (stdlib only)."""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from bots.pgit.state import CIStateSummary, ReviewStateSummary

GhRunner = Callable[[Sequence[str], Path, float], tuple[int, str, str]]

KNOWN_REVIEW_BOT_MARKERS: tuple[str, ...] = (
    "coderabbitai",
    "coderabbit",
    "chatgpt-codex-connector",
    "copilot-pull-request-reviewer",
    "github-copilot",
    "gemini-code-assist",
    "qodo-merge",
)

_BOT_IN_PROGRESS_HINTS: tuple[str, ...] = (
    "review in progress",
    "currently reviewing",
    "analyzing changes",
    "walkthrough in progress",
)
_ACTIONABLE_SEVERITY_HINTS: tuple[str, ...] = (
    "critical",
    "major",
    "high",
    "bug",
    "security",
    "vulnerability",
    "[p0]",
    "[p1]",
    "p0:",
    "p1:",
    "⚠️",
    "🛑",
    "❌",
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ERROR_LINE_RE = re.compile(
    r"(?:^|\b)(?:error|fail(?:ed|ure)?|exception|traceback|assertionerror|panic|fatal|##\[error\])",
    re.IGNORECASE,
)
_GH_JOB_URL_RE = re.compile(r"/actions/runs/\d+/job/(\d+)")


class GhOpsError(RuntimeError):
    """Raised when a `gh` CLI invocation fails unexpectedly."""


@dataclass(frozen=True)
class PRInfo:
    """Summary of an open GitHub Pull Request."""

    number: int
    url: str
    title: str
    body: str
    is_draft: bool
    head_ref: str
    base_ref: str


@dataclass(frozen=True)
class CICheckEntry:
    """Normalized CI check-run or commit status entry."""

    name: str
    state: Literal["passing", "failing", "pending"]
    url: str = ""
    log_excerpt: str = ""


@dataclass(frozen=True)
class CISnapshot:
    """Aggregated CI status for a single commit SHA."""

    sha: str
    overall: CIStateSummary
    checks: tuple[CICheckEntry, ...]
    active_review_bot_checks: tuple[str, ...] = ()
    completed_review_bot_checks: tuple[str, ...] = ()

    def failed_checks(self) -> tuple[CICheckEntry, ...]:
        return tuple(c for c in self.checks if c.state == "failing")


@dataclass(frozen=True)
class GitHubReviewItem:
    """Single review or inline/PR comment posted on a Pull Request."""

    author: str
    is_bot: bool
    source: Literal["review", "inline_comment", "issue_comment"]
    state: str
    body: str
    path: str = ""
    line: int | None = None
    actionable: bool = False


@dataclass(frozen=True)
class GitHubReviewSnapshot:
    """Collected GitHub Bot & human reviews for the current commit round."""

    overall: ReviewStateSummary
    bot_seen: bool
    bot_in_progress: bool
    items: tuple[GitHubReviewItem, ...]

    def actionable_items(self) -> tuple[GitHubReviewItem, ...]:
        return tuple(item for item in self.items if item.actionable)


def default_gh_runner(args: Sequence[str], cwd: Path, timeout: float = 30.0) -> tuple[int, str, str]:
    res = subprocess.run(
        ["gh", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return res.returncode, res.stdout, res.stderr


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _compact_failed_log(raw_log: str, max_lines: int = 45) -> str:
    cleaned_lines = [_strip_ansi(line).rstrip() for line in raw_log.splitlines()]
    non_empty = [line for line in cleaned_lines if line.strip()]
    if not non_empty:
        return ""
    matched: list[str] = []
    for idx, line in enumerate(non_empty):
        if _ERROR_LINE_RE.search(line):
            start = max(0, idx - 1)
            end = min(len(non_empty), idx + 4)
            for sub in non_empty[start:end]:
                if sub not in matched:
                    matched.append(sub)
        if len(matched) >= max_lines:
            break
    if not matched:
        matched = non_empty[-max_lines:]
    return "\n".join(line[:300] for line in matched[:max_lines])


def is_review_bot_identity(name_or_login: str) -> bool:
    lowered = name_or_login.strip().lower()
    if not lowered:
        return False
    return any(marker in lowered for marker in KNOWN_REVIEW_BOT_MARKERS)


def _classify_gh_check(status: str | None, conclusion: str | None) -> Literal["passing", "failing", "pending"]:
    st = (status or "").strip().lower()
    conc = (conclusion or "").strip().lower()
    if conc in ("success", "neutral", "skipped"):
        return "passing"
    if conc in ("failure", "timed_out", "cancelled", "action_required", "startup_failure", "error"):
        return "failing"
    if st in ("queued", "in_progress", "waiting", "pending", "requested"):
        return "pending"
    if st == "completed":
        return "failing" if conc else "passing"
    return "pending"


def resolve_default_branch(repo: str, cwd: Path, *, runner: GhRunner | None = None) -> str:
    gh = runner or default_gh_runner
    args = ["repo", "view"]
    if repo:
        args.append(repo)
    args.extend(["--json", "defaultBranchRef"])
    rc, out, _ = gh(args, cwd, 20.0)
    if rc == 0 and out.strip():
        try:
            obj = json.loads(out)
            ref = obj.get("defaultBranchRef") if isinstance(obj, dict) else None
            name = ref.get("name") if isinstance(ref, dict) else None
            if isinstance(name, str) and name.strip():
                return str(name).strip()
        except ValueError:
            pass
    return "main"


def find_open_pr(repo: str, branch: str, cwd: Path, *, runner: GhRunner | None = None) -> PRInfo | None:
    gh = runner or default_gh_runner
    args = ["pr", "list", "--head", branch, "--state", "open", "--limit", "1"]
    if repo:
        args.extend(["-R", repo])
    args.extend(["--json", "number,url,title,body,isDraft,headRefName,baseRefName"])
    rc, out, _ = gh(args, cwd, 25.0)
    if rc != 0 or not out.strip():
        return None
    try:
        items = json.loads(out)
    except ValueError:
        return None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None
    first = items[0]
    number = first.get("number")
    url = first.get("url")
    if not isinstance(number, int) or not isinstance(url, str):
        return None
    return PRInfo(
        number=number,
        url=url,
        title=str(first.get("title") or ""),
        body=str(first.get("body") or ""),
        is_draft=bool(first.get("isDraft", False)),
        head_ref=str(first.get("headRefName") or branch),
        base_ref=str(first.get("baseRefName") or "main"),
    )


def create_pr(
    repo: str,
    *,
    head: str,
    base: str,
    title: str,
    body: str,
    draft: bool,
    cwd: Path,
    runner: GhRunner | None = None,
) -> PRInfo:
    gh = runner or default_gh_runner
    args = ["pr", "create", "--head", head, "--base", base, "--title", title, "--body", body]
    if draft:
        args.append("--draft")
    if repo:
        args.extend(["-R", repo])
    rc, out, err = gh(args, cwd, 45.0)
    if rc != 0:
        raise GhOpsError(f"gh pr create failed: {err.strip() or out.strip()}")

    found = find_open_pr(repo, head, cwd, runner=gh)
    if found is not None:
        return found

    url = out.strip().splitlines()[-1].strip() if out.strip() else ""
    m = re.search(r"/pull/(\d+)", url)
    pr_num = int(m.group(1)) if m else 0
    return PRInfo(
        number=pr_num,
        url=url,
        title=title,
        body=body,
        is_draft=draft,
        head_ref=head,
        base_ref=base,
    )


def update_pr(
    repo: str,
    pr_number: int,
    *,
    title: str | None = None,
    body: str | None = None,
    cwd: Path,
    runner: GhRunner | None = None,
) -> None:
    gh = runner or default_gh_runner
    args = ["pr", "edit", str(pr_number)]
    if title is not None:
        args.extend(["--title", title])
    if body is not None:
        args.extend(["--body", body])
    if repo:
        args.extend(["-R", repo])
    rc, _, err = gh(args, cwd, 30.0)
    if rc != 0:
        raise GhOpsError(f"gh pr edit #{pr_number} failed: {err.strip()}")


def mark_pr_ready(repo: str, pr_number: int, cwd: Path, *, runner: GhRunner | None = None) -> None:
    gh = runner or default_gh_runner
    args = ["pr", "ready", str(pr_number)]
    if repo:
        args.extend(["-R", repo])
    rc, _, err = gh(args, cwd, 30.0)
    if rc != 0:
        raise GhOpsError(f"gh pr ready #{pr_number} failed: {err.strip()}")


def post_pr_comment(repo: str, pr_number: int, body: str, cwd: Path, *, runner: GhRunner | None = None) -> None:
    gh = runner or default_gh_runner
    args = ["pr", "comment", str(pr_number), "--body", body]
    if repo:
        args.extend(["-R", repo])
    gh(args, cwd, 30.0)


def _fetch_failed_job_log(repo: str, html_url: str, cwd: Path, gh: GhRunner) -> str:
    if not repo or not html_url:
        return ""
    m = _GH_JOB_URL_RE.search(html_url)
    if not m:
        return ""
    job_id = m.group(1)
    rc, out, _ = gh(["api", f"repos/{repo}/actions/jobs/{job_id}/logs"], cwd, 25.0)
    if rc != 0 or not out:
        return ""
    return _compact_failed_log(out)


def fetch_ci_snapshot(
    repo: str,
    sha: str,
    cwd: Path,
    *,
    fetch_failed_logs: bool = False,
    runner: GhRunner | None = None,
) -> CISnapshot:
    """Fetch CheckRuns + Commit Statuses for `sha`, separating Review Bot statuses from build/test CI."""
    gh = runner or default_gh_runner
    if not repo:
        return CISnapshot(sha=sha, overall="none", checks=())

    by_name: dict[str, CICheckEntry] = {}
    active_bot_checks: list[str] = []
    done_bot_checks: list[str] = []

    rc_cr, out_cr, _ = gh(["api", f"repos/{repo}/commits/{sha}/check-runs?per_page=100"], cwd, 25.0)
    cr_ok = rc_cr == 0
    if cr_ok and out_cr.strip():
        try:
            cr_obj = json.loads(out_cr)
        except ValueError:
            cr_obj = {}
        runs = cr_obj.get("check_runs") if isinstance(cr_obj, dict) else None
        if isinstance(runs, list):
            for item in runs:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                app = item.get("app")
                app_slug = str(app.get("slug") or "") if isinstance(app, dict) else ""
                state = _classify_gh_check(
                    str(item.get("status") or ""),
                    str(item.get("conclusion") or ""),
                )
                if is_review_bot_identity(app_slug) or name.lower() in ("coderabbit", "coderabbitai"):
                    if state == "pending":
                        active_bot_checks.append(name)
                    else:
                        done_bot_checks.append(name)
                    continue
                html_url = str(item.get("html_url") or item.get("details_url") or "")
                excerpt = (
                    _fetch_failed_job_log(repo, html_url, cwd, gh) if fetch_failed_logs and state == "failing" else ""
                )
                prev = by_name.get(name)
                if prev is None or (prev.state != "failing" and state == "failing") or prev.state == "passing":
                    by_name[name] = CICheckEntry(name=name, state=state, url=html_url, log_excerpt=excerpt)

    rc_st, out_st, _ = gh(["api", f"repos/{repo}/commits/{sha}/status"], cwd, 25.0)
    st_ok = rc_st == 0
    if st_ok and out_st.strip():
        try:
            st_obj = json.loads(out_st)
        except ValueError:
            st_obj = {}
        statuses = st_obj.get("statuses") if isinstance(st_obj, dict) else None
        if isinstance(statuses, list):
            for item in statuses:
                if not isinstance(item, dict):
                    continue
                ctx = str(item.get("context") or "").strip()
                if not ctx:
                    continue
                raw_state = str(item.get("state") or "").strip().lower()
                if raw_state == "success":
                    mapped: Literal["passing", "failing", "pending"] = "passing"
                elif raw_state in ("failure", "error"):
                    mapped = "failing"
                else:
                    mapped = "pending"
                if ctx.lower() in ("coderabbit", "coderabbitai") or is_review_bot_identity(ctx):
                    if mapped == "pending":
                        active_bot_checks.append(ctx)
                    else:
                        done_bot_checks.append(ctx)
                    continue
                if ctx not in by_name:
                    by_name[ctx] = CICheckEntry(
                        name=ctx,
                        state=mapped,
                        url=str(item.get("target_url") or ""),
                    )

    entries = tuple(sorted(by_name.values(), key=lambda e: e.name))
    if not cr_ok or not st_ok:
        overall: CIStateSummary = "failing" if any(e.state == "failing" for e in entries) else "pending"
    elif not entries:
        overall = "none"
    elif any(e.state == "failing" for e in entries):
        overall = "failing"
    elif any(e.state == "pending" for e in entries):
        overall = "pending"
    else:
        overall = "passing"

    return CISnapshot(
        sha=sha,
        overall=overall,
        checks=entries,
        active_review_bot_checks=tuple(active_bot_checks),
        completed_review_bot_checks=tuple(done_bot_checks),
    )


def _is_comment_actionable(body: str, *, state: str = "", source: str = "") -> bool:
    text = body.strip()
    if not text:
        return False
    upper_state = state.strip().upper()
    if upper_state == "CHANGES_REQUESTED":
        return True
    if upper_state == "APPROVED":
        return False
    if source == "inline_comment":
        return True
    lower = text.lower()
    if any(hint in lower for hint in _BOT_IN_PROGRESS_HINTS):
        return False
    return any(marker in lower for marker in _ACTIONABLE_SEVERITY_HINTS)


def fetch_github_reviews(
    repo: str,
    pr_number: int,
    sha: str,
    *,
    since_iso: str = "",
    summon_markers: Sequence[str] = (),
    active_bot_checks: Sequence[str] = (),
    completed_bot_checks: Sequence[str] = (),
    cwd: Path,
    runner: GhRunner | None = None,
) -> GitHubReviewSnapshot:
    """Collect PR reviews, inline review comments, and bot comments posted for `pr_number`."""
    gh = runner or default_gh_runner
    if not repo or pr_number <= 0:
        return GitHubReviewSnapshot(overall="none", bot_seen=False, bot_in_progress=False, items=())

    items: list[GitHubReviewItem] = []
    bot_seen = bool(active_bot_checks or completed_bot_checks)
    bot_in_progress = bool(active_bot_checks)
    summon_set = {s.strip() for s in summon_markers if s.strip()}

    # 1. Formal PR reviews
    rc_rev, out_rev, _ = gh(["api", f"repos/{repo}/pulls/{pr_number}/reviews?per_page=100"], cwd, 25.0)
    if rc_rev == 0 and out_rev.strip():
        try:
            rev_list = json.loads(out_rev)
        except ValueError:
            rev_list = []
        if isinstance(rev_list, list):
            for rev in rev_list:
                if not isinstance(rev, dict):
                    continue
                submitted_at = str(rev.get("submitted_at") or "")
                commit_id = str(rev.get("commit_id") or "")
                if since_iso and submitted_at and submitted_at < since_iso and commit_id != sha:
                    continue
                user = rev.get("user")
                login = str(user.get("login") or "") if isinstance(user, dict) else ""
                user_type = str(user.get("type") or "") if isinstance(user, dict) else ""
                is_bot = user_type.lower() == "bot" or login.endswith("[bot]") or is_review_bot_identity(login)
                if is_bot:
                    bot_seen = True
                state = str(rev.get("state") or "")
                body = str(rev.get("body") or "").strip()
                if not body and state.upper() not in ("APPROVED", "CHANGES_REQUESTED"):
                    continue
                items.append(
                    GitHubReviewItem(
                        author=login or "unknown",
                        is_bot=is_bot,
                        source="review",
                        state=state,
                        body=body,
                        actionable=_is_comment_actionable(body, state=state, source="review"),
                    )
                )

    # 2. Inline code review comments
    rc_ic, out_ic, _ = gh(["api", f"repos/{repo}/pulls/{pr_number}/comments?per_page=100"], cwd, 25.0)
    if rc_ic == 0 and out_ic.strip():
        try:
            ic_list = json.loads(out_ic)
        except ValueError:
            ic_list = []
        if isinstance(ic_list, list):
            for cm in ic_list:
                if not isinstance(cm, dict):
                    continue
                created_at = str(cm.get("created_at") or "")
                commit_id = str(cm.get("commit_id") or "")
                if since_iso and created_at and created_at < since_iso and commit_id != sha:
                    continue
                user = cm.get("user")
                login = str(user.get("login") or "") if isinstance(user, dict) else ""
                user_type = str(user.get("type") or "") if isinstance(user, dict) else ""
                is_bot = user_type.lower() == "bot" or login.endswith("[bot]") or is_review_bot_identity(login)
                if is_bot:
                    bot_seen = True
                body = str(cm.get("body") or "").strip()
                if not body:
                    continue
                line_val = cm.get("line") or cm.get("original_line")
                items.append(
                    GitHubReviewItem(
                        author=login or "unknown",
                        is_bot=is_bot,
                        source="inline_comment",
                        state="COMMENTED",
                        body=body,
                        path=str(cm.get("path") or ""),
                        line=int(line_val) if isinstance(line_val, int) else None,
                        actionable=True,
                    )
                )

    # 3. PR issue comments (CodeRabbit / Codex summary or progress comments)
    rc_iss, out_iss, _ = gh(["api", f"repos/{repo}/issues/{pr_number}/comments?per_page=100"], cwd, 25.0)
    if rc_iss == 0 and out_iss.strip():
        try:
            iss_list = json.loads(out_iss)
        except ValueError:
            iss_list = []
        if isinstance(iss_list, list):
            has_final_bot_review = any(it.is_bot and it.source in ("review", "inline_comment") for it in items)
            for cm in iss_list:
                if not isinstance(cm, dict):
                    continue
                created_at = str(cm.get("created_at") or cm.get("updated_at") or "")
                if since_iso and created_at and created_at < since_iso:
                    continue
                body = str(cm.get("body") or "").strip()
                if not body or body in summon_set:
                    continue
                user = cm.get("user")
                login = str(user.get("login") or "") if isinstance(user, dict) else ""
                user_type = str(user.get("type") or "") if isinstance(user, dict) else ""
                is_bot = user_type.lower() == "bot" or login.endswith("[bot]") or is_review_bot_identity(login)
                if is_bot:
                    bot_seen = True
                    lower_body = body.lower()
                    if not has_final_bot_review and any(h in lower_body for h in _BOT_IN_PROGRESS_HINTS):
                        bot_in_progress = True
                        continue
                actionable = _is_comment_actionable(body, source="issue_comment")
                if is_bot or actionable:
                    items.append(
                        GitHubReviewItem(
                            author=login or "unknown",
                            is_bot=is_bot,
                            source="issue_comment",
                            state="COMMENTED",
                            body=body,
                            actionable=actionable,
                        )
                    )

    if bot_in_progress:
        overall: ReviewStateSummary = "pending"
    elif any(it.actionable for it in items):
        overall = "findings"
    elif items or completed_bot_checks:
        overall = "approved"
    else:
        overall = "none"

    return GitHubReviewSnapshot(
        overall=overall,
        bot_seen=bot_seen,
        bot_in_progress=bot_in_progress,
        items=tuple(items),
    )


def wait_for_ci_and_github_reviews(
    *,
    repo: str,
    sha: str,
    pr_number: int | None,
    watch_github_reviews: bool,
    since_iso: str,
    summon_markers: Sequence[str] = (),
    ci_timeout_seconds: float = 1800.0,
    poll_interval_seconds: float = 15.0,
    bot_appear_timeout_seconds: float = 75.0,
    bot_complete_timeout_seconds: float = 480.0,
    ci_appear_grace_seconds: float = 20.0,
    cwd: Path,
    runner: GhRunner | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[CISnapshot, GitHubReviewSnapshot]:
    """Poll CI and optional GitHub PR Review Bots until settled or timed out."""
    gh = runner or default_gh_runner
    started = clock_fn()

    last_ci = CISnapshot(sha=sha, overall="none", checks=())
    last_rev = GitHubReviewSnapshot(overall="none", bot_seen=False, bot_in_progress=False, items=())

    while True:
        elapsed = clock_fn() - started
        last_ci = fetch_ci_snapshot(repo, sha, cwd, fetch_failed_logs=False, runner=gh)

        if watch_github_reviews and pr_number is not None and pr_number > 0:
            last_rev = fetch_github_reviews(
                repo,
                pr_number,
                sha,
                since_iso=since_iso,
                summon_markers=summon_markers,
                active_bot_checks=last_ci.active_review_bot_checks,
                completed_bot_checks=last_ci.completed_review_bot_checks,
                cwd=cwd,
                runner=gh,
            )

        ci_settled = (
            last_ci.overall in ("passing", "failing")
            or (last_ci.overall == "none" and elapsed >= ci_appear_grace_seconds)
            or elapsed >= ci_timeout_seconds
        )

        if not watch_github_reviews or pr_number is None or pr_number <= 0:
            rev_settled = True
        elif last_rev.bot_in_progress:
            rev_settled = elapsed >= bot_complete_timeout_seconds
        elif last_rev.bot_seen:
            rev_settled = True
        else:
            rev_settled = elapsed >= bot_appear_timeout_seconds

        if ci_settled and rev_settled:
            break

        sleep_fn(poll_interval_seconds)

    if last_ci.overall == "failing":
        last_ci = fetch_ci_snapshot(repo, sha, cwd, fetch_failed_logs=True, runner=gh)

    return last_ci, last_rev
