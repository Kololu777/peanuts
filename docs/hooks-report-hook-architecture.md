# Report Hook 設計書 (`src/hooks/report_hook`)

`src/hooks/report_hook`（大規模作業ターン完了時に指定スキルへ誘導する `Stop` フック発火ツール）の内部アーキテクチャ、判定フロー、計測モデル、およびループ防止設計の仕様書です。

使いかた・設定例は [Report Hook ガイド](../src/hooks/report_hook/README.md) を参照してください。

---

## 1. 設計方針

1. **完全独立（依存ゼロ）**: Python 3.11+ 標準ライブラリのみで実装し、`peanuts1`・他カテゴリ・外部パッケージへ一切依存しません（`tests/hooks/report_hook/test_independence.py` で AST 検証）。
2. **発火判定への責務限定**: 報告書本文は生成せず、「このターンは報告すべき規模か？」の判定と `skill_name` への誘導プロンプト返却だけに専念します。
3. **ターン単体計測 & 並列エージェント耐性 (`diff_scope = "turn"`)**: 未コミット累積や同リポジトリで並列稼働する別エージェントの編集による誤発火を防ぐため、最新ターンの transcript 編集履歴を一次ソースとし、シェルコマンド実行が検出された場合のみリポジトリ共有の git ベースライン差分を参照します。
4. **サブエージェント / read-only 除外と二重の無限ループ防止**:
   - `skip_subagents = true`（既定）により、`agy` の親エージェント委譲メッセージのみで始まる transcript や `claude` / `codex` の `SubagentStop` / `agent_id` / `subagents/` / `isSidechain` セッション、および明示的 read-only セッション（`readOnly` / `sandbox_mode = "read-only"`）では Stop 発火をスキップします。
   - CLI 側の継続フラグ（`continuationActive` / `stop_hook_active`）に加え、最新ターンから算出した `turn_fingerprint`（`USER_INPUT` 不在時もエージェント間メッセージや先頭エントリ、未存在時は `no_transcript` へフォールバック）を `fired-turns.json` に記録して **1 ターン最大 1 回** の発火を保証します。
5. **ホスト CLI を絶対に壊さない**: stdin JSON が破損していても例外で落とさず `{}` を返して安全に通過させます。

---

## 2. 全体アーキテクチャ

```mermaid
flowchart LR
    subgraph CALLERS["呼び出し元"]
        CLI["AI CLI\n(agy / Claude Code / Codex)\nStop Hook stdin JSON"]
        BROWSER["ブラウザ\n(ローカル HTML チューナー UI)"]
    end

    CFG["report-hook.toml\n(TOML 設定)"] --> CONF

    subgraph HOOK["src/hooks/report_hook (Python stdlib のみ / 単一プロセス)"]
        CONF["config.py\nTOML 検証・書き戻し\n~ パス正規化"]
        PROV["providers.py\n3 CLI 入力正規化\ncontinue / block 出力"]
        MET["metrics.py\n3 形式 transcript 解析\n.gitignore + glob 除外\ngit スナップショット差分"]
        EVAL["evaluator.py\nOR / AND 閾値判定\n誘導プロンプト生成"]
        STATE["state.py\nfired-turns / cooldowns\ngit-baselines / test-armed\ndecisions.jsonl"]
        PIPE["printer_test.py\nHook 実行パイプライン\ntest-fire / test-live"]
        GUIDE["guide.py\n導入手順書ジェネレータ"]
        UI["ui_server.py + ui.html\nローカル HTTP UI (:8787)"]

        CONF --> PIPE
        CONF --> GUIDE
        CONF --> UI
        PROV --> PIPE
        MET --> PIPE
        EVAL --> PIPE
        STATE <--> PIPE
        UI --> PIPE
        UI --> GUIDE
    end

    CLI -->|"stdin JSON"| PIPE
    PIPE -->|"stdout JSON (continue / block / {})"| CLI
    BROWSER <-->|"HTTP /api/*"| UI
```

---

## 3. Stop Hook 実行〜プリンターテスト発火フロー

