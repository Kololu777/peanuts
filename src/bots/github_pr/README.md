# GitHub PR Bot ガイド (`peanuts-bot-github-pr`)

**GitHub PR Bot**（`bots.github_pr`）は、Python 3.11+ 標準ライブラリのみで動作する **完全非ポーリング（イベント駆動）** の GitHub PR 監視・自動反応 Bot です。

PR の作成・更新・レビュー・コメント・CI チェック結果をリアルタイムで購読し、条件に一致したイベントに対して任意のコマンド／AI CLI の実行や Output Sinks への配信、および PR ごとの CI 実施状況トラッキングを行います。

内部アーキテクチャとセキュリティ設計は [GitHub PR Bot 設計書](../../../docs/bots-github-pr-architecture.md) を参照してください。

---

## 主な機能

- **完全非ポーリング（直接 HTTP Webhook 受信に一本化）**:
  - **内蔵 HTTP Webhook サーバー (`[server]`)**: GitHub Webhook の `POST` を直接受信（`X-Hub-Signature-256` 定数時間 HMAC-SHA256 検証、同時接続上限、リクエスト全体デッドライン、`GET /healthz` 完備）。
  - NAT 配下では生 HTTP ボディをそのまま転送できる **`gh webhook forward` / Tailscale Funnel / Cloudflare Tunnel** を使用します（生バイト列の署名検証と相性が悪い SSE リレー `[relay]` はセキュリティ上の理由で廃止）。
  - 既定で `[server].secret`（非空）が必須です（署名なしのローカル試験を行う場合のみループバック bind＋`allow_unsigned = true` を明示設定）。
- **7 種類の PR 関連イベントを正規化**:
  - `pull_request`（`opened`, `synchronize`, `reopened`, `ready_for_review`, `closed`, エイリアス `merged` 等）
  - `pull_request_review`（`approved`, `changes_requested` 等）
  - `pull_request_review_comment`
  - `issue_comment`（PR に紐づくコメントのみ自動抽出し、通常 Issue コメントは無視）
  - `check_run` / `check_suite`（GitHub Actions 等のチェック）
  - `status`（Commit Status API を使う外部 CI）
- **SQLite WAL による CI 状態管理・永続重複排除・ジョブ耐久性 (`status`)**:
  - `state_file`（例: `~/.local/share/peanuts/github-pr/pr-status.db`、標準ライブラリ `sqlite3` WAL モード・権限 `0o600`）と `[required_checks]` を設定すると、PR × 最新 `head_sha` ごとの必須チェック状態を **成功 (`passing`) / 失敗 (`failing`) / 実行中 (`pending`) / 未実施 (`not_run`)** の 4 状態で追跡します。
  - `delivery_id` 重複排除・PR 状態更新・マッチ済みハンドラジョブ（`pending_jobs`）を単一の ACID トランザクションで永続化するため、クラッシュ／再起動時にも未実行ジョブを自動再開します。
- **運用ガード**: PR 単位の並行制御（`per_pr_queue` / `per_pr_skip` / `allow`）、即時 `202 Accepted` 応答（GitHub の 10 秒タイムアウト回避）、`kill_grace_seconds` 付き Graceful Shutdown。

---

## クイックスタート

```bash
# 1. スターター設定を作成
peanuts-bot-github-pr init -o ~/.config/peanuts/github-pr.toml

# 2. 設定検証とルール一覧表示
peanuts-bot-github-pr validate -c ~/.config/peanuts/github-pr.toml
peanuts-bot-github-pr list -c ~/.config/peanuts/github-pr.toml

# 3. ローカルのサンプル Webhook JSON でテスト（通知なし）
peanuts-bot-github-pr replay -c ~/.config/peanuts/github-pr.toml \
  --event pull_request --payload sample-pr.json --no-outputs

# 4. 常駐起動（Ctrl-C / SIGTERM で安全終了）
peanuts-bot-github-pr run -c ~/.config/peanuts/github-pr.toml
```

- 環境変数 `GITHUB_PR_BOT_CONFIG=~/.config/peanuts/github-pr.toml` を設定すると `-c` を省略できます。
- 依存ゼロのため、`PYTHONPATH=src python3 -m bots.github_pr run -c github-pr.toml` でも直接実行できます。

