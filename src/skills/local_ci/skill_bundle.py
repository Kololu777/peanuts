"""Skill bundle installer and self-hosted CI wiring guide generator for `skills.local_ci` (stdlib only)."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ProviderName = Literal["agy", "claude", "codex"]
ScopeKind = Literal["global", "project"]

ALL_PROVIDERS: tuple[ProviderName, ...] = ("agy", "claude", "codex")
SKILL_NAME = "local-ci-run"
BUNDLED_SKILL_DIR = Path(__file__).resolve().parent / "skill" / SKILL_NAME


class SkillInstallError(RuntimeError):
    """Raised when installing the bundled `local-ci-run` skill fails."""


@dataclass(frozen=True)
class InstallResult:
    """Result of installing (or planning to install) `local-ci-run` for one CLI provider."""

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
    """List relative paths of all files included in the bundled `local-ci-run` skill."""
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
    """Install the bundled `local-ci-run` skill to one or more CLI providers."""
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


def generate_self_hosted_guide(
    *,
    repo: str = "owner/repo",
    repo_root: str = "/path/to/repo",
    allowed_user: str = "YOUR_GITHUB_LOGIN",
    config_path: str = "~/.config/peanuts/local-ci.toml",
) -> str:
    """Generate a copy-pasteable Markdown guide wiring `github_pr` Bot -> `local_ci` (Docker / VM only) -> GitHub Commit Status."""
    user_lit = json.dumps(allowed_user)
    repo_lit = json.dumps(repo)
    root_lit = json.dumps(repo_root)
    cfg_lit = json.dumps(config_path)
    user_sh = shlex.quote(allowed_user)
    repo_sh = shlex.quote(repo)
    root_sh = shlex.quote(repo_root)
    cfg_sh = shlex.quote(config_path)
    return f"""# Self-Hosted CI 連携ガイド（`github_pr` Bot → `local_ci` [Docker / VM] → GitHub Commit Status）

`peanuts-bot-github-pr`（直接 HTTP Webhook + 必須 HMAC-SHA256 署名検証・Allowlist ガード）と `peanuts-skill-local-ci`（ハードニング済み **Docker / VM 専用** 隔離ランナー＋独立 GitHub PR 照合＋Commit Status 報告）を組み合わせた Self-Hosted CI 構築手順書です。

---

## 1. セキュリティ設計（独立二重検証 ＋ 認証と実行の完全分離）

- **直接 HTTP + 必須 HMAC-SHA256**: 受信経路は `[server]` のみ（`gh webhook forward` / Tailscale Funnel / Cloudflare Tunnel 経由で生 HTTP ボディを転送）。
- **独立した二重検証**: `github-pr.toml` の Allowlist に加え、`local_ci` は **リポジトリ外に置いた信頼済み設定** で `[security]` を検証し、さらに `gh api` で GitHub 本体の PR `head.sha` / 作者 / フォーク有無を独立照合してから `git fetch` します。
- **隔離バックエンド限定（Docker / VM のみ）**: `act` および `host` バックエンドは禁止されています。既定 Docker は `--rm --init --cap-drop=ALL --security-opt=no-new-privileges:true --read-only --pids-limit --memory --cpus --network=none` を強制し、タイムアウト・SIGTERM 時もコンテナを強制回収します。

---

## 2. リポジトリ外に信頼済み CI 設定を用意する

```bash
mkdir -p ~/.config/peanuts
peanuts-skill-local-ci init --repo-root {root_sh} -o {cfg_sh} --allowed-user {user_sh}
peanuts-skill-local-ci validate --repo-root {root_sh} -c {cfg_sh}
peanuts-skill-local-ci run --repo-root {root_sh} -c {cfg_sh} --dry-run
```

他人／フォークの PR も `ok-to-test` ラベルで承認実行したい場合は、`{config_path}` の `[security]` に以下を設定します：

