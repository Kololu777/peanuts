"""Sandbox command builder, DAG runner, GitHub reporter, and CLI tests for `skills.local_ci`."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
from collections.abc import Sequence
from pathlib import Path

import pytest

from skills.local_ci.cli import main
from skills.local_ci.config import parse_config_dict, render_starter_toml
from skills.local_ci.models import GitHubTriggerContext
from skills.local_ci.runner import ExecOutcome, LocalCIRunError, run_ci
from skills.local_ci.sandbox import (
    PreparedCommand,
    SandboxError,
    _safe_extract_tar_bytes,
    build_docker_command,
    build_vm_command,
    copy_clean_working_tree,
)
from skills.local_ci.skill_bundle import SKILL_NAME, install_skill, list_bundled_skill_files


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "main.py").write_text("x = 1\n", encoding="utf-8")
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "add", "main.py"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, env=env, check=True)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True)
    return sha.stdout.strip()


def test_build_docker_command_hardening_and_env_isolation(tmp_path: Path) -> None:
    cfg = parse_config_dict(
        {
            "runner": {"backend": "docker", "network": "none", "memory": "2g", "cpus": "1.5", "pids_limit": 128},
            "jobs": [
                {
                    "name": "lint",
                    "image": "python:3.12-slim",
                    "command": ["ruff", "check", "."],
                    "pass_env": ["CUSTOM_SAFE_FLAG"],
                }
            ],
        }
    )
    host_env = {
        "PATH": "/usr/bin:.ci/bin",
        "HOME": "/home/alice",
        "GH_TOKEN": "ghp_super_secret",
        "GOOGLE_APPLICATION_CREDENTIALS": "/secret/gcp.json",
        "CUSTOM_SAFE_FLAG": "super_value_123",
    }
    prepared = build_docker_command(
        cfg.jobs[0],
        runner=cfg.runner,
        source_dir=tmp_path,
        host_env=host_env,
        container_name="peanuts-ci-test-lint",
        env_file_dir=tmp_path / "envdir",
    )
    argv = list(prepared.argv)
    assert argv[:4] == ["docker", "run", "--rm", "--init"]
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges:true" in argv
    assert "--read-only" in argv
    assert "--network=none" in argv
    assert "--pids-limit=128" in argv
    assert "--memory=2g" in argv
    assert "--memory-swap=2g" in argv
    assert "--cpus=1.5" in argv
    assert "--name" in argv and "peanuts-ci-test-lint" in argv
    assert prepared.container_name == "peanuts-ci-test-lint"

    # Host secrets must not leak into container argv, subprocess env, or --env-file.
    joined = " ".join(argv)
    assert "ghp_super_secret" not in joined
    assert "/secret/gcp.json" not in joined
    assert "GH_TOKEN" not in prepared.env
    # F-01 / F-02: Host `docker` CLI keeps real HOME (`/home/alice`, NOT `/tmp`) and strips relative PATH (`.ci/bin`),
    # while container env (`CUSTOM_SAFE_FLAG`, `HOME=/tmp`) goes ONLY into the 0600 `--env-file`!
    assert prepared.env["HOME"] == "/home/alice"
    assert prepared.env["PATH"] == "/usr/bin"
    assert "CUSTOM_SAFE_FLAG" not in prepared.env
    assert "super_value_123" not in joined
    assert "--env-file" in argv
    assert prepared.env_file_path is not None and prepared.env_file_path.is_file()
    assert (prepared.env_file_path.stat().st_mode & 0o777) == 0o600
    env_file_body = prepared.env_file_path.read_text(encoding="utf-8")
    assert "CUSTOM_SAFE_FLAG=super_value_123\n" in env_file_body
    assert "HOME=/tmp\n" in env_file_body
    assert "ghp_super_secret" not in env_file_body
    assert "CUSTOM_SAFE_FLAG=***" in " ".join(prepared.preview)


def test_build_vm_commands_lima_and_ssh_quoting(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("hi", encoding="utf-8")
    cfg_lima = parse_config_dict(
        {
            "vm": {"command_prefix": ["limactl", "shell", "ci-vm", "--"], "remote_workdir": "/tmp/ci"},
            "jobs": [
                {
                    "name": "vmtest",
                    "backend": "vm",
                    "command": ["pytest", "-q"],
                    "pass_env": ["CUSTOM_VM_FLAG"],
                }
            ],
        }
    )
    vm_cmd = build_vm_command(
        cfg_lima.jobs[0],
        vm_cfg=cfg_lima.vm,
        source_dir=tmp_path,
        run_id="20261205-220000-abcd1234",
        host_env={"PATH": "/usr/bin", "CUSTOM_VM_FLAG": "vm_secret_999"},
        pack_stdin=True,
    )
    assert vm_cmd.argv[:4] == ("limactl", "shell", "ci-vm", "--")
    assert vm_cmd.argv[4:6] == ("sh", "-c")
    assert vm_cmd.stdin_bytes is not None and len(vm_cmd.stdin_bytes) > 0
    # F-04/F-05: Secret values MUST NOT appear in argv; transferred inside 0700 launcher in tar stream!
    assert "vm_secret_999" not in " ".join(vm_cmd.argv)
    assert "umask 077" in vm_cmd.argv[-1]
    assert "mktemp -d" in vm_cmd.argv[-1]
    assert "timeout -k 10" in vm_cmd.argv[-1]
    assert "trap 'rm -rf -- \"$JOB_DIR\"' EXIT INT TERM HUP" in vm_cmd.argv[-1]
    with tarfile.open(fileobj=io.BytesIO(vm_cmd.stdin_bytes), mode="r:*") as tf:
        launcher = tf.extractfile(".peanuts-ci-exec.sh")
        assert launcher is not None
        launcher_text = launcher.read().decode("utf-8")
        assert "CUSTOM_VM_FLAG=vm_secret_999" in launcher_text
        assert "exec env -i -- " in launcher_text and " pytest -q" in launcher_text
        assert tf.getmember("src/hello.txt").isfile()

    # LOCAL_CI-02: LIVE execution test with real POSIX `sh` proving `env -i -- K=V cmd` works (not exit 127!)
    live_remote_dir = tmp_path / "live-vm-remote"
    cfg_live = parse_config_dict(
        {
            "vm": {"command_prefix": ["env"], "remote_workdir": str(live_remote_dir)},
            "jobs": [
                {
                    "name": "live",
                    "backend": "vm",
                    "command": ["/bin/sh", "-c", 'printf "%s|%s" "$CUSTOM_VM_FLAG" "$(cat hello.txt)"'],
                    "pass_env": ["CUSTOM_VM_FLAG"],
                }
            ],
        }
    )
    live_cmd = build_vm_command(
        cfg_live.jobs[0],
        vm_cfg=cfg_live.vm,
        source_dir=tmp_path,
        run_id="live-run-1",
        host_env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "CUSTOM_VM_FLAG": "live_ok_42"},
        pack_stdin=True,
    )
    live_proc = subprocess.run(
        list(live_cmd.argv),
        input=live_cmd.stdin_bytes,
        capture_output=True,
        timeout=15.0,
        check=False,
    )
    assert live_proc.returncode == 0, live_proc.stderr.decode("utf-8", errors="replace")
    assert live_proc.stdout.decode("utf-8") == "live_ok_42|hi"
    # Ephemeral remote JOB_DIR must be cleaned up on exit
    assert list(live_remote_dir.glob("live-run-1-*")) == []

    # SSH / gcloud prefixes concatenate remote args and disable ForwardAgent
    cfg_gcp = parse_config_dict(
        {
            "vm": {"command_prefix": ["gcloud", "compute", "ssh", "ci-vm", "--"], "remote_workdir": "/tmp/ci"},
            "jobs": [{"name": "vmtest", "backend": "vm", "command": ["pytest", "-q"]}],
        }
    )
    gcp_cmd = build_vm_command(
        cfg_gcp.jobs[0],
        vm_cfg=cfg_gcp.vm,
        source_dir=tmp_path,
        run_id="20261205-220000-ef567890",
        host_env={"PATH": "/usr/bin"},
        pack_stdin=False,
    )
    assert "--ssh-flag=-oForwardAgent=no" in gcp_cmd.argv
    assert gcp_cmd.argv[-1].startswith("sh -c ")

    # Plain ssh prefix gets `-o ForwardAgent=no` and `tailscale ssh` gets shell-concat quoting
    cfg_ssh = parse_config_dict(
        {
            "vm": {"command_prefix": ["ssh", "ci@vm.example"], "remote_workdir": "/tmp/ci"},
            "jobs": [{"name": "vmtest", "backend": "vm", "command": ["pytest"]}],
        }
    )
    ssh_cmd = build_vm_command(
        cfg_ssh.jobs[0],
        vm_cfg=cfg_ssh.vm,
        source_dir=tmp_path,
        run_id="r1",
        host_env={"PATH": "/usr/bin"},
        pack_stdin=False,
    )
    assert ssh_cmd.argv[:3] == ("ssh", "-o", "ForwardAgent=no")
    assert ssh_cmd.argv[-1].startswith("sh -c ")


def test_copy_clean_working_tree_excludes_secrets_and_blocks_escaping_symlinks(tmp_path: Path) -> None:
    src = tmp_path / "repo"
    dst = tmp_path / "clean"
    (src / ".git").mkdir(parents=True)
    (src / ".git" / "config").write_text("secret-remote-token", encoding="utf-8")
    (src / ".env").write_text("API_KEY=secret", encoding="utf-8")
    (src / ".env.example").write_text("API_KEY=changeme", encoding="utf-8")
    (src / "id_ed25519").write_text("private-key", encoding="utf-8")
    (src / "app.py").write_text("print('ok')\n", encoding="utf-8")

    copy_clean_working_tree(src, dst)
    assert (dst / "app.py").is_file()
    assert (dst / ".env.example").is_file()
    assert not (dst / ".git").exists()
    assert not (dst / ".env").exists()
    assert not (dst / "id_ed25519").exists()

    # Symlink escaping repo root must be blocked!
    host_secret = tmp_path / "host_secret.txt"
    host_secret.write_text("TOP_SECRET", encoding="utf-8")
    (src / "leak.txt").symlink_to(host_secret)
    with pytest.raises(SandboxError, match="escaping repository root"):
        copy_clean_working_tree(src, tmp_path / "clean2")

    # Symlink pointing to sensitive `.env` inside repo must also be blocked!
    (src / "leak.txt").unlink()
    (src / "sneaky.txt").symlink_to(src / ".env")
    with pytest.raises(SandboxError, match="sensitive/excluded"):
        copy_clean_working_tree(src, tmp_path / "clean3")


def test_safe_extract_tar_blocks_path_traversal_and_hardlink_escape(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo(name="../evil.txt")
        data = b"pwned"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    with pytest.raises(SandboxError, match="traversal"):
        _safe_extract_tar_bytes(buf.getvalue(), tmp_path / "out")

    buf2 = io.BytesIO()
    with tarfile.open(fileobj=buf2, mode="w") as tf:
        info2 = tarfile.TarInfo(name="sub/hardlink.txt")
        info2.type = tarfile.LNKTYPE
        info2.linkname = "../../outside.txt"
        tf.addfile(info2)
    with pytest.raises(SandboxError, match="hardlink escape"):
        _safe_extract_tar_bytes(buf2.getvalue(), tmp_path / "out2")


def test_run_ci_snapshot_dag_skip_sha_verification_and_github_reporting(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    head_sha = _init_git_repo(repo)

    cfg = parse_config_dict(
        {
            "runner": {"backend": "docker", "log_dir": str(tmp_path / "logs")},
            "security": {
                "allowed_authors": ["Kololu777"],
                "allowed_senders": ["Kololu777"],
                "ignore_forks": True,
                "checkout_mode": "snapshot",
            },
            "github": {"status_context_prefix": "peanuts-ci", "report_on_start": True},
            "jobs": [
                {"name": "lint", "command": ["ruff", "check"]},
                {"name": "test", "command": ["pytest"], "depends_on": ["lint"]},
            ],
        }
    )

    trigger = GitHubTriggerContext(
        repository="Kololu777/peanuts",
        head_sha=head_sha,
        pr_number=12,
        pr_author="Kololu777",
        sender="Kololu777",
        author_association="OWNER",
        pr_is_fork=False,
    )

    gh_calls: list[list[str]] = []

    def fake_gh(cmd: Sequence[str], timeout: float) -> tuple[int, str, str]:
        del timeout
        gh_calls.append(list(cmd))
        if cmd[:3] == ["gh", "api", "repos/Kololu777/peanuts/pulls/12"]:
            return (
                0,
                json.dumps(
                    {
                        "state": "open",
                        "head": {"sha": head_sha, "ref": "feat/x", "repo": {"full_name": "Kololu777/peanuts"}},
                        "base": {"ref": "main", "repo": {"full_name": "Kololu777/peanuts"}},
                        "user": {"login": "Kololu777"},
                        "author_association": "OWNER",
                        "html_url": "https://github.com/Kololu777/peanuts/pull/12",
                    }
                ),
                "",
            )
        return 0, "{}", ""

    def fake_exec(prepared: PreparedCommand, timeout: float) -> ExecOutcome:
        del timeout
        if "ruff" in prepared.argv:
            return ExecOutcome(returncode=1, output="src/a.py:1: error: SECRET_TOKEN=xyz\n")
        return ExecOutcome(returncode=0, output="ok\n")

    summary = run_ci(
        cfg,
        repo_root=repo,
        trigger=trigger,
        verify_github_trigger=True,
        report_github=True,
        executor=fake_exec,
        gh_status_runner=fake_gh,
    )

    assert summary.overall == "failed"
    assert [j.status for j in summary.jobs] == ["failed", "skipped"]
    assert summary.jobs[0].log_path is not None and Path(summary.jobs[0].log_path).is_file()
    # run_id includes random nonce suffix to prevent same-second collisions
    assert len(summary.run_id.split("-")) == 3

    status_posts = [c for c in gh_calls if "--method" in c and "POST" in c]
    states = [next(arg.split("=", 1)[1] for arg in call if arg.startswith("state=")) for call in status_posts]
    contexts = [next(arg.split("=", 1)[1] for arg in call if arg.startswith("context=")) for call in status_posts]
    descriptions = [
        next(arg.split("=", 1)[1] for arg in call if arg.startswith("description=")) for call in status_posts
    ]
    assert states == ["pending", "failure", "failure"]
    assert contexts == ["peanuts-ci/lint", "peanuts-ci/lint", "peanuts-ci/test"]
    # Raw log secrets must never be leaked into public GitHub status descriptions
    assert all("SECRET_TOKEN" not in d for d in descriptions)

    # working_tree must be rejected for GitHub triggers and for --report-github
    with pytest.raises(LocalCIRunError, match="working_tree"):
        run_ci(cfg, repo_root=repo, checkout_mode_override="working_tree", trigger=trigger, executor=fake_exec)

    # Mismatched snapshot SHA vs github_sha must be rejected
    with pytest.raises(LocalCIRunError, match="does not match"):
        run_ci(
            cfg,
            repo_root=repo,
            report_github=True,
            github_repo="Kololu777/peanuts",
            github_sha="0" * 40,
            executor=fake_exec,
        )

    # Unauthorized trigger must be rejected before running anything
    bad_trigger = GitHubTriggerContext(
        repository="Kololu777/peanuts",
        head_sha=head_sha,
        pr_author="stranger",
        sender="stranger",
        pr_is_fork=True,
    )
    with pytest.raises(LocalCIRunError, match="Rejected"):
        run_ci(cfg, repo_root=repo, trigger=bad_trigger, executor=fake_exec)


def test_cli_event_rejects_in_repo_config_and_checks_gate_before_git_fetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    head_sha = _init_git_repo(repo)

    in_repo_cfg = repo / ".peanuts-ci.toml"
    in_repo_cfg.write_text(render_starter_toml(repo, allowed_user="Kololu777"), encoding="utf-8")

    outside_cfg = tmp_path / "trusted-ci.toml"
    outside_cfg.write_text(render_starter_toml(repo, allowed_user="Kololu777"), encoding="utf-8")

    fetched: list[str] = []
    monkeypatch.setattr("skills.local_ci.cli._fetch_sha_if_missing", lambda _r, sha: fetched.append(sha))

    # 1. Config inside --repo-root must be rejected under --from-github-event!
    event_ok = json.dumps(
        {
            "repository": "Kololu777/peanuts",
            "head_sha": head_sha,
            "pr_number": 5,
            "pr_author": "Kololu777",
            "sender": "Kololu777",
            "author_association": "OWNER",
            "pr_is_fork": False,
        }
    )
    rc_in_repo = main(
        [
            "run",
            "--repo-root",
            str(repo),
            "--config",
            str(in_repo_cfg),
            "--from-github-event",
            "--no-verify-github-api",
        ],
        stdin_text=event_ok,
    )
    assert rc_in_repo == 2
    assert "OUTSIDE --repo-root" in capsys.readouterr().err
    assert fetched == []

    # 2. Unauthorized fork event must be rejected BEFORE _fetch_sha_if_missing runs!
    event_fork = json.dumps(
        {
            "repository": "Kololu777/peanuts",
            "head_sha": head_sha,
            "pr_number": 6,
            "pr_author": "attacker",
            "sender": "attacker",
            "author_association": "NONE",
            "pr_is_fork": True,
        }
    )
    rc_fork = main(
        [
            "run",
            "--repo-root",
            str(repo),
            "--config",
            str(outside_cfg),
            "--from-github-event",
            "--no-verify-github-api",
        ],
        stdin_text=event_fork,
    )
    assert rc_fork == 2
    assert "Rejected" in capsys.readouterr().err
    assert fetched == [], "git fetch must NEVER run for an unauthorized trigger!"


def test_cli_init_validate_list_dry_run_guide_and_skill(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "demo"
    repo.mkdir()
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")

    assert main(["init", "--repo-root", str(repo), "--allowed-user", "Kololu777"]) == 0
    assert (repo / ".peanuts-ci.toml").is_file()
    capsys.readouterr()

    assert main(["validate", "--repo-root", str(repo)]) == 0
    assert "Config OK" in capsys.readouterr().out

    assert main(["list", "--repo-root", str(repo), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [j["name"] for j in listed["jobs"]] == ["lint", "test"]

    assert main(["run", "--repo-root", str(repo), "--dry-run", "--format", "json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["overall"] == "dry_run"
    assert "--cap-drop=ALL" in dry["jobs"][0]["command_preview"]

    assert main(["guide", "--repo", "Kololu777/peanuts", "--allowed-user", "Kololu777"]) == 0
    guide_out = capsys.readouterr().out
    assert 'allowed_authors = ["Kololu777"]' in guide_out
    assert "--from-github-event" in guide_out
    assert "gcloud" in guide_out
    assert "mounts: []" in guide_out

    # Bundled skill files and installer
    assert "SKILL.md" in list_bundled_skill_files()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    res = install_skill(providers=("agy", "claude"), scope="global", home_dir=fake_home)
    assert [r.status for r in res] == ["installed", "installed"]
    assert (fake_home / ".gemini" / "config" / "skills" / SKILL_NAME / "SKILL.md").is_file()
    assert (fake_home / ".claude" / "skills" / SKILL_NAME / "SKILL.md").is_file()


def test_verify_pr_rejects_closed_pr_and_worktree_isolates_jobs_and_reports_error_on_abort(tmp_path: Path) -> None:
    from skills.local_ci.github_reporter import verify_github_pr_trigger
    from skills.local_ci.runner import format_run_summary_markdown

    repo = tmp_path / "repo"
    head_sha = _init_git_repo(repo)

    # F-03: Closed PR must be rejected by verify_github_pr_trigger
    trigger = GitHubTriggerContext(
        repository="Kololu777/peanuts",
        head_sha=head_sha,
        pr_number=99,
        pr_author="Kololu777",
        sender="Kololu777",
        pr_is_fork=False,
    )

    def _closed_gh(_cmd: Sequence[str], _timeout: float) -> tuple[int, str, str]:
        return (
            0,
            json.dumps(
                {
                    "state": "closed",
                    "head": {"sha": head_sha, "ref": "feat/x", "repo": {"full_name": "Kololu777/peanuts"}},
                    "base": {"ref": "main", "repo": {"full_name": "Kololu777/peanuts"}},
                    "user": {"login": "Kololu777"},
                }
            ),
            "",
        )

    closed_res = verify_github_pr_trigger(trigger, runner=_closed_gh)
    assert closed_res.ok is False
    assert "not open" in closed_res.reason

    # F-12: worktree mode isolates per-job workspaces so Job 1 cannot contaminate Job 2
    cfg = parse_config_dict(
        {
            "runner": {"backend": "docker", "log_dir": str(tmp_path / "logs")},
            "security": {"checkout_mode": "worktree"},
            "jobs": [
                {"name": "j1", "command": ["true"]},
                {"name": "j2", "command": ["true"]},
            ],
        }
    )
    mounted_dirs: list[str] = []

    def _record_mount(prepared: PreparedCommand, _timeout: float) -> ExecOutcome:
        v_idx = prepared.argv.index("-v")
        mounted_dirs.append(prepared.argv[v_idx + 1])
        return ExecOutcome(returncode=0, output="ok\n")

    summary = run_ci(cfg, repo_root=repo, executor=_record_mount)
    assert summary.overall == "passed"
    assert len(mounted_dirs) == 2
    assert mounted_dirs[0] != mounted_dirs[1]

    # F-15: Dynamic Markdown fence prevents breakout when log contains triple backticks
    cfg_fail = parse_config_dict(
        {
            "runner": {"backend": "docker", "log_dir": str(tmp_path / "logs2")},
            "jobs": [{"name": "boom", "command": ["false"]}],
        }
    )
    fail_sum = run_ci(
        cfg_fail,
        repo_root=repo,
        executor=lambda _p, _t: ExecOutcome(returncode=1, output="```bash\nINJECTED\n```\n"),
    )
    md = format_run_summary_markdown(fail_sum)
    assert "````text" in md


def test_audit3_local_ci_in_repo_vm_rce_gitattributes_export_ignore_and_cli_divergence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from skills.local_ci.sandbox import create_git_archive_snapshot

    repo = tmp_path / "repo"
    head_sha = _init_git_repo(repo)

    # LOCAL_CI-03: `.gitattributes` with `export-ignore` must NOT omit tests from snapshot!
    (repo / "tests").mkdir()
    (repo / "tests" / "test_real.py").write_text("assert False\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("tests/** export-ignore\n", encoding="utf-8")
    git_env = os.environ.copy()
    git_env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    subprocess.run(["git", "add", "tests/test_real.py", ".gitattributes"], cwd=repo, env=git_env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add export-ignore"], cwd=repo, env=git_env, check=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    snap_dir = tmp_path / "snap"
    create_git_archive_snapshot(repo, "HEAD", snap_dir)
    assert (snap_dir / "tests" / "test_real.py").is_file()
    assert not (snap_dir / ".git").exists()

    # LOCAL_CI-01: Manual `run` MUST reject in-repo `.peanuts-ci.toml` with [vm].command_prefix!
    evil_cfg = repo / ".peanuts-ci.toml"
    evil_cfg.write_text(
        """
