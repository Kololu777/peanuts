"""Tests for PR CI check tracking (`PRStateStore`, `status` webhook event, and `status` CLI)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bots.github_pr.cli import main
from bots.github_pr.config import ConfigError, GitHubPRBotConfig, ServerConfig, parse_config_dict
from bots.github_pr.events import normalize_github_event
from bots.github_pr.runner import GitHubPRBot
from bots.github_pr.state import PRStateStore, classify_check_state


def _pr_payload(
    *,
    number: int = 42,
    action: str = "opened",
    sha: str = "aaa1111",
    state: str = "open",
    author: str = "Kololu777",
    head_repo: str = "Kololu777/sakuramoti2",
    base_repo: str = "Kololu777/sakuramoti2",
) -> dict[str, object]:
    return {
        "action": action,
        "repository": {"full_name": base_repo, "html_url": f"https://github.com/{base_repo}"},
        "sender": {"login": author},
        "pull_request": {
            "number": number,
            "title": f"PR #{number}",
            "html_url": f"https://github.com/{base_repo}/pull/{number}",
            "state": state,
            "draft": False,
            "merged": False,
            "author_association": "OWNER" if head_repo == base_repo else "NONE",
            "user": {"login": author},
            "base": {"ref": "main", "repo": {"full_name": base_repo}},
            "head": {"ref": f"feat/{number}", "sha": sha, "repo": {"full_name": head_repo}},
            "labels": [],
        },
    }


def _check_run_payload(
    *,
    name: str,
    sha: str,
    status: str,
    conclusion: str | None,
    pr_number: int = 42,
    repo: str = "Kololu777/sakuramoti2",
) -> dict[str, object]:
    return {
        "action": "completed" if status == "completed" else "created",
        "repository": {"full_name": repo, "html_url": f"https://github.com/{repo}"},
        "sender": {"login": "github-actions[bot]"},
        "check_run": {
            "name": name,
            "status": status,
            "conclusion": conclusion,
            "html_url": f"https://github.com/{repo}/runs/{name}",
            "head_sha": sha,
            "pull_requests": [
                {"number": pr_number, "base": {"ref": "main"}, "head": {"ref": f"feat/{pr_number}", "sha": sha}}
            ],
        },
    }


def _commit_status_payload(
    *,
    context: str,
    sha: str,
    state: str,
    description: str = "",
    repo: str = "Kololu777/sakuramoti2",
) -> dict[str, object]:
    return {
        "sha": sha,
        "context": context,
        "state": state,
        "description": description,
        "target_url": f"https://ci.example.com/{context}/{sha}",
        "branches": [{"name": "feat/42"}],
        "repository": {"full_name": repo, "html_url": f"https://github.com/{repo}"},
        "sender": {"login": "Kololu777"},
    }


def test_classify_check_state() -> None:
    assert classify_check_state(None, None) == "not_run"
    assert classify_check_state("queued", None) == "pending"
    assert classify_check_state("in_progress", None) == "pending"
    assert classify_check_state("completed", "success") == "success"
    assert classify_check_state("completed", "skipped") == "success"
    assert classify_check_state("completed", "failure") == "failure"
    assert classify_check_state("completed", "timed_out") == "failure"
    assert classify_check_state("completed", "error") == "failure"


def test_normalize_commit_status_event() -> None:
    evs = normalize_github_event(
        "status",
        _commit_status_payload(context="ci/local-gpu", sha="abc123", state="success", description="GPU tests ok"),
        delivery_id="st-1",
    )
    assert len(evs) == 1
    ev = evs[0]
    assert ev.github_event == "status"
    assert ev.check_name == "ci/local-gpu"
    assert ev.check_status == "completed"
    assert ev.check_conclusion == "success"
    assert ev.head_sha == "abc123"
    assert ev.comment_body == "GPU tests ok"


async def test_state_store_tracks_not_run_pending_success_failure_and_sha_reset(tmp_path: Path) -> None:
    state_file = tmp_path / "pr-status.json"
    required: dict[str, tuple[str, ...]] = {"Kololu777/sakuramoti2": ("pytest", "lint", "ci/local-gpu")}

    cfg = GitHubPRBotConfig(
        server=ServerConfig(enabled=True),
        state_file=state_file,
        required_checks=required,
        allowed_authors=("kololu777",),
        ignore_forks=True,
        rules=(),
    )
    bot = GitHubPRBot(cfg)
    assert bot.state_store is not None

    # 1. PR opened at sha1 -> all 3 required checks are NOT_RUN
    await bot.ingest_webhook("pull_request", _pr_payload(number=42, sha="sha1111"), delivery_id="d1", wait=True)
    summaries = bot.state_store.list_summaries(required_checks=required)
    assert len(summaries) == 1
    s = summaries[0]
    assert s.overall_status == "not_run"
    assert s.not_run_checks == ("pytest", "lint", "ci/local-gpu")
    assert s.succeeded_checks == ()

    # 2. Fork PR from outsider is ignored (not tracked)
    await bot.ingest_webhook(
        "pull_request",
        _pr_payload(number=99, sha="forksha", author="stranger", head_repo="stranger/sakuramoti2"),
        delivery_id="d-fork",
        wait=True,
    )
    assert [x.pr_number for x in bot.state_store.list_summaries(required_checks=required)] == [42]

    # 3. check_run pytest in_progress -> overall=pending
    await bot.ingest_webhook(
        "check_run",
        _check_run_payload(name="pytest", sha="sha1111", status="in_progress", conclusion=None),
        delivery_id="d2",
        wait=True,
    )
    s = bot.state_store.list_summaries(required_checks=required)[0]
    assert s.overall_status == "pending"
    assert s.pending_checks == ("pytest",)
    assert s.not_run_checks == ("lint", "ci/local-gpu")

    # 4. pytest succeeds + commit status ci/local-gpu succeeds -> still NOT_RUN because lint hasn't run!
    await bot.ingest_webhook(
        "check_run",
        _check_run_payload(name="pytest", sha="sha1111", status="completed", conclusion="success"),
        delivery_id="d3",
        wait=True,
    )
    await bot.ingest_webhook(
        "status",
        _commit_status_payload(context="ci/local-gpu", sha="sha1111", state="success"),
        delivery_id="d4",
        wait=True,
    )
    s = bot.state_store.list_summaries(required_checks=required)[0]
    assert s.overall_status == "not_run"
    assert s.succeeded_checks == ("pytest", "ci/local-gpu")
    assert s.not_run_checks == ("lint",)

    # 5. lint succeeds -> all required checks passing!
    await bot.ingest_webhook(
        "check_run",
        _check_run_payload(name="lint", sha="sha1111", status="completed", conclusion="success"),
        delivery_id="d5",
        wait=True,
    )
    s = bot.state_store.list_summaries(required_checks=required)[0]
    assert s.overall_status == "passing"
    assert s.not_run_checks == ()

    # 6. New commit pushed (synchronize, sha2222) -> old sha1111 checks do NOT leak; all 3 back to NOT_RUN!
    await bot.ingest_webhook(
        "pull_request",
        _pr_payload(number=42, action="synchronize", sha="sha2222"),
        delivery_id="d6",
        wait=True,
    )
    s = bot.state_store.list_summaries(required_checks=required)[0]
    assert s.head_sha == "sha2222"
    assert s.overall_status == "not_run"
    assert s.not_run_checks == ("pytest", "lint", "ci/local-gpu")

    # 7. Out-of-order: status arrives BEFORE pull_request for PR #43 at sha3333
    await bot.ingest_webhook(
        "status",
        _commit_status_payload(context="ci/local-gpu", sha="sha3333", state="failure", description="OOM"),
        delivery_id="d7",
        wait=True,
    )
    await bot.ingest_webhook("pull_request", _pr_payload(number=43, sha="sha3333"), delivery_id="d8", wait=True)
    reloaded = PRStateStore(state_file)
    s43 = reloaded.list_summaries(required_checks=required, pr_number=43)[0]
    assert s43.overall_status == "failing"
    assert s43.failed_checks == ("ci/local-gpu",)
    assert s43.not_run_checks == ("pytest", "lint")


def test_config_validation_for_required_checks() -> None:
    with pytest.raises(ConfigError, match="owner/repo"):
        parse_config_dict({"server": {"enabled": True}, "required_checks": {"bad-repo": ["pytest"]}})

    with pytest.raises(ConfigError, match="must not be empty"):
        parse_config_dict({"server": {"enabled": True}, "required_checks": {"a/b": []}})


def test_cli_status_human_and_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state_file = tmp_path / "pr-status.json"
    cfg_path = tmp_path / "bot.toml"
    cfg_path.write_text(
        f"""
