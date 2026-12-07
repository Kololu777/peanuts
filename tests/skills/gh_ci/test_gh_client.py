"""Offline unit tests for `skills.gh_ci.gh_client` and URL/log helpers."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from skills.gh_ci.gh_client import (
    CommandResult,
    GHCIError,
    fetch_pr_ci_report,
    list_open_prs_ci,
    parse_buildkite_url,
    parse_github_actions_url,
    strip_ansi,
    trim_log_excerpt,
    watch_pr_ci,
)


def test_url_parsers() -> None:
    gh_ref = parse_github_actions_url("https://github.com/Kololu777/peanuts/actions/runs/123456/job/987654")
    assert gh_ref is not None
    assert gh_ref.repository == "Kololu777/peanuts"
    assert gh_ref.run_id == 123456
    assert gh_ref.job_id == 987654

    gh_run_only = parse_github_actions_url("https://github.com/org/repo/actions/runs/555")
    assert gh_run_only is not None
    assert gh_run_only.run_id == 555
    assert gh_run_only.job_id is None
    assert parse_github_actions_url("https://example.com/other") is None

    bk_ref = parse_buildkite_url("https://buildkite.com/my-org/my-pipe/builds/789#job-uuid-1")
    assert bk_ref is not None
    assert bk_ref.organization == "my-org"
    assert bk_ref.pipeline == "my-pipe"
    assert bk_ref.build_number == 789
    assert bk_ref.job_id == "job-uuid-1"
    assert parse_buildkite_url("https://github.com/a/b/actions/runs/1") is None


def test_strip_ansi_and_trim_log_excerpt() -> None:
    raw_lines = [f"line {i}" for i in range(1, 150)]
    raw_lines[40] = "\x1b[31mAssertionError: expected 200 got 500\x1b[0m"
    raw = "\n".join(raw_lines)

    assert "\x1b" not in strip_ansi(raw)
    trimmed = trim_log_excerpt(raw, max_lines=30)
    assert "AssertionError: expected 200 got 500" in trimmed
    assert "line 149" in trimmed
    assert "omitted" in trimmed


def test_fetch_pr_ci_report_with_actions_and_buildkite() -> None:
    pr_payload = {
        "number": 42,
        "title": "Add gh_ci inspector",
        "url": "https://github.com/Kololu777/peanuts/pull/42",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefName": "feat/gh-ci",
        "headRefOid": "abcdef1234567890",
        "author": {"login": "ko"},
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "pytest",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "detailsUrl": "https://github.com/Kololu777/peanuts/actions/runs/1001/job/2001",
                "startedAt": "2026-12-05T10:00:00Z",
                "completedAt": "2026-12-05T10:01:30Z",
            },
            {
                "__typename": "CheckRun",
                "name": "ruff",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "detailsUrl": "https://github.com/Kololu777/peanuts/actions/runs/1001/job/2002",
                "startedAt": "2026-12-05T10:00:00Z",
                "completedAt": "2026-12-05T10:00:15Z",
            },
            {
                "__typename": "StatusContext",
                "context": "buildkite/peanuts-ci",
                "state": "FAILURE",
                "description": "Build #88 failed",
                "targetUrl": "https://buildkite.com/acme/peanuts-ci/builds/88",
            },
        ],
    }

    run_view_payload = {
        "workflowName": "CI",
        "headSha": "abcdef1234567890",
        "jobs": [
            {
                "databaseId": 2001,
                "name": "pytest",
                "steps": [
                    {
                        "name": "Checkout",
                        "number": 1,
                        "status": "completed",
                        "conclusion": "success",
                        "startedAt": "2026-12-05T10:00:00Z",
                        "completedAt": "2026-12-05T10:00:05Z",
                    },
                    {
                        "name": "Run pytest",
                        "number": 2,
                        "status": "completed",
                        "conclusion": "failure",
                        "startedAt": "2026-12-05T10:00:05Z",
                        "completedAt": "2026-12-05T10:01:30Z",
                    },
                ],
            }
        ],
    }

    annotations_payload = [
        {
            "path": "tests/test_sample.py",
            "start_line": 17,
            "end_line": 17,
            "annotation_level": "failure",
            "title": "AssertionError",
            "message": "assert 1 == 2",
        }
    ]

    called_cmds: list[list[str]] = []

    def fake_runner(cmd: Sequence[str], cwd: Path | None, timeout: float) -> CommandResult:
        del cwd, timeout
        cmd_list = list(cmd)
        called_cmds.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "view"]:
            return CommandResult(0, json.dumps(pr_payload), "")
        if cmd_list[:4] == ["gh", "run", "view", "1001"] and "--json" in cmd_list:
            return CommandResult(0, json.dumps(run_view_payload), "")
        if cmd_list[:3] == ["gh", "api", "repos/Kololu777/peanuts/actions/runs/1001"]:
            return CommandResult(0, ".github/workflows/ci.yml\n", "")
        if cmd_list[:3] == ["gh", "api", "repos/Kololu777/peanuts/check-runs/2001/annotations"]:
            return CommandResult(0, json.dumps(annotations_payload), "")
        if cmd_list[:4] == ["gh", "run", "view", "1001"] and "--log-failed" in cmd_list:
            return CommandResult(0, "FAILED tests/test_sample.py::test_eq - AssertionError: assert 1 == 2\n", "")
        raise AssertionError(f"Unexpected command: {cmd_list}")

    bk_build_payload = {
        "commit": "abcdef1234567890",
        "jobs": [
            {"id": "w1", "type": "waiter"},
            {
                "id": "bk-job-1",
                "type": "script",
                "name": ":pytest: unit tests",
                "state": "failed",
                "started_at": "2026-12-05T10:00:00Z",
                "finished_at": "2026-12-05T10:00:45Z",
                "web_url": "https://buildkite.com/acme/peanuts-ci/builds/88#bk-job-1",
            },
        ],
    }

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> tuple[int, str]:
        del timeout
        assert headers["Authorization"] == "Bearer bk-secret"
        if url.endswith("/builds/88"):
            return 200, json.dumps(bk_build_payload)
        if url.endswith("/builds/88/jobs/bk-job-1/log"):
            return 200, json.dumps({"content": "ERROR: Buildkite test failed on line 9\n"})
        raise AssertionError(f"Unexpected URL: {url}")

    report = fetch_pr_ci_report(
        "42",
        buildkite_token="bk-secret",
        runner=fake_runner,
        http_fetcher=fake_http,
    )

    assert report.overall == "failing"
    assert report.counts == {"pass": 1, "fail": 2, "pending": 0, "skipping": 0, "cancel": 0, "total": 3}
    assert report.workflow_paths == (".github/workflows/ci.yml",)

    by_name = {c.name: c for c in report.checks}
    pytest_chk = by_name["pytest"]
    assert pytest_chk.provider == "github_actions"
    assert pytest_chk.workflow_path == ".github/workflows/ci.yml"
    assert [s.name for s in pytest_chk.steps] == ["Checkout", "Run pytest"]
    assert len(pytest_chk.annotations) == 1
    assert pytest_chk.annotations[0].path == "tests/test_sample.py"
    assert pytest_chk.log_excerpt is not None
    assert "AssertionError: assert 1 == 2" in pytest_chk.log_excerpt

    bk_chk = by_name["buildkite/peanuts-ci"]
    assert bk_chk.provider == "buildkite"
    assert len(bk_chk.steps) == 1
    assert bk_chk.steps[0].name == ":pytest: unit tests"
    assert bk_chk.log_excerpt is not None
    assert "Buildkite test failed on line 9" in bk_chk.log_excerpt

    # Passing `ruff` check was not queried for steps (include_all_steps=False), and run 1001 fetched only once.
    run_view_json_calls = [c for c in called_cmds if c[:4] == ["gh", "run", "view", "1001"] and "--json" in c]
    assert len(run_view_json_calls) == 1


def test_buildkite_without_token_sets_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BUILDKITE_API_TOKEN", raising=False)
    pr_payload = {
        "number": 7,
        "title": "BK only",
        "url": "https://github.com/org/repo/pull/7",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefName": "feat/bk",
        "headRefOid": "11112222",
        "author": {"login": "ko"},
        "statusCheckRollup": [
            {
                "__typename": "StatusContext",
                "context": "buildkite/ci",
                "state": "FAILURE",
                "targetUrl": "https://buildkite.com/org/ci/builds/12",
            }
        ],
    }

    def fake_runner(cmd: Sequence[str], cwd: Path | None, timeout: float) -> CommandResult:
        del cmd, cwd, timeout
        return CommandResult(0, json.dumps(pr_payload), "")

    report = fetch_pr_ci_report("7", runner=fake_runner)
    assert report.overall == "failing"
    assert report.checks[0].external_hint is not None
    assert "BUILDKITE_API_TOKEN" in report.checks[0].external_hint


def test_list_open_prs_ci_filters_by_only() -> None:
    prs = [
        {
            "number": 1,
            "title": "Green PR",
            "url": "https://github.com/o/r/pull/1",
            "state": "OPEN",
            "isDraft": False,
            "headRefName": "feat/green",
            "headRefOid": "aaa",
            "author": {"login": "ko"},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}
            ],
        },
        {
            "number": 2,
            "title": "Red PR",
            "url": "https://github.com/o/r/pull/2",
            "state": "OPEN",
            "isDraft": True,
            "headRefName": "feat/red",
            "headRefOid": "bbb",
            "author": {"login": "ko"},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}
            ],
        },
    ]

    def fake_runner(cmd: Sequence[str], cwd: Path | None, timeout: float) -> CommandResult:
        del cwd, timeout
        assert cmd[:3] == ["gh", "pr", "list"]
        return CommandResult(0, json.dumps(prs), "")

    failing_only = list_open_prs_ci(only="failing", runner=fake_runner)
    assert [e.number for e in failing_only] == [2]
    assert failing_only[0].failing_checks == ("test",)


def test_watch_pr_ci_polls_until_settled_and_handles_timeout() -> None:
    polls = {"count": 0}

    def fake_runner(cmd: Sequence[str], cwd: Path | None, timeout: float) -> CommandResult:
        del cwd, timeout
        if cmd[:3] == ["gh", "pr", "view"]:
            polls["count"] += 1
            status = "IN_PROGRESS" if polls["count"] == 1 else "COMPLETED"
            conclusion = None if polls["count"] == 1 else "SUCCESS"
            payload = {
                "number": 9,
                "title": "Watch PR",
                "url": "https://github.com/o/r/pull/9",
                "state": "OPEN",
                "isDraft": False,
                "baseRefName": "main",
                "headRefName": "feat/watch",
                "headRefOid": "ccc",
                "author": {"login": "ko"},
                "statusCheckRollup": [
                    {"__typename": "CheckRun", "name": "ci", "status": status, "conclusion": conclusion}
                ],
            }
            return CommandResult(0, json.dumps(payload), "")
        return CommandResult(0, "{}", "")

    sleeps: list[float] = []
    now = {"t": 0.0}

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        now["t"] += sec

    report, timed_out = watch_pr_ci(
        "9",
        interval_seconds=5.0,
        timeout_seconds=60.0,
        runner=fake_runner,
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: now["t"],
    )
    assert timed_out is False
    assert report.overall == "passing"
    assert sleeps == [5.0]

    # Timeout case when always pending
    def always_pending(cmd: Sequence[str], cwd: Path | None, timeout: float) -> CommandResult:
        del cmd, cwd, timeout
        payload = {
            "number": 10,
            "title": "Slow PR",
            "url": "https://github.com/o/r/pull/10",
            "state": "OPEN",
            "isDraft": False,
            "baseRefName": "main",
            "headRefName": "feat/slow",
            "headRefOid": "ddd",
            "author": {"login": "ko"},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "ci", "status": "IN_PROGRESS", "conclusion": None}
            ],
        }
        return CommandResult(0, json.dumps(payload), "")

    t_clock = {"t": 0.0}

    def tick_sleep(sec: float) -> None:
        t_clock["t"] += sec

    rep2, timed_out2 = watch_pr_ci(
        "10",
        interval_seconds=10.0,
        timeout_seconds=15.0,
        runner=always_pending,
        sleep_fn=tick_sleep,
        monotonic_fn=lambda: t_clock["t"],
    )
    assert timed_out2 is True
    assert rep2.overall == "pending"


def test_gh_error_raises_ghci_error() -> None:
    def failing_runner(cmd: Sequence[str], cwd: Path | None, timeout: float) -> CommandResult:
        del cmd, cwd, timeout
        return CommandResult(1, "", "no pull requests found for branch")

    with pytest.raises(GHCIError, match="no pull requests found"):
        fetch_pr_ci_report(runner=failing_runner)


def test_strip_ansi_removes_osc52_and_control_chars() -> None:
    raw = "ok\x1b]52;c;cHduZWQ=\x07\x1b]8;;https://evil.test\x1b\\link\x08\x07\tkeep\nline2"
    cleaned = strip_ansi(raw)
    assert "\x1b" not in cleaned
    assert "\x07" not in cleaned
    assert "\x08" not in cleaned
    assert "cHduZWQ=" not in cleaned
    assert "\tkeep\nline2" in cleaned


def test_trim_log_excerpt_respects_small_max_lines() -> None:
    raw = "\n".join(f"line {i}" for i in range(100))
    for limit in (1, 3, 5, 10):
        out = trim_log_excerpt(raw, max_lines=limit)
        assert len(out.splitlines()) <= limit


def test_url_parsers_reject_untrusted_host_and_traversal() -> None:
    assert parse_github_actions_url("https://evil.example/org/repo/actions/runs/123") is None
    assert parse_buildkite_url("https://buildkite.com/../secret/builds/1") is None
    assert parse_buildkite_url("https://buildkite.com/org/pipe?x=1/builds/1") is None
    assert parse_buildkite_url("http://buildkite.com/org/pipe/builds/1") is None


def test_watch_waits_for_none_grace_and_pending_checks_and_avoids_refetch_drift() -> None:
    # Poll 1: no checks yet ("none") -> must NOT exit immediately
    # Poll 2: c1 failed, c2 pending -> must NOT exit while c2 is still pending
    # Poll 3: c1 failed, c2 passed -> settled! Enriches logs without a 4th `gh pr view`
    polls = {"view_calls": 0}

    def fake_runner(cmd: Sequence[str], cwd: Path | None, timeout: float) -> CommandResult:
        del cwd, timeout
        if cmd[:3] == ["gh", "pr", "view"]:
            assert "--" in cmd and cmd[-1] == "99"
            polls["view_calls"] += 1
            if polls["view_calls"] == 1:
                rollup: list[dict[str, object]] = []
            elif polls["view_calls"] == 2:
                rollup = [
                    {
                        "__typename": "CheckRun",
                        "name": "lint",
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/o/r/actions/runs/77/job/88",
                    },
                    {"__typename": "CheckRun", "name": "test", "status": "IN_PROGRESS", "conclusion": None},
                ]
            else:
                rollup = [
                    {
                        "__typename": "CheckRun",
                        "name": "lint",
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/o/r/actions/runs/77/job/88",
                    },
                    {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
                ]
            return CommandResult(
                0,
                json.dumps(
                    {
                        "number": 99,
                        "title": "Watch robustness",
                        "url": "https://github.com/o/r/pull/99",
                        "state": "OPEN",
                        "isDraft": False,
                        "baseRefName": "main",
                        "headRefName": "feat/x",
                        "headRefOid": "1111111",
                        "author": {"login": "ko"},
                        "statusCheckRollup": rollup,
                    }
                ),
                "",
            )
        if cmd[:4] == ["gh", "run", "view", "77"] and "--json" in cmd:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "workflowName": "CI",
                        "headSha": "1111111",
                        "jobs": [{"databaseId": 88, "name": "lint", "steps": []}],
                    }
                ),
                "",
            )
        if cmd[:3] == ["gh", "api", "repos/o/r/actions/runs/77"]:
            return CommandResult(0, ".github/workflows/ci.yml\n", "")
        if cmd[:3] == ["gh", "api", "repos/o/r/check-runs/88/annotations"]:
            return CommandResult(0, "[]", "")
        if cmd[:4] == ["gh", "run", "view", "77"] and "--log-failed" in cmd:
            return CommandResult(0, "ERROR: lint failed\n", "")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    clock = {"t": 0.0}

    def tick_sleep(sec: float) -> None:
        clock["t"] += sec

    report, timed_out = watch_pr_ci(
        "99",
        interval_seconds=5.0,
        timeout_seconds=60.0,
        none_grace_seconds=20.0,
        include_failed_logs=True,
        runner=fake_runner,
        sleep_fn=tick_sleep,
        monotonic_fn=lambda: clock["t"],
    )
    assert timed_out is False
    assert report.overall == "failing"
    assert report.counts["pending"] == 0
    # Exactly 3 `gh pr view` calls (no 4th refetch call that could drift to a new head_sha!)
    assert polls["view_calls"] == 3
    lint_item = next(c for c in report.checks if c.name == "lint")
    assert lint_item.log_excerpt == "ERROR: lint failed"


def test_buildkite_commit_mismatch_is_skipped_and_log_timeout_becomes_warning() -> None:
    pr_payload = {
        "number": 50,
        "title": "Mismatch test",
        "url": "https://github.com/o/r/pull/50",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefName": "feat/m",
        "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "author": {"login": "ko"},
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "pytest",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "detailsUrl": "https://github.com/o/r/actions/runs/501/job/601",
            },
            {
                "__typename": "StatusContext",
                "context": "buildkite/ci",
                "state": "FAILURE",
                "targetUrl": "https://buildkite.com/org/pipe/builds/9",
            },
        ],
    }

    def fake_runner(cmd: Sequence[str], cwd: Path | None, timeout: float) -> CommandResult:
        del cwd, timeout
        if cmd[:3] == ["gh", "pr", "view"]:
            return CommandResult(0, json.dumps(pr_payload), "")
        if cmd[:4] == ["gh", "run", "view", "501"] and "--json" in cmd:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "workflowName": "CI",
                        "headSha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        "jobs": [{"databaseId": 601, "name": "pytest", "steps": []}],
                    }
                ),
                "",
            )
        if cmd[:3] == ["gh", "api", "repos/o/r/actions/runs/501"]:
            raise GHCIError("timed out")
        if cmd[:3] == ["gh", "api", "repos/o/r/check-runs/601/annotations"]:
            raise GHCIError("annotations timed out")
        if cmd[:4] == ["gh", "run", "view", "501"] and "--log-failed" in cmd:
            raise GHCIError("log timed out")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> tuple[int, str]:
        del headers, timeout
        assert url.endswith("/builds/9")
        return 200, json.dumps({"commit": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "jobs": []})

    report = fetch_pr_ci_report("50", buildkite_token="tok", runner=fake_runner, http_fetcher=fake_http)
    assert report.overall == "failing"
    assert any("does not match PR head" in w for w in report.warnings)
    assert any("annotations" in w for w in report.warnings)
    assert any("failed log" in w for w in report.warnings)


def test_completed_null_and_broken_classified_as_fail() -> None:
    from skills.gh_ci.models import classify_check_bucket

    assert classify_check_bucket("completed", None) == "fail"
    assert classify_check_bucket("completed", "broken") == "fail"


def test_trim_log_excerpt_exact_omitted_count_and_no_silent_drop() -> None:
    raw = "\n".join(f"line {i}" for i in range(1, 11))
    trimmed = trim_log_excerpt(raw, max_lines=4)
    out_lines = trimmed.splitlines()
    assert len(out_lines) == 4
    assert out_lines == [
        "... (7 earlier line(s) omitted) ...",
        "line 8",
        "line 9",
        "line 10",
    ]


def test_watch_resets_none_grace_on_sha_change_and_fetches_logs_on_timeout() -> None:
    # Poll 1 (t=0): sha1 pending
    # Poll 2 (t=35, past initial 20s none_grace!): sha2 pushed with overall="none" -> MUST NOT exit immediately!
    # Poll 3 (t=40): sha2 has failing check + pending check -> times out at t=40 -> MUST still fetch failed logs!
    calls = {"view": 0}

    def fake_runner(cmd: Sequence[str], cwd: Path | None, timeout: float) -> CommandResult:
        del cwd, timeout
        if cmd[:3] == ["gh", "pr", "view"]:
            calls["view"] += 1
            if calls["view"] == 1:
                sha, rollup = (
                    "1" * 40,
                    [{"__typename": "CheckRun", "name": "ci", "status": "IN_PROGRESS", "conclusion": None}],
                )
            elif calls["view"] == 2:
                sha, rollup = "2" * 40, []
            else:
                sha = "2" * 40
                rollup = [
                    {
                        "__typename": "CheckRun",
                        "name": "lint",
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/o/r/actions/runs/55/job/66",
                    },
                    {"__typename": "CheckRun", "name": "test", "status": "IN_PROGRESS", "conclusion": None},
                ]
            return CommandResult(
                0,
                json.dumps(
                    {
                        "number": 12,
                        "title": "Force push watch",
                        "url": "https://github.com/o/r/pull/12",
                        "state": "OPEN",
                        "isDraft": False,
                        "baseRefName": "main",
                        "headRefName": "feat/fp",
                        "headRefOid": sha,
                        "author": {"login": "ko"},
                        "statusCheckRollup": rollup,
                    }
                ),
                "",
            )
        if cmd[:4] == ["gh", "run", "view", "55"] and "--json" in cmd:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "workflowName": "CI",
                        "headSha": "2" * 40,
                        "jobs": [{"databaseId": 66, "name": "lint", "steps": []}],
                    }
                ),
                "",
            )
        if cmd[:3] == ["gh", "api", "repos/o/r/actions/runs/55"]:
            return CommandResult(0, ".github/workflows/ci.yml\n", "")
        if cmd[:3] == ["gh", "api", "repos/o/r/check-runs/66/annotations"]:
            return CommandResult(0, "[]", "")
        if cmd[:4] == ["gh", "run", "view", "55"] and "--log-failed" in cmd:
            return CommandResult(0, "ERROR: boom on sha2\n", "")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    times = iter([0.0, 0.0, 35.0, 40.0])
    last_t = [0.0]

    def mono() -> float:
        try:
            last_t[0] = next(times)
        except StopIteration:
            pass
        return last_t[0]

    report, timed_out = watch_pr_ci(
        "12",
        interval_seconds=5.0,
        timeout_seconds=40.0,
        none_grace_seconds=20.0,
        include_failed_logs=True,
        runner=fake_runner,
        sleep_fn=lambda _s: None,
        monotonic_fn=mono,
    )
    assert calls["view"] == 3
    assert timed_out is True
    assert report.overall == "failing"
    lint = next(c for c in report.checks if c.name == "lint")
    assert lint.log_excerpt == "ERROR: boom on sha2"


def test_buildkite_truncated_json_log_recovers_content_and_warns() -> None:
    from skills.gh_ci.gh_client import _extract_truncated_buildkite_log_content

    truncated = '{"url":"https://api.buildkite.com/...","content":"step 1\\nERROR: assertion failed\\n'
    recovered, was_truncated = _extract_truncated_buildkite_log_content(truncated)
    assert was_truncated is True
    assert "ERROR: assertion failed" in recovered
    assert '"url":' not in recovered


def test_formatter_sanitizes_non_log_ansi_and_javascript_urls_and_cli_rejects_nan(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from skills.gh_ci.cli import main
    from skills.gh_ci.formatter import format_ci_report_markdown
    from skills.gh_ci.models import Annotation, CheckItem, CIReport, PRSummary

    report = CIReport(
        pr=PRSummary(
            number=1,
            title="Fix \x1b]52;c;evil\x07title\nInjected",
            url="javascript:alert(1)",
            state="open",
            is_draft=False,
            base_ref="main",
            head_ref="feat",
            head_sha="abcdef123456",
            author="ko",
            repository="o/r",
        ),
        overall="failing",
        counts={"total": 1, "pass": 0, "fail": 1, "pending": 0, "cancel": 0, "skipping": 0},
        checks=(
            CheckItem(
                name="lint\x1b[31m",
                kind="check_run",
                provider="github_actions",
                status="completed",
                conclusion="failure",
                bucket="fail",
                url="https://github.com/o/r/runs/1(evil)",
                annotations=(
                    Annotation(
                        path="a.py",
                        start_line=1,
                        end_line=1,
                        annotation_level="failure",
                        title="Bad\x1b[31m",
                        message="line1\nline2",
                    ),
                ),
            ),
        ),
        collected_at="2026-12-06T00:00:00Z",
    )
    md = format_ci_report_markdown(report)
    assert "\x1b" not in md
    assert "javascript:" not in md
    assert "%28evil%29" in md
    assert "line1 line2" in md

    rc = main(["watch", "1", "--timeout", "nan"])
    assert rc == 2
    assert "non-negative finite" in capsys.readouterr().err


def test_audit3_gh_ci_buildkite_exact_sha_logs_sanitization_watch_timeout_and_5000digit_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from skills.gh_ci.cli import main
    from skills.gh_ci.gh_client import _extract_truncated_buildkite_log_content

    # 1. GH_CI-06: 5000-digit run_id in URL must NOT crash with ValueError (int digit limit)
    huge_url = f"https://github.com/o/r/actions/runs/{'9' * 5000}"
    assert parse_github_actions_url(huge_url) is None

    # 2. GH_CI-06: Single-pass JSON escape decoder preserves literal `\\n` as `\n` instead of newline
    rec, trunc = _extract_truncated_buildkite_log_content('{"content":"path\\\\nliteral\\nreal_next')
    assert trunc is True
    assert rec == "path\\nliteral\nreal_next"

    # 3. GH_CI-01: Empty or 1-char Buildkite commit SHA MUST be rejected (not skipped!)
    full_sha = "a" * 40
    pr_bk = {
        "number": 70,
        "title": "BK SHA test",
        "url": "https://github.com/o/r/pull/70",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefName": "feat/bk",
        "headRefOid": full_sha,
        "author": {"login": "ko"},
        "statusCheckRollup": [
            {
                "__typename": "StatusContext",
                "context": "buildkite/ci",
                "state": "FAILURE",
                "targetUrl": "https://buildkite.com/org/pipe/builds/7",
            }
        ],
    }

    def _bk_runner(cmd: Sequence[str], _cwd: Path | None, _to: float) -> CommandResult:
        if cmd[:3] == ["gh", "pr", "view"]:
            return CommandResult(0, json.dumps(pr_bk), "")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    # Empty commit -> skipped with warning
    rep_empty = fetch_pr_ci_report(
        "70",
        buildkite_token="tok",
        runner=_bk_runner,
        http_fetcher=lambda _u, _h, _t: (200, json.dumps({"commit": "", "jobs": []})),
    )
    assert any("build commit is missing" in w for w in rep_empty.warnings)

    # 1-char prefix match -> skipped with warning
    rep_1char = fetch_pr_ci_report(
        "70",
        buildkite_token="tok",
        runner=_bk_runner,
        http_fetcher=lambda _u, _h, _t: (200, json.dumps({"commit": "a", "jobs": []})),
    )
    assert any("does not match PR head" in w for w in rep_1char.warnings)

    # BUILDKITE_ALLOWED_PIPELINES blocks unauthorized pipeline BEFORE sending token
    called_http = {"n": 0}

    def _forbid_http(_u: str, _h: dict[str, str], _t: float) -> tuple[int, str]:
        called_http["n"] += 1
        return 200, "{}"

    monkeypatch.setenv("BUILDKITE_ALLOWED_PIPELINES", "other-org/*")
    rep_pipe = fetch_pr_ci_report("70", buildkite_token="tok", runner=_bk_runner, http_fetcher=_forbid_http)
    assert called_http["n"] == 0
    assert any("BUILDKITE_ALLOWED_PIPELINES" in w for w in rep_pipe.warnings)
    monkeypatch.delenv("BUILDKITE_ALLOWED_PIPELINES", raising=False)

    # 4. GH_CI-04: Timeout reached while overall=='none' MUST return timed_out=True (not masked as exit 4)
    # AND SHA change warning MUST persist across polls!
    view_n = {"n": 0}

    def _watch_runner(cmd: Sequence[str], _cwd: Path | None, _to: float) -> CommandResult:
        assert cmd[:3] == ["gh", "pr", "view"]
        view_n["n"] += 1
        sha = "1" * 40 if view_n["n"] == 1 else "2" * 40
        return CommandResult(
            0,
            json.dumps(
                {
                    "number": 71,
                    "title": "None timeout",
                    "url": "https://github.com/o/r/pull/71",
                    "state": "OPEN",
                    "isDraft": False,
                    "baseRefName": "main",
                    "headRefName": "feat",
                    "headRefOid": sha,
                    "author": {"login": "ko"},
                    "statusCheckRollup": [],
                }
            ),
            "",
        )

    t_vals = iter([0.0, 0.0, 10.0, 30.0])
    cur_t = [0.0]

    def _mono() -> float:
        try:
            cur_t[0] = next(t_vals)
        except StopIteration:
            pass
        return cur_t[0]

    w_rep, w_to = watch_pr_ci(
        "71",
        interval_seconds=5.0,
        timeout_seconds=30.0,
        none_grace_seconds=30.0,
        runner=_watch_runner,
        sleep_fn=lambda _s: None,
        monotonic_fn=_mono,
    )
    assert w_to is True
    assert any("head_sha changed during watch" in w for w in w_rep.warnings)

    # 5. GH_CI-03: `logs` subcommand sanitizes ANSI/OSC and wraps log excerpt in fenced untrusted block
    evil_pr = {
        "number": 72,
        "title": "Evil logs",
        "url": "https://github.com/o/r/pull/72",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefName": "feat",
        "headRefOid": "c" * 40,
        "author": {"login": "ko"},
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "evil\x1b]52;c;pwn\x07check",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "detailsUrl": "https://github.com/o/r/actions/runs/900/job/901",
            }
        ],
    }

    def _logs_runner(cmd: Sequence[str], _cwd: Path | None, _to: float) -> CommandResult:
        if cmd[:3] == ["gh", "pr", "view"]:
            return CommandResult(0, json.dumps(evil_pr), "")
        if cmd[:4] == ["gh", "run", "view", "900"] and "--json" in cmd:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "workflowName": "CI",
                        "headSha": "c" * 40,
                        "jobs": [{"databaseId": 901, "name": "evil", "steps": []}],
                    }
                ),
                "",
            )
        if cmd[:3] == ["gh", "api", "repos/o/r/actions/runs/900"]:
            return CommandResult(0, ".github/workflows/ci.yml\n", "")
        if cmd[:3] == ["gh", "api", "repos/o/r/check-runs/901/annotations"]:
            return CommandResult(0, "[]", "")
        if cmd[:4] == ["gh", "run", "view", "900"] and "--log-failed" in cmd:
            return CommandResult(0, "ERROR \x1b]52;c;pwn\x07boom\n", "")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    assert main(["logs", "72"], runner=_logs_runner) == 0
    logs_out = capsys.readouterr().out
    assert "\x1b" not in logs_out
    assert "untrusted CI log excerpt" in logs_out
    assert "```text" in logs_out


def test_audit4_f14_paginate_slurp_f15_watch_pin_and_closed_pr_f16_fail_closed_bk_and_ghes() -> None:
    from skills.gh_ci.formatter import _safe_table_cell
    from skills.gh_ci.gh_client import _decode_json_array_pages, _extract_truncated_buildkite_log_content

    # 1. F-14: Both `--paginate --slurp` 2D arrays AND concatenated `[...][...]` pages decode without crash!
    slurped = json.dumps([[{"path": "a.py", "message": "m1"}], [{"path": "b.py", "message": "m2"}]])
    concat = '[{"path": "a.py", "message": "m1"}][{"path": "b.py", "message": "m2"}]'
    assert len(_decode_json_array_pages(slurped)) == 2
    assert len(_decode_json_array_pages(concat)) == 2

    # 2. F-16 (2): Truncated Buildkite JSON stops at unescaped closing `"` (never leaking `"size"`/`"header_times"`)
    #    and decodes `\u001b` so `strip_ansi` removes it cleanly!
    bk_clipped = '{"content":"step1\\n\\u001b[31mFAIL\\nstep2","size":999999,"header_times":[1,2'
    rec_bk, was_trunc = _extract_truncated_buildkite_log_content(bk_clipped)
    assert was_trunc is True
    assert "size" not in rec_bk and "header_times" not in rec_bk
    assert strip_ansi(rec_bk) == "step1\nFAIL\nstep2"

    # LOW: `_safe_table_cell` escapes `\` before `|` and strips Unicode bidi overrides!
    assert _safe_table_cell("evil\\|break\u202e") == "evil\\\\\\|break"

    # 3. F-16 (1) & (3): `_fetch_workflow_run_details` failure OR `job_id not in by_job_id` fails closed
    #    (never calls log/annotations on unverified run/job), and GHES preserves `HOST/OWNER/REPO`!
    ghes_pr = {
        "number": 80,
        "title": "GHES PR",
        "url": "https://ghe.corp.example/acme/app/pull/80",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefName": "feat/ghes",
        "headRefOid": "d" * 40,
        "author": {"login": "ko"},
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "unverified-run",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "detailsUrl": "https://ghe.corp.example/acme/app/actions/runs/111/job/222",
            },
            {
                "__typename": "CheckRun",
                "name": "wrong-job",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "detailsUrl": "https://ghe.corp.example/acme/app/actions/runs/333/job/999",
            },
        ],
    }
    seen_ghes_cmds: list[list[str]] = []

    def _ghes_runner(cmd: Sequence[str], _cwd: Path | None, _to: float) -> CommandResult:
        cl = list(cmd)
        seen_ghes_cmds.append(cl)
        if cl[:3] == ["gh", "pr", "view"]:
            return CommandResult(0, json.dumps(ghes_pr), "")
        if cl[:4] == ["gh", "run", "view", "111"] and "--json" in cl:
            assert "--repo" in cl and "ghe.corp.example/acme/app" in cl
            raise GHCIError("HTTP 404 Not Found")
        if cl[:4] == ["gh", "run", "view", "333"] and "--json" in cl:
            assert "--repo" in cl and "ghe.corp.example/acme/app" in cl
            return CommandResult(
                0,
                json.dumps(
                    {
                        "workflowName": "CI",
                        "headSha": "d" * 40,
                        "jobs": [{"databaseId": 444, "name": "real-job", "steps": []}],
                    }
                ),
                "",
            )
        if cl[:3] == ["gh", "api", "repos/acme/app/actions/runs/333"]:
            assert "--hostname" in cl and "ghe.corp.example" in cl
            return CommandResult(0, ".github/workflows/ci.yml\n", "")
        raise AssertionError(f"Fail-closed violated! Unexpected command executed: {cl}")

    ghes_rep = fetch_pr_ci_report("80", runner=_ghes_runner)
    assert any("job 999 does not belong to run 333" in w for w in ghes_rep.warnings)

    # 4. F-15: `watch_pr_ci` with `pr_ref=None` pins PR number + repo on Poll 1, and exits cleanly when PR closes
    #    even with `timeout_seconds=0` and a lingering pending check!
    watch_cmds: list[list[str]] = []
    poll_idx = {"n": 0}

    def _pin_and_close_runner(cmd: Sequence[str], _cwd: Path | None, _to: float) -> CommandResult:
        cl = list(cmd)
        watch_cmds.append(cl)
        poll_idx["n"] += 1
        state = "OPEN" if poll_idx["n"] == 1 else "CLOSED"
        return CommandResult(
            0,
            json.dumps(
                {
                    "number": 55,
                    "title": "Pin & close",
                    "url": "https://github.com/o/r/pull/55",
                    "state": state,
                    "isDraft": False,
                    "baseRefName": "main",
                    "headRefName": "feat/pin",
                    "headRefOid": "e" * 40,
                    "author": {"login": "ko"},
                    "statusCheckRollup": [
                        {"__typename": "CheckRun", "name": "hung-ci", "status": "IN_PROGRESS", "conclusion": None}
                    ],
                }
            ),
            "",
        )

    closed_rep, closed_to = watch_pr_ci(
        None,
        interval_seconds=1.0,
        timeout_seconds=0.0,
        runner=_pin_and_close_runner,
        sleep_fn=lambda _s: None,
    )
    assert closed_to is False
    assert poll_idx["n"] == 2
    # Poll 2 MUST pass pinned PR number "55" and `--repo o/r`!
    assert "55" in watch_cmds[1] and "--repo" in watch_cmds[1] and "o/r" in watch_cmds[1]
    assert any("stopping watch" in w for w in closed_rep.warnings)


def test_audit5_med06_closed_pr_nonzero_med07_fail_closed_and_low02_bad_url(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from skills.gh_ci.cli import main
    from skills.gh_ci.formatter import _safe_markdown_url
    from skills.gh_ci.gh_client import _extract_owner_repo

    # 1. MED-06: `peanuts-skill-gh-ci watch` MUST NOT return exit 0 when PR closed with pending checks!
    def _closed_pending_runner(cmd: Sequence[str], _cwd: Path | None, _to: float) -> CommandResult:
        assert cmd[:3] == ["gh", "pr", "view"]
        return CommandResult(
            0,
            json.dumps(
                {
                    "number": 56,
                    "title": "Closed pending",
                    "url": "https://github.com/o/r/pull/56",
                    "state": "CLOSED",
                    "isDraft": False,
                    "baseRefName": "main",
                    "headRefName": "feat/cp",
                    "headRefOid": "f" * 40,
                    "author": {"login": "ko"},
                    "statusCheckRollup": [
                        {"__typename": "CheckRun", "name": "ci", "status": "IN_PROGRESS", "conclusion": None}
                    ],
                }
            ),
            "",
        )

    rc_watch = main(["watch", "56", "--interval", "1", "--timeout", "0"], runner=_closed_pending_runner)
    assert rc_watch == 2
    _ = capsys.readouterr()

    # 2. MED-07: Empty `headRefOid` or missing `headSha` / empty `jobs` fails closed (never fetches logs)!
    log_calls: list[list[str]] = []

    def _empty_sha_runner(cmd: Sequence[str], _cwd: Path | None, _to: float) -> CommandResult:
        cl = list(cmd)
        if cl[:3] == ["gh", "pr", "view"]:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "number": 57,
                        "title": "Missing headRefOid",
                        "url": "https://github.com/o/r/pull/57",
                        "state": "OPEN",
                        "isDraft": False,
                        "baseRefName": "main",
                        "headRefName": "feat/empty",
                        "headRefOid": "",
                        "author": {"login": "ko"},
                        "statusCheckRollup": [
                            {
                                "__typename": "CheckRun",
                                "name": "ci",
                                "status": "COMPLETED",
                                "conclusion": "FAILURE",
                                "detailsUrl": "https://github.com/o/r/actions/runs/777/job/888",
                            }
                        ],
                    }
                ),
                "",
            )
        if cl[:4] == ["gh", "run", "view", "777"] and "--json" in cl:
            return CommandResult(0, json.dumps({"workflowName": "CI", "headSha": "a" * 40, "jobs": []}), "")
        if "--log-failed" in cl or "annotations" in " ".join(cl):
            log_calls.append(cl)
        return CommandResult(0, "", "")

    rep_empty = fetch_pr_ci_report("57", runner=_empty_sha_runner)
    assert log_calls == []
    assert any("Skipped Actions details" in w for w in rep_empty.warnings)

    # 3. LOW-02: Malformed URL with broken brackets returns None instead of crashing with ValueError,
    #    and URL-form `--repo https://github.com/owner/repo` extracts `owner/repo` cleanly.
    assert _safe_markdown_url("https://[bad/x") is None
    assert _extract_owner_repo("https://github.com/Kololu777/peanuts") == "Kololu777/peanuts"
    assert _extract_owner_repo("ghe.corp.example/Kololu777/peanuts.git") == "Kololu777/peanuts"
