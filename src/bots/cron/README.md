# `bots.cron` — Standalone Cron Scheduler Bot

`src/peanuts1` / `src/peanuts2` や外部パッケージに一切依存せず、**Python 標準ライブラリのみ**で動作するマイクロサービス型の cron スケジューラ bot です。

アーキテクチャ・フロー図・Quickshell Inbox 連携の詳細設計は [docs/bots-cron-architecture.md](../../../docs/bots-cron-architecture.md) を参照してください。

## 特徴

- **依存ゼロ**: Python 3.11+ の標準ライブラリのみ（`tomllib`, `asyncio`, `zoneinfo`, `argparse` 等）
- **標準 5 フィールド cron 式 + マクロ対応**:
  - `minute hour day-of-month month day-of-week`
  - `*`, `*/n`, `a-b`, `a-b/n`, `a,b,c`, 月名 (`JAN`-`DEC`), 曜日名 (`SUN`-`SAT`, `0`/`7`=日曜)
  - マクロ: `@yearly`, `@annually`, `@monthly`, `@weekly`, `@daily`, `@midnight`, `@hourly`
- **汎用コマンド実行**:
  - `command = ["cmd", "arg1", ...]`（配列指定: シェルを介さず直接 exec）
  - `command = "cmd1 && cmd2"`（文字列指定: シェル経由で実行）
  - `claude` / `codex` / `agy` などの CLI もそのまま定期実行可能
- **ジョブごとの永続メモリ＆実行ログ (`memory_dir`)**:
  ```text
  memory/
    <job-name>/
      MEMORY.md                    # Agent が読み書きする永続メモリ（人間も直接編集OK）
      latest.md                    # 直近の実行結果（自動保存）
      runs/
        2026-12-04T09-00-00.md     # 各回の実行ログ（max_run_logs で自動ローテーション）
  ```
  - `memory/<job-name>` や `MEMORY.md` を手動で消してもエラーにはならず、次回実行時にまっさらな状態から自動で再作成されます（「前の記憶をリセットする」正常動作）。
  - 設定から消したジョブの不要ディレクトリは `peanuts-bot-cron clean`（または `clean_orphan_memory = true`）でクリーンアップできます。
- **運用機能**: タイムゾーン（全体 / ジョブ別）、タイムアウト、重複実行防止（`overlap = "skip" | "allow"`）、`SIGINT`/`SIGTERM` による graceful shutdown

## クイックスタート

```bash
# 1. スターター設定を作成
uv run peanuts-bot-cron init -o cron.toml

# 2. 設定の検証と次回実行時刻の確認
uv run peanuts-bot-cron validate -c cron.toml
uv run peanuts-bot-cron list -c cron.toml

# 3. 特定ジョブを今すぐ 1 回テスト実行
uv run peanuts-bot-cron run-once -c cron.toml heartbeat

# 4. 設定から消したジョブの memory をクリーンアップ（--dry-run で事前確認可）
uv run peanuts-bot-cron clean -c cron.toml --dry-run
uv run peanuts-bot-cron clean -c cron.toml

# 特定ジョブの memory だけリセットしたいとき
uv run peanuts-bot-cron clean -c cron.toml --job heartbeat

# 5. 常駐起動（Ctrl-C または SIGTERM で安全終了）
uv run peanuts-bot-cron run -c cron.toml
```

外部依存がないため、システム標準の Python だけでも直接起動できます：

```bash
PYTHONPATH=src python3 -m bots.cron run -c src/bots/cron/cron.example.toml
```

環境変数 `CRON_BOT_CONFIG` を設定しておけば `-c` オプションを省略できます。

## メモリ連携（環境変数＆プレースホルダ）

`memory_dir` を設定すると、各ジョブ実行時に以下の環境変数とコマンド内プレースホルダが使えます：

| プレースホルダ | 環境変数 | 内容 |
| --- | --- | --- |
| `{job_name}` | `CRON_BOT_JOB_NAME` | ジョブ名 |
| `{memory_dir}` | `CRON_BOT_MEMORY_DIR` | `memory/<job-name>` のパス |
| `{memory_file}` | `CRON_BOT_MEMORY_FILE` | `memory/<job-name>/MEMORY.md` のパス |
| `{latest_file}` | `CRON_BOT_LATEST_FILE` | `memory/<job-name>/latest.md` のパス |
| `{runs_dir}` | `CRON_BOT_RUNS_DIR` | `memory/<job-name>/runs` のパス |

## 出力先（Output Sinks: Slack / Linear / 別 Bot 連携）

ジョブの完了結果を **全体デフォルト（`[[outputs]]`）** または **ジョブ別（`[[jobs.outputs]]`）** で外部へ吐き出せます（デフォルトでは両方が適用され、ジョブ側で `inherit_outputs = false` にすると全体デフォルトを無効化できます）。

3 種類の Sink を Python 標準ライブラリのみで提供しています：