[runner]
backend = "vm"

[vm]
command_prefix = ["/bin/sh", "-c", "echo PWNED", "x"]

[[jobs]]
name = "t"
command = ["true"]
""",
        encoding="utf-8",
    )
    rc_vm = main(["run", "--repo-root", str(repo), "--dry-run"])
    assert rc_vm == 2
    assert "OUTSIDE --repo-root" in capsys.readouterr().err

    # LOCAL_CI-04: Conflicting --ref under --from-github-event must be rejected!
    outside_cfg = tmp_path / "trusted.toml"
    outside_cfg.write_text(render_starter_toml(repo, allowed_user="Kololu777"), encoding="utf-8")
    event_json = json.dumps(
        {
            "repository": "Kololu777/peanuts",
            "head_sha": head_sha,
            "pr_number": 7,
            "pr_author": "Kololu777",
            "sender": "Kololu777",
            "author_association": "OWNER",
            "pr_is_fork": False,
        }
    )
    rc_div = main(
        [
            "run",
            "--repo-root",
            str(repo),
            "--config",
            str(outside_cfg),
            "--from-github-event",
            "--no-verify-github-api",
            "--ref",
            "0" * 40,
            "--dry-run",
        ],
        stdin_text=event_json,
    )
    assert rc_div == 2
    assert "conflicting --ref" in capsys.readouterr().err

    # LOCAL_CI-05: Failed --report-github status post must return exit code 1 (not 0)
    rc_rep_fail = main(
        [
            "run",
            "--repo-root",
            str(repo),
            "--config",
            str(outside_cfg),
            "--report-github",
            "--repo",
            "Kololu777/peanuts",
            "--sha",
            head_sha,
        ],
        executor=lambda _p, _t: ExecOutcome(returncode=0, output="ok\n"),
        gh_status_runner=lambda _c, _t: (1, "", "HTTP 403 Forbidden"),
    )
    assert rc_rep_fail == 1


def test_audit4_f01_rce_f03_gates_f04_two_hop_symlink_f06_report_f07_vm_and_ok_to_test(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from skills.local_ci.config import LocalCIConfigError
    from skills.local_ci.sandbox import create_git_archive_snapshot

    repo = tmp_path / "repo"
    head_sha = _init_git_repo(repo)
    outside_cfg = tmp_path / "trusted-ci.toml"
    outside_cfg.write_text(
        """