### PR の CI ステータスを確認する

```bash
# オープン中の全 PR の CI ステータスを一覧表示
peanuts-bot-github-pr status -c ~/.config/peanuts/github-pr.toml

# 必須チェックが未実施（NOT_RUN）の PR のみ抽出
peanuts-bot-github-pr status -c ~/.config/peanuts/github-pr.toml --only not_run

# リポジトリ・PR 番号で絞り込み / JSON 出力
peanuts-bot-github-pr status -c ~/.config/peanuts/github-pr.toml --repo "owner/*" --json
```

---

## GitHub との接続方式（環境に合わせて 2 択）

| 方式 | 向いている環境 | HMAC 検証 | セットアップ概要 |
| --- | --- | --- | --- |
| **A. `gh webhook forward`**（手元開発推奨） | ローカル開発機（ポート開放不要） | 厳格検証あり | `[server]` に `secret = "${GITHUB_WEBHOOK_SECRET}"` を設定し、別ターミナルで `gh webhook forward` を実行 |
| **B. 直接 Webhook 受信 / トンネル**（常駐推奨） | 公開サーバー / Tailscale Funnel / Cloudflare Tunnel | 厳格検証あり | `[server]` に `secret = "${GITHUB_WEBHOOK_SECRET}"` を設定し公開 URL を GitHub へ登録 |

### 方式 A: `gh webhook forward` を使う例

```bash
export GITHUB_WEBHOOK_SECRET="your-secret"

# ターミナル 1: Bot 起動
peanuts-bot-github-pr run -c ~/.config/peanuts/github-pr.toml

# ターミナル 2: GitHub CLI で Webhook をローカル転送（シングルユーザー開発機向け）
# ※ `--secret` 引数は共有ホスト上では `ps` 等から他ユーザーに見える可能性があるため、
#   本番／共有環境では方式 B（Tailscale Funnel / Cloudflare Tunnel + 環境変数のみ）を推奨します。
gh webhook forward \
  --repo=owner/repo \
  --events=pull_request,pull_request_review,issue_comment,check_run \
  --secret="$GITHUB_WEBHOOK_SECRET" \
  --url=http://127.0.0.1:8787/webhook
```

---

## ハンドラコマンドへのコンテキスト受け渡し

`[[rules]]` に `command` を設定すると、以下の 3 経路で PR メタデータを受け取れます（`command` を省略すれば純粋なイベントルーターとして `[[outputs]]` へのみ配信します）。

1. **標準入力（stdin）**: `pass_event_stdin = true`（既定）のとき、正規化済み PR イベント JSON が 1 行で渡されます。
2. **環境変数**: `GITHUB_PR_RULE_NAME`, `GITHUB_PR_DELIVERY_ID`, `GITHUB_PR_SOURCE`, `GITHUB_PR_EVENT`, `GITHUB_PR_ACTION`, `GITHUB_PR_REPO`, `GITHUB_PR_NUMBER`, `GITHUB_PR_TITLE`, `GITHUB_PR_URL`, `GITHUB_PR_STATE`, `GITHUB_PR_DRAFT`, `GITHUB_PR_MERGED`, `GITHUB_PR_AUTHOR`, `GITHUB_PR_SENDER`, `GITHUB_PR_BASE_BRANCH`, `GITHUB_PR_HEAD_BRANCH`, `GITHUB_PR_HEAD_SHA`, `GITHUB_PR_LABELS`, `GITHUB_PR_REVIEW_STATE`, `GITHUB_PR_CHECK_NAME`, `GITHUB_PR_CHECK_STATUS`, `GITHUB_PR_CHECK_CONCLUSION`, `GITHUB_PR_COMMENT_URL`
3. **プレースホルダ置換**: `{rule_name}`, `{delivery_id}`, `{source}`, `{github_event}`, `{action}`, `{repo}`, `{repository}`, `{pr_number}`, `{pr_title}`, `{pr_url}`, `{pr_state}`, `{pr_author}`, `{sender}`, `{base_branch}`, `{head_branch}`, `{head_sha}`, `{labels}`, `{review_state}`, `{check_name}`, `{check_status}`, `{check_conclusion}`, `{comment_url}`

