"""End-to-end offline tests for `bots.pgit.worker` and `bots.pgit.cli` using temporary Git repositories."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from bots.pgit.cli import handle_push_command, main, split_pgit_push_args
from bots.pgit.config import LLMSpec, PGitConfig, parse_config_dict
from bots.pgit.git_worktree import parse_github_repo_from_remote_url
from bots.pgit.state import PGitStateStore
from bots.pgit.worker import run_pgit_worker


def _make_fake_clock() -> tuple[Callable[[], float], Callable[[float], None]]:
    now = [0.0]

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        now[0] += max(seconds, 1.0)

    return clock, sleep


def _git(args: Sequence[str], cwd: Path) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _setup_git_repo_with_bare_remote(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(["init", "--bare", "-b", "main"], bare)

    repo = tmp_path / "work"
    repo.mkdir()
    _git(["init", "-b", "main"], repo)
    _git(["config", "user.email", "test@example.com"], repo)
    _git(["config", "user.name", "Test User"], repo)
    # Use a github-shaped push URL alias or configure origin to bare while testing both
    _git(["remote", "add", "origin", str(bare)], repo)

    (repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    _git(["add", "app.py"], repo)
    _git(["commit", "-m", "chore: initial commit"], repo)
    _git(["push", "-u", "origin", "main"], repo)

    _git(["checkout", "-b", "feat/calc"], repo)
    (repo / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    _git(["add", "app.py"], repo)
    _git(["commit", "-m", "feat: update add implementation"], repo)
    _git(["push", "-u", "origin", "feat/calc"], repo)
    return repo, bare


def test_split_pgit_push_args_and_failed_push_guard(tmp_path: Path) -> None:
    git_args, cfg, role, llm, caller, no_ag, wait = split_pgit_push_args(
        ["-u", "origin", "feat/x", "--pgit-role=copilot", "--pgit-llm", "agy/carbon@high"]
    )
    assert git_args == ["-u", "origin", "feat/x"]
    assert cfg is None
    assert role == "copilot"
    assert llm is not None and llm.to_shorthand() == "agy/carbon@high"
    assert caller is None and no_ag is False and wait is False

    spawned: list[str] = []
    rc = handle_push_command(
        ["origin", "feat/x"],
        cwd=tmp_path,
        environ={"PGIT_STATE_DIR": str(tmp_path / "state")},
        git_runner=lambda _a, _d: 128,
        spawner=lambda rid, _c, _r, _l, _lp: spawned.append(rid) or 999,
    )
    assert rc == 128
    assert spawned == []


def test_pgit_push_spawns_on_feature_branch_and_skips_internal_push(tmp_path: Path) -> None:
    repo, _ = _setup_git_repo_with_bare_remote(tmp_path)
    state_dir = tmp_path / "state"
    spawned: list[str] = []

    # Internal push from autopilot must NOT spawn a second worker
    rc_internal = handle_push_command(
        ["origin", "feat/calc"],
        cwd=repo,
        environ={"PGIT_STATE_DIR": str(state_dir), "PEANUTS_PGIT_INTERNAL": "1"},
        git_runner=lambda _a, _d: 0,
        spawner=lambda rid, _c, _r, _l, _lp: spawned.append(rid) or 4321,
    )
    assert rc_internal == 0
    assert spawned == []

    # Normal push on feature branch -> records caller & spawns worker
    rc_ok = handle_push_command(
        ["-u", "origin", "feat/calc", "--pgit-role", "copilot"],
        cwd=repo,
        environ={"PGIT_STATE_DIR": str(state_dir), "AGY_CONVERSATION_ID": "conv-xyz"},
        git_runner=lambda _a, _d: 0,
        spawner=lambda rid, _c, _r, _l, _lp: spawned.append(rid) or 4321,
    )
    assert rc_ok == 0
    assert len(spawned) == 1
    store = PGitStateStore(state_dir)
    rec = store.get_run(spawned[0])
    assert rec is not None
    assert rec.caller_provider == "agy"
    assert rec.caller_session_id == "conv-xyz"
    assert rec.role == "copilot"
    assert rec.worker_pid == 4321


def test_worker_happy_path_creates_draft_watches_ci_and_promotes_ready(tmp_path: Path) -> None:
    repo, _ = _setup_git_repo_with_bare_remote(tmp_path)
    store = PGitStateStore(tmp_path / "state")
    head_sha = _git(["rev-parse", "HEAD"], repo)

    rec = store.create_run(
        repo_root=repo,
        github_repo="Kololu777/peanuts",
        branch="feat/calc",
        sha=head_sha,
        role="messenger",
        llm_spec="agy@low",
    )

    pr_created_draft = False
    pr_marked_ready = False

    def fake_gh(args: Sequence[str], _cwd: Path, _t: float) -> tuple[int, str, str]:
        nonlocal pr_created_draft, pr_marked_ready
        cmd = list(args)
        if cmd[:2] == ["repo", "view"]:
            return 0, json.dumps({"defaultBranchRef": {"name": "main"}}), ""
        if cmd[:2] == ["pr", "list"]:
            if not pr_created_draft:
                return 0, "[]", ""
            return (
                0,
                json.dumps(
                    [
                        {
                            "number": 42,
                            "url": "https://github.com/Kololu777/peanuts/pull/42",
                            "title": "Draft PR",
                            "body": "init",
                            "isDraft": not pr_marked_ready,
                            "headRefName": "feat/calc",
                            "baseRefName": "main",
                        }
                    ]
                ),
                "",
            )
        if cmd[:2] == ["pr", "create"]:
            pr_created_draft = "--draft" in cmd
            return 0, "https://github.com/Kololu777/peanuts/pull/42\n", ""
        if cmd[:2] == ["pr", "edit"]:
            return 0, "", ""
        if cmd[:2] == ["pr", "ready"]:
            pr_marked_ready = True
            return 0, "", ""
        if cmd[0] == "api" and "/check-runs" in cmd[1]:
            return (
                0,
                json.dumps(
                    {
                        "check_runs": [
                            {"name": "pytest", "status": "completed", "conclusion": "success"},
                            {"name": "CodeRabbit", "status": "completed", "conclusion": "success"},
                        ]
                    }
                ),
                "",
            )
        if cmd[0] == "api" and cmd[1].endswith("/status"):
            return 0, json.dumps({"statuses": []}), ""
        if cmd[0] == "api" and "/reviews" in cmd[1]:
            return (
                0,
                json.dumps(
                    [
                        {
                            "user": {"login": "coderabbitai[bot]", "type": "Bot"},
                            "state": "APPROVED",
                            "body": "LGTM!",
                            "commit_id": head_sha,
                        }
                    ]
                ),
                "",
            )
        if cmd[0] == "api":
            return 0, "[]", ""
        return 0, "", ""

    def fake_llm(_spec: LLMSpec, prompt: str, _cwd: Path, _writable: bool, _t: float) -> str:
        if "strict code reviewer" in prompt:
            return '{"verdict": "approve", "summary": "問題なし", "findings": []}'
        return '{"title": "feat: improve calc", "body": "## 概要\\nテスト通過"}'

    clock_fn, sleep_fn = _make_fake_clock()
    done = run_pgit_worker(
        run_id=rec.run_id,
        config=PGitConfig(role="messenger"),
        store=store,
        gh_runner=fake_gh,
        llm_executor=fake_llm,
        clock_fn=clock_fn,
        sleep_fn=sleep_fn,
    )
    assert pr_created_draft is True
    assert pr_marked_ready is True
    assert done.status == "completed"
    assert done.outcome == "pr_ready"
    assert done.pr_is_draft is False
    assert done.pr_number == 42


def test_worker_copilot_generates_isolated_patch_and_cli_apply_succeeds(tmp_path: Path) -> None:
    repo, _ = _setup_git_repo_with_bare_remote(tmp_path)
    state_dir = tmp_path / "state"
    store = PGitStateStore(state_dir)
    head_sha = _git(["rev-parse", "HEAD"], repo)

    cfg_file = tmp_path / "pgit.toml"
    cfg_file.write_text(
        f'role = "copilot"\nllm = "agy/carbon@high"\nstate_dir = "{state_dir.as_posix()}"\n',
        encoding="utf-8",
    )
    cfg = parse_config_dict({"role": "copilot", "llm": "agy/carbon@high", "state_dir": str(state_dir)})

    rec = store.create_run(
        repo_root=repo,
        github_repo="Kololu777/peanuts",
        branch="feat/calc",
        sha=head_sha,
        role="copilot",
        llm_spec="agy/carbon@high",
        caller_provider="agy",
        caller_session_id="conv-copilot",
    )

    def fake_gh(args: Sequence[str], _cwd: Path, _t: float) -> tuple[int, str, str]:
        cmd = list(args)
        if cmd[:2] == ["repo", "view"]:
            return 0, json.dumps({"defaultBranchRef": {"name": "main"}}), ""
        if cmd[:2] == ["pr", "list"]:
            return (
                0,
                json.dumps(
                    [
                        {
                            "number": 7,
                            "url": "https://github.com/Kololu777/peanuts/pull/7",
                            "title": "Draft",
                            "body": "",
                            "isDraft": True,
                            "headRefName": "feat/calc",
                            "baseRefName": "main",
                        }
                    ]
                ),
                "",
            )
        if cmd[0] == "api" and "/check-runs" in cmd[1]:
            return (
                0,
                json.dumps(
                    {
                        "check_runs": [
                            {
                                "name": "pytest",
                                "status": "completed",
                                "conclusion": "failure",
                                "html_url": "https://github.com/Kololu777/peanuts/actions/runs/1/job/99",
                            }
                        ]
                    }
                ),
                "",
            )
        if cmd[0] == "api" and "/jobs/99/logs" in cmd[1]:
            return 0, "AssertionError: add(2, 3) returned -1 instead of 5\n", ""
        if cmd[0] == "api" and cmd[1].endswith("/status"):
            return 0, json.dumps({"statuses": []}), ""
        if cmd[0] == "api":
            return 0, "[]", ""
        return 0, "", ""

    def fake_llm(_spec: LLMSpec, prompt: str, cwd: Path, writable: bool, _t: float) -> str:
        if writable:
            # Running inside isolated worktree! Fix bug + add regression test file
            (cwd / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            (cwd / "test_app.py").write_text(
                "from app import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8"
            )
            return (
                '{"summary": "減算になっていたバグを修正し回帰テストを追加", "commit_message": "fix: restore addition"}'
            )
        if "strict code reviewer" in prompt:
            return '{"verdict": "approve", "summary": "ok", "findings": []}'
        return "pytest で add(2, 3) の符号バグにより失敗しています。"

    clock_fn, sleep_fn = _make_fake_clock()
    done = run_pgit_worker(
        run_id=rec.run_id,
        config=cfg,
        store=store,
        gh_runner=fake_gh,
        llm_executor=fake_llm,
        resume_runner=lambda _c, _d, _t: (0, "", ""),
        clock_fn=clock_fn,
        sleep_fn=sleep_fn,
    )
    assert done.outcome == "patch_proposed"
    assert done.patch_path is not None and Path(done.patch_path).is_file()
    # Isolated worktrees must be completely cleaned up, and main repo untouched so far
    assert list(store.worktrees_dir().iterdir()) == []
    assert "return a - b" in (repo / "app.py").read_text(encoding="utf-8")
    assert not (repo / "test_app.py").exists()

    # Apply the proposed patch via `pgit agent apply`
    rc_apply = main(["agent", "apply", done.run_id, "-c", str(cfg_file)])
    assert rc_apply == 0
    assert "return a + b" in (repo / "app.py").read_text(encoding="utf-8")
    assert (repo / "test_app.py").is_file()


def test_worker_autopilot_autofixes_pushes_and_passes_next_round(tmp_path: Path) -> None:
    repo, bare = _setup_git_repo_with_bare_remote(tmp_path)
    store = PGitStateStore(tmp_path / "state")
    initial_sha = _git(["rev-parse", "HEAD"], repo)

    cfg = parse_config_dict({"role": "autopilot", "review_by": [], "max_autofix_rounds": 2})
    rec = store.create_run(
        repo_root=repo,
        github_repo="Kololu777/peanuts",
        branch="feat/calc",
        sha=initial_sha,
        role="autopilot",
        llm_spec="codex@high",
        max_rounds=2,
    )

    def fake_gh(args: Sequence[str], _cwd: Path, _t: float) -> tuple[int, str, str]:
        cmd = list(args)
        if cmd[:2] == ["repo", "view"]:
            return 0, json.dumps({"defaultBranchRef": {"name": "main"}}), ""
        if cmd[:2] == ["pr", "list"]:
            return 0, "[]", ""
        if cmd[:2] == ["pr", "create"]:
            return 0, "https://github.com/Kololu777/peanuts/pull/88\n", ""
        if cmd[0] == "api" and "/check-runs" in cmd[1]:
            # Fail on `initial_sha`, pass on the autofixed commit SHA!
            conc = "failure" if initial_sha in cmd[1] else "success"
            return 0, json.dumps({"check_runs": [{"name": "pytest", "status": "completed", "conclusion": conc}]}), ""
        if cmd[0] == "api" and cmd[1].endswith("/status"):
            return 0, json.dumps({"statuses": []}), ""
        return 0, "[]", ""

    def fake_llm(_spec: LLMSpec, _prompt: str, cwd: Path, writable: bool, _t: float) -> str:
        if writable:
            (cwd / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            return '{"summary": "自動修正完了", "commit_message": "fix: correct add return"}'
        return '{"title": "feat: calc fixed", "body": "## 概要\\nOK"}'

    clock_fn, sleep_fn = _make_fake_clock()
    done = run_pgit_worker(
        run_id=rec.run_id,
        config=cfg,
        store=store,
        gh_runner=fake_gh,
        llm_executor=fake_llm,
        clock_fn=clock_fn,
        sleep_fn=sleep_fn,
    )
    assert done.status == "completed"
    assert done.outcome == "pr_ready"
    assert done.round == 1
    assert done.current_sha != initial_sha
    # Verify the bare remote actually received the fast-forward autofix commit!
    remote_sha = _git(["rev-parse", "refs/heads/feat/calc"], bare)
    assert remote_sha == done.current_sha


def test_worker_autopilot_escalates_to_caller_at_max_rounds(tmp_path: Path) -> None:
    repo, _ = _setup_git_repo_with_bare_remote(tmp_path)
    store = PGitStateStore(tmp_path / "state")
    initial_sha = _git(["rev-parse", "HEAD"], repo)

    cfg = parse_config_dict({"role": "autopilot", "review_by": [], "max_autofix_rounds": 1})
    rec = store.create_run(
        repo_root=repo,
        github_repo="Kololu777/peanuts",
        branch="feat/calc",
        sha=initial_sha,
        role="autopilot",
        llm_spec="codex@high",
        max_rounds=1,
        caller_provider="agy",
        caller_session_id="conv-escalate",
        caller_pid=999_999_999,
    )

    def always_failing_gh(args: Sequence[str], _cwd: Path, _t: float) -> tuple[int, str, str]:
        cmd = list(args)
        if cmd[:2] == ["repo", "view"]:
            return 0, json.dumps({"defaultBranchRef": {"name": "main"}}), ""
        if cmd[:2] == ["pr", "list"]:
            return 0, "[]", ""
        if cmd[0] == "api" and "/check-runs" in cmd[1]:
            return (
                0,
                json.dumps({"check_runs": [{"name": "pytest", "status": "completed", "conclusion": "failure"}]}),
                "",
            )
        if cmd[0] == "api" and cmd[1].endswith("/status"):
            return 0, json.dumps({"statuses": []}), ""
        return 0, "[]", ""

    attempt = [0]

    def fake_llm(_spec: LLMSpec, _prompt: str, cwd: Path, writable: bool, _t: float) -> str:
        if writable:
            attempt[0] += 1
            (cwd / "app.py").write_text(f"# attempt {attempt[0]}\n", encoding="utf-8")
            return '{"summary": "修正試行", "commit_message": "fix: try again"}'
        return "CI が引き続き失敗しています。"

    resumed_calls: list[list[str]] = []
    clock_fn, sleep_fn = _make_fake_clock()
    done = run_pgit_worker(
        run_id=rec.run_id,
        config=cfg,
        store=store,
        gh_runner=always_failing_gh,
        llm_executor=fake_llm,
        resume_runner=lambda cmd, _d, _t: (resumed_calls.append(list(cmd)) or 0, "", ""),
        clock_fn=clock_fn,
        sleep_fn=sleep_fn,
    )
    assert done.status == "completed"
    assert done.outcome == "caller_notified"
    assert done.round == 1
    assert "max_autofix_rounds = 1" in done.summary_markdown
    assert len(resumed_calls) == 1


def test_non_github_host_and_non_publishing_pushes_skipped(tmp_path: Path) -> None:
    assert parse_github_repo_from_remote_url("git@github.com:Kololu777/peanuts.git") == "Kololu777/peanuts"
    assert parse_github_repo_from_remote_url("https://github.com/Kololu777/peanuts.git") == "Kololu777/peanuts"
    assert parse_github_repo_from_remote_url("git@git.in.ai-tr.co.jp:team/project.git") == ""
    assert parse_github_repo_from_remote_url("https://gitlab.example.com/team/project.git") == ""

    repo, _ = _setup_git_repo_with_bare_remote(tmp_path)
    spawned: list[str] = []
    for push_flags in (
        ["--dry-run", "origin", "feat/calc"],
        ["origin", "--delete", "feat/calc"],
        ["origin", ":feat/calc"],
    ):
        rc = handle_push_command(
            push_flags,
            cwd=repo,
            environ={"PGIT_STATE_DIR": str(tmp_path / "state")},
            git_runner=lambda _a, _d: 0,
            spawner=lambda rid, _c, _r, _l, _lp: spawned.append(rid) or 123,
        )
        assert rc == 0
    assert spawned == []
