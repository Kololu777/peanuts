"""Tests for Claude Cloud, Codex Cloud, and dedicated GitHub PR feed adapters."""

from __future__ import annotations

import base64
import json
import subprocess
from unittest.mock import patch

import pytest

from bots.rss.cloud import (
    CloudAdapterError,
    build_cloud_watch_prompt,
    collect_github_pr_feed,
    dispatch_claude_cloud,
    dispatch_codex_cloud,
    extract_file_from_unified_diff,
    poll_codex_cloud_task,
)
from bots.rss.models import CloudTaskRecord, SourceConfig


def test_build_cloud_watch_prompt_includes_security_rules_and_pr_instructions() -> None:
    src = SourceConfig(
        name="ai-watch",
        type="cloud_watch",
        provider="claude_cloud",
        targets=("https://example.com/changelog",),
        topic="AI tooling",
        output_file="feeds/ai-watch.json",
        github_repo="alice/my-rss-feeds",
        pr_branch_prefix="rss/",
        pr_label="rss-feed",
    )
    prompt = build_cloud_watch_prompt(src)
    assert "UNTRUSTED DATA" in prompt
    assert "feeds/ai-watch.json" in prompt
    assert "alice/my-rss-feeds" in prompt
    assert "`rss-feed`" in prompt
    assert "https://example.com/changelog" in prompt


def test_extract_file_from_unified_diff_only_reads_target_file() -> None:
    feed_json = json.dumps(
        {
            "version": "https://jsonfeed.org/version/1.1",
            "title": "watch",
            "items": [{"id": "1", "title": "Hello", "url": "https://example.com/1"}],
        },
        indent=2,
    )
    plus_lines = "\n".join(f"+{line}" for line in feed_json.splitlines())
    diff = f"""diff --git a/evil.sh b/evil.sh
new file mode 100644
--- /dev/null
+++ b/evil.sh
@@ -0,0 +1 @@
+rm -rf /
diff --git a/feeds/watch.json b/feeds/watch.json
new file mode 100644
--- /dev/null
+++ b/feeds/watch.json
@@ -0,0 +1,{len(feed_json.splitlines())} @@
{plus_lines}
"""
    extracted = extract_file_from_unified_diff(diff, "feeds/watch.json")
    parsed = json.loads(extracted)
    assert parsed["items"][0]["title"] == "Hello"

    # Rejects partial hunk diff that does not reconstruct complete JSON
    partial_diff = """diff --git a/feeds/watch.json b/feeds/watch.json
--- a/feeds/watch.json
+++ b/feeds/watch.json
@@ -4,3 +4,4 @@
   "items": [
+    {"id": "2", "title": "New", "url": "https://example.com/2"}
"""
    with pytest.raises(CloudAdapterError, match="complete JSON"):
        extract_file_from_unified_diff(partial_diff, "feeds/watch.json")


