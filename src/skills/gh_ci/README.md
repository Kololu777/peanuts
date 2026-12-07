# GitHub PR CI Check ガイド (`peanuts-skill-gh-ci`)

**GH CI Check**（`skills.gh_ci`）は、GitHub CLI（`gh`）を使って PR に紐づく CI チェック（GitHub Actions・Buildkite・その他 Commit Status）を **Buildkite のビルドビューのようにジョブ／ステップ／アノテーション／失敗ログ抜粋まで 1 コマンドで確認** できる独立 CLI ＋ エージェントスキル（`gh-ci-check`）です。

内部構造・プロバイダ判別・ログ要約の仕組みは [GH CI Check 設計書](../../../docs/skills-gh-ci-architecture.md) を参照してください。

---

## 主な機能

- **依存ゼロ**: Python 3.11+ 標準ライブラリとログイン済み `gh` CLI のみで動作します。
- **PR の全 CI を 1 画面で把握 (`status`)**:
  - GitHub Actions の `CheckRun` と外部 CI（Buildkite 等）の `StatusContext` を統合し、`FAIL` / `CANC` / `RUN` / `PASS` / `SKIP` で優先順ソート表示します。
  - 失敗・実行中チェックについては **ステップ単位の状態・所要時間**、**Check Run アノテーション（ファイル:行番号）**、**コンパクト整形した失敗ログ抜粋**（ANSI 除去＋エラー行周辺＆末尾優先抽出）を自動取得します。
  - 対象ワークフローファイルパス（`.github/workflows/*.yml`）も構造化出力するため、ローカル再現コマンドの確認・次ステップ（ローカル CI 実行）へそのまま繋げられます。
- **オープン PR 一覧の CI 俯瞰 (`list`)**:
  - リポジトリ内の PR ごとの総合 CI ステータス（`PASS` / `FAIL` / `PENDING` / `NONE`）と失敗チェック名を一覧表示します（`--author @me` / `--only failing` 対応）。
- **失敗ログのピンポイント抽出 (`logs`) & 完了待ち (`watch`)**:
  - `logs --check pytest` で特定ジョブのエラー抜粋だけを確認、`watch` で CI 完了まで待機して最終レポート（失敗時はログ付き）を表示できます。
- **Buildkite API オプション連携**:
  - PR チェックに `https://buildkite.com/<org>/<pipeline>/builds/<n>` の URL がある場合、`BUILDKITE_API_TOKEN` を設定しておくと Buildkite REST API からジョブ単位ステップと失敗ログ抜粋も透過的に取得します（未設定でも GitHub 側のステータス＋URL は表示されます）。
- **`gh-ci-check` スキル同梱 (`install-skill`)**:
  - `agy` / Claude Code / Codex CLI へ 1 コマンドで配置でき、「PR の CI 確認して」「落ちてる CI 直して」を自律的に進められます。

---

## クイックスタート

```bash
# 1. 現在のブランチの PR の CI 状況（ステップ・アノテーション・失敗ログ抜粋付き）を確認
peanuts-skill-gh-ci status

# 2. PR 番号やリポジトリを明示して確認（JSON 出力も可）
peanuts-skill-gh-ci status 42 --repo owner/repo
peanuts-skill-gh-ci status 42 --format json

# 3. オープン中の PR の CI ステータスを一覧表示（失敗中のみ抽出）
peanuts-skill-gh-ci list --only failing

# 4. 失敗したチェックのログ抜粋だけを取得
peanuts-skill-gh-ci logs --check pytest --max-log-lines 120

# 5. 実行中の CI が完了するまで待機
peanuts-skill-gh-ci watch --interval 15 --timeout 900

# 6. エージェント向けスキル `gh-ci-check` を配置
peanuts-skill-gh-ci install-skill --providers agy,claude,codex --scope global
```

信頼できる `peanuts` チェックアウト内であれば、インストールせず直接実行することもできます（**非信頼 PR のチェックアウト内では実行せず、グローバル導入済みの `peanuts-skill-gh-ci` を使用してください**）：

```bash
PYTHONPATH=src python3 -m skills.gh_ci status
```

---

## サブコマンド一覧

| サブコマンド | 主なオプション | 用途 |
| --- | --- | --- |
| `status [pr]` | `-R/--repo`, `--cwd`, `--all-steps`, `--no-logs`, `--max-log-lines`, `--format (markdown\|json)`, `--fail-on-error` | 指定 PR（既定は現ブランチ）の CI 全体・ステップ・アノテーション・失敗ログ抜粋を表示 |
| `list` | `-R/--repo`, `--author`, `--state`, `--limit`, `--only (passing\|failing\|pending\|none)`, `--format` | リポジトリ内の PR 群の CI 総合ステータス一覧を表示 |
| `logs [pr]` | `-R/--repo`, `--check`, `--max-log-lines`, `--json` | 失敗チェックのログ抜粋を抽出（チェック名部分一致フィルタ対応） |
| `watch [pr]` | `-R/--repo`, `--interval`, `--timeout`, `--no-logs`, `--max-log-lines`, `--format` | CI が完了するまでポーリング待機（PASS: 0 / FAIL: 1 / タイムアウト: 3） |
| `install-skill` | `--providers`, `--scope (global\|project)`, `--project-root`, `--symlink`, `--force`, `--dry-run`, `--json` | 同梱の `gh-ci-check` スキルを各 AI CLI へ配置 |

## 環境変数（任意）

| 変数 | 用途 |
| --- | --- |
| `BUILDKITE_API_TOKEN` | PR チェックに Buildkite URL が含まれる場合、コミット SHA が完全一致するビルドのジョブ単位ステップと失敗ログ抜粋を Buildkite REST API から追加取得 |
| `BUILDKITE_ALLOWED_PIPELINES` | カンマ区切り `org/pipeline` 許可リスト（設定時は一致するパイプラインにのみ `BUILDKITE_API_TOKEN` を送信） |
