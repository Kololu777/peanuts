"""Data models and GitHub event security gate for `skills.local_ci` (stdlib only)."""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass
from typing import Literal

BackendName = Literal["docker", "vm"]
CheckoutMode = Literal["snapshot", "worktree", "working_tree"]
JobStatus = Literal["passed", "failed", "timed_out", "skipped", "dry_run", "error"]
OverallRunStatus = Literal["passed", "failed", "dry_run"]

VALID_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
VALID_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def is_valid_repo_slug(slug: str) -> bool:
    """Validate `owner/repo` slug format while rejecting `.` and `..` path traversal segments."""
    if not VALID_REPO_SLUG_RE.match(slug):
        return False
    owner, repo = slug.split("/", 1)
    return owner not in (".", "..") and repo not in (".", "..")


@dataclass(frozen=True)
class GitHubTriggerContext:
    """Normalized PR trigger payload accepted from `peanuts-bot-github-pr` stdin JSON or CLI flags."""

    repository: str
    head_sha: str
    pr_number: int | None = None
    pr_author: str = ""
    sender: str = ""
    author_association: str | None = None
    pr_is_fork: bool | None = None
    head_branch: str = ""
    base_branch: str = ""
    pr_url: str = ""
    github_event: str = ""
    action: str = ""
    labels: tuple[str, ...] = ()
    added_label: str | None = None

    @classmethod
    def from_json_text(cls, raw_text: str) -> GitHubTriggerContext:
        """Parse a normalized PR event JSON emitted by `bots.github_pr`."""
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid GitHub event JSON on stdin: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("GitHub event payload must be a JSON object")

        repo = str(data.get("repository") or "").strip()
        sha = str(data.get("head_sha") or "").strip()
        if not repo or not is_valid_repo_slug(repo):
            raise ValueError(f"GitHub event JSON has missing or invalid 'repository': {repo!r}")
        if not sha or not VALID_FULL_SHA_RE.match(sha):
            raise ValueError(
                f"GitHub event JSON has missing or invalid 'head_sha' (expected 40/64-char hex OID): {sha!r}"
            )

        raw_num = data.get("pr_number")
        pr_number = raw_num if isinstance(raw_num, int) and not isinstance(raw_num, bool) else None
        raw_fork = data.get("pr_is_fork")
        pr_is_fork = raw_fork if isinstance(raw_fork, bool) else None
        raw_assoc = data.get("author_association")
        assoc = str(raw_assoc).strip().upper() if isinstance(raw_assoc, str) and raw_assoc.strip() else None
        raw_labels = data.get("labels")
        labels: tuple[str, ...] = ()
        if isinstance(raw_labels, list):
            labels = tuple(str(item).strip() for item in raw_labels if isinstance(item, str) and item.strip())
        raw_added = data.get("added_label")
        added_label = str(raw_added).strip() if isinstance(raw_added, str) and raw_added.strip() else None

        return cls(
            repository=repo,
            head_sha=sha,
            pr_number=pr_number,
            pr_author=str(data.get("pr_author") or "").strip(),
            sender=str(data.get("sender") or "").strip(),
            author_association=assoc,
            pr_is_fork=pr_is_fork,
            head_branch=str(data.get("head_branch") or "").strip(),
            base_branch=str(data.get("base_branch") or "").strip(),
            pr_url=str(data.get("pr_url") or "").strip(),
            github_event=str(data.get("github_event") or "").strip(),
            action=str(data.get("action") or "").strip(),
            labels=labels,
            added_label=added_label,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "repository": self.repository,
            "head_sha": self.head_sha,
            "pr_number": self.pr_number,
            "pr_author": self.pr_author,
            "sender": self.sender,
            "author_association": self.author_association,
            "pr_is_fork": self.pr_is_fork,
            "head_branch": self.head_branch,
            "base_branch": self.base_branch,
            "pr_url": self.pr_url,
            "github_event": self.github_event,
            "action": self.action,
            "labels": list(self.labels),
            "added_label": self.added_label,
        }