```toml
[security]
allowed_authors = [{user_lit}]
allowed_senders = [{user_lit}]
allowed_author_associations = ["OWNER"]
ignore_forks = true
approval_labels = ["ok-to-test"]
allow_approved_forks = true
checkout_mode = "snapshot"
```

---

## 3. `github-pr.toml` を作成する（自分の PR は自動・他人の PR は `ok-to-test` ラベル承認）

```toml
# グローバル設定（最初の [table] より前に配置・空欄 Allowlist は fail-closed で全ブロック）
ignore_forks = true
state_file = "./state/pr-status.db"

[server]
enabled = true
host = "127.0.0.1"
port = 8787
path = "/webhook"
secret = "${{GITHUB_WEBHOOK_SECRET}}"

# ルール 1: 自分が出した PR は自動で CI 実行
[[rules]]
name = "self-hosted-ci-own-prs"
repos = [{repo_lit}]
events = ["pull_request"]
actions = ["opened", "synchronize", "reopened"]
authors = [{user_lit}]
senders = [{user_lit}]
concurrency = "per_pr_queue"
pass_event_stdin = true
pass_env = ["GH_TOKEN"]             # Explicitly allow only GH_TOKEN for host-side PR verify & status reporting
timeout_seconds = 1800
kill_grace_seconds = 60
command = [
  "peanuts-skill-local-ci",
  "run",
  "--repo-root", {root_lit},
  "--config", {cfg_lit},
  "--from-github-event",
  "--report-github",
]

# ルール 2 (任意): 他人／フォークの PR は、差分確認後に自分が `ok-to-test` ラベルを付けた時点の SHA だけ実行
[[rules]]
name = "self-hosted-ci-ok-to-test"
repos = [{repo_lit}]
events = ["pull_request"]
actions = ["labeled"]
labels = ["ok-to-test"]
senders = [{user_lit}]              # ラベルを付けた本人（メンテナ）のみ許可
ignore_forks = false                # ラベル承認ルールのみフォーク PR も対象化（local-ci.toml 側は approval_labels=["ok-to-test"], allow_approved_forks=true）
concurrency = "per_pr_queue"
pass_event_stdin = true
pass_env = ["GH_TOKEN"]
timeout_seconds = 1800
kill_grace_seconds = 60
command = [
  "peanuts-skill-local-ci",
  "run",
  "--repo-root", {root_lit},
  "--config", {cfg_lit},
  "--from-github-event",
  "--report-github",
]
```

NAT 配下で受信する場合は、以下のように生 HTTP を `127.0.0.1:8787/webhook` へ転送します：
- 手元検証: `gh webhook forward --repo {repo_sh} --events pull_request --url http://127.0.0.1:8787/webhook`
- 常駐運用: **Tailscale Funnel** または **Cloudflare Tunnel (`cloudflared`)**

---

## 4. 隔離レベル別の運用構成（Local VM / GCP 専用 VM）

### A. ローカル PC でカーネルごと分離したい場合（Lima VM）

> **重要**: Lima の既定テンプレートはホストの `~`（`~/.ssh`, `~/.config/gh` 等）をマウントするため、CI 用 VM テンプレートには必ず **`mounts: []`** を指定してホームディレクトリ共有を無効化してください。

```toml
[runner]
backend = "vm"

[vm]
command_prefix = ["limactl", "shell", "peanuts-ci", "--"]
remote_workdir = "/tmp/peanuts-ci"
```

### B. GCP の専用 VM（Spot VM / サービスアカウントなし）で回す場合

1. サービスアカウントを紐付けない（`--no-service-account`）専用 GCE VM を作成
2. 手元から `backend = "vm"` で `gcloud compute ssh ... --` 経由実行（`--command` は使わないこと）：

```toml
[runner]
backend = "vm"

[vm]
command_prefix = ["gcloud", "compute", "ssh", "peanuts-ci-vm", "--zone", "asia-northeast1-a", "--"]
remote_workdir = "/tmp/peanuts-ci"
```
"""
