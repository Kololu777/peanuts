# RSS Bot ガイド (`prss` / `peanuts-bot-rss`)

**RSS Bot**（`bots.rss`）は、Python 3.11+ 標準ライブラリのみで動作する **ローカル RSS/Atom/JSON Feed コア ＋ Claude Cloud / Codex Cloud サイト巡回連携 CLI** です。

- **安全なローカル Core**: RSS 2.0 / RSS 1.0 / Atom 1.0 / JSON Feed 1.1 を Python 標準ライブラリのみで取得・パースし、SSRF 防御・ETag 差分取得・SQLite 重複排除を行います。
- **危険なサイト巡回はクラウド隔離へ委譲**: RSS がないサイトやテーマ巡回（ブラウザ／Computer Use を伴う外部巡回）はローカル PC で実行せず、**Claude Cloud** や **Codex Cloud** へ委譲します。専用 GitHub リポジトリに開かれた PR（JSON Feed ファイル）や `codex cloud diff` からデータだけを取り込み、ローカルへのパッチ適用やコード実行は一切行いません。
- **`bots/cron` と疎結合連携**: 常駐スケジューラを重複実装せず、[Cron Bot](../cron/README.md)（`peanuts-bot-cron`）から定期実行するワンショット CLI として設計されています。

内部アーキテクチャ・セキュリティ境界・データ契約の詳細は [RSS Bot 設計書](../../../docs/bots-rss-architecture.md) を参照してください。

---

## クイックスタート

### 1. 設定ファイルの生成と検証

```bash
# スターター設定を ~/.config/peanuts/rss.toml へ生成
prss init

# 設定ファイルを検証
prss validate
```

環境変数 `RSS_BOT_CONFIG` を設定すると毎回の `-c` 指定を省略できます。完全な設定例は [rss.example.toml](rss.example.toml) を参照してください。

### 2. 初回シードと新着取得

```bash
# 初回は既存記事を既読登録のみ（通知爆弾を防止）
prss fetch --seed

# 2回目以降: 新着のみ取得・SQLite保存・Output Sinks 配信
prss fetch

# 通常 RSS だけ／特定タグだけ取得
prss fetch --kind feed
prss fetch --tag ai
```

### 3. 溜まった記事の閲覧・ダイジェスト

```bash
# 未読記事を Markdown で表示
prss items --unread

# 直近 24 時間の未読ダイジェストを出力して既読化
prss digest --unread --since 24h --mark-read

# JSON 出力（将来の薄い Skill や外部ツールからそのまま利用可能）
prss items --unread --format json
```

---

## Claude Cloud / Codex Cloud との連携（専用 GitHub PR 方式）

RSS を出していないお気に入りサイトやテーマの巡回は、**普段の開発リポジトリとは分けた専用 GitHub リポジトリ**（例: `your-user/my-rss-feeds`）を仲介に使う運用を推奨します。

### 手順 A: Claude Cloud（Cloud Scheduled Tasks / 旧 Routines）で巡回して PR を出す

1. `rss.toml` に `type = "cloud_watch"`・`provider = "claude_cloud"`・`github_repo = "your-user/my-rss-feeds"` を定義します。
2. クラウド側へ渡す厳格プロンプトを出力します：

   ```bash
   prss cloud prompt --source favorite-sites
   ```

3. 出力されたプロンプトを Claude Cloud（`claude.ai/code/routines`）に設定します。
   - **クラウド側 Cron 運用（`pull_only`）**: `trigger_url` を省略し、Claude Cloud 自身の定期実行で PR を作らせます。
   - **ローカル起動運用（`api_trigger`）**: `trigger_url = "${CLAUDE_ROUTINE_URL}"` と `auth_token = "${CLAUDE_ROUTINE_TOKEN}"` を設定し、`prss cloud dispatch` から API 起動します。
4. ローカルで PR から JSON Feed だけを安全に回収します：

   ```bash
   prss cloud collect
   ```

### 手順 B: OpenAI Codex Cloud（`codex cloud`）で巡回する

1. `rss.toml` に `provider = "codex_cloud"`・`env_id = "${CODEX_CLOUD_ENV_ID}"` を定義します。
   - `github_repo` を設定すると専用リポジトリの PR から回収します。
   - `github_repo` を省略すると `codex cloud diff <TASK_ID>` から **`output_file` の JSON テキストだけを安全に抽出** します（`codex cloud apply` は絶対に実行しません）。
