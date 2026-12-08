"""Skill bundle installer for `gh-ci-check` across agy / Claude Code / Codex CLI (stdlib only)."""

from __future__ import annotations

from pathlib import Path

from skills._common.skill_bundle import (
    ALL_PROVIDERS as ALL_PROVIDERS,
)
from skills._common.skill_bundle import (
    InstallResult as InstallResult,
)
from skills._common.skill_bundle import (
    ProviderName as ProviderName,
)
from skills._common.skill_bundle import (
    ScopeKind as ScopeKind,
)
from skills._common.skill_bundle import (
    SkillInstallError as SkillInstallError,
)
from skills._common.skill_bundle import (
    install_skill as _install_skill,
)
from skills._common.skill_bundle import (
    list_bundled_skill_files as _list_bundled_skill_files,
)
from skills._common.skill_bundle import (
    provider_skill_dir as _provider_skill_dir,
)

SKILL_NAME = "gh-ci-check"
BUNDLED_SKILL_DIR = Path(__file__).resolve().parent / "skill" / SKILL_NAME


def provider_skill_dir(
    provider: ProviderName,
    *,
    skill_name: str = SKILL_NAME,
    scope: ScopeKind = "global",
    project_root: Path | None = None,
    home_dir: Path | None = None,
) -> Path:
    """Return the destination directory for a skill under the given CLI provider & scope."""
    return _provider_skill_dir(
        provider,
        skill_name=skill_name,
        scope=scope,
        project_root=project_root,
        home_dir=home_dir,
    )


def list_bundled_skill_files() -> tuple[str, ...]:
    """List relative paths of all files included in the bundled `gh-ci-check` skill."""
    return _list_bundled_skill_files(BUNDLED_SKILL_DIR, skill_name=SKILL_NAME)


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
    return _install_skill(
        bundled_skill_dir=BUNDLED_SKILL_DIR,
        skill_name=SKILL_NAME,
        providers=providers,
        scope=scope,
        project_root=project_root,
        home_dir=home_dir,
        symlink=symlink,
        force=force,
        dry_run=dry_run,
    )
