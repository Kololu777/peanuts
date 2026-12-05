# `bots.github_pr` — Event-Driven GitHub PR Subscriber Bot

`src/peanuts1` / `src/peanuts2` や他の bot・外部パッケージに一切依存せず、**Python 標準ライブラリのみ**で動作する **サブスクライバー型（非ポーリング）** の GitHub PR 監視 bot です。

アーキテクチャとシーケンス図は [docs/bots-github-pr-architecture.md](../../../docs/bots-github-pr-architecture.md) を参照してください。

## 特徴

- **完全非ポーリング（2 つの Push 購読方式に両対応）**:
  - **内蔵 HTTP Webhook サーバー (`[server]`)**: GitHub Webhook の `POST` を直接受信（`X-Hub-Signature-256` HMAC-SHA256 検証、`GET /healthz`、`application/json` & `application/x-www-form-urlencoded`、chunked 転送、ボディサイズ上限）。Tailscale Funnel / Cloudflare Tunnel / `gh webhook forward` との組み合わせにも最適。
  - **アウトバウンド SSE リレー購読 (`[relay]`)**: `smee.io` などの SSE Webhook リレーへこちらから常時接続してプッシュ受信（**ローカル開発機でもポート開放・リバースプロキシ不要**、自動再接続＆指数バックオフ対応）。
  - 片方だけでも両方同時でも起動可能。
- **PR 関連イベントを幅広く正規化＆柔軟にフィルタ**:
  - `pull_request`（`opened`, `synchronize`, `reopened`, `ready_for_review`, `closed`, 便利エイリアス `merged` 等）
  - `pull_request_review`（`review_states = ["approved", "changes_requested", ...]`）
  - `pull_request_review_comment`
  - `issue_comment`（PR に紐づくコメントのみ自動抽出し、通常 Issue のコメントは無視）
  - `check_run` / `check_suite`（PR に紐づく GitHub Actions 等の CI チェック）
  - `status`（Buildkite / 自前 CI 等が使う GitHub Commit Status API イベント）
- **CI 実施状況トラッカー（成功 / 失敗 / 実行中 / 未実施 の区別）**:
  - `state_file` と `[required_checks]` を設定しておくと、受信した `pull_request` / `check_run` / `status` から PR ごと・最新コミット（`head_sha`）ごとの CI 状態を自動記録します。
  - 新しいコミットが push（`synchronize`）されると新 `head_sha` に切り替わり、未報告の必須チェックは即座に **`NOT_RUN`（未実施）** として区別されます。
  - `peanuts-bot-github-pr status -c github-pr.toml [--only not_run] [--json]` でいつでも一覧確認できます。
  - リポジトリ glob（`owner/repo`, `owner/*`）、ベース/ヘッドブランチ、ラベル、Draft 除外、著者/送信者フィルタ（Bot 無限ループ防止）に対応。
- **汎用ハンドラ実行 ＋ Output Sinks (`bots.cron` 互換思想)**:
  - ルールごとに任意コマンド / AI CLI (`claude`, `codex`, `agy` 等) を実行（PR メタデータを環境変数 `GITHUB_PR_*`・プレースホルダ `{pr_url}` 等・stdin JSON で受け渡し）。
  - `command` を省略すれば、マッチした PR イベントをそのまま Output Sinks（`command` stdin JSON / `webhook` / `jsonl`）へ流す純粋イベントルーターとして動作。
- **運用ガード**:
  - `X-GitHub-Delivery` による重複配送排除（LRU キャッシュ）
  - PR 単位の並行制御（`per_pr_queue` / `per_pr_skip` / `allow`）
  - Webhook は即時 `202 Accepted` を返して非同期実行（GitHub の 10 秒タイムアウト回避）
  - `SIGINT` / `SIGTERM` で実行中ハンドラの完了を待つ graceful shutdown

## クイックスタート

```bash
# 1. スターター設定を作成
uv run peanuts-bot-github-pr init -o github-pr.toml

# 2. 設定の検証とルール一覧表示
uv run peanuts-bot-github-pr validate -c github-pr.toml
uv run peanuts-bot-github-pr list -c github-pr.toml

# 3. ローカルで Webhook ペイロードをリプレイしてテスト
uv run peanuts-bot-github-pr replay -c github-pr.toml --event pull_request --payload pr.json --no-outputs

# 4. 常駐起動（Ctrl-C / SIGTERM で安全終了）
uv run peanuts-bot-github-pr run -c github-pr.toml
```

外部依存がないため、システム標準の Python だけでも直接起動できます：

```bash
PYTHONPATH=src python3 -m bots.github_pr run -c src/bots/github_pr/github-pr.example.toml
```

環境変数 `GITHUB_PR_BOT_CONFIG` を設定しておけば `-c` を省略できます。

## GitHub との接続方法

### パターン A: ローカル PC でポート開放なし（`smee.io` SSE リレー）

1. https://smee.io/new で専用チャネル URL（例: `https://smee.io/xxxxxx`）を取得します。
2. 監視したい GitHub リポジトリの **Settings → Webhooks → Add webhook** で：
   - **Payload URL**: 取得した `https://smee.io/xxxxxx`
   - **Content type**: `application/json`
   - **Events**: `Pull requests`, `Pull request reviews`, `Pull request review comments`, `Issue comments`, `Check runs` 等を選択
