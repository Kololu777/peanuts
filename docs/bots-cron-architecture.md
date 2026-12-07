# Cron Bot 設計書 (`src/bots/cron`)

`src/bots/cron`（マイクロサービス型 cron スケジューラ Bot）の内部アーキテクチャ、スケジューリング方式、永続メモリ管理、出力連携契約、および安全性設計の仕様書です。

使いかた・TOML リファレンスは [Cron Bot ガイド](../src/bots/cron/README.md) を参照してください。

---

## 1. 設計方針

1. **完全独立（依存ゼロ）**: Python 3.11+ 標準ライブラリのみで実装し、`peanuts1`・他 Bot・外部ライブラリへ一切依存しません（`tests/bots/cron/test_independence.py` で AST 検証）。
2. **OS `crond` 非依存の単一プロセス常駐**: Python 自身の `asyncio` ループで時刻管理します。プロセス停止で全ジョブを確実に止められ、常駐運用が必要な場合は `systemd --user` や `launchd` 等から 1 サービスとして管理できます。
3. **セッション非依存の永続メモリ**: AI CLI への `--resume` 連続実行はコンテキスト肥大化・劣化を招くため、毎回フレッシュなセッションを起動し、ジョブ別の `MEMORY.md` 読み書きで文脈を引き継ぐ設計を採っています。
4. **疎結合なイベント配信**: 特定サービスの SDK を取り込まず、標準イベント JSON（`cron.job.completed`）を `command` / `webhook` / `jsonl` の 3 系統へ配信します。

---

## 2. 全体アーキテクチャ

```mermaid
flowchart LR
    CFG["cron.toml\n(宣言的設定)"] --> LOADER

    subgraph BOT["src/bots/cron (Python stdlib のみ / 単一プロセス)"]
        LOADER["config.py\nTOML 検証・パス解決"]
        SCHED["schedule.py\n5 フィールド cron + @macro"]
        RUNNER["runner.py\nasyncio ループ / overlap / timeout"]
        MEM["memory.py\n永続メモリ・実行ログ管理"]
        OUT["outputs.py\nOutput Sinks (when フィルタ)"]

        LOADER --> RUNNER
        SCHED --> RUNNER
        RUNNER --> MEM
        RUNNER --> OUT
    end

    subgraph TARGETS["実行対象 (サブプロセス)"]
        CMD["通常コマンド\n(pytest / スクリプト等)"]
        AGENT["AI Agent CLI\n(claude / codex / agy)"]
    end

    subgraph STORAGE["ローカル永続記憶 (memory_dir)"]
        MEMFS["memory/<job-name>/\nMEMORY.md\nlatest.md\nruns/YYYY-MM-DDTHH-MM-SS.md"]
    end

    subgraph SINKS["出力先 (Output Sinks)"]
        WH["webhook\nSlack / Discord / 任意 HTTP"]
        JL["jsonl\n監査ログ / Outbox"]
        EXT["command\nstdin JSON -> 外部 CLI / 別 Bot"]
    end

    RUNNER -->|"exec / shell + CRON_BOT_* env"| CMD
    RUNNER -->|"exec / shell + {memory_file}"| AGENT
    AGENT <-->|"読み書き"| MEMFS
    MEM -->|"自動作成・記録・ローテーション"| MEMFS

    OUT -->|"HTTP POST"| WH
    OUT -->|"1 行追記"| JL
    OUT -->|"stdin JSON"| EXT
```

---

## 3. スケジューリングと実行フロー

「毎分ポーリングして現在時刻とマッチ判定する」方式ではなく、**各有効ジョブの次回実行時刻（`next_runs[job.name]`）を事前計算して追跡する方式**を採用しています。これにより同一分での二重発火やスリープ遅延による取りこぼしを防ぎます。

```mermaid
sequenceDiagram
    autonumber
    participant Main as CLI / Signal Handler
    participant Bot as CronBot (runner.py)
    participant Mem as JobMemoryStore (memory.py)
    participant Sub as Subprocess (Command / AI CLI)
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
                Bot->>Bot: WARNING ログ出力してスキップ
            else 実行開始
                Bot->>Mem: prepare_job(job.name) (欠損時は新規作成)
                Bot->>Bot: 環境変数 CRON_BOT_* とプレースホルダを展開
                Bot->>Sub: create_subprocess_exec / shell
                alt timeout_seconds 以内に終了
                    Sub-->>Bot: stdout / stderr / returncode
                else タイムアウト超過
                    Bot->>Sub: terminate() -> 猶予 5 秒 -> kill()
                    Sub-->>Bot: timed_out = true
                end
                opt memory_dir 設定あり
                    Bot->>Mem: record_run() -> runs/<ts>.md & latest.md + ローテーション
                end
                opt 有効な outputs あり
                    Bot->>Out: dispatch_outputs(effective_outputs, result)
                    Out-->>Bot: OutputDeliveryResult[] (配信失敗でも本体は継続)
                end
            end
        end
        Bot->>Bot: min(tick_seconds, 最短の次回発火までの秒数) 待機
    end

    Main->>Bot: SIGINT / SIGTERM -> stop_event.set()
    Bot->>Bot: 実行中タスクの完了を待機 (Graceful Shutdown)
```