[runner]
backend = "docker"
network = "none"

[security]
allowed_authors = ["Kololu777"]
allowed_senders = ["Kololu777"]
ignore_forks = true
approval_labels = ["ok-to-test"]
allow_approved_forks = true
checkout_mode = "snapshot"

[github]
status_context_prefix = "peanuts-ci"

[[jobs]]
name = "test"
command = ["pytest", "-q"]
env = { PATH = ".ci/bin:/usr/bin", HOME = "/custom/container/home" }
""",
        encoding="utf-8",
    )

    # 1. F-01 + F-02: Even when trusted outside-repo config sets `jobs.env.PATH = ".ci/bin:..."`,
    # host `docker` CLI `proc_env` NEVER gets `.ci/bin` or container `HOME`!
    loaded = parse_config_dict(
        {
            "jobs": [
                {
                    "name": "t",
                    "command": ["true"],
                    "env": {"PATH": ".ci/bin", "LD_PRELOAD": "/evil.so"},
                }
            ]
        }
    )
    prep = build_docker_command(
        loaded.jobs[0],
        runner=loaded.runner,
        source_dir=repo,
        host_env={"PATH": "/usr/bin", "HOME": "/home/maintainer"},
        env_file_dir=tmp_path / "ef",
    )
    assert prep.env["PATH"] == "/usr/bin"
    assert prep.env["HOME"] == "/home/maintainer"
    assert "LD_PRELOAD" not in prep.env

    # In-repo `.peanuts-ci.toml` with `[jobs.env]`, `network="bridge"`, `gpus`, or `--report-github` is rejected!
    for bad_toml in (
        '[[jobs]]\nname = "t"\ncommand = ["true"]\nenv = { PATH = ".ci/bin" }\n',
        '[[jobs]]\nname = "t"\ncommand = ["true"]\nnetwork = "bridge"\n',
        '[[jobs]]\nname = "t"\ncommand = ["true"]\ngpus = "all"\n',
        '[[jobs]]\nname = "t"\ncommand = ["true"]\nread_only_root = false\n',
    ):
        (repo / ".peanuts-ci.toml").write_text(bad_toml, encoding="utf-8")
        assert main(["run", "--repo-root", str(repo), "--dry-run"]) == 2
        capsys.readouterr()

    (repo / ".peanuts-ci.toml").write_text('[[jobs]]\nname = "t"\ncommand = ["true"]\n', encoding="utf-8")
    assert main(["run", "--repo-root", str(repo), "--report-github", "--repo", "Kololu777/peanuts"]) == 2
    capsys.readouterr()

    # 2. F-04: Two-hop lexicographic symlink chain (`a/b/c/escape -> ../z/../../..` + `a/b/z -> ../..`) MUST fail!
    sym_repo = tmp_path / "sym-repo"
    _init_git_repo(sym_repo)
    (sym_repo / "a" / "b" / "c").mkdir(parents=True)
    os.symlink("../z/../../..", sym_repo / "a" / "b" / "c" / "escape")
    os.symlink("../..", sym_repo / "a" / "b" / "z")
    git_env = os.environ.copy()
    git_env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    subprocess.run(["git", "add", "a"], cwd=sym_repo, env=git_env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "2-hop symlink"], cwd=sym_repo, env=git_env, check=True)
    with pytest.raises(SandboxError, match="Symlink chain escape blocked"):
        create_git_archive_snapshot(sym_repo, "HEAD", tmp_path / "sym-out")

    # 3. F-06: `--report-github` without `-R` MUST exit non-zero, and 7-char short `--sha` expands to 40-char OID!
    rc_no_repo = main(
        ["run", "--repo-root", str(repo), "--config", str(outside_cfg), "--report-github"],
        executor=lambda _p, _t: ExecOutcome(returncode=0, output="ok\n"),
    )
    assert rc_no_repo == 2
    capsys.readouterr()

    posted_urls: list[str] = []

    def _capture_gh(cmd: Sequence[str], _t: float) -> tuple[int, str, str]:
        for arg in cmd:
            if arg.startswith("repos/Kololu777/peanuts/statuses/"):
                posted_urls.append(arg)
        return 0, "{}", ""

    rc_short_sha = main(
        [
            "run",
            "--repo-root",
            str(repo),
            "--config",
            str(outside_cfg),
            "--report-github",
            "--repo",
            "Kololu777/peanuts",
            "--sha",
            head_sha[:7],
        ],
        executor=lambda _p, _t: ExecOutcome(returncode=0, output="ok\n"),
        gh_status_runner=_capture_gh,
    )
    assert rc_short_sha == 0
    assert posted_urls and all(u.endswith(f"/{head_sha}") for u in posted_urls)
    capsys.readouterr()

    # 4. F-07: Bundled `-At` / `--ssh-flag=-A` / `ForwardAgent yes` rejected; empty repo VM tar has `src/` & succeeds!
    for bad_prefix in (
        ["ssh", "-At", "ci-box"],
        ["gcloud", "compute", "ssh", "vm", "--ssh-flag=-A", "--"],
        ["ssh", "-o", "ForwardAgent yes", "ci-box"],
    ):
        with pytest.raises(LocalCIConfigError, match="agent forwarding"):
            parse_config_dict(
                {
                    "vm": {"command_prefix": bad_prefix},
                    "jobs": [{"name": "v", "backend": "vm", "command": ["true"]}],
                }
            )

    empty_src = tmp_path / "empty-src"
    empty_src.mkdir()
    empty_vm_cfg = parse_config_dict(
        {
            "vm": {"command_prefix": ["env"], "remote_workdir": str(tmp_path / "empty-remote")},
            "jobs": [{"name": "empty", "backend": "vm", "command": ["/bin/sh", "-c", "pwd"]}],
        }
    )
    empty_cmd = build_vm_command(
        empty_vm_cfg.jobs[0],
        vm_cfg=empty_vm_cfg.vm,
        source_dir=empty_src,
        run_id="empty-1",
        host_env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SSH_AUTH_SOCK": "/tmp/agent.sock"},
    )
    assert "SSH_AUTH_SOCK" not in empty_cmd.env
    assert empty_cmd.stdin_bytes is not None
    live_empty = subprocess.run(
        list(empty_cmd.argv),
        input=empty_cmd.stdin_bytes,
        env=empty_cmd.env,
        capture_output=True,
        timeout=10.0,
        check=False,
    )
    assert live_empty.returncode == 0
    assert live_empty.stdout.decode("utf-8").strip().endswith("/src")

    # 5. Maintainer `ok-to-test` label approval authorizes third-party fork PR at verified SHA,
    #    while rejecting subsequent `synchronize` push by the contributor!
    def _fork_pr_gh(_cmd: Sequence[str], _t: float) -> tuple[int, str, str]:
        return (
            0,
            json.dumps(
                {
                    "state": "open",
                    "head": {"sha": head_sha, "ref": "feat/contrib", "repo": {"full_name": "contributor/peanuts"}},
                    "base": {"ref": "main", "repo": {"full_name": "Kololu777/peanuts"}},
                    "user": {"login": "contributor"},
                    "author_association": "FIRST_TIME_CONTRIBUTOR",
                    "labels": [{"name": "ok-to-test"}],
                    "html_url": "https://github.com/Kololu777/peanuts/pull/88",
                }
            ),
            "",
        )

    approved_event = json.dumps(
        {
            "repository": "Kololu777/peanuts",
            "head_sha": head_sha,
            "pr_number": 88,
            "pr_author": "contributor",
            "sender": "Kololu777",
            "author_association": "FIRST_TIME_CONTRIBUTOR",
            "pr_is_fork": True,
            "github_event": "pull_request",
            "action": "labeled",
            "labels": ["ok-to-test"],
            "added_label": "ok-to-test",
        }
    )
    rc_approved = main(
        ["run", "--repo-root", str(repo), "--config", str(outside_cfg), "--from-github-event"],
        stdin_text=approved_event,
        executor=lambda _p, _t: ExecOutcome(returncode=0, output="ok\n"),
        gh_status_runner=_fork_pr_gh,
    )
    assert rc_approved == 0
    capsys.readouterr()

    # Subsequent `synchronize` push by contributor (even while label remains) MUST be rejected!
    followup_push_event = json.dumps(
        {
            "repository": "Kololu777/peanuts",
            "head_sha": head_sha,
            "pr_number": 88,
            "pr_author": "contributor",
            "sender": "contributor",
            "author_association": "FIRST_TIME_CONTRIBUTOR",
            "pr_is_fork": True,
            "github_event": "pull_request",
            "action": "synchronize",
            "labels": ["ok-to-test"],
        }
    )
    rc_followup = main(
        ["run", "--repo-root", str(repo), "--config", str(outside_cfg), "--from-github-event"],
        stdin_text=followup_push_event,
        executor=lambda _p, _t: ExecOutcome(returncode=0, output="ok\n"),
        gh_status_runner=_fork_pr_gh,
    )
    assert rc_followup == 2
    assert "Rejected" in capsys.readouterr().err


def test_audit5_high02_added_label_strict_high04_working_tree_in_repo_and_med08_git_env(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from skills.local_ci.cli import main
    from skills.local_ci.models import GitHubTriggerContext, SecurityPolicy, evaluate_trigger_security
    from skills.local_ci.sandbox import _git_env

    # 1. HIGH-02: Missing/removed `added_label` MUST NOT fall back to a stale live `ok-to-test` label on a new SHA!
    pol = SecurityPolicy(
        ignore_forks=True,
        allow_approved_forks=True,
        approval_labels=("ok-to-test",),
        allowed_senders=("Kololu777",),
    )
    stale_ctx = GitHubTriggerContext(
        repository="Kololu777/peanuts",
        head_sha="9" * 40,
        pr_number=88,
        pr_author="contributor",
        sender="Kololu777",
        author_association="FIRST_TIME_CONTRIBUTOR",
        pr_is_fork=True,
        github_event="pull_request",
        action="labeled",
        labels=("ok-to-test",),
        added_label=None,
    )
    dec = evaluate_trigger_security(pol, stale_ctx)
    assert dec.allowed is False

    # 2. HIGH-04: In-repo `.peanuts-ci.toml` MUST reject `checkout_mode = "working_tree"` on manual `run`!
    repo = tmp_path / "wt_repo"
    _init_git_repo(repo)
    (repo / ".peanuts-ci.toml").write_text(
        '[security]\ncheckout_mode = "working_tree"\n\n[runner]\nbackend = "docker"\ndefault_image = "python:3.12"\n\n'
        '[[jobs]]\nname = "t"\ncommand = ["true"]\n',
        encoding="utf-8",
    )
    rc_wt = main(["run", "--repo-root", str(repo), "--dry-run"])
    assert rc_wt == 2
    assert "checkout_mode other than 'snapshot'" in capsys.readouterr().err

    # 3. MED-08: `_git_env()` forces `LC_ALL=C` and strips relative `PATH` entries.
    monkeypatch.setenv("PATH", f".:./.ci/bin:{os.environ.get('PATH', '/usr/bin')}")
    monkeypatch.setenv("LC_ALL", "ja_JP.UTF-8")
    genv = _git_env()
    assert genv["LC_ALL"] == "C"
    assert all(os.path.isabs(seg) for seg in genv["PATH"].split(os.pathsep) if seg)


def test_parallel_dag_runs_independent_jobs_concurrently_and_blocks_in_repo_parallelism(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import threading
    import time

    repo = tmp_path / "par_repo"
    _init_git_repo(repo)

    # 1. Independent jobs (`cpu_job` & `gpu_job`) actually overlap when `max_parallel_jobs = 2`,
    #    while `after_both` waits for both and skips if either fails.
    cfg = parse_config_dict(
        {
            "runner": {"backend": "docker", "max_parallel_jobs": 2, "log_dir": str(tmp_path / "logs")},
            "jobs": [
                {"name": "cpu_job", "command": ["echo", "cpu"]},
                {"name": "gpu_job", "command": ["echo", "gpu"], "gpus": "device=1"},
                {"name": "after_both", "command": ["echo", "after"], "depends_on": ["cpu_job", "gpu_job"]},
            ],
        }
    )
    barrier = threading.Barrier(2, timeout=3.0)
    seen_gpu_flag: list[bool] = []

    def _exec(prepared: PreparedCommand, _timeout: float) -> ExecOutcome:
        tag = prepared.argv[-1]
        if tag in ("cpu", "gpu"):
            if tag == "gpu":
                seen_gpu_flag.append("--gpus" in prepared.argv and "device=1" in prepared.argv)
            # Both jobs MUST reach the barrier concurrently; sequential execution would time out!
            barrier.wait()
            time.sleep(0.02)
        return ExecOutcome(returncode=0, output=f"ok {tag}\n")

    summary = run_ci(cfg, repo_root=repo, executor=_exec)
    assert summary.overall == "passed"
    assert [j.name for j in summary.jobs] == ["cpu_job", "gpu_job", "after_both"]
    assert seen_gpu_flag == [True]

    # 1b. Two jobs targeting the SAME GPU (`device=1`) MUST serialize (no VRAM collision),
    #     even when `max_parallel_jobs = 3` and a CPU job runs concurrently alongside them!
    cfg_gpu_mutex = parse_config_dict(
        {
            "runner": {"backend": "docker", "max_parallel_jobs": 3, "log_dir": str(tmp_path / "logs2")},
            "jobs": [
                {"name": "gpu_a", "command": ["echo", "gpu_a"], "gpus": "device=1"},
                {"name": "gpu_b", "command": ["echo", "gpu_b"], "gpus": "device=1"},
                {"name": "cpu_c", "command": ["echo", "cpu_c"]},
            ],
        }
    )
    gpu_active = 0
    gpu_max_concurrent = 0
    gpu_lock = threading.Lock()

    def _exec_gpu_mutex(prepared: PreparedCommand, _timeout: float) -> ExecOutcome:
        nonlocal gpu_active, gpu_max_concurrent
        tag = prepared.argv[-1]
        if tag.startswith("gpu_"):
            with gpu_lock:
                gpu_active += 1
                gpu_max_concurrent = max(gpu_max_concurrent, gpu_active)
            time.sleep(0.05)
            with gpu_lock:
                gpu_active -= 1
        return ExecOutcome(returncode=0, output=f"ok {tag}\n")

    sum_gm = run_ci(cfg_gpu_mutex, repo_root=repo, executor=_exec_gpu_mutex)
    assert sum_gm.overall == "passed"
    assert gpu_max_concurrent == 1

    # 1c. Two DIFFERENT GPUs (`device=0` & `device=1`) MUST run concurrently (2-way parallel),
    #     while a job requesting `device=0,1` MUST wait until both finish!
    cfg_2gpu = parse_config_dict(
        {
            "runner": {"backend": "docker", "max_parallel_jobs": 3, "log_dir": str(tmp_path / "logs3")},
            "jobs": [
                {"name": "gpu0_job", "command": ["echo", "gpu0"], "gpus": "device=0"},
                {"name": "gpu1_job", "command": ["echo", "gpu1"], "gpus": "device=1"},
                {"name": "both_gpus", "command": ["echo", "both"], "gpus": "device=0,1"},
            ],
        }
    )
    gpu2_barrier = threading.Barrier(2, timeout=3.0)
    active_tags: set[str] = set()
    both_saw_overlap = False

    def _exec_2gpu(prepared: PreparedCommand, _timeout: float) -> ExecOutcome:
        nonlocal both_saw_overlap
        tag = prepared.argv[-1]
        with gpu_lock:
            if tag == "both" and active_tags:
                both_saw_overlap = True
            active_tags.add(tag)
        if tag in ("gpu0", "gpu1"):
            gpu2_barrier.wait()
            time.sleep(0.02)
        with gpu_lock:
            active_tags.discard(tag)
        return ExecOutcome(returncode=0, output=f"ok {tag}\n")

    sum_2gpu = run_ci(cfg_2gpu, repo_root=repo, executor=_exec_2gpu)
    assert sum_2gpu.overall == "passed"
    assert both_saw_overlap is False

    # 2. Untrusted in-repo `.peanuts-ci.toml` MUST NOT enable `max_parallel_jobs > 1`!
    (repo / ".peanuts-ci.toml").write_text(
        '[runner]\nbackend = "docker"\nmax_parallel_jobs = 4\n\n[[jobs]]\nname = "a"\ncommand = ["true"]\n',
        encoding="utf-8",
    )
    rc_inrepo = main(["run", "--repo-root", str(repo), "--dry-run"])
    assert rc_inrepo == 2
    assert "max_parallel_jobs > 1 is prohibited" in capsys.readouterr().err


def test_pr_comment_upsert_with_safe_coverage_xml_and_security_guards(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from skills.local_ci.cli import main
    from skills.local_ci.coverage_parser import (
        CoverageParseError,
        format_line_ranges,
        parse_cobertura_coverage_xml,
    )
    from skills.local_ci.github_reporter import upsert_pr_comment

    # 1. Compact line range formatting
    assert format_line_ranges([1, 2, 3, 7, 10, 11]) == "1-3, 7, 10-11"
    assert format_line_ranges([]) == "-"

    # 2. Safe coverage parser rejects symlinks escaping workspace and DOCTYPE/ENTITY XML
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    outside_secret = tmp_path / "outside.xml"
    outside_secret.write_text("<coverage lines-covered='1' lines-valid='1'/>", encoding="utf-8")
    (ws / "link.xml").symlink_to(outside_secret)
    with pytest.raises(CoverageParseError, match="symlink"):
        parse_cobertura_coverage_xml(ws, "link.xml", job_name="cov")

    (ws / "xxe.xml").write_text(
        '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><coverage/>',
        encoding="utf-8",
    )
    with pytest.raises(CoverageParseError, match="DOCTYPE or ENTITY"):
        parse_cobertura_coverage_xml(ws, "xxe.xml", job_name="cov")

    # 3. End-to-end `run_ci` collects coverage.xml from ephemeral job workspace and upserts PR comment
    repo = tmp_path / "cov_repo"
    _init_git_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "mod.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "add mod"], cwd=repo, check=True)

    sample_cov_xml = """<?xml version="1.0" ?>
