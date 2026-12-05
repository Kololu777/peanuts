"""Tests for GitHub signature verification, event normalization, and rule matching."""

from __future__ import annotations

import hashlib
import hmac

from bots.github_pr.config import RuleConfig
from bots.github_pr.events import normalize_github_event, verify_github_signature
from bots.github_pr.runner import rule_matches_event


def _make_pr_payload(
    *,
    action: str = "opened",
    repo: str = "Kololu777/peanuts",
    number: int = 42,
    draft: bool = False,
    merged: bool = False,
    author: str = "alice",
    sender: str = "alice",
    base: str = "main",
    head: str = "feat/sub",
    labels: list[str] | None = None,
) -> dict[str, object]:
    return {
        "action": action,
        "repository": {"full_name": repo, "html_url": f"https://github.com/{repo}"},
        "sender": {"login": sender},
        "pull_request": {
            "number": number,
            "title": "Add PR subscriber bot",
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "state": "closed" if action == "closed" else "open",
            "draft": draft,
            "merged": merged,
            "user": {"login": author},
            "base": {"ref": base},
            "head": {"ref": head, "sha": "deadbeef1234"},
            "labels": [{"name": lbl} for lbl in (labels or [])],
        },
    }


def test_verify_github_signature() -> None:
    secret = "super-secret"
    body = b'{"action":"opened"}'
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

    assert verify_github_signature(secret, body, f"sha256={digest}") is True
    assert verify_github_signature(secret, body, f"sha256={digest.upper()}") is True
    assert verify_github_signature("wrong", body, f"sha256={digest}") is False
    assert verify_github_signature(secret, body, f"sha1={digest}") is False
    assert verify_github_signature(secret, body, None) is False
    assert verify_github_signature(secret, body, "sha256=short") is False


def test_normalize_pull_request_and_merged_alias() -> None:
    events = normalize_github_event(
        "pull_request",
        _make_pr_payload(action="closed", merged=True, labels=["enhancement", "bot"]),
        delivery_id="d-1",
    )
    assert len(events) == 1
    ev = events[0]
    assert ev.repository == "Kololu777/peanuts"
    assert ev.pr_number == 42
    assert ev.is_merged_event is True
    assert ev.labels == ("enhancement", "bot")

    merged_rule = RuleConfig(name="on-merge", repos=("kololu777/*",), actions=("merged",))
    assert rule_matches_event(merged_rule, ev) is True

    # Closed without merging must NOT match `actions = ["merged"]`
    unmerged = normalize_github_event(
        "pull_request",
        _make_pr_payload(action="closed", merged=False),
        delivery_id="d-2",
    )[0]
    assert unmerged.is_merged_event is False
    assert rule_matches_event(merged_rule, unmerged) is False


def test_normalize_issue_comment_filters_non_pr_issues() -> None:
    regular_issue_payload: dict[str, object] = {
        "action": "created",
        "repository": {"full_name": "Kololu777/peanuts"},
        "sender": {"login": "bob"},
        "issue": {"number": 10, "title": "Bug report", "state": "open", "user": {"login": "alice"}},
        "comment": {"body": "me too", "html_url": "https://github.com/Kololu777/peanuts/issues/10#issuecomment-1"},
    }
    assert normalize_github_event("issue_comment", regular_issue_payload, delivery_id="d-issue") == []

    pr_comment_payload: dict[str, object] = {
        "action": "created",
        "repository": {"full_name": "Kololu777/peanuts"},
        "sender": {"login": "bob"},
        "issue": {
            "number": 42,
            "title": "PR title",
            "state": "open",
            "user": {"login": "alice"},
            "pull_request": {"html_url": "https://github.com/Kololu777/peanuts/pull/42"},
        },
        "comment": {"body": "LGTM!", "html_url": "https://github.com/Kololu777/peanuts/pull/42#issuecomment-2"},
    }
    events = normalize_github_event("issue_comment", pr_comment_payload, delivery_id="d-pr-comment")
    assert len(events) == 1
    assert events[0].pr_number == 42
    assert events[0].comment_body == "LGTM!"


