# Peanuts Bots (`src/bots`)

`src/peanuts1` / `src/peanuts2` のような親-子オーケストレーション（dots ライク）とは独立した、**マイクロサービス型の単機能 bot** を配置するディレクトリです。

## 設計原則

1. **完全独立（依存なし）**
   - 各 bot は `src/bots/<bot_name>/` に完結します。
   - `peanuts1` / `peanuts2` に依存しません。
   - 他の `bots.<other>` にも依存しません（共通ライブラリによる暗黙結合を作らない）。
   - Python 標準ライブラリのみで動作することを基本とします。
2. **単一プロセスでそのまま起動可能**
   - `python -m bots.<bot_name>` または対応する CLI スクリプト（`peanuts-bot-<bot_name>`）で単独起動できます。
   - 外部ライブラリが不要なため、このリポジトリの `src` にパスを通すだけで標準の `python3`（3.11+）から直接動かせます。

## 提供中の Bot

| Bot | パス | 設計書 | 説明 |
| --- | --- | --- | --- |
| `cron` | [src/bots/cron](cron/README.md) | [docs/bots-cron-architecture.md](../../docs/bots-cron-architecture.md) | TOML 設定でコマンドや AI CLI を cron 式で定期実行するスケジューラ bot |
| `github_pr` | [src/bots/github_pr](github_pr/README.md) | [docs/bots-github-pr-architecture.md](../../docs/bots-github-pr-architecture.md) | Webhook 受信＆SSE リレー (`smee.io`) 両対応のサブスクライバー型 GitHub PR 監視 bot |