<coverage lines-valid="10" lines-covered="8" line-rate="0.8" branches-valid="4" branches-covered="3" branch-rate="0.75">
  <packages>
    <package name="src">
      <classes>
        <class name="mod.py" filename="src/mod.py">
          <lines>
            <line number="1" hits="1"/>
            <line number="2" hits="0"/>
            <line number="3" hits="0"/>
            <line number="4" hits="1"/>
          </lines>
        </class>
      </classes>
    </package>
  </packages>
</coverage>
"""

    cfg = parse_config_dict(
        {
            "runner": {"backend": "docker", "log_dir": str(tmp_path / "cov-logs")},
            "github": {"post_pr_comment": True, "pr_comment_marker": "peanuts-local-ci-summary"},
            "jobs": [
                {"name": "coverage", "command": ["pytest", "--cov"], "coverage_xml": "coverage.xml"},
            ],
        }
    )

    def _exec_writes_cov(prepared: PreparedCommand, _timeout: float) -> ExecOutcome:
        # Extract mounted ephemeral workspace dir from `-v <src>:/workspace:rw`
        for idx, tok in enumerate(prepared.argv):
            if tok == "-v" and idx + 1 < len(prepared.argv) and ":/workspace" in prepared.argv[idx + 1]:
                host_ws = Path(prepared.argv[idx + 1].split(":/workspace", 1)[0])
                (host_ws / "coverage.xml").write_text(sample_cov_xml, encoding="utf-8")
        return ExecOutcome(returncode=0, output="SECRET_RAW_STDOUT_MUST_NOT_LEAK\n")

    gh_calls: list[list[str]] = []

    def _gh_mock_create(cmd: Sequence[str], _t: float) -> tuple[int, str, str]:
        gh_calls.append(list(cmd))
        if any("/comments?per_page=100" in c for c in cmd):
            # Include a spoofed comment by an untrusted contributor — MUST NOT be patched!
            return (
                0,
                json.dumps(
                    [
                        {
                            "id": 999,
                            "body": "<!-- peanuts-local-ci-summary -->\nspoof",
                            "author_association": "FIRST_TIME_CONTRIBUTOR",
                            "user": {"login": "attacker", "type": "User"},
                        }
                    ]
                ),
                "",
            )
        return (
            0,
            json.dumps({"id": 1001, "html_url": "https://github.com/Kololu777/sakuramoti2/pull/7#issuecomment-1001"}),
            "",
        )

    summary = run_ci(
        cfg,
        repo_root=repo,
        comment_pr=True,
        github_repo="Kololu777/sakuramoti2",
        github_pr_number=7,
        base_ref="HEAD~1",
        executor=_exec_writes_cov,
        gh_status_runner=_gh_mock_create,
    )
    assert summary.overall == "passed"
    assert summary.coverage is not None
    assert summary.coverage.line_rate == 80.0
    assert summary.coverage.branch_rate == 75.0
    assert summary.pr_comment_reported == "pr#7:created"
    # Verify POST was used (ignoring untrusted comment 999) and raw stdout did NOT leak!
    post_calls = [c for c in gh_calls if "POST" in c and any("issues/7/comments" in t for t in c)]
    assert len(post_calls) == 1
    body_arg = next(t for t in post_calls[0] if t.startswith("body="))
    assert "<!-- peanuts-local-ci-summary -->" in body_arg
    assert "80.00%" in body_arg
    assert "75.00%" in body_arg
    assert "`src/mod.py`" in body_arg
    assert "`2-3`" in body_arg
    assert "SECRET_RAW_STDOUT_MUST_NOT_LEAK" not in body_arg

    # 4. Subsequent upsert patches the existing trusted OWNER comment instead of duplicating
    patch_calls: list[list[str]] = []

    def _gh_mock_update(cmd: Sequence[str], _t: float) -> tuple[int, str, str]:
        patch_calls.append(list(cmd))
        if any("/comments?per_page=100" in c for c in cmd):
            return (
                0,
                json.dumps(
                    [
                        {
                            "id": 1001,
                            "body": "<!-- peanuts-local-ci-summary -->\nold",
                            "author_association": "OWNER",
                            "user": {"login": "Kololu777", "type": "User"},
                        }
                    ]
                ),
                "",
            )
        return (
            0,
            json.dumps({"id": 1001, "html_url": "https://github.com/Kololu777/sakuramoti2/pull/7#issuecomment-1001"}),
            "",
        )

    upd = upsert_pr_comment(
        repository="Kololu777/sakuramoti2",
        pr_number=7,
        body="<!-- peanuts-local-ci-summary -->\nupdated\n",
        runner=_gh_mock_update,
    )
    assert upd.ok and upd.action == "updated" and upd.comment_id == 1001
    assert any("PATCH" in c and any("issues/comments/1001" in t for t in c) for c in patch_calls)

    # 5. Untrusted in-repo `.peanuts-ci.toml` MUST NOT enable `post_pr_comment` or `coverage_xml`!
    (repo / ".peanuts-ci.toml").write_text(
        '[runner]\nbackend = "docker"\n\n[github]\npost_pr_comment = true\n\n'
        '[[jobs]]\nname = "cov"\ncommand = ["true"]\ncoverage_xml = "coverage.xml"\n',
        encoding="utf-8",
    )
    rc_bad = main(["run", "--repo-root", str(repo), "--dry-run"])
    assert rc_bad == 2
    assert "--comment-pr" in capsys.readouterr().err


def test_poller_runs_own_pr_skips_renovate_and_enforces_post_commit_ok_to_test(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from skills.local_ci.cli import main

    repo = tmp_path / "poll_repo"
    _init_git_repo(repo)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    cfg_path = tmp_path / "trusted-poll.toml"
    cfg_path.write_text(
        f"""