def test_normalize_review_and_review_comment() -> None:
    review_payload = _make_pr_payload(action="submitted", sender="reviewer")
    review_payload["review"] = {
        "state": "CHANGES_REQUESTED",
        "body": "Please add a test.",
        "html_url": "https://github.com/Kololu777/peanuts/pull/42#pullrequestreview-1",
    }
    rev = normalize_github_event("pull_request_review", review_payload, delivery_id="d-rev")[0]
    assert rev.review_state == "changes_requested"
    assert rev.comment_body == "Please add a test."

    rule = RuleConfig(
        name="rev-watch",
        repos=("Kololu777/peanuts",),
        events=("pull_request_review",),
        review_states=("changes_requested",),
    )
    assert rule_matches_event(rule, rev) is True

    rc_payload = _make_pr_payload(action="created", sender="reviewer")
    rc_payload["comment"] = {
        "body": "Nit: rename variable",
        "path": "src/bots/github_pr/runner.py",
        "html_url": "https://github.com/Kololu777/peanuts/pull/42#discussion_r1",
    }
    rc = normalize_github_event("pull_request_review_comment", rc_payload, delivery_id="d-rc")[0]
    assert rc.comment_path == "src/bots/github_pr/runner.py"
    assert rc.comment_body == "Nit: rename variable"


def test_normalize_check_run_emits_per_pr_or_empty() -> None:
    no_pr_payload: dict[str, object] = {
        "action": "completed",
        "repository": {"full_name": "Kololu777/peanuts", "html_url": "https://github.com/Kololu777/peanuts"},
        "sender": {"login": "github-actions[bot]"},
        "check_run": {
            "name": "pytest",
            "status": "completed",
            "conclusion": "failure",
            "head_sha": "abc123",
            "pull_requests": [],
        },
    }
    assert normalize_github_event("check_run", no_pr_payload, delivery_id="d-check-0") == []

    with_prs_payload: dict[str, object] = {
        "action": "completed",
        "repository": {"full_name": "Kololu777/peanuts", "html_url": "https://github.com/Kololu777/peanuts"},
        "sender": {"login": "github-actions[bot]"},
        "check_run": {
            "name": "pytest",
            "status": "completed",
            "conclusion": "failure",
            "html_url": "https://github.com/Kololu777/peanuts/runs/999",
            "head_sha": "abc123",
            "pull_requests": [
                {"number": 7, "base": {"ref": "main"}, "head": {"ref": "feat/a", "sha": "abc123"}},
                {"number": 8, "base": {"ref": "dev"}, "head": {"ref": "feat/b", "sha": "abc123"}},
            ],
        },
    }
    evs = normalize_github_event("check_run", with_prs_payload, delivery_id="d-check-1")
    assert [e.pr_number for e in evs] == [7, 8]
    assert evs[0].check_name == "pytest"
    assert evs[0].check_conclusion == "failure"

    ci_rule = RuleConfig(
        name="ci-fail-main",
        repos=("Kololu777/peanuts",),
        events=("check_run",),
        actions=("completed",),
        base_branches=("main",),
        check_conclusions=("failure",),
    )
    assert rule_matches_event(ci_rule, evs[0]) is True
    assert rule_matches_event(ci_rule, evs[1]) is False


def test_rule_filters_draft_branch_labels_authors_senders() -> None:
    ev = normalize_github_event(
        "pull_request",
        _make_pr_payload(
            action="opened",
            draft=True,
            author="alice",
            sender="bot-user",
            base="release/1.0",
            head="feat/widget",
            labels=["Urgent"],
        ),
        delivery_id="d-f",
    )[0]

    assert rule_matches_event(RuleConfig(name="r", repos=("Kololu777/peanuts",), ignore_drafts=True), ev) is False
    assert (
        rule_matches_event(
            RuleConfig(
                name="r",
                repos=("Kololu777/peanuts",),
                base_branches=("release/*",),
                head_branches=("feat/*",),
                labels=("urgent",),
                authors=("alice",),
            ),
            ev,
        )
        is True
    )
    assert (
        rule_matches_event(RuleConfig(name="r", repos=("Kololu777/peanuts",), ignore_authors=("alice",)), ev) is False
    )
    assert (
        rule_matches_event(RuleConfig(name="r", repos=("Kololu777/peanuts",), ignore_senders=("bot-user",)), ev)
        is False
    )
    assert rule_matches_event(RuleConfig(name="r", repos=("Kololu777/peanuts",), enabled=False), ev) is False
