"""GitHub PR webhook signature verification and event normalization (stdlib only)."""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

EventSource = Literal["webhook", "replay"]
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

SUPPORTED_GITHUB_EVENTS: frozenset[str] = frozenset(
    {
        "pull_request",
        "pull_request_review",
        "pull_request_review_comment",
        "issue_comment",
        "check_run",
        "check_suite",
        "status",
    }
)

COMMAND_PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {
        "{rule_name}",
        "{delivery_id}",
        "{source}",
        "{github_event}",
        "{action}",
        "{repo}",
        "{repository}",
        "{pr_number}",
        "{pr_title}",
        "{pr_url}",
        "{pr_state}",
        "{pr_author}",
        "{sender}",
        "{base_branch}",
        "{head_branch}",
        "{head_sha}",
        "{labels}",
        "{review_state}",
        "{check_name}",
        "{check_status}",
        "{check_conclusion}",
        "{comment_url}",
        "{author_association}",
    }
)


def verify_github_signature(secret: str, raw_body: bytes, signature_header: str | None) -> bool:
    """Verify GitHub's `X-Hub-Signature-256` HMAC-SHA256 header in constant time."""
    if not secret or not secret.strip() or not signature_header:
        return False
    prefix = "sha256="
    if not signature_header.startswith(prefix):
        return False
    provided = signature_header[len(prefix) :].strip().lower()
    if not _HEX64_RE.match(provided):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode("ascii"), provided.encode("ascii"))