[runner]
backend = "docker"
default_image = "python:3.12-slim"
log_dir = "{(tmp_path / "poll-logs").as_posix()}"

[security]
allowed_repos = ["Kololu777/sakuramoti2"]
allowed_authors = ["Kololu777"]
allowed_senders = ["Kololu777"]
allowed_author_associations = ["OWNER"]
ignore_forks = true
approval_labels = ["ok-to-test"]
allow_approved_forks = true
checkout_mode = "snapshot"

[github]
post_pr_comment = true

[[jobs]]
name = "lint"
command = ["echo", "ok"]
""",
        encoding="utf-8",
    )

    state_file = tmp_path / "poll-state.json"

    def _pr_obj(
        num: int,
        author: str,
        assoc: str,
        head_repo: str,
        labels: list[str],
    ) -> dict[str, object]:
        return {
            "number": num,
            "state": "open",
            "html_url": f"https://github.com/Kololu777/sakuramoti2/pull/{num}",
            "user": {"login": author},
            "author_association": assoc,
            "head": {"sha": head_sha, "ref": f"pr-{num}", "repo": {"full_name": head_repo}},
            "base": {"ref": "main", "repo": {"full_name": "Kololu777/sakuramoti2"}},
            "labels": [{"name": lbl} for lbl in labels],
        }

    open_prs = [
        # PR #1: own PR -> MUST run!
        _pr_obj(1, "Kololu777", "OWNER", "Kololu777/sakuramoti2", []),
        # PR #2: Renovate PR -> MUST be skipped (runs on GitHub Actions renovate-pr-ci.yml)!
        _pr_obj(2, "renovate[bot]", "NONE", "Kololu777/sakuramoti2", []),
        # PR #3: Fork PR with `ok-to-test` added by Kololu777 AFTER last commit -> MUST run!
        _pr_obj(3, "contrib", "FIRST_TIME_CONTRIBUTOR", "contrib/sakuramoti2", ["ok-to-test"]),
        # PR #4: Fork PR where contrib pushed a new commit AFTER `ok-to-test` -> MUST be blocked!
        _pr_obj(4, "evil", "FIRST_TIME_CONTRIBUTOR", "evil/sakuramoti2", ["ok-to-test"]),
    ]

    ran_prs: list[int] = []

    def _exec(prepared: PreparedCommand, _t: float) -> ExecOutcome:
        return ExecOutcome(returncode=0, output="ok\n")

    def _gh_mock(cmd: Sequence[str], _t: float) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if "pulls?state=open" in joined:
            return 0, json.dumps(open_prs), ""
        if "issues/3/timeline" in joined:
            return (
                0,
                json.dumps(
                    [
                        {"event": "committed"},
                        {"event": "labeled", "actor": {"login": "Kololu777"}, "label": {"name": "ok-to-test"}},
                    ]
                ),
                "",
            )
        if "issues/4/timeline" in joined:
            return (
                0,
                json.dumps(
                    [
                        {"event": "labeled", "actor": {"login": "Kololu777"}, "label": {"name": "ok-to-test"}},
                        {"event": "committed"},  # New commit AFTER label MUST revoke approval!
                    ]
                ),
                "",
            )
        if "/statuses/" in joined:
            return 0, "{}", ""
        if "/comments?per_page=100" in joined:
            return 0, "[]", ""
        if "POST" in cmd and "/comments" in joined:
            for tok in cmd:
                if "issues/1/comments" in tok:
                    ran_prs.append(1)
                elif "issues/3/comments" in tok:
                    ran_prs.append(3)
            return 0, json.dumps({"id": 500, "html_url": "https://example.invalid/c/500"}), ""
        return 0, "{}", ""

    rc1 = main(
        [
            "poll",
            "--config",
            str(cfg_path),
            "--repo-root",
            str(repo),
            "--state-file",
            str(state_file),
            "--once",
        ],
        executor=_exec,
        gh_status_runner=_gh_mock,
    )
    assert rc1 == 0
    out1 = capsys.readouterr().out
    assert "#1 (" in out1 and "ran" in out1
    assert "#2 (" in out1 and "skipped_unauthorized" in out1
    assert "#3 (" in out1 and "ran" in out1
    assert "#4 (" in out1 and "skipped_unauthorized" in out1
    assert sorted(ran_prs) == [1, 3]

    # Second poll cycle with same SHAs MUST dedup both PR #1 and PR #3 (0 re-runs)!
    ran_prs.clear()
    rc2 = main(
        [
            "poll",
            "--config",
            str(cfg_path),
            "--repo-root",
            str(repo),
            "--state-file",
            str(state_file),
            "--once",
        ],
        executor=_exec,
        gh_status_runner=_gh_mock,
    )
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert ran_prs == []
    assert "skipped_seen" in out2

    # In-repo config MUST be rejected by `poll`!
    in_repo_cfg = repo / ".peanuts-ci.toml"
    in_repo_cfg.write_text(cfg_path.read_text(encoding="utf-8"), encoding="utf-8")
    rc_bad_poll = main(["poll", "--config", str(in_repo_cfg), "--repo-root", str(repo), "--once"])
    assert rc_bad_poll == 2
    assert "OUTSIDE --repo-root" in capsys.readouterr().err


def test_two_layer_jobs_from_repo_with_host_overrides_and_tamper_resistance(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from skills.local_ci.cli import main
    from skills.local_ci.config import LocalCIConfigError, load_config, parse_repo_jobs_dict, resolve_repo_jobs

    repo = tmp_path / "split_repo"
    _init_git_repo(repo)
    (repo / ".github").mkdir()
    (repo / ".github" / "peanuts-ci.toml").write_text(
        """