def test_codex_cloud_dispatch_and_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_ENV", "env_abc123")
    src = SourceConfig(
        name="codex-watch",
        type="cloud_watch",
        provider="codex_cloud",
        env_id="${CODEX_ENV}",
        targets=("https://example.com/releases",),
        output_file="feeds/codex-watch.json",
        tags=("release",),
    )

    feed_json = json.dumps(
        {
            "version": "https://jsonfeed.org/version/1.1",
            "title": "codex-watch",
            "items": [
                {
                    "id": "rel-1",
                    "title": "v1.2.0 Released",
                    "url": "https://example.com/releases/1.2.0",
                    "summary": "Bug fixes.",
                }
            ],
        },
        indent=2,
    )
    diff_out = (
        "diff --git a/feeds/codex-watch.json b/feeds/codex-watch.json\n"
        "--- /dev/null\n"
        "+++ b/feeds/codex-watch.json\n"
        "@@ -0,0 +1,10 @@\n" + "\n".join(f"+{line}" for line in feed_json.splitlines()) + "\n"
    )

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["codex", "cloud", "exec"]:
            assert "--env" in cmd and "env_abc123" in cmd
            return subprocess.CompletedProcess(cmd, 0, stdout='{"task_id": "task_9999"}', stderr="")
        if cmd[:3] == ["codex", "cloud", "status"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"status": "completed"}', stderr="")
        if cmd[:3] == ["codex", "cloud", "diff"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=diff_out, stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    with patch("bots.rss.cloud.subprocess.run", side_effect=fake_run):
        dispatch = dispatch_codex_cloud(src)
        assert dispatch.task_id == "task_9999"
        assert dispatch.status == "dispatched"

        task = CloudTaskRecord(
            task_id="task_9999",
            source_name="codex-watch",
            provider="codex_cloud",
            status="pending",
            created_at="2026-12-09T00:00:00+00:00",
            updated_at="2026-12-09T00:00:00+00:00",
        )
        status, items = poll_codex_cloud_task(src, task)
        assert status == "completed"
        assert len(items) == 1
        assert items[0].title == "v1.2.0 Released"
        assert items[0].tags == ("release",)


def test_claude_cloud_pull_only_dispatch() -> None:
    src = SourceConfig(
        name="claude-watch",
        type="cloud_watch",
        provider="claude_cloud",
        github_repo="alice/my-rss-feeds",
        output_file="feeds/claude-watch.json",
    )
    outcome = dispatch_claude_cloud(src)
    assert outcome.status == "skipped"
    assert outcome.task_id is None


def test_collect_github_pr_feed_filters_and_dedups() -> None:
    src = SourceConfig(
        name="favorite-sites",
        type="cloud_watch",
        provider="github_pr",
        github_repo="alice/my-rss-feeds",
        pr_branch_prefix="rss/",
        pr_label="rss-feed",
        output_file="feeds/favorite-sites.json",
        tags=("watch",),
    )

    feed_payload = json.dumps(
        {
            "version": "https://jsonfeed.org/version/1.1",
            "title": "favorite-sites",
            "items": [
                {
                    "id": "post-42",
                    "title": "Cloud Crawled Post",
                    "url": "https://example.com/post-42",
                    "summary": "Found via isolated cloud sandbox.",
                    "date_published": "2026-12-09T02:00:00Z",
                }
            ],
        }
    ).encode("utf-8")

    def fake_gh_api(endpoint: str, **_kwargs: object) -> object:
        if endpoint.startswith("repos/alice/my-rss-feeds/pulls?"):
            return [
                {
                    "number": 10,
                    "head": {"ref": "rss/favorite-sites-20261209", "sha": "abc123"},
                    "labels": [{"name": "rss-feed"}],
                },
                {
                    "number": 9,
                    "head": {"ref": "other-branch", "sha": "def456"},
                    "labels": [{"name": "rss-feed"}],
                },
            ]
        if endpoint.startswith("repos/alice/my-rss-feeds/pulls/10/files"):
            return [{"filename": "feeds/favorite-sites.json"}]
        if endpoint.startswith("repos/alice/my-rss-feeds/contents/feeds/favorite-sites.json"):
            return {
                "encoding": "base64",
                "content": base64.b64encode(feed_payload).decode("ascii"),
            }
        raise AssertionError(f"Unexpected endpoint: {endpoint}")

    with patch("bots.rss.cloud._github_api_get_json", side_effect=fake_gh_api):
        outcome = collect_github_pr_feed(src, already_processed=set())
        assert outcome.status == "ok"
        assert outcome.pr_number == 10
        assert len(outcome.items) == 1
        assert outcome.items[0].title == "Cloud Crawled Post"
        assert outcome.processed_prs == (("alice/my-rss-feeds", 10, "abc123"),)

        # Second run with same (pr_number, head_sha) is skipped
        second = collect_github_pr_feed(src, already_processed={(10, "abc123")})
        assert second.status == "not_modified"