@dataclass(frozen=True)
class SecurityPolicy:
    """Defense-in-depth authorization policy enforced on GitHub-triggered CI runs."""

    allowed_authors: tuple[str, ...] = ()
    allowed_senders: tuple[str, ...] = ()
    allowed_author_associations: tuple[str, ...] = ()
    allowed_repos: tuple[str, ...] = ()
    ignore_forks: bool = True
    checkout_mode: CheckoutMode = "snapshot"
    approval_labels: tuple[str, ...] = ()
    allow_approved_forks: bool = False


@dataclass(frozen=True)
class PolicyDecision:
    """Authorization decision for a GitHub-triggered CI run."""

    allowed: bool
    reason: str


def evaluate_trigger_security(policy: SecurityPolicy, ctx: GitHubTriggerContext) -> PolicyDecision:
    """Enforce fail-closed authorization for GitHub-triggered CI execution.

    Supports two fail-closed authorization paths:
    1. Standard author-based CI: requires at least one GitHub-API-verifiable PR identity allowlist
       (`allowed_authors` or `allowed_author_associations`), plus `ignore_forks` and optional `allowed_senders`.
    2. Maintainer `ok-to-test` label approval: when `approval_labels` and `allowed_senders` are both configured,
       a `pull_request` `labeled` event triggered by an allowed `sender` where the approval label is present on
       the live PR authorizes that exact commit `head_sha` (including forks if `allow_approved_forks=true` or
       `ignore_forks=false`). Subsequent `synchronize` pushes by untrusted authors remain blocked.
    """
    if policy.allowed_repos:
        if not any(fnmatch.fnmatchcase(ctx.repository.lower(), pat.lower()) for pat in policy.allowed_repos):
            return PolicyDecision(
                allowed=False,
                reason=f"Rejected: repository {ctx.repository!r} does not match allowed_repos.",
            )

    # Check whether this trigger is an explicit maintainer label approval (`ok-to-test` pattern).
    # HIGH-02: Require `ctx.added_label` to be non-None AND explicitly match BOTH `approval_labels`
    # and the live GitHub PR labels — NEVER fall back to stale labels when `added_label` is missing/removed!
    approval_set = {lbl.lower() for lbl in policy.approval_labels}
    allowed_sender_set = {u.lower() for u in policy.allowed_senders}
    live_label_set = {lbl.lower() for lbl in ctx.labels}
    matched_approval_label = False
    if approval_set and ctx.github_event == "pull_request" and ctx.action == "labeled" and ctx.added_label is not None:
        matched_approval_label = ctx.added_label.lower() in approval_set and ctx.added_label.lower() in live_label_set

    if matched_approval_label and allowed_sender_set and ctx.sender and ctx.sender.lower() in allowed_sender_set:
        if ctx.pr_is_fork is False:
            return PolicyDecision(
                allowed=True,
                reason=f"Authorized via approval label by trusted sender {ctx.sender!r}.",
            )
        if ctx.pr_is_fork is True and (policy.allow_approved_forks or not policy.ignore_forks):
            return PolicyDecision(
                allowed=True,
                reason=f"Authorized fork PR via approval label by trusted sender {ctx.sender!r}.",
            )
        if ctx.pr_is_fork is True:
            return PolicyDecision(
                allowed=False,
                reason="Rejected: fork PR requires allow_approved_forks=true (or ignore_forks=false) even with approval label.",
            )
        return PolicyDecision(
            allowed=False,
            reason="Rejected: pr_is_fork is unknown (fail-closed).",
        )

    if not (policy.allowed_authors or policy.allowed_author_associations):
        return PolicyDecision(
            allowed=False,
            reason=(
                "Fail-closed: [security] must define at least one GitHub-verifiable PR identity allowlist "
                "(allowed_authors or allowed_author_associations, or approval_labels + allowed_senders for "
                "labeled approvals) for GitHub-triggered runs; allowed_senders alone is insufficient."
            ),
        )

    if policy.ignore_forks and ctx.pr_is_fork is not False:
        if ctx.pr_is_fork is True:
            return PolicyDecision(allowed=False, reason="Rejected: PR originates from a fork (ignore_forks=true).")
        return PolicyDecision(
            allowed=False,
            reason="Rejected: pr_is_fork is unknown while ignore_forks=true (fail-closed).",
        )

    if policy.allowed_authors:
        allowed_lower = {u.lower() for u in policy.allowed_authors}
        if not ctx.pr_author or ctx.pr_author.lower() not in allowed_lower:
            return PolicyDecision(
                allowed=False,
                reason=f"Rejected: pr_author {ctx.pr_author!r} is not in allowed_authors.",
            )

    if policy.allowed_senders:
        allowed_lower = {u.lower() for u in policy.allowed_senders}
        if not ctx.sender or ctx.sender.lower() not in allowed_lower:
            return PolicyDecision(
                allowed=False,
                reason=f"Rejected: sender {ctx.sender!r} is not in allowed_senders.",
            )

    if policy.allowed_author_associations:
        allowed_assoc = {a.upper() for a in policy.allowed_author_associations}
        if not ctx.author_association or ctx.author_association.upper() not in allowed_assoc:
            return PolicyDecision(
                allowed=False,
                reason=f"Rejected: author_association {ctx.author_association!r} is not allowed.",
            )

    return PolicyDecision(allowed=True, reason="Authorized by [security] policy.")


