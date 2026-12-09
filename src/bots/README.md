# Bots ガイド (`src/bots`)

`src/bots/` は、常駐して外部トリガー（時刻・GitHub Webhook 等）を待ち受け、任意のコマンド・AI CLI（`claude` / `codex` / `agy`）・通知先へ連携する **独立マイクロサービス型 Bot 群** です。

- **設定ファイル 1 つで開始**: TOML ファイルを作成し、コマンドを 1 本起動するだけで動作します。
- **依存ゼロ**: Python 3.11+ の標準ライブラリのみで動作し、`peanuts1` や他の Bot へ依存しません。
- システム全体の設計方針・依存境界は [全体設計 (System Architecture)](../../docs/overview-architecture.md) を参照してください。

---

## 提供中の Bot

| Bot | CLI コマンド | 役割 | ガイド | 設計書 |
| --- | --- | --- | --- | --- |
| **Cron Bot** | `peanuts-bot-cron` | cron 式で定期的にコマンド / AI CLI を実行（ジョブ別 `MEMORY.md` 永続化付き） | [Cron Bot ガイド](cron/README.md) | [Cron Bot 設計書](../../docs/bots-cron-architecture.md) |
| **GitHub PR Bot** | `peanuts-bot-github-pr` | GitHub の PR・レビュー・コメント・CI チェックを非ポーリングでリアルタイム監視＆自動反応 | [GitHub PR Bot ガイド](github_pr/README.md) | [GitHub PR Bot 設計書](../../docs/bots-github-pr-architecture.md) |
| **PGit Bot** | `pgit` / `peanuts-git` | 呼び出し元 Agent を記憶する `git push` ラッパー＋裏で CI・CodeRabbit/Codex レビュー監視・PR 作成・修正を行うオンデマンド Sub-Agent | [PGit Bot ガイド](pgit/README.md) | [PGit Bot 設計書](../../docs/bots-pgit-architecture.md) |
| **RSS Bot** | `prss` / `peanuts-bot-rss` | ローカル stdlib RSS/Atom/JSON Feed コア＋非 RSS サイト巡回を Claude Cloud / Codex Cloud（専用 GitHub PR）へ委譲するステートフル CLI（`bots/cron` 連携対応） | [RSS Bot ガイド](rss/README.md) | [RSS Bot 設計書](../../docs/bots-rss-architecture.md) |

---

## 共通の使いかた（5 ステップ）

すべての Bot は一貫した CLI フロー（`init` → `validate` → `list` → 単発テスト → `run`）を備えています。

1. **設定ひな形を生成 (`init`)**: `~/.config/peanuts/<bot>.toml` など任意のパスへ生成します。
2. **設定を検証 (`validate` / `list`)**: 未知キーや書式ミスを事前に検出します。
3. **単発で動作テスト (`run-once` / `replay`)**: `--no-outputs` を付けると外部通知を飛ばさずに動作確認できます。
4. **常駐起動 (`run`)**: フォアグラウンドで常駐します（`Ctrl-C` / `SIGTERM` で実行中タスクを待って安全終了）。常時稼働させたい場合は `systemd --user` や `launchd` 等から起動してください。
5. **環境変数で `-c` を省略**: `CRON_BOT_CONFIG` や `GITHUB_PR_BOT_CONFIG` を設定しておけば毎回の `-c` 指定は不要です。

> **依存パッケージを入れずに試す場合**:
> `PYTHONPATH=src python3 -m bots.cron --help` や `PYTHONPATH=src python3 -m bots.github_pr --help` のように、システムの Python 3.11+ から直接実行できます。

---

## 共通の出力連携（Output Sinks）

`cron` と `github_pr` はどちらも同じ 3 種類の出力先（`[[outputs]]` / 個別 `outputs`）と発火条件 `when = "always" | "on_success" | "on_failure"` に対応しています。

| `type` | 必須キー | 動作 | 主な用途 |
| --- | --- | --- | --- |
| `webhook` | `url` | イベント JSON を HTTP POST（`url` / `headers` で `${ENV_VAR}` 展開、カスタム `[outputs.payload]` 対応） | Slack / Discord / 任意 HTTP 通知 |
| `jsonl` | `path` | 完了イベント JSON を 1 行ずつ追記 | 監査ログ・Outbox 記録 |
| `command` | `command` | 完了イベント JSON を **標準入力（stdin）** へ流して別コマンドを実行 | 別 Bot・通知 CLI・デスクトップ UI 等への疎結合パイプ連携 |

### シークレット管理のルール

Slack Webhook URL や GitHub Webhook Secret などの機密情報は TOML ファイルに直接書かず、`${SLACK_WEBHOOK_URL}` のように環境変数参照を使ってください。実行時に環境変数から展開されます。
