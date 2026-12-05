"""Skill installer, end-to-end pipeline flow checker, and 3-layer setup guide generator (stdlib only)."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ProviderName = Literal["agy", "claude", "codex"]
ScopeKind = Literal["global", "project"]

ALL_PROVIDERS: tuple[ProviderName, ...] = ("agy", "claude", "codex")
SKILL_NAME = "report-skill"
ARTIFACTS_SKILL_NAME = "make-artifacts"
DEFAULT_ARTIFACTS_DIR = "~/.local/share/peanuts-artifacts"
DEFAULT_REPO_URL = "https://github.com/Kololu777/peanuts"
DEFAULT_ENTRY_SCRIPT = "peanuts-tool-report-skill"

_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/@:+-]+$")

BUNDLED_SKILL_DIR = Path(__file__).resolve().parent / "skill" / SKILL_NAME


class SkillInstallError(RuntimeError):
    """Raised when installing the bundled report-skill fails."""


@dataclass(frozen=True)
class InstallResult:
    """Result of installing (or planning to install) `report-skill` for one CLI provider."""

    provider: ProviderName
    target_dir: Path
    mode: Literal["copy", "symlink"]
    status: Literal["installed", "updated", "skipped", "would_install", "would_update"]
    files: tuple[str, ...]


@dataclass(frozen=True)
class FlowCheckItem:
    """Single check item in the end-to-end `report-hook -> report-skill -> make-artifacts` pipeline."""

    name: str
    status: Literal["ok", "warn", "missing"]
    detail: str
    hint: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "hint": self.hint,
        }


@dataclass(frozen=True)
class RepoPinInfo:
    """Detected git repository URL and commit SHA for `uvx` pinning."""

    repo_url: str
    ref: str
    is_dirty: bool


def contract_home_path(path: Path) -> str:
    """Format a path with `~` when inside the user's home directory."""
    resolved = path.expanduser().resolve()
    home = Path.home().resolve()
    try:
        rel = resolved.relative_to(home)
    except ValueError:
        return str(resolved)
    return "~" if str(rel) == "." else f"~/{rel.as_posix()}"


def _normalize_repo_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not url:
        return DEFAULT_REPO_URL
    ssh_match = re.match(r"^git@([^:]+):(.+?)(?:\.git)?$", url)
    if ssh_match:
        return f"https://{ssh_match.group(1)}/{ssh_match.group(2)}"
    if url.endswith(".git"):
        url = url[:-4]
    return url


