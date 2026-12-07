# Local / Self-Hosted CI Runner ガイド (`peanuts-skill-local-ci`)

**Local CI**（`skills.local_ci`）は、Python 3.11+ 標準ライブラリのみで動作する **ハードニング済みローカル & Self-Hosted CI ランナー** とエージェントスキル（`local-ci-run`）です。

- **ハードニング済み Docker（既定）**・**VM / SSH（Lima / Multipass / GCP 専用 VM）** の **隔離 2 バックエンドのみ** を許可します（非隔離になりやすい `act` と `host` は設計上禁止）。
- 既存の [GitHub PR Bot](../../bots/github_pr/README.md) と繋ぎ、**`--from-github-event --report-github`** を有効にすると、**特定ユーザー限定（Allowlist＋フォーク拒否＋独立 `gh api` PR 照合）のミニ Buildkite（Self-Hosted CI）** として GitHub PR の Checks 欄へ `pending` / `success` / `failure` を自動書き戻しできます。

内部セキュリティ設計とデータフローは [Local CI 設計書](../../../docs/skills-local-ci-architecture.md) を参照してください。

---

## セキュリティ設計の要点

1. **認証と実行の完全分離**:
   - `git ls-tree -r -z`＋ストリーミング `git cat-file --batch`＋**2 パス目 symlink 再検証**（`checkout_mode = "snapshot"` 既定・イベント実行時必須）により、PR 内 `.gitattributes` フィルタの影響や多段 symlink 脱出を防ぎつつ `.git` やローカル `.env`・秘密鍵を隔離環境へ一切渡しません。
   - Docker コンテナの環境変数は `0o600` の一時 `--env-file` で注入し、ホスト側 `docker` CLI の環境変数（実 `HOME`・絶対パスのみの `PATH`）とは完全分離します。`GH_TOKEN` / `GITHUB_TOKEN` / `GITHUB_WEBHOOK_SECRET` / `AWS_*` / `PGPASSWORD` / `KUBECONFIG` / `SSH_AUTH_SOCK` 等や SSH エージェント転送（`-A` / `-At` / `ForwardAgent=yes`）は設定検証時に機械的に拒否します。
   - GitHub Commit Status への投稿（`gh api`）は常に信頼領域（ホスト側）のみで行い、終了報告中は `pthread_sigmask` で `SIGTERM`/`SIGINT` を破棄せず遅延配送します。
2. **隔離バックエンド限定（Docker / VM のみ）＋強制後始末**:
   - `--rm --init --cap-drop=ALL --security-opt=no-new-privileges:true --read-only --tmpfs /tmp:rw,noexec,nosuid --pids-limit --memory --memory-swap --cpus --network=none --user <uid>:<gid>` を自動付与し、タイムアウトや中断時も `--name` 指定で `docker rm -f` します。
   - `act`・`host` バックエンドおよび `network = "host"` は設定検証で拒否します。
3. **独立二重検証・`ok-to-test` ラベル承認・リポジトリ内設定制限（Fail-Closed）**:
   - `--from-github-event` で起動された場合、リポジトリ外の信頼済み設定ファイル（`--config ~/.config/peanuts/local-ci.toml` 等）を必須とし、**`git fetch` の前に** `gh api` で GitHub 本体の PR `head.sha`/作者/ラベル/フォーク有無を独立照合＋`[security]` 検証を行います（`approval_labels = ["ok-to-test"]`＋`allow_approved_forks = true` を設定すれば、メンテナが `ok-to-test` ラベルを付与した時点の SHA だけ他人／フォーク PR も安全に承認実行可能）。
   - 手動 `run` でも、リポジトリ内 `.peanuts-ci.toml` に `[vm]` / `[jobs.env]` / `pass_env` / `network != "none"` / `gpus` / `read_only_root = false` / `run_as_non_root = false` / `worktree` / カスタム `log_dir` / `--report-github` が含まれる場合は拒否し、信頼できるリポジトリ外 `--config` の指定を要求します。

---

## クイックスタート

```bash
# 1. スターター `.peanuts-ci.toml` を生成
peanuts-skill-local-ci init --allowed-user Kololu777

# 2. 設定・DAG 依存・セキュリティ制約を検証
peanuts-skill-local-ci validate
peanuts-skill-local-ci list

# 3. 実行されるハードニング済みコマンドを事前確認（実行しない）
peanuts-skill-local-ci run --dry-run

# 4. クリーンな HEAD スナップショットを隔離 Docker で実行
peanuts-skill-local-ci run

# 5. 未コミットのローカル変更を手元でテストしたい場合（.git/.venv/.env は自動除外）
peanuts-skill-local-ci run --from-working-tree --job test

# 6. 結果を GitHub PR の Commit Status に書き戻す
peanuts-skill-local-ci run --report-github --repo Kololu777/peanuts --sha "$(git rev-parse HEAD)"

# 7. github_pr Bot 連携 & Local VM / GCP VM 運用ガイドを出力
peanuts-skill-local-ci guide --repo Kololu777/peanuts --allowed-user Kololu777

# 8. エージェント向け `local-ci-run` スキルを配置
peanuts-skill-local-ci install-skill --providers agy,claude,codex --scope global
```

信頼できる `peanuts` チェックアウト内であれば `PYTHONPATH=src python3 -m skills.local_ci run --dry-run` でも直接起動できます（非信頼 PR のチェックアウト内ではグローバル導入済みバイナリ＋リポジトリ外 `--config` を使用してください）。

---

## サブコマンド一覧

| サブコマンド | 主なオプション | 用途 |
| --- | --- | --- |
| `init` | `--repo-root`, `-o/--output`, `--allowed-user`, `--force` | ハードニング既定の `.peanuts-ci.toml` スターターを生成 |
| `validate` | `-c/--config`, `--repo-root` | TOML・DAG 循環依存・セキュリティ制約を検証 |
| `list` | `-c/--config`, `--repo-root`, `--json` | トポロジカル順の実行ジョブ一覧を表示 |
| `run` | `-c`, `--repo-root`, `-j/--job`, `--no-deps`, `--ref`, `--checkout-mode`, `--from-working-tree`, `--from-github-event`, `--fetch`, `--report-github`, `-R/--repo`, `--sha`, `--dry-run`, `--format` | 隔離バックエンドで CI ジョブを実行し、任意で GitHub Commit Status を報告 |
| `guide` | `--repo`, `--repo-root`, `--allowed-user`, `-c`, `-o` | `github_pr` Bot 連携および Local VM / GCP VM 運用ガイドを出力 |
| `install-skill` | `--providers`, `--scope`, `--project-root`, `--symlink`, `--force`, `--dry-run`, `--json` | 同梱の `local-ci-run` スキルを各 AI CLI へ配置 |
