"""Shared skill bundle installer and `install-skill` CLI helpers across agy / Claude Code / Codex CLI (stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ProviderName = Literal["agy", "claude", "codex"]
ScopeKind = Literal["global", "project"]

ALL_PROVIDERS: tuple[ProviderName, ...] = ("agy", "claude", "codex")


class SkillInstallError(RuntimeError):
    """Raised when installing a bundled skill fails."""


@dataclass(frozen=True)
class InstallResult:
    """Result of installing (or planning to install) a bundled skill for one CLI provider."""

    provider: ProviderName
    target_dir: Path
    mode: Literal["copy", "symlink"]
    status: Literal["installed", "updated", "skipped", "would_install", "would_update"]
    files: tuple[str, ...]


def provider_skill_dir(
    provider: ProviderName,
    *,
    skill_name: str,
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


def list_bundled_skill_files(bundled_skill_dir: Path, *, skill_name: str) -> tuple[str, ...]:
    """List relative paths of all files included in a bundled skill directory."""
    if not bundled_skill_dir.is_dir():
        raise SkillInstallError(f"Bundled skill directory missing ({skill_name}): {bundled_skill_dir}")
    rel_files = sorted(
        p.relative_to(bundled_skill_dir).as_posix()
        for p in bundled_skill_dir.rglob("*")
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
    bundled_skill_dir: Path,
    skill_name: str,
    providers: tuple[ProviderName, ...] = ALL_PROVIDERS,
    scope: ScopeKind = "global",
    project_root: Path | None = None,
    home_dir: Path | None = None,
    symlink: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> list[InstallResult]:
    """Install a bundled skill to one or more CLI providers using hardened parent & atomic-replace checks."""
    files = list_bundled_skill_files(bundled_skill_dir, skill_name=skill_name)
    mode: Literal["copy", "symlink"] = "symlink" if symlink else "copy"
    results: list[InstallResult] = []
    seen_targets: set[Path] = set()

    for prov in providers:
        target = provider_skill_dir(
            prov,
            skill_name=skill_name,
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
            os.symlink(bundled_skill_dir, target, target_is_directory=True)
        else:
            staging_root = Path(tempfile.mkdtemp(dir=target.parent, prefix=f".{target.name}.tmp."))
            staging = staging_root / target.name
            backup_root: Path | None = None
            backup_path: Path | None = None
            keep_backup = False
            try:
                shutil.copytree(bundled_skill_dir, staging)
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


def parse_providers_arg(raw: str, *, error_cls: type[Exception] = ValueError) -> tuple[ProviderName, ...]:
    """Parse a comma-separated `--providers` CLI argument into validated provider names."""
    cleaned = raw.strip().lower()
    if cleaned == "all":
        return ALL_PROVIDERS
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if not parts:
        raise error_cls("--providers must specify at least one of: agy, claude, codex, all")
    selected: list[ProviderName] = []
    for part in parts:
        if part == "all":
            return ALL_PROVIDERS
        if part not in ("agy", "claude", "codex"):
            raise error_cls(f"Unknown provider {part!r}; expected one of agy, claude, codex, all")
        typed: ProviderName = "agy" if part == "agy" else ("claude" if part == "claude" else "codex")
        if typed not in selected:
            selected.append(typed)
    return tuple(selected)


def add_install_skill_arguments(parser: argparse.ArgumentParser, *, skill_name: str) -> None:
    """Register standard `install-skill` CLI arguments on an `argparse.ArgumentParser`."""
    if not parser.description:
        parser.description = f"Install the bundled `{skill_name}` skill for agy / Claude Code / Codex CLI."
    parser.add_argument(
        "--providers",
        default="agy,claude,codex",
        help="Comma-separated providers or 'all' (default: agy,claude,codex).",
    )
    parser.add_argument(
        "--scope",
        choices=["global", "project"],
        default="global",
        help="Install globally or into the current project (default: global).",
    )
    parser.add_argument(
        "--project-root",
        help="Project root when --scope project is used (default: current directory).",
    )
    parser.add_argument("--symlink", action="store_true", help="Create symlinks instead of copying files.")
    parser.add_argument("--force", action="store_true", help="Overwrite existing skill directories.")
    parser.add_argument("--dry-run", action="store_true", help="Show planned changes without modifying disk.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")


def run_install_skill_command(
    args: argparse.Namespace,
    *,
    install_fn: Callable[..., list[InstallResult]],
    error_cls: type[Exception] = ValueError,
) -> int:
    """Execute the shared `install-skill` subcommand and print JSON or human-readable output."""
    providers = parse_providers_arg(args.providers, error_cls=error_cls)
    scope: ScopeKind = "project" if args.scope == "project" else "global"
    project_root = Path(args.project_root).expanduser().resolve() if args.project_root else None
    results = install_fn(
        providers=providers,
        scope=scope,
        project_root=project_root,
        symlink=bool(args.symlink),
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )
    if args.as_json:
        print(
            json.dumps(
                {
                    "results": [
                        {
                            "provider": r.provider,
                            "target_dir": str(r.target_dir),
                            "mode": r.mode,
                            "status": r.status,
                            "files": list(r.files),
                        }
                        for r in results
                    ]
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    for res in results:
        print(f"[{res.status}] {res.provider}: {res.target_dir} ({res.mode})")
    return 0
