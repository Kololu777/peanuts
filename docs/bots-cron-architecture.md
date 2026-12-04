# Peanuts Cron Bot Architecture Design

`src/bots/cron`（マイクロサービス型 cron スケジューラ bot）と、dotfiles 側 Quickshell Inbox（`peanuts-cron`）をはじめとする外部出力連携の設計書です。

---

## 1. コンセプトと立ち位置

Peanuts リポジトリ内で、`peanuts1`（dots ライクの親-子オーケストレーション）と `src/bots` は役割を明確に分けています。

| 系統 | パス | 役割 | 依存方針 |
| --- | --- | --- | --- |
| **対話オーケストレータ** | `src/peanuts1`, `src/peanuts2` | 人間が画面の前にいるときの並列開発・再帰委譲 | FastAPI / Textual / SQLite 等 |
| **マイクロサービス Bot 群** | `src/bots/<name>/` | 人間が席を離れている間や裏で淡々と動く単機能自動運転 | **完全独立（bot間・peanuts1/2・外部ライブラリすべて非依存、Python 標準ライブラリのみ）** |

### 設計原則
1. **依存ゼロ**: `src/bots/cron` は Python 3.11+ の標準ライブラリのみで構成し、AST 解析テスト（`tests/bots/cron/test_independence.py`）で外部・横断 import の混入を機械的に防止します。
2. **OS の `crond` に依存しない**: Python 自身の `asyncio` 常駐ループで動かします。プロセスを止めれば確実に全ジョブが止まる安全性を保ちつつ、常駐・再起動復帰が必要なときだけ `systemctl --user` で 1 プロセスとして管理します（`sudo` 不要）。
3. **疎結合な出力契約**: Slack や Linear の SDK を `bots/cron` に取り込まず、標準化された完了イベント JSON（`cron.job.completed`）を `command` / `webhook` / `jsonl` へ吐き出すことで、外部サービスや別 bot と自由に接続します。

---

## 2. 全体アーキテクチャ

```mermaid
flowchart LR
    CFG["cron.toml\n(宣言的設定)"] --> BOT

    subgraph BOT["src/bots/cron (Python stdlib のみ / 単一プロセス)"]
        LOADER["config.py\nTOML検証・パス解決"]
        SCHED["schedule.py\n5フィールド cron + @macro"]
        RUNNER["runner.py\nasyncio ループ / overlap / timeout"]
        MEM["memory.py\n永続メモリ・実行ログ管理"]
        OUT["outputs.py\nOutput Sinks (when フィルタ)"]

        LOADER --> RUNNER
        SCHED --> RUNNER
        RUNNER --> MEM
        RUNNER --> OUT
    end

    subgraph TARGETS["実行対象 (サブプロセス)"]
        CMD["通常コマンド\n(uv run pytest 等)"]
        AGENT["AI Agent CLI\n(claude / codex / agy)"]
    end

    subgraph STORAGE["ローカル永続記憶"]
        MEMFS["memory/<job-name>/\nMEMORY.md\nlatest.md\nruns/YYYY-MM-DDTHH-MM-SS.md"]
    end

    subgraph SINKS["出力先 (外部・別マイクロサービス)"]
        QS["Quickshell Inbox\npeanuts-cron ingest"]
        WH["HTTP Webhook\nSlack / Discord / Linear"]
        JL["JSONL Outbox\nevents.jsonl"]
        OTHER["将来の独立 Bot\npeanuts-bot-linear 等"]
    end

    RUNNER -->|"exec / shell\n+ CRON_BOT_* env"| CMD
    RUNNER -->|"exec / shell\n+ {memory_file}"| AGENT
    AGENT <-->|"読み書き"| MEMFS
    MEM -->|"自動作成・記録・ローテ"| MEMFS

    OUT -->|"type=command (stdin JSON)"| QS
    OUT -->|"type=webhook (HTTP POST)"| WH
    OUT -->|"type=jsonl (1行追記)"| JL
    OUT -->|"type=command (stdin JSON)"| OTHER
```

---

## 3. スケジューラと 1 ジョブ実行フロー

