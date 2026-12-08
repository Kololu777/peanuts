"""Tests for PR CI check tracking (`PRStateStore`, `status` webhook event, and `status` CLI)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bots.github_pr.cli import main
from bots.github_pr.config import ConfigError, GitHubPRBotConfig, RuleConfig, ServerConfig, parse_config_dict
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
allow_unsigned = true
""",
        encoding="utf-8",
    )

    store = PRStateStore(state_file)
    events_to_seed = [
        *normalize_github_event("pull_request", _pr_payload(number=10, sha="111aaaa"), delivery_id="x1"),
        *normalize_github_event(
            "check_run",
            _check_run_payload(name="pytest", sha="111aaaa", status="completed", conclusion="success", pr_number=10),
            delivery_id="x2",
        ),
    ]
    was_dup, _ = store.check_and_commit_delivery_transaction([(ev, True) for ev in events_to_seed])
    assert was_dup is False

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


async def test_state_store_monotonic_out_of_order_and_persistent_dedup_across_restart(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    state_file = tmp_path / "pr-status.json"
    required: dict[str, tuple[str, ...]] = {"Kololu777/sakuramoti2": ("pytest",)}

    t1 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 6, 10, 1, 0, tzinfo=UTC)
    clock = {"now": t2}

    cfg = GitHubPRBotConfig(
        server=ServerConfig(enabled=True, allow_unsigned=True),
        state_file=state_file,
        required_checks=required,
        rules=(RuleConfig(name="watch", repos=("Kololu777/sakuramoti2",)),),
    )
    bot1 = GitHubPRBot(cfg, now_fn=lambda: clock["now"])

    # 1. Newer `synchronize` (sha2) arrives first at t2
    out1 = await bot1.ingest_webhook(
        "pull_request", _pr_payload(number=7, action="synchronize", sha="sha2222"), delivery_id="deliv-sync", wait=True
    )
    assert out1.status == "accepted"

    # 2. Delayed older `opened` (sha1) arrives with older timestamp t1 -> must NOT regress head_sha!
    clock["now"] = t1
    await bot1.ingest_webhook(
        "pull_request", _pr_payload(number=7, action="opened", sha="sha1111"), delivery_id="deliv-open-old", wait=True
    )
    assert bot1.state_store is not None
    assert bot1.state_store.list_summaries(required_checks=required)[0].head_sha == "sha2222"

    # 3. Terminal failure check recorded at t2, then stale `in_progress` at t1 -> must NOT overwrite failure!
    clock["now"] = t2
    await bot1.ingest_webhook(
        "check_run",
        _check_run_payload(name="pytest", sha="sha2222", status="completed", conclusion="failure", pr_number=7),
        delivery_id="deliv-fail",
        wait=True,
    )
    clock["now"] = t1
    await bot1.ingest_webhook(
        "check_run",
        _check_run_payload(name="pytest", sha="sha2222", status="in_progress", conclusion=None, pr_number=7),
        delivery_id="deliv-pend-old",
        wait=True,
    )
    assert bot1.state_store.list_summaries(required_checks=required)[0].overall_status == "failing"

    # 4. Simulated bot restart: new GitHubPRBot loading the same state_file must still deduplicate `deliv-sync`!
    bot2 = GitHubPRBot(cfg, now_fn=lambda: t2)
    dup = await bot2.ingest_webhook(
        "pull_request", _pr_payload(number=7, action="synchronize", sha="sha2222"), delivery_id="deliv-sync", wait=True
    )
    assert dup.status == "duplicate"


