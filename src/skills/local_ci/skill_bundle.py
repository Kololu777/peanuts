"""Skill bundle installer and self-hosted CI wiring guide generator for `skills.local_ci` (stdlib only)."""

from __future__ import annotations

import json
import shlex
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

SKILL_NAME = "local-ci-run"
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
    """List relative paths of all files included in the bundled `local-ci-run` skill."""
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
    """Install the bundled `local-ci-run` skill to one or more CLI providers."""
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