スケジューラは「毎分ポーリングして現在時刻とマッチ判定する」方式ではなく、**各有効ジョブの次回実行時刻（`next_runs[job.name]`）を事前計算して追跡する方式**を採っています。これにより、同一分での二重発火やわずかなスリープ遅延による取りこぼしを防いでいます。

```mermaid
sequenceDiagram
    autonumber
    participant Main as CLI / Signal Handler
    participant Bot as CronBot (runner.py)
    participant Mem as JobMemoryStore (memory.py)
    participant Sub as Subprocess (Command / Agent CLI)
    participant Out as Output Dispatcher (outputs.py)

    Main->>Bot: run_forever(stop_event)
    opt clean_orphan_memory = true
        Bot->>Mem: clean_orphans(active_job_names)
    end
    Bot->>Bot: 各有効ジョブの next_runs[name] = next_after(now)

    loop stop_event 未セットの間
        Bot->>Bot: now >= next_runs[name] を判定
        alt 発火時刻に到達
            Bot->>Bot: next_runs[name] = next_after(now) に更新
            alt overlap == "skip" かつ実行中タスクあり
                Bot->>Bot: warning ログを出してスキップ
            else 実行開始
                Bot->>Mem: prepare_job(job.name) (欠損時は新規作成)
                Bot->>Bot: 環境変数 CRON_BOT_* とプレースホルダを展開
                Bot->>Sub: create_subprocess_exec / shell
                alt timeout_seconds 以内に終了
                    Sub-->>Bot: stdout / stderr / returncode
                else タイムアウト超過
                    Bot->>Sub: terminate() -> 猶予5秒 -> kill()
                    Sub-->>Bot: timed_out = true
                end
                opt memory_dir 設定あり
                    Bot->>Mem: record_run() -> runs/<ts>.md & latest.md + ローテーション
                end
                opt 有効な outputs あり
                    Bot->>Out: dispatch_outputs(effective_outputs, result)
                    Out-->>Bot: OutputDeliveryResult[] (失敗しても本体は継続)
                end
            end
        end
        Bot->>Bot: min(tick_seconds, 最短の次回発火までの秒数) 待機
    end

    Main->>Bot: SIGINT / SIGTERM -> stop_event.set()
    Bot->>Bot: 実行中タスクの完了を待機 (Graceful Shutdown)
```

---

## 4. 内部モジュール構成

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Schedule** | [schedule.py](../src/bots/cron/schedule.py) | 5 フィールド cron 式（`*`, `*/n`, `a-b`, `a-b/n`, `a,b`, `JAN`-`DEC`, `SUN`-`SAT`, `0`/`7`=日曜）と `@hourly` 等のマクロをパース。Vixie cron 準拠の DOM/DOW OR 判定、`next_after()` による厳密未来の次回時刻計算（うるう年対応、最大 8 年探索）。 |
| **Config** | [config.py](../src/bots/cron/config.py) | `tomllib` による TOML 読込・厳格バリデーション。未知キー検出、ジョブ名の安全文字制限（`[A-Za-z0-9][A-Za-z0-9._-]*`）、タイムゾーン解決（`ZoneInfo` / `local`）、相対パスの設定ファイル基準解決。 |
| **Memory** | [memory.py](../src/bots/cron/memory.py) | `memory/<job-name>/{MEMORY.md, latest.md, runs/*.md}` の作成・追記・ローテーション・孤立ディレクトリ掃除・単一ジョブリセット。 |
| **Outputs** | [outputs.py](../src/bots/cron/outputs.py) | 完了イベント JSON 生成、`when` フィルタ判定、`command` / `webhook` / `jsonl` 配信、`${ENV_VAR}` 展開、構造化 `payload` の安全な再帰置換。 |
| **Runner** | [runner.py](../src/bots/cron/runner.py) | `asyncio` 常駐ループ、重複実行制御（`overlap = "skip" \| "allow"`）、サブプロセス起動・タイムアウト強制終了、graceful shutdown。 |
| **CLI** | [cli.py](../src/bots/cron/cli.py) / [__main__.py](../src/bots/cron/__main__.py) | `init` / `validate` / `list` / `run-once [--no-outputs]` / `clean [--dry-run] [--job]` / `run` サブコマンド。 |

