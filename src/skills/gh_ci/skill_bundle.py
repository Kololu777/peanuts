"""Skill bundle installer for `gh-ci-check` across agy / Claude Code / Codex CLI (stdlib only)."""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ProviderName = Literal["agy", "claude", "codex"]
ScopeKind = Literal["global", "project"]

ALL_PROVIDERS: tuple[ProviderName, ...] = ("agy", "claude", "codex")
SKILL_NAME = "gh-ci-check"
BUNDLED_SKILL_DIR = Path(__file__).resolve().parent / "skill" / SKILL_NAME


class SkillInstallError(RuntimeError):
    """Raised when installing the bundled `gh-ci-check` skill fails."""


@dataclass(frozen=True)
class InstallResult:
    """Result of installing (or planning to install) `gh-ci-check` for one CLI provider."""

    provider: ProviderName
    target_dir: Path
    mode: Literal["copy", "symlink"]
    status: Literal["installed", "updated", "skipped", "would_install", "would_update"]
    files: tuple[str, ...]


def provider_skill_dir(
    provider: ProviderName,
    *,
    skill_name: str = SKILL_NAME,
    scope: ScopeKind = "global",
    project_root: Path | None = None,
    home_dir: Path | None = None,
) -> Path:
    """Return the destination directory for a skill under the given CLI provider & scope."""
    if scope == "global":
        base_home = (home_dir or Path.home()).expanduser().resolve()
        if provider == "agy":
            return base_home / ".gemini" / "config" / "skills" / skill_name
        if provider == "claude":
            return base_home / ".claude" / "skills" / skill_name
        return base_home / ".codex" / "skills" / skill_name

    base_proj = (project_root or Path.cwd()).expanduser().resolve()
    if provider == "claude":
        return base_proj / ".claude" / "skills" / skill_name
    return base_proj / ".agents" / "skills" / skill_name


def list_bundled_skill_files() -> tuple[str, ...]:
    """List relative paths of all files included in the bundled `gh-ci-check` skill."""
    if not BUNDLED_SKILL_DIR.is_dir():
        raise SkillInstallError(f"Bundled skill directory missing: {BUNDLED_SKILL_DIR}")
    rel_files = sorted(
        p.relative_to(BUNDLED_SKILL_DIR).as_posix()
        for p in BUNDLED_SKILL_DIR.rglob("*")
        if p.is_file() and not p.name.startswith(".")
    )
    return tuple(rel_files)


def _remove_existing_target(target_dir: Path) -> None:
    if target_dir.is_symlink() or target_dir.is_file():
        target_dir.unlink()
    elif target_dir.is_dir():
        shutil.rmtree(target_dir)


def install_skill(
    *,
    providers: tuple[ProviderName, ...] = ALL_PROVIDERS,
    scope: ScopeKind = "global",
    project_root: Path | None = None,
    home_dir: Path | None = None,
    symlink: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> list[InstallResult]:
    """Install the bundled `gh-ci-check` skill to one or more CLI providers."""
    files = list_bundled_skill_files()
    mode: Literal["copy", "symlink"] = "symlink" if symlink else "copy"
    results: list[InstallResult] = []
    seen_targets: set[Path] = set()

    for prov in providers:
        target = provider_skill_dir(
            prov,
            skill_name=SKILL_NAME,
            scope=scope,
            project_root=project_root,
            home_dir=home_dir,
        )
        if target in seen_targets:
            results.append(InstallResult(provider=prov, target_dir=target, mode=mode, status="skipped", files=files))
            continue
        seen_targets.add(target)

        exists = target.exists() or target.is_symlink()
        if exists and not force:
            results.append(InstallResult(provider=prov, target_dir=target, mode=mode, status="skipped", files=files))
            continue

        if dry_run:
            results.append(
                InstallResult(
                    provider=prov,
                    target_dir=target,
                    mode=mode,
                    status="would_update" if exists else "would_install",
                    files=files,
                )
            )
            continue

        if scope == "project":
            base_proj = (project_root or Path.cwd()).expanduser().resolve()
            resolved_parent = target.parent.resolve()
            try:
                resolved_parent.relative_to(base_proj)
            except ValueError as exc:
                raise SkillInstallError(
                    f"Refusing to install skill outside project root via symlink parent: {target.parent}"
                ) from exc

        target.parent.mkdir(parents=True, exist_ok=True)
        if symlink:
            if exists:
                _remove_existing_target(target)
            os.symlink(BUNDLED_SKILL_DIR, target, target_is_directory=True)
        else:
            staging_root = Path(tempfile.mkdtemp(dir=target.parent, prefix=f".{target.name}.tmp."))
            staging = staging_root / target.name
            backup_root: Path | None = None
            backup_path: Path | None = None
            keep_backup = False
            try:
                shutil.copytree(BUNDLED_SKILL_DIR, staging)
                if exists:
                    backup_root = Path(tempfile.mkdtemp(dir=target.parent, prefix=f".{target.name}.bak."))
                    backup_path = backup_root / target.name
                    os.replace(target, backup_path)
                os.replace(staging, target)
            except Exception:
                if backup_path is not None and (backup_path.exists() or backup_path.is_symlink()):
                    try:
                        if not (target.exists() or target.is_symlink()):
                            os.replace(backup_path, target)
                    except OSError:
                        keep_backup = True
                raise
            finally:
                shutil.rmtree(staging_root, ignore_errors=True)
                if backup_root is not None and not keep_backup:
                    shutil.rmtree(backup_root, ignore_errors=True)

        results.append(
            InstallResult(
                provider=prov,
                target_dir=target,
                mode=mode,
                status="updated" if exists else "installed",
                files=files,
            )
        )

    return results