```mermaid
sequenceDiagram
    autonumber
    participant CLI as agy / claude / codex
    participant Pipe as run_hook_pipeline (printer_test.py)
    participant Prov as providers.py
    participant State as state.py
    participant Met as metrics.py
    participant Eval as evaluator.py

    CLI->>Pipe: Stop Hook 発火 (stdin JSON)
    Pipe->>Prov: parse_provider_input()
    Prov-->>Pipe: ProviderInput (allow_trigger, loop_active, transcript_path, cwd)

    alt ループ防止フラグ / 異常終了ガード該当
        Pipe->>State: decisions.jsonl 記録 (kind=guard)
        Pipe-->>CLI: {} (即終了)
    else 通常終了
        Pipe->>State: has_fired_for_turn(turn_key)?
        alt このターンで既に発火済み
            Pipe-->>CLI: {} (already_fired_for_turn)
        else 未発火
            Pipe->>State: consume_armed_test()? (ワンショット予約確認)
            alt プリンターテスト予約あり
                Pipe->>State: record_fired_turn() + write_test_receipt()
                Pipe-->>CLI: decision=continue/block (PRINTER TEST OK 指示)
            else 通常判定
                Pipe->>Met: collect_turn_metrics(diff_scope, prev_baseline)
                Met-->>Pipe: TurnMetrics + current_git_snapshot
                Pipe->>State: write_git_baseline(repo:<cwd>, current_git_snapshot)
                Pipe->>Eval: evaluate_trigger(trigger, prompt, metrics)
                alt 閾値超え (FIRE)
                    Pipe->>State: record_fired_turn() + record_cooldown() + decisions.jsonl
                    Pipe-->>CLI: decision=continue/block + skill 誘導メッセージ
                else 閾値未満 (PASS)
                    Pipe->>State: decisions.jsonl 記録 (below_threshold)
                    Pipe-->>CLI: {} (通常終了)
                end
            end
        end
    end
```

---

## 4. 状態ファイル管理 (`state.py`)

`state_dir`（既定: `~/.cache/peanuts-report-hook/`）へすべて原子的書き込み（一時ファイル作成 → `os.replace`）で永続化します。

| ファイル | 役割 |
| --- | --- |
| `fired-turns.json` | 会話×ターン指紋の発火済み記録（1 ターン最大 1 回発火を保証） |
| `cooldowns.json` | 会話ごとの最終発火時刻（`cooldown_seconds` 制御用） |
| `git-baselines.json` | リポジトリ単位の直前 git スナップショット（`diff_scope = "turn"` 時の差分基準） |
| `test-armed.json` | `test-arm` / `test-live` によるワンショット強制発火予約（TTL 付き） |
| `test-receipt.json` | プリンターテスト発火時に書き出す検証レシート |
| `decisions.jsonl` | 各ターンの計測値・判定結果ログ（`max_log_entries` でローテーション、`history` で参照） |

---

## 5. モジュール構成とテスト

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Config** | [config.py](../src/hooks/report_hook/config.py) | `tomllib` 厳格検証、`TriggerConfig`（`mode`, `diff_scope`, 5 軸閾値, `respect_gitignore`, `exclude_paths`, `cooldown_seconds`）、`~/` 収縮付き TOML 書き戻し |
| **Providers** | [providers.py](../src/hooks/report_hook/providers.py) | `agy` / `claude` / `codex` の自動判別、stdin JSON 正規化、ループ防止フラグ判定、`continue` / `block` / `{}` 出力整形 |
| **Metrics** | [metrics.py](../src/hooks/report_hook/metrics.py) | 3 CLI の transcript JSONL 方言解析、`.gitignore`＋glob 除外、リポジトリ単位 git スナップショット＆差分計算 |
| **Evaluator** | [evaluator.py](../src/hooks/report_hook/evaluator.py) | `any` (OR) / `all` (AND) の閾値評価とプレースホルダ安全展開による誘導メッセージ生成 |
| **State** | [state.py](../src/hooks/report_hook/state.py) | 状態 JSON / JSONL の原子的読み書きとローテーション |
| **Pipeline & Printer Test** | [printer_test.py](../src/hooks/report_hook/printer_test.py) | Hook 実行本体 `run_hook_pipeline()`、18 ケースのオフライン契約テスト `test-fire`、実 CLI を起動してレシート検証する `test-live` |
| **Guide** | [guide.py](../src/hooks/report_hook/guide.py) | 対象 CLI 向けの導入手順書ジェネレータ（`uvx` ハッシュ固定または任意コマンド対応） |
| **UI Server** | [ui_server.py](../src/hooks/report_hook/ui_server.py) / [ui.html](../src/hooks/report_hook/ui.html) | `ThreadingHTTPServer` ベースのローカルチューナー UI（設定編集・シミュレータ・手順書・テスト・履歴リプレイ） |
| **CLI** | [cli.py](../src/hooks/report_hook/cli.py) / [__main__.py](../src/hooks/report_hook/__main__.py) | `init` / `validate` / `run` / `guide` / `test-fire` / `test-arm` / `test-status` / `test-live` / `history` / `ui` サブコマンド |

### 自動テスト (`tests/hooks/report_hook/`)

- `test_config.py` / `test_metrics.py` / `test_evaluator_and_pipeline.py` / `test_guide_and_cli.py` / `test_ui_server.py` で設定・計測・判定・ループ防止・UI API・CLI を網羅。
- `test_independence.py` の AST 解析により、標準ライブラリ＋`hooks.report_hook` 以外の import 禁止を保証。