def _run_git_text(args: list[str], cwd: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def detect_repo_pin() -> RepoPinInfo:
    """Detect git remote URL, HEAD commit SHA, and dirty flag."""
    repo_dir = Path(__file__).resolve().parents[3]
    raw_url = _run_git_text(["remote", "get-url", "origin"], repo_dir)
    repo_url = _normalize_repo_url(raw_url) if raw_url else DEFAULT_REPO_URL
    head_sha = _run_git_text(["rev-parse", "HEAD"], repo_dir) or "main"
    status = _run_git_text(["status", "--porcelain"], repo_dir)
    return RepoPinInfo(repo_url=repo_url, ref=head_sha, is_dirty=bool(status))


def build_uvx_runner_command(
    script_name: str = DEFAULT_ENTRY_SCRIPT,
    *,
    repo_url: str | None = None,
    ref: str | None = None,
) -> str:
    """Build a commit-pinned `uvx --from git+<url>@<ref> <script>` command."""
    detected = detect_repo_pin()
    resolved_url = _normalize_repo_url(repo_url) if (repo_url and repo_url.strip()) else detected.repo_url
    resolved_ref = ref.strip() if (ref and ref.strip()) else detected.ref
    spec = f"git+{resolved_url}@{resolved_ref}"
    quoted_spec = spec if _SAFE_REF_RE.match(spec) else shlex.quote(spec)
    return f"uvx --from {quoted_spec} {script_name}"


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
    """List relative paths of all files included in the bundled `report-skill`."""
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
    """Install the bundled `report-skill` to one or more CLI providers."""
    files = list_bundled_skill_files()
    mode: Literal["copy", "symlink"] = "symlink" if symlink else "copy"
    results: list[InstallResult] = []
    seen_targets: set[Path] = set()

    for prov in providers:
        target = provider_skill_dir(
            prov, skill_name=SKILL_NAME, scope=scope, project_root=project_root, home_dir=home_dir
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

        target.parent.mkdir(parents=True, exist_ok=True)
        if exists:
            _remove_existing_target(target)

        if symlink:
            os.symlink(BUNDLED_SKILL_DIR, target, target_is_directory=True)
        else:
            shutil.copytree(BUNDLED_SKILL_DIR, target)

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


def check_end_to_end_flow(
    *,
    providers: tuple[ProviderName, ...] = ALL_PROVIDERS,
    scope: ScopeKind = "global",
    project_root: Path | None = None,
    home_dir: Path | None = None,
    artifacts_dir: Path | None = None,
) -> list[FlowCheckItem]:
    """Inspect whether the 3-layer flow (`report-hook` -> `report-skill` -> `make-artifacts`) is ready."""
    items: list[FlowCheckItem] = []

    # 1. report-skill installation per provider
    for prov in providers:
        dest = provider_skill_dir(
            prov, skill_name=SKILL_NAME, scope=scope, project_root=project_root, home_dir=home_dir
        )
        if (dest / "SKILL.md").is_file():
            items.append(FlowCheckItem(name=f"report-skill ({prov})", status="ok", detail=str(dest)))
        else:
            items.append(
                FlowCheckItem(
                    name=f"report-skill ({prov})",
                    status="missing",
                    detail=f"Not found: {dest / 'SKILL.md'}",
                    hint=f"peanuts-tool-report-skill install-skill --providers {prov} --scope {scope}",
                )
            )

    # 2. make-artifacts skill (optional companion for non-report visual artifacts)
    installed_art_skills: list[str] = []
    for prov in providers:
        art_dest = provider_skill_dir(
            prov,
            skill_name=ARTIFACTS_SKILL_NAME,
            scope=scope,
            project_root=project_root,
            home_dir=home_dir,
        )
        if (art_dest / "SKILL.md").is_file():
            installed_art_skills.append(prov)
    if installed_art_skills:
        items.append(
            FlowCheckItem(
                name="make-artifacts skill",
                status="ok",
                detail=f"Installed for: {', '.join(installed_art_skills)}",
            )
        )
    else:
        items.append(
            FlowCheckItem(
                name="make-artifacts skill",
                status="warn",
                detail="Not installed yet (optional for general diagrams/explanations)",
                hint=f"peanuts-tool-make-artifacts install-skill --providers {','.join(providers)} --scope {scope}",
            )
        )

    # 3. Artifacts Hub directory readiness
    raw_hub = artifacts_dir or Path(os.environ.get("PEANUTS_ARTIFACTS_DIR", DEFAULT_ARTIFACTS_DIR))
    hub_dir = raw_hub.expanduser().resolve()
    if (hub_dir / "manifest.json").is_file() and (hub_dir / "index.html").is_file():
        items.append(FlowCheckItem(name="artifacts hub", status="ok", detail=str(hub_dir)))
    else:
        items.append(
            FlowCheckItem(
                name="artifacts hub",
                status="missing",
                detail=f"Not initialized: {hub_dir}",
                hint=f"peanuts-tool-make-artifacts init --dir {hub_dir}",
            )
        )

    # 4. CLI availability on PATH
    art_bin = shutil.which("peanuts-tool-make-artifacts")
    if art_bin:
        items.append(FlowCheckItem(name="make-artifacts CLI", status="ok", detail=art_bin))
    else:
        items.append(
            FlowCheckItem(
                name="make-artifacts CLI",
                status="warn",
                detail="Not directly on PATH (agents will fall back to `uv run` / `uvx` / direct file drop)",
                hint="uv tool install .  # or run via `uv run peanuts-tool-make-artifacts`",
            )
        )

    return items


def generate_setup_guide(
    *,
    providers: tuple[ProviderName, ...] = ALL_PROVIDERS,
    scope: ScopeKind = "global",
    base_command: str | None = None,
    repo_url: str | None = None,
    ref: str | None = None,
) -> str:
    """Generate a portable Markdown setup guide wiring `report-hook` -> `report-skill` -> `make-artifacts`."""
    report_skill_cmd = (
        base_command.strip()
        if (base_command and base_command.strip())
        else build_uvx_runner_command(DEFAULT_ENTRY_SCRIPT, repo_url=repo_url, ref=ref)
    )
    make_artifacts_cmd = build_uvx_runner_command("peanuts-tool-make-artifacts", repo_url=repo_url, ref=ref)
    prov_csv = ",".join(providers)

    rows = []
    for prov in providers:
        dest = provider_skill_dir(prov, skill_name=SKILL_NAME, scope=scope)
        dest_str = contract_home_path(dest) if scope == "global" else str(dest)
        rows.append(f"| `{prov}` | `{dest_str}` |")
    targets_table = "\n".join(["| CLI | `report-skill` 配置先 |", "| --- | --- |", *rows])

    return "\n".join(
        [
            "# Report Skill 導入手順書（`report-hook` → `report-skill` → `make-artifacts` 一貫フロー）",
            "",
            "大規模作業の完了時に **`report-hook` が発火 → `report-skill` が事実取材＆レビュー観点で HTML 報告書を作成 → `make-artifacts` Hub に登録 → ブラウザ / Scope / AWS S3 で閲覧** する一連フローを構築します。",
            "",
            "## 1. `report-skill` を配置",
            "",
            targets_table,
            "",
            "```bash",
            f"{report_skill_cmd} install-skill --providers {prov_csv} --scope {scope} --force",
            "```",
            "",
            "## 2. 出力先となる Artifacts Hub（`make-artifacts`）を準備",
            "",
            "```bash",
            f"{make_artifacts_cmd} init",
            f"{make_artifacts_cmd} install-skill --providers {prov_csv} --scope {scope} --force",
            "```",
            "",
            "## 3. `report-hook` との接続確認",
            "",
            '`report-hook.toml` の `[prompt]` はデフォルトのまま `skill_name = "report-skill"` で接続されます：',
            "",
            "```toml",
            "[prompt]",
            'skill_name = "report-skill"',
            "```",
            "",
            "## 4. 一貫フロー疎通チェック & ビューア起動",
            "",
            "```bash",
            f"{report_skill_cmd} check-flow --providers {prov_csv} --scope {scope}",
            f"{make_artifacts_cmd} serve",
            "```",
            "",
            "- ビューア: `http://127.0.0.1:8787/`",
            "- Scope 用単体 HTML: `http://127.0.0.1:8787/artifacts/<id>.html`",
            "",
        ]
    )