---

## 5. 永続メモリとライフサイクル設計

AI Agent CLI を定期実行するとき、同じセッションへ `--resume` し続けるとコンテキストが肥大化・劣化しやすくなります。そのため `bots/cron` では **「毎回フレッシュなセッション ＋ ジョブ専用 `MEMORY.md` の読み書き」** を標準パターンとしています。

```text
cron.toml
memory/
  <job-name>/
    MEMORY.md                    # Agent が読み書きする永続メモリ（人間も直接編集可）
    latest.md                    # 直近の実行結果（stdout / stderr / rc / duration）
    runs/
      2026-12-04T09-00-00.md     # 実行履歴（max_run_logs で古い順に削除、0 で無制限）
```

### メモリ削除の 2 パターンと挙動

```mermaid
flowchart TD
    A["運用上の削除操作"] --> B["cron.toml からジョブを削除した"]
    A --> C["memory/<job-name> や MEMORY.md だけを手動削除した"]

    B --> B1["明示クリーン:\npeanuts-bot-cron clean -c cron.toml\n(--dry-run で事前確認可)"]
    B --> B2["起動時自動クリーン:\nclean_orphan_memory = true"]
    B1 --> B3["設定外の memory/<old-job>/ を削除\n(隠しディレクトリ・通常ファイルは保護)"]
    B2 --> B3

    C --> C1["正常ムーブ（記憶リセット）として扱う"]
    C1 --> C2["エラーにせず、次回ジョブ実行時に\nディレクトリと空の MEMORY.md を自動再生成"]
```

### ジョブへのパス受け渡し
`memory_dir` 設定時は、コマンド実行前に以下を自動注入します（配列コマンドでもシェルコマンドでも利用可能）：

| プレースホルダ | 環境変数 | 値 |
| --- | --- | --- |
| `{job_name}` | `CRON_BOT_JOB_NAME` | ジョブ名 |
| `{memory_dir}` | `CRON_BOT_MEMORY_DIR` | `memory/<job-name>` |
| `{memory_file}` | `CRON_BOT_MEMORY_FILE` | `memory/<job-name>/MEMORY.md` |
| `{latest_file}` | `CRON_BOT_LATEST_FILE` | `memory/<job-name>/latest.md` |
| `{runs_dir}` | `CRON_BOT_RUNS_DIR` | `memory/<job-name>/runs` |

※ プレースホルダ置換は上記 5 トークンの明示的な文字列置換のみ行うため、`awk '{print $1}'` や Python の辞書リテラル等に含まれる `{...}` を壊しません。

---

## 6. 出力先（Output Sinks）と Quickshell Inbox 連携

### 6.1 共通イベント JSON 契約
ジョブ完了時に生成される標準ペイロード（`schema_version: 1`）：

```json
{
  "schema_version": 1,
  "event": "cron.job.completed",
  "job_name": "peanuts-git-summary",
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
  "run_log_path": "/abs/path/to/memory/peanuts-git-summary/runs/2026-12-04T09-00-00.md"
}
```

### 6.2 Sink 種別と合成ルール
- **全体デフォルト (`[[outputs]]`) ＋ ジョブ別 (`[[jobs.outputs]]`)** が両方適用されます（特定ジョブで `inherit_outputs = false` にすると全体デフォルトを除外）。
- 各 Sink は `when = "always" | "on_success" | "on_failure"` で発火条件を絞れます。
- **`type = "command"`**: イベント JSON を `stdin` へ流して任意コマンド／別マイクロサービス bot を起動。
- **`type = "webhook"`**: HTTP POST（`urllib.request` を `asyncio.to_thread` で非同期実行）。`url` と `headers` は実行時に `${ENV_VAR}` を展開し、`[*.payload]` 指定時は文字列値のみトークン置換してから `json.dumps()` するためエスケープ崩れが起きません。
- **`type = "jsonl"`**: 1 行 JSON をファイル追記（Outbox / 監査ログ）。

### 6.3 Quickshell メール風 Inbox（dotfiles `apps/peanuts-cron`）との連携フロー