@dataclass(frozen=True)
class JobResult:
    """Execution outcome for a single CI job."""

    name: str
    backend: BackendName
    status: JobStatus
    returncode: int | None
    duration_seconds: float
    command_preview: tuple[str, ...]
    log_path: str | None = None
    log_excerpt: str = ""
    error: str | None = None
    github_status_reported: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "backend": self.backend,
            "status": self.status,
            "returncode": self.returncode,
            "duration_seconds": self.duration_seconds,
            "command_preview": list(self.command_preview),
            "log_path": self.log_path,
            "log_excerpt": self.log_excerpt,
            "error": self.error,
            "github_status_reported": self.github_status_reported,
        }


@dataclass(frozen=True)
class FileCoverage:
    """Per-file line coverage metrics extracted from a Cobertura `coverage.xml` report."""

    path: str
    lines_covered: int
    lines_valid: int
    line_rate: float
    missing_lines: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "lines_covered": self.lines_covered,
            "lines_valid": self.lines_valid,
            "line_rate": round(self.line_rate, 2),
            "missing_lines": list(self.missing_lines),
        }


@dataclass(frozen=True)
class CoverageSummary:
    """Aggregate coverage metrics collected on the trusted host from an isolated CI job."""

    job_name: str
    source_file: str
    lines_covered: int
    lines_valid: int
    line_rate: float
    branches_covered: int = 0
    branches_valid: int = 0
    branch_rate: float | None = None
    files: tuple[FileCoverage, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "job_name": self.job_name,
            "source_file": self.source_file,
            "lines_covered": self.lines_covered,
            "lines_valid": self.lines_valid,
            "line_rate": round(self.line_rate, 2),
            "branches_covered": self.branches_covered,
            "branches_valid": self.branches_valid,
            "branch_rate": round(self.branch_rate, 2) if self.branch_rate is not None else None,
            "files": [f.to_dict() for f in self.files],
        }


@dataclass(frozen=True)
class RunSummary:
    """Aggregate execution outcome for a local / self-hosted CI invocation."""

    run_id: str
    overall: OverallRunStatus
    repo_root: str
    commit_sha: str | None
    checkout_mode: CheckoutMode
    started_at: str
    finished_at: str
    duration_seconds: float
    jobs: tuple[JobResult, ...]
    trigger: GitHubTriggerContext | None = None
    warnings: tuple[str, ...] = ()
    coverage: CoverageSummary | None = None
    pr_comment_reported: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "run_id": self.run_id,
            "overall": self.overall,
            "repo_root": self.repo_root,
            "commit_sha": self.commit_sha,
            "checkout_mode": self.checkout_mode,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_seconds": self.duration_seconds,
            "trigger": self.trigger.to_dict() if self.trigger else None,
            "jobs": [j.to_dict() for j in self.jobs],
            "warnings": list(self.warnings),
            "coverage": self.coverage.to_dict() if self.coverage else None,
            "pr_comment_reported": self.pr_comment_reported,
        }