2. ジョブ投入と回収：

   ```bash
   # 非同期タスク投入
   prss cloud dispatch --source codex-changelog-watch

   # 完了確認と JSON Feed 回収
   prss cloud collect --source codex-changelog-watch
   ```

---

## `peanuts-bot-cron` との連携

定期実行は [Cron Bot](../cron/README.md) に任せます。次のコマンドで `cron.toml` にそのまま貼れる `[[jobs]]` ブロックを出力できます：

```bash
prss cron-snippet
```

出力例：

```toml
[[jobs]]
name = "rss-feeds"
schedule = "*/30 * * * *"
command = ["peanuts-bot-rss", "-c", "/home/you/.config/peanuts/rss.toml", "fetch", "--kind", "feed"]
timeout_seconds = 120
overlap = "skip"

[[jobs]]
name = "rss-cloud-dispatch"
schedule = "0 8,18 * * *"
command = ["peanuts-bot-rss", "-c", "/home/you/.config/peanuts/rss.toml", "cloud", "dispatch"]
timeout_seconds = 180
overlap = "skip"

[[jobs]]
name = "rss-cloud-collect"
schedule = "*/15 * * * *"
command = ["peanuts-bot-rss", "-c", "/home/you/.config/peanuts/rss.toml", "cloud", "collect"]
timeout_seconds = 120
overlap = "skip"

[[jobs]]
name = "rss-morning-digest"
schedule = "0 9 * * *"
command = ["peanuts-bot-rss", "-c", "/home/you/.config/peanuts/rss.toml", "digest", "--unread", "--mark-read", "--format", "markdown"]
timeout_seconds = 60
overlap = "skip"
```

---

## OPML インポート / エクスポート

既存の RSS リーダー（Feedly / Inoreader / NetNewsWire 等）からの移行や書き出しにも対応しています。

```bash
# OPML から [[sources]] TOML スニペットを生成
prss opml import subscriptions.opml >> ~/.config/peanuts/rss.toml

# 登録中の通常フィードを OPML 2.0 として書き出し
prss opml export > export.opml
```

---

## Web Reader UI (`prss ui` — React / TypeScript)

ブラウザで記事一覧・未読管理・検索・クラウド巡回プロンプトのコピーができる軽量 3 ペイン UI を同梱しています（バックエンド API は Python 標準ライブラリ `http.server` 完結）。

```bash
# 初回のみフロントエンドをビルド
cd src/bots/rss/frontend
npm install
npm run build
cd -

# ローカル UI サーバーを起動 (http://127.0.0.1:8791/)
prss ui --open
```

- **キーボード操作**: `j` / `k`（上下移動）、`m`（既読/未読切替）、`o`（元記事を新規タブで開く）、`r`（再読込）
- **開発モード**: `prss ui` を起動した状態で `src/bots/rss/frontend` にて `npm run dev`（`http://127.0.0.1:5181/`、`/api/v1` は自動で `8791` へプロキシ）

---

## コマンド一覧

| コマンド | 説明 |
| --- | --- |
| `prss init [path] [--force]` | スターター `rss.toml` を生成 |
| `prss validate [-c path]` | TOML 設定の厳格検証（未知キー拒否） |
| `prss list [--json]` | ソース一覧・未読数・進行中クラウドタスク・直近状態を表示 |
| `prss fetch [--source ...] [--kind ...] [--tag ...] [--seed] [--dry-run] [--no-outputs] [--json]` | フィード取得＆準備完了済みクラウド巡回の回収（エイリアス: `run-once`） |
| `prss cloud dispatch [--source ...] [--dry-run]` | Claude Cloud / Codex Cloud へ巡回ジョブを投入 |
| `prss cloud collect [--source ...] [--seed] [--dry-run]` | 完了済みクラウドタスク・専用 GitHub PR から JSON Feed を安全回収 |
| `prss cloud prompt --source <name>` | クラウド側へ設定するセキュリティ強化済みプロンプトを出力 |
| `prss items / digest [--unread] [--since 24h] [--tag ...] [--query ...] [--mark-read] [--format markdown\|json]` | SQLite から記事一覧・ダイジェストを出力 |
| `prss mark-read [--source ...] [--all] [KEY ...]` | 既読化 |
| `prss opml import <file>` / `prss opml export` | OPML 2.0 インポート／エクスポート |
| `prss cron-snippet` | `peanuts-bot-cron` 用 `[[jobs]]` スニペット出力 |
| `prss ui [--host 127.0.0.1] [--port 8791] [--open]` | ローカル Web リーダー UI サーバーを起動 |