async def test_state_store_uses_github_timestamps_and_rolls_back_dedup_on_save_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    state_file = tmp_path / "pr-status.json"
    required: dict[str, tuple[str, ...]] = {"Kololu777/sakuramoti2": ("pytest",)}
    clock_tick = [0]

    def _advancing_clock() -> datetime:
        clock_tick[0] += 1
        return datetime(2026, 12, 6, 10, clock_tick[0], 0, tzinfo=UTC)

    cfg = GitHubPRBotConfig(
        server=ServerConfig(enabled=True, allow_unsigned=True),
        state_file=state_file,
        required_checks=required,
        rules=(RuleConfig(name="watch", repos=("Kololu777/sakuramoti2",)),),
    )
    bot = GitHubPRBot(cfg, now_fn=_advancing_clock)
    assert bot.state_store is not None

    # 1. Newer synchronize (sha3, GH updated_at=10:02) arrives FIRST (bot clock=10:01)
    p_new = _pr_payload(number=8, action="synchronize", sha="sha3333")
    assert isinstance(p_new["pull_request"], dict)
    p_new["pull_request"]["updated_at"] = "2026-12-06T10:02:00Z"
    await bot.ingest_webhook("pull_request", p_new, delivery_id="gh-ts-1", wait=True)

    # 2. Delayed older synchronize (sha2, GH updated_at=10:01) arrives LATER (bot clock=10:02) -> MUST NOT regress!
    p_old = _pr_payload(number=8, action="synchronize", sha="sha2222")
    assert isinstance(p_old["pull_request"], dict)
    p_old["pull_request"]["updated_at"] = "2026-12-06T10:01:00Z"
    await bot.ingest_webhook("pull_request", p_old, delivery_id="gh-ts-2", wait=True)
    assert bot.state_store.list_summaries(required_checks=required, pr_number=8)[0].head_sha == "sha3333"

    # 3. Completed check arrives first, then delayed pending arrives with LATER bot received_at -> MUST NOT regress!
    c_done = _check_run_payload(name="pytest", sha="sha3333", status="completed", conclusion="success", pr_number=8)
    assert isinstance(c_done["check_run"], dict)
    c_done["check_run"]["id"] = 100
    c_done["check_run"]["completed_at"] = "2026-12-06T10:03:00Z"
    await bot.ingest_webhook("check_run", c_done, delivery_id="gh-chk-1", wait=True)

    c_late_pend = _check_run_payload(name="pytest", sha="sha3333", status="in_progress", conclusion=None, pr_number=8)
    assert isinstance(c_late_pend["check_run"], dict)
    c_late_pend["check_run"]["id"] = 100
    c_late_pend["check_run"]["started_at"] = "2026-12-06T10:02:30Z"
    await bot.ingest_webhook("check_run", c_late_pend, delivery_id="gh-chk-2", wait=True)
    assert bot.state_store.list_summaries(required_checks=required, pr_number=8)[0].overall_status == "passing"

    # 4. If SQLite save fails during dedup persistence, memory must NOT mark delivery seen so retry succeeds!
    orig_commit = bot.state_store.check_and_commit_delivery_transaction

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise OSError("disk full")

    monkeypatch.setattr(bot.state_store, "check_and_commit_delivery_transaction", _boom)
    retry_payload = _pr_payload(number=8, action="synchronize", sha="sha4444")
    assert isinstance(retry_payload["pull_request"], dict)
    retry_payload["pull_request"]["updated_at"] = "2026-12-06T10:04:00Z"
    with pytest.raises(OSError, match="disk full"):
        await bot.ingest_webhook("pull_request", retry_payload, delivery_id="retry-me", wait=True)
    monkeypatch.setattr(bot.state_store, "check_and_commit_delivery_transaction", orig_commit)
    assert bot._check_seen_in_memory("retry-me") is False
    assert bot.state_store.has_seen_delivery("retry-me") is False
    retry_outcome = await bot.ingest_webhook("pull_request", retry_payload, delivery_id="retry-me", wait=True)
    assert retry_outcome.status == "accepted"

    # 5. Read-only store must NOT create .corrupt.<pid> files on corrupt JSON
    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_bytes(b"\xff\xfe{not-utf8")
    _ro = PRStateStore(corrupt_path, read_only=True)
    assert list(tmp_path.glob("corrupt.json.corrupt.*")) == []