3. `github-pr.toml` で `[server].enabled = false`、`[relay].enabled = true`、`url = "${SMEE_URL}"` を設定して起動：

```bash
export SMEE_URL="https://smee.io/xxxxxx"
uv run peanuts-bot-github-pr run -c github-pr.toml
```

> **補足 (`smee.io` の署名検証)**: `smee.io` は受信した JSON ボディをパースして再シリアライズするため、元の生バイト列が失われます。デフォルトの `verify_signature = "if_raw"` は生バイト列を含むリレーでは `X-Hub-Signature-256` を厳格検証し、`smee.io` のようなパース済み JSON フレームでは警告を出して受理します。厳格な HMAC 検証が必須の場合はパターン B または C を使ってください。

### パターン B: ローカル PC で `gh webhook forward` を使う（HMAC 検証あり）

GitHub CLI が入っていれば、ポート開放なしで内蔵 HTTP Webhook サーバーへ転送できます：

```bash
export GITHUB_WEBHOOK_SECRET="your-secret"
# ターミナル 1: bot 起動
uv run peanuts-bot-github-pr run -c github-pr.toml
# ターミナル 2: GitHub CLI で Webhook をローカル転送
gh webhook forward --repo=owner/repo --events=pull_request,pull_request_review,issue_comment --secret="$GITHUB_WEBHOOK_SECRET" --url=http://127.0.0.1:8787/webhook
```

### パターン C: 公開サーバー / Tailscale Funnel / Cloudflare Tunnel で直接受信

`[server]` で `secret = "${GITHUB_WEBHOOK_SECRET}"` を設定し、公開 URL（例: `https://example.com/webhook`）を GitHub Webhook の Payload URL に登録します。

## ハンドラコマンドへ渡されるコンテキスト

`[[rules]]` に `command` を設定すると、以下の 3 経路で PR 情報を受け取れます：

1. **標準入力（stdin）**: `pass_event_stdin = true`（デフォルト）のとき、正規化済み PR イベント JSON が 1 行で渡されます。
2. **環境変数**: `GITHUB_PR_RULE_NAME`, `GITHUB_PR_DELIVERY_ID`, `GITHUB_PR_SOURCE`, `GITHUB_PR_EVENT`, `GITHUB_PR_ACTION`, `GITHUB_PR_REPO`, `GITHUB_PR_NUMBER`, `GITHUB_PR_TITLE`, `GITHUB_PR_URL`, `GITHUB_PR_STATE`, `GITHUB_PR_DRAFT`, `GITHUB_PR_MERGED`, `GITHUB_PR_AUTHOR`, `GITHUB_PR_SENDER`, `GITHUB_PR_BASE_BRANCH`, `GITHUB_PR_HEAD_BRANCH`, `GITHUB_PR_HEAD_SHA`, `GITHUB_PR_LABELS`, `GITHUB_PR_REVIEW_STATE`, `GITHUB_PR_CHECK_NAME`, `GITHUB_PR_CHECK_STATUS`, `GITHUB_PR_CHECK_CONCLUSION`, `GITHUB_PR_COMMENT_URL`
3. **プレースホルダ置換**: `{rule_name}`, `{delivery_id}`, `{source}`, `{github_event}`, `{action}`, `{repo}`, `{repository}`, `{pr_number}`, `{pr_title}`, `{pr_url}`, `{pr_state}`, `{pr_author}`, `{sender}`, `{base_branch}`, `{head_branch}`, `{head_sha}`, `{labels}`, `{review_state}`, `{check_name}`, `{check_status}`, `{check_conclusion}`, `{comment_url}`

> **セキュリティガード（シェルインジェクション防止＆許可リスト）**:
> - **シェルインジェクション防止**: シェル文字列形式（`command = "..."`）に `{pr_title}` などのイベントプレースホルダを含めると **設定検証時および実行時に機械的に拒否**されます。プレースホルダを使う場合は必ず **配列指定（`command = ["cmd", "{pr_title}"]`、シェル非経由で直接 exec）** を使うか、シェル文字列なら **`"$GITHUB_PR_TITLE"` 環境変数 / stdin JSON** から読んでください。
> - **許可リスト（Allowlist）**: トップレベル（全ルール共通）または `[[rules]]` 個別に `allowed_authors` / `allowed_senders`（またはルール側 `authors` / `senders`）、`allowed_author_associations`（`OWNER` / `MEMBER` / `COLLABORATOR` 等）、`ignore_forks = true`（外部フォークからの PR を拒否）を設定できます。特に公開リポジトリでは、自分の PR へ他人がコメントを付けられるため **`allowed_senders` / `senders`** の併用を推奨します。

## 共通イベント JSON スキーマ（Output Sinks）

```json
{
  "schema_version": 1,
  "event": "github.pr.handled",
  "rule_name": "pr-lifecycle",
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
  "repository": "Kololu777/peanuts",
  "pr_number": 42,
  "pr_title": "Add subscriber PR bot",
  "pr_url": "https://github.com/Kololu777/peanuts/pull/42",
  "pr_state": "open",
  "pr_draft": false,
  "pr_merged": false,
  "pr_author": "Kololu777",
  "sender": "Kololu777",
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