def _as_dict(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return {}


def _as_list(value: object) -> list[object]:
    if isinstance(value, list):
        items: list[object] = []
        items.extend(value)
        return items
    return []


def _as_str(value: object) -> str:
    if isinstance(value, str):
        return value
    return ""


def _as_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _as_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    return None


def _extract_labels(raw_labels: object) -> tuple[str, ...]:
    labels: list[str] = []
    for item in _as_list(raw_labels):
        if isinstance(item, dict):
            name = _as_str(item.get("name"))
            if name:
                labels.append(name)
        elif isinstance(item, str) and item:
            labels.append(item)
    return tuple(labels)


@dataclass(frozen=True)
class PullRequestEvent:
    """Normalized GitHub Pull Request-related event."""

    delivery_id: str
    github_event: str
    action: str
    received_at: datetime
    source: EventSource
    repository: str
    pr_number: int | None
    pr_title: str = ""
    pr_url: str = ""
    pr_state: str = ""
    pr_draft: bool | None = None
    pr_merged: bool | None = None
    pr_is_fork: bool | None = None
    pr_author: str = ""
    sender: str = ""
    author_association: str | None = None
    base_branch: str = ""
    head_branch: str = ""
    head_sha: str = ""
    labels: tuple[str, ...] = ()
    review_state: str | None = None
    check_name: str | None = None
    check_status: str | None = None
    check_conclusion: str | None = None
    comment_body: str | None = None
    comment_url: str | None = None
    comment_path: str | None = None
    github_updated_at: str | None = None
    check_run_id: int | None = None
    check_suite_id: int | None = None
    before_sha: str = ""
    added_label: str | None = None

    @property
    def is_merged_event(self) -> bool:
        """True when this is a `pull_request` `closed` event with `merged == True`."""
        return self.github_event == "pull_request" and self.action == "closed" and self.pr_merged is True

    def to_dict(self) -> dict[str, object]:
        """Serialize this normalized PR event into a JSON-compatible dictionary."""
        return {
            "delivery_id": self.delivery_id,
            "github_event": self.github_event,
            "action": self.action,
            "received_at": self.received_at.isoformat(),
            "source": self.source,
            "repository": self.repository,
            "pr_number": self.pr_number,
            "pr_title": self.pr_title,
            "pr_url": self.pr_url,
            "pr_state": self.pr_state,
            "pr_draft": self.pr_draft,
            "pr_merged": self.pr_merged,
            "pr_is_fork": self.pr_is_fork,
            "pr_author": self.pr_author,
            "sender": self.sender,
            "author_association": self.author_association,
            "base_branch": self.base_branch,
            "head_branch": self.head_branch,
            "head_sha": self.head_sha,
            "labels": list(self.labels),
            "added_label": self.added_label,
            "before_sha": self.before_sha,
            "review_state": self.review_state,
            "check_name": self.check_name,
            "check_status": self.check_status,
            "check_conclusion": self.check_conclusion,
            "comment_body": self.comment_body,
            "comment_url": self.comment_url,
            "comment_path": self.comment_path,
            "github_updated_at": self.github_updated_at,
            "check_run_id": self.check_run_id,
            "check_suite_id": self.check_suite_id,
        }


def _extract_pr_fields(pr: dict[str, object]) -> dict[str, object]:
    base = _as_dict(pr.get("base"))
    head = _as_dict(pr.get("head"))
    user = _as_dict(pr.get("user"))

    pr_is_fork: bool | None = None
    base_repo = _as_str(_as_dict(base.get("repo")).get("full_name"))
    head_repo_raw = head.get("repo")
    head_repo = _as_str(_as_dict(head_repo_raw).get("full_name"))
    if base_repo and head_repo:
        pr_is_fork = head_repo.lower() != base_repo.lower()
    elif "repo" in head and head_repo_raw is None:
        pr_is_fork = True

    assoc = _as_str(pr.get("author_association")).upper() or None
    return {
        "pr_number": _as_int(pr.get("number")),
        "pr_title": _as_str(pr.get("title")),
        "pr_url": _as_str(pr.get("html_url")),
        "pr_state": _as_str(pr.get("state")),
        "pr_draft": _as_bool(pr.get("draft")),
        "pr_merged": _as_bool(pr.get("merged")),
        "pr_is_fork": pr_is_fork,
        "pr_author": _as_str(user.get("login")),
        "author_association": assoc,
        "base_branch": _as_str(base.get("ref")),
        "head_branch": _as_str(head.get("ref")),
        "head_sha": _as_str(head.get("sha")),
        "labels": _extract_labels(pr.get("labels")),
    }


def normalize_github_event(
    github_event: str,
    payload: dict[str, object],
    *,
    delivery_id: str,
    source: EventSource = "webhook",
    received_at: datetime | None = None,
) -> list[PullRequestEvent]:
    """Normalize a raw GitHub webhook payload into zero or more `PullRequestEvent` instances.

    Non-PR events (such as `ping` or `issue_comment` on a regular issue without a PR) return `[]`.
    """
    event_name = github_event.strip().lower()
    if event_name not in SUPPORTED_GITHUB_EVENTS:
        return []

    ts = received_at or datetime.now(UTC)
    action = _as_str(payload.get("action")).lower()
    repo_dict = _as_dict(payload.get("repository"))
    repository = _as_str(repo_dict.get("full_name"))
    sender = _as_str(_as_dict(payload.get("sender")).get("login"))

    if not repository:
        return []

    if event_name == "pull_request":
        pr = _as_dict(payload.get("pull_request"))
        if not pr:
            return []
        fields = _extract_pr_fields(pr)
        gh_updated = _as_str(pr.get("updated_at")) or _as_str(pr.get("created_at")) or None
        before_sha = _as_str(payload.get("before"))
        added_label: str | None = None
        if action == "labeled":
            lbl_obj = _as_dict(payload.get("label"))
            lbl_name = _as_str(lbl_obj.get("name")).strip()
            if lbl_name:
                added_label = lbl_name
        return [
            PullRequestEvent(
                delivery_id=delivery_id,
                github_event=event_name,
                action=action,
                received_at=ts,
                source=source,
                repository=repository,
                pr_number=fields["pr_number"] if isinstance(fields["pr_number"], int) else None,
                pr_title=str(fields["pr_title"]),
                pr_url=str(fields["pr_url"]),
                pr_state=str(fields["pr_state"]),
                pr_draft=fields["pr_draft"] if isinstance(fields["pr_draft"], bool) else None,
                pr_merged=fields["pr_merged"] if isinstance(fields["pr_merged"], bool) else None,
                pr_is_fork=fields["pr_is_fork"] if isinstance(fields["pr_is_fork"], bool) else None,
                pr_author=str(fields["pr_author"]),
                sender=sender,
                author_association=(
                    fields["author_association"] if isinstance(fields["author_association"], str) else None
                ),
                base_branch=str(fields["base_branch"]),
                head_branch=str(fields["head_branch"]),
                head_sha=str(fields["head_sha"]),
                labels=fields["labels"] if isinstance(fields["labels"], tuple) else (),
                github_updated_at=gh_updated,
                before_sha=before_sha,
                added_label=added_label,
            )
        ]

    if event_name == "pull_request_review":
        pr = _as_dict(payload.get("pull_request"))
        review = _as_dict(payload.get("review"))
        if not pr:
            return []
        fields = _extract_pr_fields(pr)
        review_state_raw = _as_str(review.get("state")).lower()
        review_body = _as_str(review.get("body"))
        review_url = _as_str(review.get("html_url"))
        review_assoc = _as_str(review.get("author_association")).upper() or None
        return [
            PullRequestEvent(
                delivery_id=delivery_id,
                github_event=event_name,
                action=action,
                received_at=ts,
                source=source,
                repository=repository,
                pr_number=fields["pr_number"] if isinstance(fields["pr_number"], int) else None,
                pr_title=str(fields["pr_title"]),
                pr_url=str(fields["pr_url"]),
                pr_state=str(fields["pr_state"]),
                pr_draft=fields["pr_draft"] if isinstance(fields["pr_draft"], bool) else None,
                pr_merged=fields["pr_merged"] if isinstance(fields["pr_merged"], bool) else None,
                pr_is_fork=fields["pr_is_fork"] if isinstance(fields["pr_is_fork"], bool) else None,
                pr_author=str(fields["pr_author"]),
                sender=sender,
                author_association=review_assoc,
                base_branch=str(fields["base_branch"]),
                head_branch=str(fields["head_branch"]),
                head_sha=str(fields["head_sha"]),
                labels=fields["labels"] if isinstance(fields["labels"], tuple) else (),
                review_state=review_state_raw or None,
                comment_body=review_body or None,
                comment_url=review_url or None,
            )
        ]

    if event_name == "pull_request_review_comment":
        pr = _as_dict(payload.get("pull_request"))
        comment = _as_dict(payload.get("comment"))
        if not pr:
            return []
        fields = _extract_pr_fields(pr)
        comment_assoc = _as_str(comment.get("author_association")).upper() or None
        return [
            PullRequestEvent(
                delivery_id=delivery_id,
                github_event=event_name,
                action=action,
                received_at=ts,
                source=source,
                repository=repository,
                pr_number=fields["pr_number"] if isinstance(fields["pr_number"], int) else None,
                pr_title=str(fields["pr_title"]),
                pr_url=str(fields["pr_url"]),
                pr_state=str(fields["pr_state"]),
                pr_draft=fields["pr_draft"] if isinstance(fields["pr_draft"], bool) else None,
                pr_merged=fields["pr_merged"] if isinstance(fields["pr_merged"], bool) else None,
                pr_is_fork=fields["pr_is_fork"] if isinstance(fields["pr_is_fork"], bool) else None,
                pr_author=str(fields["pr_author"]),
                sender=sender,
                author_association=comment_assoc,
                base_branch=str(fields["base_branch"]),
                head_branch=str(fields["head_branch"]),
                head_sha=str(fields["head_sha"]),
                labels=fields["labels"] if isinstance(fields["labels"], tuple) else (),
                comment_body=_as_str(comment.get("body")) or None,
                comment_url=_as_str(comment.get("html_url")) or None,
                comment_path=_as_str(comment.get("path")) or None,
            )
        ]

    if event_name == "issue_comment":
        issue = _as_dict(payload.get("issue"))
        # GitHub includes `issue.pull_request` only when the issue is actually a Pull Request.
        if not isinstance(issue.get("pull_request"), dict):
            return []
        comment = _as_dict(payload.get("comment"))
        pr_info = _as_dict(issue.get("pull_request"))
        pr_url = _as_str(pr_info.get("html_url")) or _as_str(issue.get("html_url"))
        pr_author = _as_str(_as_dict(issue.get("user")).get("login"))
        comment_assoc = _as_str(comment.get("author_association")).upper() or None
        return [
            PullRequestEvent(
                delivery_id=delivery_id,
                github_event=event_name,
                action=action,
                received_at=ts,
                source=source,
                repository=repository,
                pr_number=_as_int(issue.get("number")),
                pr_title=_as_str(issue.get("title")),
                pr_url=pr_url,
                pr_state=_as_str(issue.get("state")),
                pr_draft=_as_bool(issue.get("draft")),
                pr_merged=None,
                pr_is_fork=None,
                pr_author=pr_author,
                sender=sender,
                author_association=comment_assoc,
                labels=_extract_labels(issue.get("labels")),
                comment_body=_as_str(comment.get("body")) or None,
                comment_url=_as_str(comment.get("html_url")) or None,
            )
        ]

    if event_name == "status":
        sha = _as_str(payload.get("sha"))
        context = _as_str(payload.get("context"))
        state_val = _as_str(payload.get("state")).lower()
        if not sha or not context or not state_val:
            return []
        check_status_val = "in_progress" if state_val == "pending" else "completed"
        check_conclusion_val = None if state_val == "pending" else state_val
        branches = _as_list(payload.get("branches"))
        first_branch = _as_str(_as_dict(branches[0]).get("name")) if branches else ""
        status_ts = _as_str(payload.get("updated_at")) or _as_str(payload.get("created_at")) or None
        status_id = _as_int(payload.get("id"))
        return [
            PullRequestEvent(
                delivery_id=delivery_id,
                github_event=event_name,
                action=state_val,
                received_at=ts,
                source=source,
                repository=repository,
                pr_number=None,
                sender=sender,
                head_branch=first_branch,
                head_sha=sha,
                check_name=context,
                check_status=check_status_val,
                check_conclusion=check_conclusion_val,
                comment_body=_as_str(payload.get("description")) or None,
                comment_url=_as_str(payload.get("target_url")) or None,
                github_updated_at=status_ts,
                check_run_id=status_id,
            )
        ]

    # check_run / check_suite
    check_obj = _as_dict(payload.get("check_run" if event_name == "check_run" else "check_suite"))
    if not check_obj:
        return []
    raw_prs = _as_list(check_obj.get("pull_requests"))
    if not raw_prs:
        return []

    check_name = _as_str(check_obj.get("name")) or None
    check_status = _as_str(check_obj.get("status")).lower() or None
    check_conclusion = _as_str(check_obj.get("conclusion")).lower() or None
    check_url = _as_str(check_obj.get("html_url")) or None
    default_head_sha = _as_str(check_obj.get("head_sha"))
    default_head_branch = _as_str(check_obj.get("head_branch"))
    check_ts = (
        _as_str(check_obj.get("completed_at"))
        or _as_str(check_obj.get("updated_at"))
        or _as_str(check_obj.get("started_at"))
        or _as_str(check_obj.get("created_at"))
        or None
    )
    check_id = _as_int(check_obj.get("id"))
    suite_id = _as_int(_as_dict(check_obj.get("check_suite")).get("id")) if event_name == "check_run" else check_id
    repo_html_url = _as_str(repo_dict.get("html_url")).rstrip("/")

    events: list[PullRequestEvent] = []
    for raw_pr in raw_prs:
        pr_item = _as_dict(raw_pr)
        pr_num = _as_int(pr_item.get("number"))
        if pr_num is None:
            continue
        base = _as_dict(pr_item.get("base"))
        head = _as_dict(pr_item.get("head"))
        base_repo_id = _as_int(_as_dict(base.get("repo")).get("id"))
        head_repo_id = _as_int(_as_dict(head.get("repo")).get("id"))
        check_pr_is_fork: bool | None = None
        if base_repo_id is not None and head_repo_id is not None:
            check_pr_is_fork = base_repo_id != head_repo_id
        pr_url = _as_str(pr_item.get("html_url")) or (
            f"{repo_html_url}/pull/{pr_num}" if repo_html_url else f"https://github.com/{repository}/pull/{pr_num}"
        )
        events.append(
            PullRequestEvent(
                delivery_id=delivery_id,
                github_event=event_name,
                action=action,
                received_at=ts,
                source=source,
                repository=repository,
                pr_number=pr_num,
                pr_url=pr_url,
                pr_is_fork=check_pr_is_fork,
                sender=sender,
                base_branch=_as_str(base.get("ref")),
                head_branch=_as_str(head.get("ref")) or default_head_branch,
                head_sha=default_head_sha or _as_str(head.get("sha")),
                check_name=check_name,
                check_status=check_status,
                check_conclusion=check_conclusion,
                comment_url=check_url,
                github_updated_at=check_ts,
                check_run_id=check_id,
                check_suite_id=suite_id,
            )
        )
    return events