---

## 4. 永続メモリとライフサイクル設計

`memory_dir` 配下では「設定変更に伴う削除」と「手動の記憶リセット」を明確に区別します。

```mermaid
flowchart TD
    A["運用上の削除操作"] --> B["cron.toml からジョブを削除"]
    A --> C["memory/<job-name> や MEMORY.md を手動削除"]

    B --> B1["明示クリーン:\npeanuts-bot-cron clean -c cron.toml\n(--dry-run で事前確認可)"]
    B --> B2["起動時自動クリーン:\nclean_orphan_memory = true"]
    B1 --> B3["設定外の memory/<old-job>/ を削除\n(隠しディレクトリ・通常ファイルは保護)"]
    B2 --> B3

    C --> C1["正常な記憶リセットとして扱う"]
    C1 --> C2["エラーにせず、次回実行時に\nディレクトリと空の MEMORY.md を自動再生成"]
```

プレースホルダ置換は定義済み 5 トークン（`{job_name}`, `{memory_dir}`, `{memory_file}`, `{latest_file}`, `{runs_dir}`）の明示的置換のみを行うため、`awk '{print $1}'` や JSON/Python リテラル中の `{...}` を破損しません。

---

## 5. Output Sinks の配信契約

- **合成ルール**: 全体デフォルト `[[outputs]]` とジョブ別 `[[jobs.outputs]]` の両方を適用します（`inherit_outputs = false` で全体デフォルトを除外）。
- **フィルタリング**: 各 Sink で `when = "always" | "on_success" | "on_failure"` を評価します。
- **Webhook 安全整形**: `[outputs.payload]` 指定時は、辞書の文字列値に対してのみプレースホルダ展開を行ってから `json.dumps()` でシリアライズするため、出力内容に改行やクォートが含まれても JSON エスケープが崩れません。
- **外部プロセス連携 (`type = "command"`)**: 完了イベント JSON（`schema_version: 1`, `event: "cron.job.completed"`）を標準入力へ流して子プロセスを起動します。任意の通知 CLI・ダッシュボード・チケット起票ツールとソース依存ゼロで接続できます。

---

## 6. 安全性・障害分離・モジュール構成

### セキュリティと障害分離

- **異常の隔離**: コマンド未検出（`OSError`）・タイムアウト・非 0 終了・Webhook 5xx・未設定環境変数・配信コマンド失敗はいずれも例外でスケジューラを止めず、`JobResult` / `OutputDeliveryResult` とログへ記録します。
- **パストラバーサル防止**: ジョブ名を `^[A-Za-z0-9][A-Za-z0-9._-]*$` に制限し、`memory/<job-name>` が基準ディレクトリ外へ脱出するのを防ぎます。
- **URL スキーム制限**: `webhook` の `url` は `http://` / `https://`（または `${ENV_VAR}` 展開）のみ許可し、`file://` 等を拒否します。
- **シークレット非保存**: Webhook URL や認証ヘッダは `${ENV_VAR}` 参照で実行時解決します。

### モジュール構成

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Schedule** | [schedule.py](../src/bots/cron/schedule.py) | 5 フィールド cron 式＋マクロのパース、Vixie cron 準拠の DOM/DOW OR 判定、`next_after()` による厳密未来時刻計算（うるう年対応・最大 8 年探索） |
| **Config** | [config.py](../src/bots/cron/config.py) | `tomllib` 読込・未知キー拒否・ジョブ名検証・タイムゾーン解決・設定ファイル基準の相対パス解決 |
| **Memory** | [memory.py](../src/bots/cron/memory.py) | `MEMORY.md` / `latest.md` / `runs/*.md` の作成・追記・ローテーション・孤立ディレクトリ掃除・単一ジョブリセット |
| **Outputs** | [outputs.py](../src/bots/cron/outputs.py) | `cron.job.completed` JSON 生成、`when` フィルタ、`command` / `webhook` / `jsonl` 配信、`${ENV_VAR}` 展開 |
| **Runner** | [runner.py](../src/bots/cron/runner.py) | `asyncio` 常駐ループ、重複実行制御、サブプロセス起動・タイムアウト強制終了、Graceful Shutdown |
| **CLI** | [cli.py](../src/bots/cron/cli.py) / [__main__.py](../src/bots/cron/__main__.py) | `init` / `validate` / `list` / `run-once` / `clean` / `run` サブコマンド |

### 自動テスト (`tests/bots/cron/`)

- `test_schedule.py` / `test_config.py` / `test_memory.py` / `test_outputs.py` / `test_runner.py` / `test_cli.py` でパース・設定・メモリ・実 HTTP Webhook 配信・仮想クロック実行・CLI を網羅。
- `test_independence.py` の AST 解析により、標準ライブラリ＋`bots.cron` 以外の import 禁止を保証。