async def test_audit3_sqlite_state_guards_stub_replacement_source_isolation_and_durable_resume(
    tmp_path: Path,
) -> None:
    import sys
    from datetime import UTC, datetime

    db_path = tmp_path / "pr-status.db"
    required: dict[str, tuple[str, ...]] = {"Kololu777/sakuramoti2": ("pytest",)}
    t_same = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)

    cfg = GitHubPRBotConfig(
        server=ServerConfig(enabled=True, allow_unsigned=True),
        state_file=db_path,
        required_checks=required,
        ignore_forks=False,
        rules=(),
    )
    bot = GitHubPRBot(cfg, now_fn=lambda: t_same)
    assert bot.state_store is not None

    # 1. GITHUB_PR-01(a): same-second synchronize(sha2) -> labeled(sha2) -> delayed opened(sha1) MUST NOT regress!
    p_sync = _pr_payload(number=20, action="synchronize", sha="sha2222")
    assert isinstance(p_sync["pull_request"], dict)
    p_sync["pull_request"]["updated_at"] = "2026-12-06T12:00:00Z"
    await bot.ingest_webhook("pull_request", p_sync, delivery_id="s1", wait=True)

    p_lbl = _pr_payload(number=20, action="labeled", sha="sha2222")
    assert isinstance(p_lbl["pull_request"], dict)
    p_lbl["pull_request"]["updated_at"] = "2026-12-06T12:00:00Z"
    await bot.ingest_webhook("pull_request", p_lbl, delivery_id="s2", wait=True)

    p_open_late = _pr_payload(number=20, action="opened", sha="sha1111")
    assert isinstance(p_open_late["pull_request"], dict)
    p_open_late["pull_request"]["updated_at"] = "2026-12-06T12:00:00Z"
    await bot.ingest_webhook("pull_request", p_open_late, delivery_id="s3", wait=True)
    assert bot.state_store.list_summaries(required_checks=required, pr_number=20)[0].head_sha == "sha2222"

    # 2. GITHUB_PR-01(b): out-of-order check_run creates stub PR at t=2; real pull_request.opened at t=1 MUST replace it!
    c_early = _check_run_payload(name="pytest", sha="sha9999", status="completed", conclusion="failure", pr_number=21)
    assert isinstance(c_early["check_run"], dict)
    c_early["check_run"]["completed_at"] = "2026-12-06T12:05:00Z"
    await bot.ingest_webhook("check_run", c_early, delivery_id="stub1", wait=True)

    p_real = _pr_payload(number=21, action="opened", sha="sha9999")
    assert isinstance(p_real["pull_request"], dict)
    p_real["pull_request"]["title"] = "Real Title Populated"
    p_real["pull_request"]["updated_at"] = "2026-12-06T12:01:00Z"
    await bot.ingest_webhook("pull_request", p_real, delivery_id="stub2", wait=True)
    s21 = bot.state_store.list_summaries(required_checks=required, pr_number=21)[0]
    assert s21.pr_title == "Real Title Populated"

    # 3. GITHUB_PR-01(c): passing Commit Status with same name MUST NOT mask failing Check Run!
    st_pass = _commit_status_payload(context="pytest", sha="sha9999", state="success")
    await bot.ingest_webhook("status", st_pass, delivery_id="mask1", wait=True)
    s21_after = bot.state_store.list_summaries(required_checks=required, pr_number=21)[0]
    assert s21_after.overall_status == "failing"

    # 4. GITHUB_PR-02: Durable pending_jobs survive crash/restart and resume cleanly on startup!
    marker = tmp_path / "resumed.txt"
    durable_cfg = GitHubPRBotConfig(
        server=ServerConfig(enabled=True, secret="s"),
        state_file=db_path,
        allowed_senders=("kololu777",),
        rules=(
            RuleConfig(
                name="durable-rule",
                repos=("Kololu777/sakuramoti2",),
                command=(sys.executable, "-c", f"import pathlib; pathlib.Path({str(marker)!r}).write_text('RESUMED')"),
            ),
        ),
    )
    store = PRStateStore(db_path)
    ev = normalize_github_event("pull_request", _pr_payload(number=30, sha="sha3030"), delivery_id="dur-1")[0]
    was_dup, _ = store.check_and_commit_delivery_transaction(
        [(ev, True)], delivery_keys=["dur-1"], pending_jobs=[("dur-1", "durable-rule", ev)]
    )
    assert was_dup is False

    bot_restarted = GitHubPRBot(durable_cfg)
    resumed_count = await bot_restarted.resume_pending_jobs(emit_outputs=False)
    assert resumed_count == 1
    await bot_restarted.wait_for_pending(timeout=10.0)
    assert marker.read_text(encoding="utf-8") == "RESUMED"
    assert store.claim_unfinished_jobs() == []