---

## セキュリティガード

- **親環境秘密変数の自動剥奪 (`pass_env` ホワイトリスト)**: ハンドラ `command` および `output.command` の子プロセスからは、既定で `GH_TOKEN` / `GITHUB_TOKEN` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `AWS_*` / `SSH_AUTH_SOCK` / `*_SECRET` / `*_TOKEN` / `*_API_KEY` 等の秘密系環境変数が自動的に剥奪されます。特定の子コマンド（例: `peanuts-skill-local-ci --report-github`）へ明示的に渡す必要がある場合だけ、該当ルールまたは出力に `pass_env = ["GH_TOKEN"]` を指定してください（Bot 自身の Webhook 署名秘密鍵は `pass_env` に含めても絶対に渡しません）。
- **シェル／オプションインジェクション防止**: シェル文字列形式（`command = "..."`）に `{pr_title}` などのイベントプレースホルダを含めると **設定検証時および実行時に機械的に拒否** されます。配列形式（`command = ["cmd", "--", "{pr_title}"]`）でも、`bash -c "... {pr_title}"` / `python -c "... {pr_title}"` / `ssh host "... {pr_title}"` のようなシェル・リモートシェル評価引数への埋め込みや、`--` より前でイベント由来値が `-` 始まりになるオプションインジェクションは拒否されます。
- **許可リスト（Allowlist）— 空欄は全ブロック（Fail-Closed）**:
  - `command`（または `output.command`）を実行するルールでは、**許可リスト（`allowed_authors`/`authors`・`allowed_senders`/`senders`・`allowed_author_associations`/`author_associations`）がすべて空欄の場合、0 人許可として全イベントをブロック（fail-closed）** します（また `ignore_forks` 既定 `true`・`allow_unsigned = true` との併用禁止を強制します）。
  - コメント／レビュー系イベント（`issue_comment` / `pull_request_review` / `pull_request_review_comment`）では PR 作者ではなく **実際にコメント／レビューを書いた本人（`senders` または `author_associations`）** の許可が必須です。
  - **他人／フォークの PR を目視確認後に回す（`ok-to-test` ラベル方式）**: 普段のルールは `authors = ["Kololu777"]` + `senders = ["Kololu777"]` にしておき、別ルールで `events = ["pull_request"]`・`actions = ["labeled"]`・`labels = ["ok-to-test"]`・`senders = ["Kololu777"]`・`ignore_forks = false` を定義すると、差分確認後にあなたが `ok-to-test` ラベルを付けた時点のコミット SHA だけを安全に承認実行できます（後続の他人の追加 push は自動で走りません）。

---

## 出力イベント JSON スキーマ（Output Sinks）

```json
{
  "schema_version": 1,
  "event": "github.pr.handled",
  "rule_name": "watch-my-repo-prs",
  "status": "ok",
  "succeeded": true,
  "has_command": true,
  "returncode": 0,
  "timed_out": false,
  "error": null,
  "started_at": "2026-12-04T14:00:00+00:00",
  "finished_at": "2026-12-04T14:00:01.200+00:00",
  "duration_seconds": 1.2,
  "stdout": "...",
  "stderr": "",
  "delivery_id": "72d3162e-cc78-11e3-81ab-4c9367dc0958",
  "source": "webhook",
  "github_event": "pull_request",
  "action": "opened",
  "repository": "owner/repo",
  "pr_number": 42,
  "pr_title": "Add subscriber PR bot",
  "pr_url": "https://github.com/owner/repo/pull/42",
  "pr_state": "open",
  "pr_draft": false,
  "pr_merged": false,
  "pr_author": "octocat",
  "sender": "octocat",
  "base_branch": "main",
  "head_branch": "feat/pr-bot",
  "head_sha": "abc1234",
  "labels": ["enhancement"],
  "review_state": null,
  "check_name": null,
  "check_status": null,
  "check_conclusion": null,
  "comment_body": null,
  "comment_url": null,
  "comment_path": null
}
```
