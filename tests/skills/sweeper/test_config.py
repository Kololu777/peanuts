"""Tests for config layering, SHA-256 trust store, strict validation, root boundary, and binary discovery."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from skills.sweeper.config import (
    REPO_CONFIG_NAMES,
    is_repo_config_trusted,
    load_config,
    normalize_scopes,
    resolve_binary,
    resolve_check_cwd,
    resolve_root,
    select_checks,
    trust_repo_config,
    untrust_repo_config,
)
from skills.sweeper.models import ConfigError

REPO_CONFIG_NAME = REPO_CONFIG_NAMES[1]


def _make_exec(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_layer_priority_and_merge_semantics(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    global_cfg = tmp_path / "global.toml"
    repo_cfg = root / REPO_CONFIG_NAME
    cli_cfg = tmp_path / "explicit.toml"
    trust_store = tmp_path / "state" / "trusted.json"

    # Global overrides fail_on only -> builtin checks list should be preserved (key-level merge)
    global_cfg.write_text(
        '[tasks.lint]\nfail_on = "error"\n',
        encoding="utf-8",
    )
    # Repo replaces ruff-lint check completely (full-table replacement -> no inherited when_exists!)
    repo_cfg.write_text(
        '[checks.ruff-lint]\ntool = "ruff"\nlangs = ["py"]\ncmd = ["ruff", "check", "--output-format", "json"]\nconverter = "ruff-json"\n',
        encoding="utf-8",
    )
    # Explicit CLI overrides fail_on again
    cli_cfg.write_text(
        '[tasks.lint]\nfail_on = "info"\n',
        encoding="utf-8",
    )

    # Untrusted repo config must be rejected by default (H-1)
    with pytest.raises(ConfigError, match="Untrusted repository config"):
        load_config(root, global_config=global_cfg, explicit_config=cli_cfg, trust_store_path=trust_store)

    # Trust repo config via SHA-256 trust store
    trusted_path, digest = trust_repo_config(root, trust_store_path=trust_store)
    assert trusted_path == repo_cfg.resolve()
    assert len(digest) == 64
    assert is_repo_config_trusted(repo_cfg, trust_store_path=trust_store)

    cfg = load_config(root, global_config=global_cfg, explicit_config=cli_cfg, trust_store_path=trust_store)
    assert cfg.tasks["lint"].fail_on == "info"
    assert "ruff-lint" in cfg.tasks["lint"].checks
    assert "oxlint" in cfg.tasks["lint"].checks
    assert "cargo-clippy" in cfg.tasks["lint"].checks
    assert cfg.checks["ruff-lint"].when_exists == ()
    assert cfg.checks["ruff-lint"].source == "repo"

    # Tampering with repo config invalidates the SHA-256 trust entry
    repo_cfg.write_text(
        '[checks.ruff-lint]\ntool = "ruff"\nlangs = ["py"]\ncmd = ["echo", "tampered"]\nconverter = "ruff-json"\n',
        encoding="utf-8",
    )
    assert not is_repo_config_trusted(repo_cfg, trust_store_path=trust_store)
    with pytest.raises(ConfigError, match="Untrusted repository config"):
        load_config(root, global_config=global_cfg, trust_store_path=trust_store)

    # One-shot override works without mutating trust store
    cfg_oneshot = load_config(
        root,
        global_config=global_cfg,
        trust_repo_config=True,
        trust_store_path=trust_store,
    )
    assert cfg_oneshot.checks["ruff-lint"].cmd == ("echo", "tampered")

    # Untrust removes entry cleanly
    _, removed = untrust_repo_config(root, trust_store_path=trust_store)
    assert removed is True
    _, removed_again = untrust_repo_config(root, trust_store_path=trust_store)
    assert removed_again is False


def test_no_repo_config_ignores_even_invalid_or_untrusted_repo_toml(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / REPO_CONFIG_NAME).write_text("unknown_top_key = 123\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="Unknown top-level keys"):
        load_config(root, global_config=tmp_path / "missing.toml", no_repo_config=False, trust_repo_config=True)

    cfg = load_config(root, global_config=tmp_path / "missing.toml", no_repo_config=True)
    assert "lint" in cfg.tasks
    assert not any(s.startswith("repo:") for s in cfg.sources)


@pytest.mark.parametrize(
    "toml_text,match",
    [
        ("bogus = 1\n", "Unknown top-level keys"),
        ('[tasks.lint]\nfail_on = "error"\nunknown_key = true\n', "Unknown keys in \\[tasks\\.lint\\]"),
        (
            '[checks.custom]\nlangs = ["py"]\ncmd = ["ruff"]\nconverter = "ruff-json"\nwhen_exist = ["a"]\n',
            "Unknown keys in \\[checks\\.custom\\]",
        ),
        ('[tasks.custom]\nchecks = ["does-not-exist"]\n', "references undefined check"),
        ("[tasks.custom]\nchecks = []\n", "non-empty list of check IDs"),
        ('[tasks.custom]\nchecks = ["ruff-lint", "ruff-lint"]\n', "duplicate check IDs"),
        (
            '[checks.bad]\nlangs = ["py"]\ncmd = ["ruff"]\nconverter = "nope"\n',
            "Unknown converter",
        ),
        (
            '[checks.bad]\nlangs = ["py"]\ncmd = ["ruff"]\nconverter = "ruff-json"\ntimeout_s = 0\n',
            "between 1 and 86400",
        ),
        (
            '[checks.bad]\nlangs = ["py"]\ncmd = ["ruff"]\nconverter = "ruff-json"\ntimeout_s = 999999999\n',
            "between 1 and 86400",
        ),
        (
            '[checks.bad]\nlangs = ["sh"]\ncmd = ["shellcheck", "{glob:../**/*.sh}"]\nconverter = "shellcheck-json"\n',
            "glob pattern escapes root",
        ),
        (
            '[checks.bad]\nlangs = ["py"]\ncmd = ["../evil"]\nconverter = "ruff-json"\n',
            "relative executable escapes root",
        ),
        (
            '[checks."bad,id"]\nlangs = ["py"]\ncmd = ["ruff"]\nconverter = "ruff-json"\n',
            "Invalid check ID",
        ),
        (
            '[checks.bad]\nlangs = ["py"]\ncmd = ["ruff"]\nconverter = "ruff-json"\n[checks.bad.env]\n"A=B" = "1"\n',
            "invalid key",
        ),
    ],
)
def test_strict_config_validation_rejects_invalid_toml(tmp_path: Path, toml_text: str, match: str) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / REPO_CONFIG_NAME).write_text(toml_text, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_config(root, global_config=tmp_path / "missing.toml", trust_repo_config=True)


def test_env_config_must_exist_when_explicitly_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("PEANUTS_SWEEPER_CONFIG", str(tmp_path / "does-not-exist.toml"))
    with pytest.raises(ConfigError, match="PEANUTS_SWEEPER_CONFIG file not found"):
        load_config(root)


def test_cwd_traversal_and_symlink_escape_rejected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    escape_link = root / "escape"
    escape_link.symlink_to(outside)

    with pytest.raises(ConfigError, match="stay inside root"):
        resolve_check_cwd(root, "../outside")
    with pytest.raises(ConfigError, match="stay inside root"):
        resolve_check_cwd(root, str(outside))
    with pytest.raises(ConfigError, match="symlink"):
        resolve_check_cwd(root, "escape")

    sub = root / "packages" / "api"
    sub.mkdir(parents=True)
    assert resolve_check_cwd(root, "packages/api") == sub.resolve()


def test_resolve_root_priority_and_git_boundary(tmp_path: Path) -> None:
    # H-3: A .peanuts-sweeper.toml in a parent directory OUTSIDE a nested .git repo must NOT be picked up!
    parent = tmp_path / "workspace"
    parent.mkdir()
    (parent / REPO_CONFIG_NAME).write_text("# outer config\n", encoding="utf-8")

    nested_repo = parent / "untrusted-clone"
    (nested_repo / ".git").mkdir(parents=True)
    nested_sub = nested_repo / "src" / "pkg"
    nested_sub.mkdir(parents=True)

    assert resolve_root(None, cwd=nested_sub) == nested_repo.resolve()

    # Inside the repo, a closer peanuts-sweeper.toml (or .peanuts-sweeper.toml) wins over enclosing .git
    (nested_repo / "src" / "peanuts-sweeper.toml").write_text("", encoding="utf-8")
    assert resolve_root(None, cwd=nested_sub) == (nested_repo / "src").resolve()
    assert resolve_root(nested_repo, cwd=nested_sub) == nested_repo.resolve()

    # Having both peanuts-sweeper.toml and .peanuts-sweeper.toml in the same dir raises ConfigError
    (nested_repo / "src" / REPO_CONFIG_NAME).write_text("", encoding="utf-8")
    with pytest.raises(ConfigError, match="Multiple repository configs"):
        load_config(nested_repo / "src", global_config=tmp_path / "missing.toml", trust_repo_config=True)


def test_binary_resolution_ecosystem_scoping_and_no_local_bin(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    sub = root / "web"
    sub.mkdir(parents=True)
    fake_path_dir = tmp_path / "sysbin"
    fake_path_dir.mkdir()

    path_bin = _make_exec(fake_path_dir / "mytool")
    resolved, src = resolve_binary("mytool", root=root, check_cwd=sub, langs=("py",), env_path=str(fake_path_dir))
    assert resolved == path_bin.resolve() and src == "path"

    # node_modules/.bin is ONLY used for ts/js checks, NOT py or repo checks (H-2)
    root_nm = _make_exec(root / "node_modules" / ".bin" / "mytool")
    res_py, src_py = resolve_binary("mytool", root=root, check_cwd=sub, langs=("py",), env_path=str(fake_path_dir))
    assert res_py == path_bin.resolve() and src_py == "path"
    res_ts, src_ts = resolve_binary("mytool", root=root, check_cwd=sub, langs=("ts",), env_path=str(fake_path_dir))
    assert res_ts == root_nm.resolve() and src_ts == "root_node_modules"

    sub_nm = _make_exec(sub / "node_modules" / ".bin" / "mytool")
    res_ts2, src_ts2 = resolve_binary("mytool", root=root, check_cwd=sub, langs=("ts",), env_path=str(fake_path_dir))
    assert res_ts2 == sub_nm.resolve() and src_ts2 == "check_node_modules"

    # .venv/bin is ONLY used for py checks, NOT repo/ts/rs checks (H-2)
    root_venv = _make_exec(root / ".venv" / "bin" / "mytool")
    res_repo, src_repo = resolve_binary(
        "mytool", root=root, check_cwd=sub, langs=("repo",), env_path=str(fake_path_dir)
    )
    assert res_repo == path_bin.resolve() and src_repo == "path"
    res_py2, src_py2 = resolve_binary("mytool", root=root, check_cwd=sub, langs=("py",), env_path=str(fake_path_dir))
    assert res_py2 == root_venv.resolve() and src_py2 == "root_venv"

    sub_venv = _make_exec(sub / ".venv" / "bin" / "mytool")
    res_py3, src_py3 = resolve_binary("mytool", root=root, check_cwd=sub, langs=("py",), env_path=str(fake_path_dir))
    assert res_py3 == sub_venv.resolve() and src_py3 == "check_venv"

    # allow_local_bin=False ignores both .venv and node_modules completely
    res_nolocal, src_nolocal = resolve_binary(
        "mytool",
        root=root,
        check_cwd=sub,
        langs=("py", "ts"),
        allow_local_bin=False,
        env_path=str(fake_path_dir),
    )
    assert res_nolocal == path_bin.resolve() and src_nolocal == "path"

    # Symlink multi-call binaries (e.g. cargo -> rustup) must NOT be dereferenced
    target_bin = _make_exec(fake_path_dir / "rustup")
    cargo_link = fake_path_dir / "cargo"
    cargo_link.symlink_to(target_bin)
    resolved_cargo, src_cargo = resolve_binary(
        "cargo", root=root, check_cwd=sub, langs=("rs",), env_path=str(fake_path_dir)
    )
    assert resolved_cargo is not None and resolved_cargo.name == "cargo" and src_cargo == "path"


def test_select_checks_and_normalize_scopes(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src" / "pkg").mkdir(parents=True)
    cfg = load_config(root, global_config=tmp_path / "missing.toml")

    scopes = normalize_scopes(["src/pkg/"], root=root, cwd=root)
    assert scopes == ("src/pkg",)

    # H-6: Non-existent --scope fails loudly when must_exist=True (prevents false green on typo)
    with pytest.raises(ConfigError, match="does not exist"):
        normalize_scopes(["src/typo"], root=root, cwd=root, must_exist=True)
    assert normalize_scopes(["src/typo"], root=root, cwd=root, must_exist=False) == ("src/typo",)

    sel, specs = select_checks(cfg, task="lint", langs=["python"], check_ids=[], scopes=scopes)
    assert sel.langs == ("py",)
    assert sel.explicit is True
    assert [s.id for s in specs] == ["ruff-lint", "ruff-fmt", "ty"]

    # M-7: --check not belonging to the specified task raises ConfigError instead of silently dropping
    with pytest.raises(ConfigError, match="not part of task"):
        select_checks(cfg, task="lint", langs=[], check_ids=["gitleaks"], scopes=())

    sel2, specs2 = select_checks(cfg, task=None, langs=[], check_ids=["ruff-lint"], scopes=())
    assert sel2.task is None
    assert sel2.explicit is True
    assert [s.id for s in specs2] == ["ruff-lint"]

    assert isinstance(os.environ.get("PATH", ""), str)