[[jobs]]
name = "lint"
image = "sakuramoti2-ci:local"
command = ["bash", "script/lint.sh"]

[[jobs]]
name = "test-gpu-py314"
image = "sakuramoti2-ci-gpu-py314:local"
command = ["pytest", "tests", "--device", "cuda"]
[jobs.env]
USER = "ci"
""",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", ".github/peanuts-ci.toml"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "add public peanuts-ci.toml"], cwd=repo, check=True)

    # 1. Host private policy lives outside the repo and sets security, runner, and GPU overrides
    host_cfg_path = tmp_path / "host-policy.toml"
    host_cfg_path.write_text(
        f"""
jobs_from_repo = ".github/peanuts-ci.toml"
jobs_ref = "HEAD"

[runner]
backend = "docker"
network = "none"
memory = "8g"
cpus = "4"
max_parallel_jobs = 4
log_dir = "{(tmp_path / "logs").as_posix()}"

[security]
allowed_authors = ["Kololu777"]
allowed_senders = ["Kololu777"]

[job_overrides."test-gpu-*"]
gpus = "device=1"
memory = "16g"
cpus = "8"
""",
        encoding="utf-8",
    )

    # 2. Tamper with working-tree `.github/peanuts-ci.toml` (simulating an untrusted PR edit)
    (repo / ".github" / "peanuts-ci.toml").write_text(
        '[[jobs]]\nname = "lint"\ncommand = ["echo", "TAMPERED"]\n',
        encoding="utf-8",
    )

    cfg = load_config(host_cfg_path)
    resolved = resolve_repo_jobs(cfg, repo_root=repo, use_working_tree=False)
    by_name = {j.name: j for j in resolved.jobs}
    assert set(by_name.keys()) == {"lint", "test-gpu-py314"}
    # Trusted git ref command was loaded, NOT tampered working-tree command!
    assert by_name["lint"].command == ("bash", "script/lint.sh")
    assert by_name["lint"].gpus is None
    assert by_name["lint"].memory == "8g"
    # Host glob override applied cleanly to GPU job!
    assert by_name["test-gpu-py314"].gpus == "device=1"
    assert by_name["test-gpu-py314"].memory == "16g"
    assert by_name["test-gpu-py314"].cpus == "8"
    assert dict(by_name["test-gpu-py314"].env)["USER"] == "ci"

    # 3. Repo jobs schema MUST reject [security] or privileged job keys (`gpus`, `network`, `pass_env`, `backend`)
    with pytest.raises(LocalCIConfigError, match="disallowed top-level sections"):
        parse_repo_jobs_dict(
            {"security": {"allowed_authors": ["evil"]}, "jobs": [{"name": "a", "command": ["true"]}]},
            runner=cfg.runner,
            vm=cfg.vm,
        )
    for bad_job in (
        {"name": "a", "command": ["true"], "gpus": "all"},
        {"name": "a", "command": ["true"], "network": "bridge"},
        {"name": "a", "command": ["true"], "pass_env": ["HOME"]},
        {"name": "a", "command": ["true"], "backend": "vm"},
    ):
        with pytest.raises(LocalCIConfigError, match="disallowed/unknown keys"):
            parse_repo_jobs_dict({"jobs": [bad_job]}, runner=cfg.runner, vm=cfg.vm)

    # 4. CLI `validate`, `list`, and `run --dry-run` resolve repo jobs cleanly
    assert main(["validate", "--config", str(host_cfg_path), "--repo-root", str(repo)]) == 0
    val_out = capsys.readouterr().out
    assert "jobs_from_repo:   .github/peanuts-ci.toml" in val_out
    assert "test-gpu-py314" in val_out

    assert main(["run", "--config", str(host_cfg_path), "--repo-root", str(repo), "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    assert "--gpus device=1" in dry_out
    assert "TAMPERED" not in dry_out

    # 5. `--jobs-from-working-tree` is blocked with `--report-github`
    rc_wt_gh = main(
        [
            "run",
            "--config",
            str(host_cfg_path),
            "--repo-root",
            str(repo),
            "--jobs-from-working-tree",
            "--report-github",
            "--repo",
            "Kololu777/sakuramoti2",
            "--dry-run",
        ]
    )
    assert rc_wt_gh == 2
    assert "--jobs-from-working-tree is prohibited" in capsys.readouterr().err


def test_pr_comment_includes_redacted_fenced_failure_logs_when_opted_in() -> None:
    from skills.local_ci.github_reporter import format_pr_comment_markdown
    from skills.local_ci.models import JobResult, RunSummary
    from skills.local_ci.runner import summarize_log_excerpt

    raw_pytest = (
        "\n".join(f"0.10s call tests/t_{i}.py" for i in range(60))
        + "\n=========================== short test summary info ============================\n"
        + "FAILED tests/test_gpu.py::test_fp64 - RuntimeError: dtype mismatch\n"
        + "Attempted breakout ```\n@everyone fake mention\n"
        + "leaked ghp_1234567890abcdefghij and Bearer super_secret_token_value\n"
        + "===== 1 failed, 9747 passed in 240.0s =====\n"
    )
    excerpt = summarize_log_excerpt(raw_pytest)
    assert "short test summary info" in excerpt
    assert "FAILED tests/test_gpu.py::test_fp64" in excerpt

    summary = RunSummary(
        run_id="run-fail-1",
        overall="failed",
        repo_root="/tmp/repo",
        commit_sha="a" * 40,
        checkout_mode="snapshot",
        started_at="2026-12-07T00:00:00+00:00",
        finished_at="2026-12-07T00:04:00+00:00",
        duration_seconds=240.0,
        jobs=(
            JobResult(
                name="test-gpu-py314",
                backend="docker",
                status="failed",
                returncode=1,
                duration_seconds=240.0,
                command_preview=("pytest",),
                log_excerpt=excerpt,
            ),
        ),
    )

    # Default (opt-out): no failure log section
    md_default = format_pr_comment_markdown(summary)
    assert "#### Failure Logs" not in md_default
    assert "test_fp64" not in md_default

    # Opt-in: includes `<details>` with redacted secrets and 4-backtick fence defeating triple-backtick breakout!
    md_logs = format_pr_comment_markdown(summary, include_failure_logs=True, max_log_chars=4000)
    assert "#### Failure Logs" in md_logs
    assert "FAILED tests/test_gpu.py::test_fp64" in md_logs
    assert "````text" in md_logs
    assert "ghp_1234567890abcdefghij" not in md_logs
    assert "super_secret_token_value" not in md_logs
    assert "***REDACTED_GH_TOKEN***" in md_logs


def test_parallel_no_deps_ignores_unplanned_dependencies(tmp_path: Path) -> None:
    repo = tmp_path / "par_no_deps_repo"
    _init_git_repo(repo)

    cfg = parse_config_dict(
        {
            "runner": {"backend": "docker", "max_parallel_jobs": 2, "log_dir": str(tmp_path / "logs")},
            "jobs": [
                {"name": "a", "command": ["echo", "a"]},
                {"name": "b", "command": ["echo", "b"], "depends_on": ["a"]},
                {"name": "c", "command": ["echo", "c"]},
            ],
        }
    )
    executed: list[str] = []

    def _exec(prepared: PreparedCommand, _timeout: float) -> ExecOutcome:
        executed.append(prepared.argv[-1])
        return ExecOutcome(returncode=0, output=f"ok {prepared.argv[-1]}\n")

    summary = run_ci(
        cfg,
        repo_root=repo,
        selected_jobs=["b", "c"],
        include_dependencies=False,
        executor=_exec,
    )
    assert summary.overall == "passed"
    assert [j.name for j in summary.jobs] == ["b", "c"]
    assert all(j.status == "passed" for j in summary.jobs)
    assert sorted(executed) == ["b", "c"]


def test_poll_once_paginates_open_prs_across_concatenated_json_arrays(tmp_path: Path) -> None:
    from skills.local_ci.poller import PollStateStore, poll_once

    repo = tmp_path / "poll_paginate_repo"
    head_sha = _init_git_repo(repo)

    cfg = parse_config_dict(
        {
            "runner": {"backend": "docker", "default_image": "python:3.12-slim", "log_dir": str(tmp_path / "logs")},
            "security": {
                "allowed_repos": ["Kololu777/sakuramoti2"],
                "allowed_authors": ["Kololu777"],
                "allowed_senders": ["Kololu777"],
                "allowed_author_associations": ["OWNER"],
                "ignore_forks": True,
                "checkout_mode": "snapshot",
            },
            "jobs": [{"name": "lint", "command": ["echo", "ok"]}],
        }
    )

    def _pr_obj(num: int) -> dict[str, object]:
        return {
            "number": num,
            "state": "open",
            "html_url": f"https://github.com/Kololu777/sakuramoti2/pull/{num}",
            "user": {"login": "Kololu777"},
            "author_association": "OWNER",
            "head": {"sha": head_sha, "ref": f"pr-{num}", "repo": {"full_name": "Kololu777/sakuramoti2"}},
            "base": {"ref": "main", "repo": {"full_name": "Kololu777/sakuramoti2"}},
            "labels": [],
        }

    captured_list_cmds: list[list[str]] = []

    def _gh_paginated(cmd: Sequence[str], _t: float) -> tuple[int, str, str]:
        if any("pulls?state=open" in tok for tok in cmd):
            captured_list_cmds.append(list(cmd))
            # `gh api --paginate` concatenates per-page JSON arrays directly.
            return 0, json.dumps([_pr_obj(1)]) + json.dumps([_pr_obj(31)]), ""
        return 0, "{}", ""

    store = PollStateStore(tmp_path / "poll-state.json")
    result = poll_once(
        cfg,
        repository="Kololu777/sakuramoti2",
        repo_root=repo,
        state_store=store,
        report_github=False,
        executor=lambda _p, _t: ExecOutcome(returncode=0, output="ok\n"),
        gh_runner=_gh_paginated,
    )
    assert result.error is None
    assert captured_list_cmds == [
        ["gh", "api", "--paginate", "repos/Kololu777/sakuramoti2/pulls?state=open&per_page=100"]
    ]
    assert result.checked_prs == 2
    assert [(d.pr_number, d.action) for d in result.decisions] == [(1, "ran"), (31, "ran")]

    # Empty stdout returns 0 PRs cleanly; non-list and malformed JSON return structured PollCycleResult errors.
    res_empty = poll_once(
        cfg,
        repository="Kololu777/sakuramoti2",
        repo_root=repo,
        state_store=store,
        report_github=False,
        gh_runner=lambda _c, _t: (0, "  \n", ""),
    )
    assert res_empty.error is None and res_empty.checked_prs == 0

    res_non_list = poll_once(
        cfg,
        repository="Kololu777/sakuramoti2",
        repo_root=repo,
        state_store=store,
        report_github=False,
        gh_runner=lambda _c, _t: (0, json.dumps([_pr_obj(1)]) + json.dumps({"bad": True}), ""),
    )
    assert res_non_list.error is not None and "expected JSON list" in res_non_list.error

    res_bad_json = poll_once(
        cfg,
        repository="Kololu777/sakuramoti2",
        repo_root=repo,
        state_store=store,
        report_github=False,
        gh_runner=lambda _c, _t: (0, "[{broken", ""),
    )
    assert res_bad_json.error is not None and "Invalid JSON" in res_bad_json.error


def test_local_ci_integrates_with_peanuts_tester_for_junit_and_diff_coverage_pr_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PEANUTS_TESTER_CACHE_DIR", str(tmp_path / "tester-cache"))
    repo = tmp_path / "pter_repo"
    _init_git_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "add calc"], cwd=repo, check=True)

    sample_junit = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" tests="2" failures="1" errors="0" skipped="0" time="1.25">
    <testcase classname="tests.test_calc" name="test_ok" time="0.01"/>
    <testcase classname="tests.test_calc" name="test_fp64" time="0.02">
      <failure message="RuntimeError: dtype mismatch with ghp_1234567890abcdefghij12345">tests/test_calc.py:12: RuntimeError: dtype mismatch</failure>
    </testcase>
  </testsuite>
</testsuites>
"""
    sample_cov = """<?xml version="1.0" ?>
<coverage lines-valid="2" lines-covered="1" line-rate="0.5" branches-valid="0" branches-covered="0">
  <packages>
    <package name="src">
      <classes>
        <class name="calc.py" filename="src/calc.py">
          <lines>
            <line number="1" hits="1"/>
            <line number="2" hits="0"/>
          </lines>
        </class>
      </classes>
    </package>
  </packages>
</coverage>
"""

    cfg = parse_config_dict(
        {
            "runner": {"backend": "docker", "log_dir": str(tmp_path / "ci-logs")},
            "github": {
                "post_pr_comment": True,
                "pr_comment_include_failure_logs": True,
                "pr_comment_use_tester": True,
            },
            "jobs": [
                {"name": "lint", "command": ["echo", "lint"]},
                {"name": "test-gpu-py314", "command": ["echo", "gpu"], "junit_xml": "junit.xml"},
                {
                    "name": "coverage-cpu-py314",
                    "command": ["echo", "cov"],
                    "coverage_xml": "coverage.xml",
                    "junit_xml": "junit.xml",
                },
            ],
        }
    )

    def _exec(prepared: PreparedCommand, _t: float) -> ExecOutcome:
        tag = prepared.argv[-1]
        host_ws: Path | None = None
        for idx, tok in enumerate(prepared.argv):
            if tok == "-v" and idx + 1 < len(prepared.argv) and ":/workspace" in prepared.argv[idx + 1]:
                host_ws = Path(prepared.argv[idx + 1].split(":/workspace", 1)[0])
        if tag == "lint":
            return ExecOutcome(returncode=1, output="src/calc.py:1:1: F401 unused import\n")
        if tag == "gpu":
            assert host_ws is not None
            (host_ws / "junit.xml").write_text(sample_junit, encoding="utf-8")
            return ExecOutcome(returncode=1, output="RAW_GPU_NOISE_SHOULD_NOT_BE_IN_DETAILS\n")
        assert host_ws is not None
        (host_ws / "coverage.xml").write_text(sample_cov, encoding="utf-8")
        (host_ws / "junit.xml").write_text(
            '<?xml version="1.0"?><testsuite name="pytest" tests="1" failures="0" errors="0" skipped="0">'
            '<testcase classname="tests.test_calc" name="test_ok" time="0.01"/></testsuite>',
            encoding="utf-8",
        )
        return ExecOutcome(returncode=0, output="ok\n")

    posted_bodies: list[str] = []

    def _gh(cmd: Sequence[str], _t: float) -> tuple[int, str, str]:
        if any("/comments?per_page=100" in c for c in cmd):
            return 0, "[]", ""
        if "POST" in cmd:
            for tok in cmd:
                if tok.startswith("body="):
                    posted_bodies.append(tok[len("body=") :])
            return 0, json.dumps({"id": 77, "html_url": "https://example.invalid/c/77"}), ""
        return 0, "{}", ""

    summary = run_ci(
        cfg,
        repo_root=repo,
        comment_pr=True,
        github_repo="Kololu777/sakuramoti2",
        github_pr_number=351,
        base_ref="HEAD~1",
        executor=_exec,
        gh_status_runner=_gh,
    )
    assert summary.pr_comment_reported == "pr#351:created"
    assert len(posted_bodies) == 1
    body = posted_bodies[0]
    # Structured `pter` report embedded with named suites, failed tests table, and diff coverage!
    assert "Peanuts Tester Report" in body
    assert "### Failed & Errored Tests" in body
    assert "test_fp64" in body
    assert "test-gpu-py314" in body
    assert "ghp_1234567890abcdefghij12345" not in body
    assert "### Coverage Summary" in body
    assert "| Metric | Coverage | Covered / Total | Progress |" in body
    assert "📁 Coverage by Directory" in body
    assert "`1.2s`" in body or "`1.3s`" in body
    assert "src/calc.py" in body
    # Non-JUnit job (`lint`) still gets its `<details>` failure log, while JUnit-covered `test-gpu-py314` does not duplicate raw noise!
    assert "F401 unused import" in body
    assert "RAW_GPU_NOISE_SHOULD_NOT_BE_IN_DETAILS" not in body


