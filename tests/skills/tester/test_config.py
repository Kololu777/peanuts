"""Tests for tester config layering, SHA-256 trust store, .git root boundary, and binary discovery."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from skills.tester.config import (
    load_config,
    normalize_scopes,
    resolve_binary,
    resolve_root,
    resolve_suite_cwd,
    select_suites,
    trust_repo_config,
    untrust_repo_config,
)
from skills.tester.models import ConfigError


def _make_exec(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_trust_store_gate_and_4_layer_merge(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    trust_file = tmp_path / "state" / "trusted.json"
    global_cfg = tmp_path / "global.toml"
    repo_cfg = root / "peanuts-tester.toml"
    cli_cfg = tmp_path / "cli.toml"

    global_cfg.write_text("[tasks.coverage]\nfail_under = 70.0\n", encoding="utf-8")
    repo_cfg.write_text(
        "[tasks.coverage]\ndiff_fail_under = 85.0\n"
        '[suites.pytest]\ntool = "pytest"\nlangs = ["py"]\ncmd = ["pytest", "-q", "--junitxml={junit_file}"]\n'
        'test_converter = "junit-xml"\n',
        encoding="utf-8",
    )
    cli_cfg.write_text("[tasks.coverage]\nfail_under = 90.0\n", encoding="utf-8")

    # 1. Untrusted repo config must be rejected by default
    with pytest.raises(ConfigError, match="Untrusted repository config"):
        load_config(root, global_config=global_cfg, trust_store_path=trust_file)

    # 2. --no-repo-config ignores untrusted repo config cleanly
    cfg_no_repo = load_config(root, global_config=global_cfg, no_repo_config=True, trust_store_path=trust_file)
    assert cfg_no_repo.tasks["coverage"].fail_under == 70.0
    assert cfg_no_repo.tasks["coverage"].diff_fail_under is None

    # 3. Trusting records SHA-256; loading merges all 4 layers
    trust_repo_config(root, trust_store_path=trust_file)
    cfg = load_config(root, global_config=global_cfg, explicit_config=cli_cfg, trust_store_path=trust_file)
    assert cfg.tasks["coverage"].fail_under == 90.0
    assert cfg.tasks["coverage"].diff_fail_under == 85.0
    assert "pytest-cov" in cfg.tasks["coverage"].suites
    assert cfg.suites["pytest"].source == "repo"

    # 4. Tampering invalidates SHA-256 trust immediately
    repo_cfg.write_text(repo_cfg.read_text(encoding="utf-8") + "\n# modified\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Untrusted repository config"):
        load_config(root, global_config=global_cfg, trust_store_path=trust_file)

    # 5. untrust removes entry
    trust_repo_config(root, trust_store_path=trust_file)
    _, removed = untrust_repo_config(root, trust_store_path=trust_file)
    assert removed is True


def test_resolve_root_never_crosses_git_boundary(tmp_path: Path) -> None:
    parent = tmp_path / "shared"
    parent.mkdir()
    (parent / ".peanuts-tester.toml").write_text('[tasks.test]\nsuites = ["pytest"]\n', encoding="utf-8")

    repo = parent / "myrepo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "src" / "pkg"
    sub.mkdir(parents=True)

    # Must stop at `repo` (.git), NEVER climbing to `parent/.peanuts-tester.toml`!
    assert resolve_root(None, cwd=sub) == repo.resolve()

    # Sub-config inside repo takes priority over outer .git
    (repo / "src" / "peanuts-tester.toml").write_text("", encoding="utf-8")
    assert resolve_root(None, cwd=sub) == (repo / "src").resolve()


@pytest.mark.parametrize(
    "toml_text,match",
    [
        ("bogus = 1\n", "Unknown top-level keys"),
        ('[tasks.test]\nsuites = ["pytest", "pytest"]\n', "duplicate suite IDs"),
        ('[tasks.test]\nsuites = ["nonexistent"]\n', "undefined suite"),
        ("[tasks.coverage]\nfail_under = 120.0\n", "between 0.0 and 100.0"),
        ('[suites."bad,id"]\nlangs = ["py"]\ncmd = ["pytest"]\ntest_converter = "junit-xml"\n', "Invalid suite ID"),
        ('[suites.s]\nlangs = ["py"]\ncmd = ["pytest"]\n', "at least one of"),
        (
            '[suites.s]\nlangs = ["py"]\ncmd = ["pytest"]\ntest_converter = "junit-xml"\ntimeout_s = 0\n',
            "between 1 and 86400",
        ),
        (
            '[suites.s]\nlangs = ["py"]\ncmd = ["pytest"]\ntest_converter = "junit-xml"\n[suites.s.env]\n"A=B" = "1"\n',
            "invalid key",
        ),
    ],
)
def test_strict_config_validation(tmp_path: Path, toml_text: str, match: str) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "peanuts-tester.toml").write_text(toml_text, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_config(root, global_config=tmp_path / "none.toml", trust_repo_config=True)


def test_cwd_symlink_escape_scope_validation_and_ecosystem_binary_lookup(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    (root / "src").mkdir(parents=True)
    outside.mkdir()
    (root / "escape").symlink_to(outside)

    with pytest.raises(ConfigError, match="stay inside root"):
        resolve_suite_cwd(root, "../outside")
    with pytest.raises(ConfigError, match="symlink"):
        resolve_suite_cwd(root, "escape")

    with pytest.raises(ConfigError, match="does not exist"):
        normalize_scopes(["src/typo"], root=root, cwd=root, must_exist=True)
    assert normalize_scopes(["src/"], root=root, cwd=root, must_exist=True) == ("src",)

    # Ecosystem-scoped binary resolution: Rust tool (`rs`) must NOT pick up `.venv/bin/cargo`!
    fake_sys = tmp_path / "sysbin"
    sys_cargo = _make_exec(fake_sys / "cargo")
    _make_exec(root / ".venv" / "bin" / "cargo")
    resolved_cargo, src_cargo = resolve_binary(
        "cargo",
        root=root,
        suite_cwd=root,
        langs=("rs",),
        allow_local_bin=True,
        env_path=str(fake_sys),
    )
    assert resolved_cargo == sys_cargo.resolve() and src_cargo == "path"

    # Python tool (`py`) picks `.venv/bin/pytest` unless `allow_local_bin=False`
    venv_pytest = _make_exec(root / ".venv" / "bin" / "pytest")
    sys_pytest = _make_exec(fake_sys / "pytest")
    res_py, src_py = resolve_binary(
        "pytest", root=root, suite_cwd=root, langs=("py",), allow_local_bin=True, env_path=str(fake_sys)
    )
    assert res_py == venv_pytest.resolve() and src_py == "suite_venv"
    res_nolocal, src_nolocal = resolve_binary(
        "pytest", root=root, suite_cwd=root, langs=("py",), allow_local_bin=False, env_path=str(fake_sys)
    )
    assert res_nolocal == sys_pytest.resolve() and src_nolocal == "path"

    # Task-excluded `--suite` must raise ConfigError instead of silently dropping
    cfg = load_config(root, global_config=tmp_path / "none.toml")
    with pytest.raises(ConfigError, match="not part of task"):
        select_suites(cfg, task="test", langs=(), suite_ids=("pytest-cov",), scopes=())