`peanuts` リポジトリと `dotfiles` リポジトリは互いにソース依存を持たず、**stdin JSON（`peanuts-cron ingest`）** だけで接続します。

```mermaid
sequenceDiagram
    autonumber
    participant Cron as peanuts-bot-cron\n(peanuts/src/bots/cron)
    participant Wrap as peanuts-cron wrapper\n(Home Manager)
    participant CLI as peanuts-cron.mjs\n(dotfiles/apps/peanuts-cron/cli)
    participant Store as $XDG_STATE_HOME/peanuts-cron\n/messages/*.json
    participant QS as Quickshell desktop-shell\n(PeanutsCronFeature)
    participant UI as SystemBar CRON Capsule\n& PeanutsCronPanel (2ペイン)

    Cron->>Wrap: spawn ["peanuts-cron", "ingest"]\nstdin: cron.job.completed JSON
    Wrap->>CLI: node peanuts-cron.mjs ingest
    CLI->>Store: atomic write msg-<ts>-<id>.json\n(read: false, max 200件ローテ)
    CLI-->>Wrap: exit 0
    Wrap->>QS: timeout 1s qs -c desktop-shell ipc call peanutsCron refresh
    QS->>CLI: peanuts-cron status --format json --compact
    CLI->>Store: メッセージ一覧読込・未読/失敗集計
    CLI-->>QS: Inbox JSON
    QS->>UI: CRON カプセルの未読バッジ更新\n(失敗未読あり -> 赤 / 通常未読 -> 青)

    Note over UI: ユーザーがカプセルをクリックして Inbox を開く
    UI->>QS: 行クリック -> selectMessage(id)
    QS->>UI: 右ペインに stdout / stderr / logPath 表示 (即時既読化)
    QS->>CLI: peanuts-cron read <id> --compact
    CLI->>Store: read: true を atomic 更新
```

---

## 7. 安全性・障害分離・テスト戦略

### 障害分離とセキュリティガード
- **異常終了の隔離**: コマンド未検出（`OSError`）・タイムアウト・非 0 終了・Webhook 500・環境変数未設定・配信コマンド失敗のいずれも例外でスケジューラを落とさず、`JobResult` / `OutputDeliveryResult` と構造化ログへ記録します。
- **パストラバーサル対策**: ジョブ名を `^[A-Za-z0-9][A-Za-z0-9._-]*$` に制限し、`memory/<job-name>` が基準ディレクトリ外へ抜けるのを防止します。
- **URL スキーム制限**: `webhook` の `url` は `http://` / `https://`（または `${ENV_VAR}` 展開）のみ許可し、`file://` 等を拒否します。
- **シークレット非保存**: Slack Webhook URL や API キーは `cron.toml` に直書きせず `${ENV_VAR}` 参照で実行時解決します。

### 自動テスト構成
- **Peanuts 側 (`tests/bots/cron/` — 74 tests)**:
  - `test_schedule.py`: cron 式パース・マクロ・曜日/月名・Vixie OR ルール・うるう年・不正表現
  - `test_config.py`: TOML ロード・相対パス解決・各種バリデーション異常系
  - `test_memory.py`: `MEMORY.md` 永続化・`runs/` ローテーション・手動削除時の正常再生成・孤立クリーン
  - `test_outputs.py`: ローカル実 HTTP サーバーへの Webhook POST・カスタム `payload`・`${ENV_VAR}`・`command` stdin JSON・`jsonl`・`when`・`inherit_outputs`・`--no-outputs`
  - `test_runner.py`: 実サブプロセス・タイムアウト・仮想クロック発火・`overlap = "skip" | "allow"`・graceful shutdown
  - `test_cli.py`: `init` / `validate` / `list` / `run-once` / `clean`
  - `test_independence.py`: AST 解析による「標準ライブラリ＋`bots.cron` 以外の import 禁止」保証
- **Dotfiles 側 (`apps/peanuts-cron/cli/test/peanuts-cron.test.mjs`)**:
  - `ingest` / `status` / `read` / `read-all` / `delete` / `clear` / 最大件数ローテーション検証