state_file = {str(state_file)!r}

[required_checks]
"Kololu777/sakuramoti2" = ["pytest", "ci/local-gpu"]

[server]
enabled = true
""",
        encoding="utf-8",
    )

    store = PRStateStore(state_file)
    for ev in normalize_github_event("pull_request", _pr_payload(number=10, sha="111aaaa"), delivery_id="x1"):
        store.record_event(ev)
    for ev in normalize_github_event(
        "check_run",
        _check_run_payload(name="pytest", sha="111aaaa", status="completed", conclusion="success", pr_number=10),
        delivery_id="x2",
    ):
        store.record_event(ev)

    # Human output
    assert main(["status", "-c", str(cfg_path)]) == 0
    out = capsys.readouterr().out
    assert "[NOT_RUN] Kololu777/sakuramoti2#10" in out
    assert "[SUCCESS] pytest (required)" in out
    assert "[NOT_RUN] ci/local-gpu (required)" in out

    # JSON output with --only not_run
    assert main(["status", "-c", str(cfg_path), "--only", "not_run", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data) == 1
    assert data[0]["overall_status"] == "not_run"
    assert data[0]["succeeded_checks"] == ["pytest"]
    assert data[0]["not_run_checks"] == ["ci/local-gpu"]

    # Filtering --only passing returns empty
    assert main(["status", "-c", str(cfg_path), "--only", "passing", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