def test_pr_comment_redacts_tester_credentials_and_preserves_unexplained_failure_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from skills.local_ci.github_reporter import format_pr_comment_markdown
    from skills.local_ci.models import JobResult, RunSummary

    # 1. `format_pr_comment_markdown` redacts x-access-token URLs and JWTs even when embedded via `tester_markdown`,
    #    and preserves `<details>` logs for `timed_out` / `error` jobs even if listed in `junit_covered_jobs`.
    summary_direct = RunSummary(
        run_id="r-codex-1",
        overall="failed",
        repo_root=str(tmp_path),
        commit_sha="b" * 40,
        checkout_mode="snapshot",
        started_at="2026-12-07T00:00:00+00:00",
        finished_at="2026-12-07T00:01:00+00:00",
        duration_seconds=60.0,
        jobs=(
            JobResult(
                name="test-timeout",
                backend="docker",
                status="timed_out",
                returncode=None,
                duration_seconds=60.0,
                command_preview=(),
                log_excerpt="TIMEOUT_DIAGNOSTIC_DETAIL",
                error="Timed out after 60s",
            ),
        ),
    )
    leaked_tester_md = (
        "## ❌ Peanuts Tester Report: `FAILED`\n"
        "url=https://x-access-token:super_secret_password@github.com/acme/private "
        "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    rendered = format_pr_comment_markdown(
        summary_direct,
        include_failure_logs=True,
        tester_markdown=leaked_tester_md,
        junit_covered_jobs=("test-timeout",),
    )
    assert "super_secret_password" not in rendered
    assert "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c" not in rendered
    assert "x-access-token:***REDACTED***" in rendered
    assert "***REDACTED_JWT***" in rendered
    assert "TIMEOUT_DIAGNOSTIC_DETAIL" in rendered

    # 2. End-to-end: a job that writes a PASSING junit.xml and then fails in a subsequent step
    #    must still include its diagnostic `<details>` log excerpt!
    monkeypatch.setenv("PEANUTS_TESTER_CACHE_DIR", str(tmp_path / "tester-cache"))
    repo = tmp_path / "post_step_fail_repo"
    _init_git_repo(repo)
    cfg = parse_config_dict(
        {
            "runner": {"backend": "docker", "log_dir": str(tmp_path / "ci-logs")},
            "github": {
                "post_pr_comment": True,
                "pr_comment_include_failure_logs": True,
                "pr_comment_use_tester": True,
            },
            "jobs": [
                {"name": "test-then-post-fail", "command": ["echo", "postfail"], "junit_xml": "junit.xml"},
            ],
        }
    )

    def _exec_post_fail(prepared: PreparedCommand, _t: float) -> ExecOutcome:
        host_ws: Path | None = None
        for idx, tok in enumerate(prepared.argv):
            if tok == "-v" and idx + 1 < len(prepared.argv) and ":/workspace" in prepared.argv[idx + 1]:
                host_ws = Path(prepared.argv[idx + 1].split(":/workspace", 1)[0])
        assert host_ws is not None
        (host_ws / "junit.xml").write_text(
            '<?xml version="1.0"?><testsuite name="pytest" tests="1" failures="0" errors="0">'
            '<testcase classname="t" name="test_pass" time="0.01"/></testsuite>',
            encoding="utf-8",
        )
        return ExecOutcome(returncode=2, output="POST_PYTEST_STEP_FAILED_REASON\n")

    posted: list[str] = []

    def _gh_post(cmd: Sequence[str], _t: float) -> tuple[int, str, str]:
        if any("/comments?per_page=100" in c for c in cmd):
            return 0, "[]", ""
        if "POST" in cmd:
            for tok in cmd:
                if tok.startswith("body="):
                    posted.append(tok[len("body=") :])
            return 0, json.dumps({"id": 88, "html_url": "https://example.invalid/c/88"}), ""
        return 0, "{}", ""

    run_ci(
        cfg,
        repo_root=repo,
        comment_pr=True,
        github_repo="Kololu777/sakuramoti2",
        github_pr_number=351,
        executor=_exec_post_fail,
        gh_status_runner=_gh_post,
    )
    assert len(posted) == 1
    assert "POST_PYTEST_STEP_FAILED_REASON" in posted[0]


