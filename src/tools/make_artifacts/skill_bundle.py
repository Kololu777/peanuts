"""Skill installer and portable setup guide generator for make-artifacts (stdlib only)."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from tools.make_artifacts.config import ArtifactsConfig, contract_home_path

ProviderName = Literal["agy", "claude", "codex"]
ScopeKind = Literal["global", "project"]

ALL_PROVIDERS: tuple[ProviderName, ...] = ("agy", "claude", "codex")
SKILL_NAME = "make-artifacts"
DEFAULT_REPO_URL = "https://github.com/Kololu777/peanuts"
DEFAULT_ENTRY_SCRIPT = "peanuts-tool-make-artifacts"

_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/@:+-]+$")
_SAFE_SHELL_REL_RE = re.compile(r"^[A-Za-z0-9._/@:+-]+$")

BUNDLED_SKILL_DIR = Path(__file__).resolve().parent / "skill" / SKILL_NAME


class SkillInstallError(RuntimeError):
    """Raised when installing the bundled skill fails."""


@dataclass(frozen=True)
class InstallResult:
    """Result of installing (or planning to install) the skill for one provider."""

    provider: ProviderName
    target_dir: Path
    mode: Literal["copy", "symlink"]
    status: Literal["installed", "updated", "skipped", "would_install", "would_update"]
    files: tuple[str, ...]


@dataclass(frozen=True)
class RepoPinInfo:
    """Detected git repository URL and commit hash for `uvx` pinning."""

    repo_url: str
    ref: str
    is_dirty: bool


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
    """Detect the current git repository URL, HEAD commit SHA, and dirty status."""
    repo_dir = Path(__file__).resolve().parents[3]
    raw_url = _run_git_text(["remote", "get-url", "origin"], repo_dir)
    repo_url = _normalize_repo_url(raw_url) if raw_url else DEFAULT_REPO_URL
    head_sha = _run_git_text(["rev-parse", "HEAD"], repo_dir) or "main"
    status = _run_git_text(["status", "--porcelain"], repo_dir)
    return RepoPinInfo(repo_url=repo_url, ref=head_sha, is_dirty=bool(status))


def build_uvx_runner_command(*, repo_url: str | None = None, ref: str | None = None) -> str:
    """Build a version-pinned `uvx --from git+<url>@<ref> peanuts-tool-make-artifacts` command."""
    detected = detect_repo_pin()
    resolved_url = _normalize_repo_url(repo_url) if (repo_url and repo_url.strip()) else detected.repo_url
    resolved_ref = ref.strip() if (ref and ref.strip()) else detected.ref
    spec = f"git+{resolved_url}@{resolved_ref}"
    quoted_spec = spec if _SAFE_REF_RE.match(spec) else shlex.quote(spec)
    return f"uvx --from {quoted_spec} {DEFAULT_ENTRY_SCRIPT}"


def format_portable_shell_path(path: Path) -> str:
    """Format a path for POSIX shells using `$HOME/...` when under the home directory."""
    resolved = path.expanduser().resolve()
    home = Path.home().resolve()
    try:
        rel = resolved.relative_to(home).as_posix()
    except ValueError:
        return shlex.quote(str(resolved))
    if rel == ".":
        return '"$HOME"'
    if _SAFE_SHELL_REL_RE.match(rel):
        return f"$HOME/{rel}"
    escaped = rel.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"$HOME/{escaped}"'


def provider_skill_dir(
    provider: ProviderName,
    *,
    scope: ScopeKind = "global",
    project_root: Path | None = None,
    home_dir: Path | None = None,
) -> Path:
    """Return the skill destination directory for a provider and scope."""
    if scope == "global":
        base_home = (home_dir or Path.home()).expanduser().resolve()
        if provider == "agy":
            return base_home / ".gemini" / "config" / "skills" / SKILL_NAME
        if provider == "claude":
            return base_home / ".claude" / "skills" / SKILL_NAME
        return base_home / ".codex" / "skills" / SKILL_NAME

    base_proj = (project_root or Path.cwd()).expanduser().resolve()
    if provider == "claude":
        return base_proj / ".claude" / "skills" / SKILL_NAME
    return base_proj / ".agents" / "skills" / SKILL_NAME


def list_bundled_skill_files() -> tuple[str, ...]:
    """List relative paths of all files included in the bundled `make-artifacts` skill."""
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
    """Install the bundled `make-artifacts` skill to one or more CLI providers."""
    files = list_bundled_skill_files()
    mode: Literal["copy", "symlink"] = "symlink" if symlink else "copy"
    results: list[InstallResult] = []
    seen_targets: set[Path] = set()

    for prov in providers:
        target = provider_skill_dir(prov, scope=scope, project_root=project_root, home_dir=home_dir)
        # In project scope, agy and codex both use .agents/skills/make-artifacts; avoid double work
        if target in seen_targets:
            results.append(
                InstallResult(
                    provider=prov,
                    target_dir=target,
                    mode=mode,
                    status="skipped",
                    files=files,
                )
            )
            continue
        seen_targets.add(target)

        exists = target.exists() or target.is_symlink()
        if exists and not force:
            results.append(
                InstallResult(
                    provider=prov,
                    target_dir=target,
                    mode=mode,
                    status="skipped",
                    files=files,
                )
            )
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


def generate_setup_guide(
    cfg: ArtifactsConfig,
    *,
    providers: tuple[ProviderName, ...] = ALL_PROVIDERS,
    scope: ScopeKind = "global",
    base_command: str | None = None,
    repo_url: str | None = None,
    ref: str | None = None,
) -> str:
    """Generate a portable, copy-pasteable Markdown setup guide for local viewing, Scope, report-hook, and AWS S3."""
    runner = (
        base_command.strip()
        if (base_command and base_command.strip())
        else build_uvx_runner_command(repo_url=repo_url, ref=ref)
    )
    display_dir = contract_home_path(cfg.artifacts_dir)
    shell_dir = format_portable_shell_path(cfg.artifacts_dir)
    prov_csv = ",".join(providers)

    target_rows: list[str] = []
    for prov in providers:
        dest = provider_skill_dir(prov, scope=scope)
        dest_str = contract_home_path(dest) if scope == "global" else str(dest)
        target_rows.append(f"| `{prov}` | `{dest_str}` |")
    targets_table = "\n".join(["| CLI | スキル配置先 |", "| --- | --- |", *target_rows])

    return "\n".join(
        [
            "# Make Artifacts 導入手順書（AI エージェントへそのままコピペ用）",
            "",
            "Claude Artifacts のように作業報告書・設計図解・比較表などのスタンドアロン HTML を 1 箇所の Artifacts Hub で一括管理し、ローカルブラウザ / **Scope** / 自前サーバー（AWS S3 等）から閲覧できる環境をセットアップします。",
            "",
            "> 補足: 既存のスキル設定や dotfiles 管理がある場合は、シンボリックリンク先（dotfiles 実体）を尊重して配置してください。",
            "",
            "## 0. コマンドのウォームアップ & Artifacts Hub 初期化",
            "",
            "```bash",
            f"{runner} --version",
            f"{runner} init --dir {shell_dir}",
            "```",
            "",
            f"- **Artifacts 保存先**: `{display_dir}`",
            f"  - `{display_dir}/artifacts/*.html`: スタンドアロン HTML 本体（手動で `.html` を放り込んでも自動認識）",
            f"  - `{display_dir}/manifest.json`: 検索・フィルタ用カタログ",
            f"  - `{display_dir}/index.html`: 静的ホスティング対応ギャラリー＆分割ビューア UI",
            "",
            "---",
            "",
            "## 1. `make-artifacts` スキルの導入",
            "",
            targets_table,
            "",
            "次のコマンドでスキルを自動配置します（確認だけ先にしたい場合は `--dry-run` を追加）：",
            "",
            "```bash",
            f"{runner} install-skill --providers {prov_csv} --scope {scope} --force",
            "```",
            "",
            "任意の保存先を常に使いたい場合は、シェル設定（`~/.zshrc` / `~/.bashrc` 等）に環境変数を追加してください：",
            "",
            "```bash",
            f'export PEANUTS_ARTIFACTS_DIR="{shell_dir}"',
            "# 自前ドメインで公開している場合のみ設定:",
            '# export PEANUTS_ARTIFACTS_URL="https://artifacts.example.com"',
            "```",
            "",
            "---",
            "",
            "## 2. ローカルビューア起動（ブラウザ / Scope で閲覧）",
            "",
            "```bash",
            f"{runner} serve --dir {shell_dir} --host {cfg.host} --port {cfg.port}",
            "```",
            "",
            f"- **ギャラリー UI**: `{cfg.viewer_url()}`",
            f"- **単体 HTML（Scope で直接開く用）**: `{cfg.base_url}/artifacts/<id>.html`",
            "- ローカルサーバー起動中は、エージェントが `add` した瞬間や `artifacts/` に `.html` を直接置いた瞬間に一覧が自動更新されます。",
            "",
            "---",
            "",
            "## 3. `report-hook` との連携（大規模作業の完了時に自動で HTML 報告書を作成）",
            "",
            "`report-hook.toml` の `[prompt]` を次のように設定すると、大規模作業の完了時に自動で `make-artifacts` スキルが起動し、作業報告書 HTML が Artifacts Hub に追加されます：",
            "",
            "```toml",
            "[prompt]",
            f'skill_name = "{SKILL_NAME}"',
            'template = """今回の作業が発火条件を満たしました（{matched_rules} / {summary}）。',
            'スキル `{skill_name}` に従って人間向けの作業報告書 HTML を作成し、Artifacts Hub に登録して URL を報告してください。"""',
            "```",
            "",
            "---",
            "",
            "## 4. 自前サーバー / AWS へ自分専用に公開したい場合",
            "",
            "`build` コマンドで静的サイト（`index.html` + `manifest.json` + `artifacts/*.html`）を最新化できます。バックエンド不要の Static Mode に自動切替されるため、そのまま S3 / CloudFront / Tailscale + nginx 等に同期できます。",
            "",
            "```bash",
            "# 1. 静的ファイルを最新化（手動ドロップした HTML も取り込み）",
            f"{runner} build --dir {shell_dir}",
            "",
            "# 2. 例: 自分専用の AWS S3 バケットへ同期（CloudFront + Basic認証 / OAC / Tailscale 推奨）",
            f"aws s3 sync {shell_dir} s3://<your-private-artifacts-bucket>/ --delete",
            "```",
            "",
            "---",
            "",
            "## 5. 動作確認（テスト用 HTML を 1 件登録）",
            "",
            "```bash",
            'printf \'<!DOCTYPE html><html lang="ja"><head><meta charset="UTF-8"><title>Hello Artifact</title></head><body><h1>Artifacts Hub 疎通確認 OK</h1></body></html>\' \\',
            f'  | {runner} add --dir {shell_dir} --title "疎通確認レポート" --kind report --project test --stdin',
            f"{runner} list --dir {shell_dir}",
            "```",
            "",
        ]
    )