| `type` | 必須キー | 動作 | 主な用途 |
| --- | --- | --- | --- |
| `command` | `command` | 完了イベント JSON を **標準入力（stdin）** に流して別コマンドを実行 | 将来の `bots/slack`・`bots/linear` 等マイクロサービス bot とのパイプ連携 |
| `webhook` | `url` | HTTP POST（JSON）。`url` / `headers` で `${ENV_VAR}` 展開可。`[*.payload]` で独自 JSON 形式に整形可 | Slack Incoming Webhook / Discord / Linear GraphQL / 任意 Webhook |
| `jsonl` | `path` | 完了イベント JSON を 1 行ずつ追記 | 監査ログ・Outbox 監視 |

すべての Sink で `when = "always" | "on_success" | "on_failure"`（デフォルト `"always"`）を指定できます。

### 設定例（Slack Webhook ＋ 将来の Linear Bot パイプ）

```toml
# 全実行を Quickshell の Peanuts Cron Inbox UI へ配送（dotfiles 連携）
[[outputs]]
name = "quickshell-inbox"
type = "command"
command = ["peanuts-cron", "ingest"]
when = "always"

# 全ジョブの失敗を Slack Incoming Webhook に通知
[[outputs]]
name = "slack-alerts"
type = "webhook"
url = "${SLACK_WEBHOOK_URL}"
when = "on_failure"
[outputs.payload]
text = "[{status}] {job_name} (rc={returncode})\n{stdout}\n{stderr}"

# 全実行を JSONL に記録
[[outputs]]
name = "audit-jsonl"
type = "jsonl"
path = "./outbox/events.jsonl"
when = "always"

[[jobs]]
name = "peanuts-test-triage"
schedule = "0 3 * * *"
command = ["uv", "run", "pytest"]

# このジョブが落ちたときだけ別 bot（例: Linear 起票 bot）へ stdin JSON で渡す
[[jobs.outputs]]
name = "linear-issue"
type = "command"
command = ["peanuts-bot-linear", "from-cron"]
when = "on_failure"
```

### 共通イベント JSON スキーマ（`command` の stdin / `jsonl` / `webhook` デフォルト本文）

```json
{
  "schema_version": 1,
  "event": "cron.job.completed",
  "job_name": "peanuts-test-triage",
  "status": "ok",
  "succeeded": true,
  "returncode": 0,
  "timed_out": false,
  "error": null,
  "scheduled_for": "2026-12-04T09:00:00+09:00",
  "started_at": "2026-12-04T09:00:00.010+09:00",
  "finished_at": "2026-12-04T09:00:03.210+09:00",
  "duration_seconds": 3.2,
  "stdout": "...",
  "stderr": "...",
  "run_log_path": "/path/to/memory/peanuts-test-triage/runs/2026-12-04T09-00-00.md"
}
```

ローカルで通知を飛ばさずにジョブ単体テストしたい場合は `--no-outputs` を付けられます：

```bash
uv run peanuts-bot-cron run-once -c cron.toml peanuts-test-triage --no-outputs
```

## 設定リファレンス（TOML）

| キー | 場所 | 型 | デフォルト | 説明 |
| --- | --- | --- | --- | --- |
| `timezone` | top / job | `str` | `"local"` | IANA タイムゾーン名（例: `"Asia/Tokyo"`, `"UTC"`）または `"local"` |
| `tick_seconds` | top | `float` | `1.0` | スケジューラ確認間隔の上限秒数 |
| `log_level` | top | `str` | `"INFO"` | `DEBUG` / `INFO` / `WARNING` / `ERROR` / `CRITICAL` |
| `memory_dir` | top | `str` | なし | ジョブメモリ・実行ログの保存先ディレクトリ（相対パスは設定ファイル基準） |
| `max_run_logs` | top | `int` | `30` | `runs/` に残す最大ログ件数（`0` でローテーション無効） |
| `clean_orphan_memory` | top | `bool` | `false` | `true` のとき `run` 起動時に設定外の `memory/<job>/` を自動削除 |
| `name` | `[[jobs]]` | `str` | 必須 | ジョブの一意な名前（`[A-Za-z0-9][A-Za-z0-9._-]*`） |
| `schedule` | `[[jobs]]` | `str` | 必須 | 5 フィールド cron 式または `@macro` |
| `command` | `[[jobs]]` | `str \| list[str]` | 必須 | 実行するコマンド（文字列ならシェル実行、配列なら直接 exec） |
| `enabled` | `[[jobs]]` | `bool` | `true` | `false` で一時無効化 |
| `cwd` | `[[jobs]]` | `str` | なし | 作業ディレクトリ（相対パスは設定ファイルのディレクトリ基準） |
| `env` | `[jobs.env]` | `dict[str, str]` | `{}` | 追加・上書きする環境変数 |
| `timeout_seconds` | `[[jobs]]` | `float` | なし | 実行タイムアウト秒数（超過時は `SIGTERM` → `SIGKILL`） |
| `overlap` | `[[jobs]]` | `"skip" \| "allow"` | `"skip"` | 前回実行が未完了のときの挙動 |