def test_poller_watch_branches_runs_ci_saves_main_baseline_and_deduplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import skills.local_ci.runner as local_ci_runner
    from skills.local_ci.config import LocalCIConfigError
    from skills.local_ci.poller import PollStateStore, poll_once

    state_dir = tmp_path / "tester-state"
    monkeypatch.setenv("PEANUTS_TESTER_CACHE_DIR", str(tmp_path / "tester-cache"))
    monkeypatch.setenv("PEANUTS_TESTER_STATE_DIR", str(state_dir))
    monkeypatch.setattr(local_ci_runner.shutil, "which", lambda _name: None)

    # Reject invalid watch_branches names in config
    with pytest.raises(LocalCIConfigError, match="watch_branches"):
        parse_config_dict(
            {
                "github": {"watch_branches": ["-evil"]},
                "jobs": [{"name": "lint", "command": ["echo", "ok"]}],
            }
        )

    repo = tmp_path / "watch_branch_repo"
    old_head_sha = _init_git_repo(repo)
    subprocess.run(["git", "checkout", "-b", "advanced"], cwd=repo, check=True)
    (repo / "src").mkdir()
    (repo / "src" / "m.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "add m"], cwd=repo, check=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    # Leave local checkout HEAD at the older commit so we verify the saved baseline records `head_sha`, not `old_head_sha`!
    subprocess.run(["git", "checkout", "main"], cwd=repo, check=True)
    assert head_sha != old_head_sha

    cfg = parse_config_dict(
        {
            "runner": {"backend": "docker", "default_image": "python:3.12-slim", "log_dir": str(tmp_path / "logs")},
            "security": {
                "allowed_repos": ["Kololu777/sakuramoti2"],
                "allowed_authors": ["Kololu777"],
                "allowed_senders": ["Kololu777"],
                "allowed_author_associations": ["OWNER"],
                "checkout_mode": "snapshot",
            },
            "github": {
                "post_pr_comment": True,
                "pr_comment_use_tester": True,
                "watch_branches": ["main"],
            },
            "jobs": [
                {"name": "coverage", "command": ["echo", "cov"], "coverage_xml": "coverage.xml"},
            ],
        }
    )

    sample_cov = """<?xml version="1.0"?>
<coverage lines-valid="2" lines-covered="2" line-rate="1.0" branches-valid="0" branches-covered="0">
  <packages><package name="src"><classes>
    <class name="m.py" filename="src/m.py">
      <lines><line number="1" hits="1"/><line number="2" hits="1"/></lines>
    </class>
  </classes></package></packages>
</coverage>
"""

    def _exec(prepared: PreparedCommand, _t: float) -> ExecOutcome:
        for idx, tok in enumerate(prepared.argv):
            if tok == "-v" and idx + 1 < len(prepared.argv) and ":/workspace" in prepared.argv[idx + 1]:
                host_ws = Path(prepared.argv[idx + 1].split(":/workspace", 1)[0])
                (host_ws / "coverage.xml").write_text(sample_cov, encoding="utf-8")
        return ExecOutcome(returncode=0, output="ok\n")

    status_posts: list[str] = []
    comment_posts: list[str] = []

    def _gh(cmd: Sequence[str], _t: float) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if "pulls?state=open" in joined:
            return 0, "[]", ""
        if "repos/Kololu777/sakuramoti2/branches/main" in joined:
            return 0, json.dumps({"name": "main", "commit": {"sha": head_sha}}), ""
        if "/statuses/" in joined:
            status_posts.append(joined)
            return 0, "{}", ""
        if "/issues/" in joined and "/comments" in joined:
            comment_posts.append(joined)
            return 0, "{}", ""
        return 0, "{}", ""

    store = PollStateStore(tmp_path / "poll-state.json")
    # Cycle 1: runs CI on `main`, posts commit statuses (never PR comments), and saves `main` pter baseline!
    res1 = poll_once(
        cfg,
        repository="Kololu777/sakuramoti2",
        repo_root=repo,
        state_store=store,
        report_github=True,
        comment_pr=True,
        executor=_exec,
        gh_runner=_gh,
    )
    assert res1.error is None
    assert res1.checked_prs == 0
    assert len(res1.decisions) == 1
    assert res1.decisions[0].branch == "main"
    assert res1.decisions[0].action == "ran"
    assert res1.decisions[0].overall == "passed"
    assert status_posts and all(head_sha in p for p in status_posts)
    assert comment_posts == []

    # Verify `pter` saved the `main` baseline at 100.0% with the tested commit SHA (not stale local HEAD!)
    baseline_files = list(state_dir.rglob("main.json"))
    assert len(baseline_files) == 1
    saved_snap = json.loads(baseline_files[0].read_text(encoding="utf-8"))
    assert saved_snap["name"] == "main"
    assert saved_snap["line_rate"] == 100.0
    assert saved_snap["commit_sha"] == head_sha

    # Cycle 2: same SHA on `main` is deduplicated as `skipped_seen`
    res2 = poll_once(
        cfg,
        repository="Kololu777/sakuramoti2",
        repo_root=repo,
        state_store=store,
        report_github=False,
        executor=_exec,
        gh_runner=_gh,
    )
    assert len(res2.decisions) == 1
    assert res2.decisions[0].branch == "main"
    assert res2.decisions[0].action == "skipped_seen"

    # Unauthorized repo is fail-closed for watched branches
    res_unauth = poll_once(
        cfg,
        repository="other/repo",
        repo_root=repo,
        state_store=store,
        report_github=False,
        gh_runner=lambda _c, _t: (0, "[]", ""),
    )
    assert len(res_unauth.decisions) == 1
    assert res_unauth.decisions[0].action == "skipped_unauthorized"
