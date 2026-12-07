# Cron Bot ガイド (`peanuts-bot-cron`)

**Cron Bot**（`bots.cron`）は、Python 3.11+ 標準ライブラリのみで動作する独立マイクロサービス型の定期実行スケジューラです。OS の `crond` を使わず単一プロセスで管理でき、通常のシェルコマンドから AI エージェント CLI（`claude` / `codex` / `agy`）の定期巡回まで幅広く扱えます。

内部構造・スケジューリングアルゴリズム・セキュリティ設計は [Cron Bot 設計書](../../../docs/bots-cron-architecture.md) を参照してください。

---

## 主な機能

- **標準 5 フィールド cron 式＋マクロ対応**:
  - `minute hour day-of-month month day-of-week`（`*`, `*/n`, `a-b`, `a-b/n`, `a,b,c`, 月名 `JAN`-`DEC`, 曜日名 `SUN`-`SAT`, `0`/`7`=日曜）
  - マクロ: `@yearly`, `@annually`, `@monthly`, `@weekly`, `@daily`, `@midnight`, `@hourly`
- **ジョブごとの永続メモリ＆実行ログ (`memory_dir`)**:
  - AI CLI を毎回フレッシュなセッションで起動しつつ、ジョブ専用の `MEMORY.md` を介して前回までの文脈を引き継げます。
  - `memory/<job-name>/MEMORY.md` を手動で削除してもエラーにならず、次回実行時に自動で再作成されます（記憶リセット）。
- **柔軟なコマンド指定**:
  - 配列形式 `command = ["cmd", "arg1"]`（シェル非経由で直接 `exec`・推奨）
  - 文字列形式 `command = "cmd1 && cmd2"`（シェル経由で実行）
- **運用ガード**: タイムゾーン（全体・ジョブ別）、タイムアウト強制終了、重複実行制御（`overlap = "skip" | "allow"`）、`SIGINT` / `SIGTERM` による Graceful Shutdown。

---

## クイックスタート

```bash
# 1. スターター設定を作成
peanuts-bot-cron init -o ~/.config/peanuts/cron.toml

# 2. 設定の検証と次回実行時刻の一覧確認
peanuts-bot-cron validate -c ~/.config/peanuts/cron.toml
peanuts-bot-cron list -c ~/.config/peanuts/cron.toml

# 3. 特定ジョブを今すぐ 1 回テスト実行（通知を飛ばさずに確認する場合は --no-outputs）
peanuts-bot-cron run-once -c ~/.config/peanuts/cron.toml heartbeat --no-outputs

# 4. 常駐起動（Ctrl-C または SIGTERM で実行中ジョブを待って終了）
peanuts-bot-cron run -c ~/.config/peanuts/cron.toml
```

- 環境変数 `CRON_BOT_CONFIG=~/.config/peanuts/cron.toml` を設定すると `-c` を省略できます。
- 依存ゼロのため、`PYTHONPATH=src python3 -m bots.cron run -c cron.toml` でもそのまま実行できます。

### メモリのメンテナンス

```bash
# 設定から削除したジョブの不要ディレクトリを確認・削除
peanuts-bot-cron clean -c ~/.config/peanuts/cron.toml --dry-run
peanuts-bot-cron clean -c ~/.config/peanuts/cron.toml

# 特定ジョブのメモリとログだけリセット
peanuts-bot-cron clean -c ~/.config/peanuts/cron.toml --job heartbeat
```

---

## ジョブ別メモリとプレースホルダ

`memory_dir` を設定すると、以下のレイアウトで自動管理されます：

```text
memory/
└── <job-name>/
    ├── MEMORY.md                  # エージェントが読み書きする永続メモリ（人間が編集しても OK）
    ├── latest.md                  # 直近の実行結果（stdout / stderr / 終了コード / 所要時間）
    └── runs/
        └── 2026-12-04T09-00-00.md # 各回の実行履歴（max_run_logs で自動ローテーション）
```

各ジョブの実行時には、コマンド内プレースホルダと環境変数の両方でこれらのパスを受け取れます：

| プレースホルダ | 環境変数 | 内容 |
| --- | --- | --- |
| `{job_name}` | `CRON_BOT_JOB_NAME` | ジョブ名 |
| `{memory_dir}` | `CRON_BOT_MEMORY_DIR` | `memory/<job-name>` のパス |
| `{memory_file}` | `CRON_BOT_MEMORY_FILE` | `memory/<job-name>/MEMORY.md` のパス |
| `{latest_file}` | `CRON_BOT_LATEST_FILE` | `memory/<job-name>/latest.md` のパス |
| `{runs_dir}` | `CRON_BOT_RUNS_DIR` | `memory/<job-name>/runs` のパス |

---

## 設定例（AI 定期巡回 ＋ Output Sinks）

```toml
timezone = "Asia/Tokyo"
tick_seconds = 1.0
log_level = "INFO"
memory_dir = "./memory"
max_run_logs = 30
clean_orphan_memory = false

# 全体デフォルト出力 1: 失敗時だけ Slack Incoming Webhook へ通知
[[outputs]]
name = "slack-alerts"
type = "webhook"
url = "${SLACK_WEBHOOK_URL}"
when = "on_failure"
[outputs.payload]
text = "[{status}] {job_name} (rc={returncode})\n{stdout}\n{stderr}"

# 全体デフォルト出力 2: 全実行結果を監査 JSONL へ記録
[[outputs]]
name = "audit-jsonl"
type = "jsonl"
path = "./outbox/events.jsonl"
when = "always"

# ジョブ 1: 毎朝 9 時に AI CLI で昨日の変更を要約（MEMORY.md を更新）
[[jobs]]
name = "daily-git-summary"
schedule = "0 9 * * 1-5"
command = [
  "claude", "-p",
  "Read {memory_file} for context, summarize yesterday's git commits in 3 bullets, and update {memory_file}."
]
cwd = "/path/to/your/repo"
timeout_seconds = 300
overlap = "skip"

# ジョブ 2: 夜間テストを実行し、失敗時だけ任意の外部コマンドへ stdin JSON で連携
[[jobs]]
name = "nightly-tests"
schedule = "0 3 * * *"
command = ["uv", "run", "pytest"]
cwd = "/path/to/your/repo"
timeout_seconds = 600

[[jobs.outputs]]
name = "custom-notifier"
type = "command"
command = ["my-notifier-cli", "ingest"]
when = "on_failure"
```

ジョブ側で `inherit_outputs = false` を指定すると、そのジョブだけ全体デフォルトの `[[outputs]]` を無効化できます。

---

## 完了イベント JSON スキーマ

`command` Sink の標準入力・`jsonl` Sink・`webhook` Sink（`payload` 省略時）に送られる標準 JSON 形式（`schema_version: 1`）：

```json
{
  "schema_version": 1,
  "event": "cron.job.completed",
  "job_name": "nightly-tests",
  "status": "ok",
  "succeeded": true,
  "returncode": 0,
  "timed_out": false,
  "error": null,
  "scheduled_for": "2026-12-04T03:00:00+09:00",
  "started_at": "2026-12-04T03:00:00.010+09:00",
  "finished_at": "2026-12-04T03:00:03.210+09:00",
  "duration_seconds": 3.2,
  "stdout": "...",
  "stderr": "...",
  "run_log_path": "/path/to/memory/nightly-tests/runs/2026-12-04T03-00-00.md"
}
```

---

## 設定リファレンス（TOML）

| キー | 場所 | 型 | デフォルト | 説明 |
| --- | --- | --- | --- | --- |
| `timezone` | top / job | `str` | `"local"` | IANA タイムゾーン名（例: `"Asia/Tokyo"`, `"UTC"`）または `"local"` |
| `tick_seconds` | top | `float` | `1.0` | スケジューラ確認間隔の上限秒数 |
| `log_level` | top | `str` | `"INFO"` | `DEBUG` / `INFO` / `WARNING` / `ERROR` / `CRITICAL` |
| `memory_dir` | top | `str` | なし | ジョブメモリ・実行ログの保存先（相対パスは設定ファイル基準） |
| `max_run_logs` | top | `int` | `30` | `runs/` に残す最大ログ件数（`0` で無制限） |
| `clean_orphan_memory` | top | `bool` | `false` | `true` のとき `run` 起動時に設定外の `memory/<job>/` を自動削除 |
| `name` | `[[jobs]]` | `str` | 必須 | ジョブの一意な名前（`[A-Za-z0-9][A-Za-z0-9._-]*`） |
| `schedule` | `[[jobs]]` | `str` | 必須 | 5 フィールド cron 式または `@macro` |
| `command` | `[[jobs]]` | `str \| list[str]` | 必須 | 実行コマンド（配列は直接 `exec`、文字列はシェル実行） |
| `enabled` | `[[jobs]]` | `bool` | `true` | `false` で一時無効化 |
| `cwd` | `[[jobs]]` | `str` | なし | 作業ディレクトリ（相対パスは設定ファイル基準） |
| `env` | `[jobs.env]` | `dict[str, str]` | `{}` | 追加・上書きする環境変数 |
| `timeout_seconds` | `[[jobs]]` | `float` | なし | 実行タイムアウト秒数（超過時は `SIGTERM` → 猶予 5 秒 → `SIGKILL`） |
| `overlap` | `[[jobs]]` | `"skip" \| "allow"` | `"skip"` | 前回実行が未完了のときの挙動 |
| `inherit_outputs` | `[[jobs]]` | `bool` | `true` | 全体デフォルトの `[[outputs]]` を引き継ぐか |
