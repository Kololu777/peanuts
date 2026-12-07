# GitHub PR Bot 設計書 (`src/bots/github_pr`)

`src/bots/github_pr`（サブスクライバー型・非ポーリングの GitHub PR 監視 Bot）の内部アーキテクチャ、イベント処理フロー、CI 状態管理、およびセキュリティ設計の仕様書です。

使いかた・接続手順は [GitHub PR Bot ガイド](../src/bots/github_pr/README.md) を参照してください。

---

## 1. 設計方針

1. **完全独立（依存ゼロ）**: Python 3.11+ 標準ライブラリのみで実装し、`peanuts1`・他 Bot・外部ライブラリへ一切依存しません（`tests/bots/github_pr/test_independence.py` で AST 検証）。
2. **完全イベント駆動（非ポーリング・直接 HTTP に一本化）**: 定期 API ポーリングを行わず、内蔵 HTTP Webhook サーバー（`[server]` + HMAC-SHA256）でプッシュ受信します。NAT 配下は `gh webhook forward` / Tailscale Funnel / Cloudflare Tunnel で生 HTTP ボディをそのまま転送します（SSE リレーは署名検証との不整合リスクを避けるため廃止）。
3. **非同期応答と PR 単位並行制御**: Webhook 受信時には検証・照合後に即時 `202 Accepted` を返して GitHub の 10 秒タイムアウトを回避し、実ハンドラ実行は PR 単位の並行制御付きバックグラウンドタスクで処理します。
4. **未実施（`NOT_RUN`）を検知できる CI 状態管理**: PR × `head_sha` ごとに必須チェックの報告有無を追跡し、「落ちた CI」だけでなく「そもそも走っていない必須チェック」を機械的に区別します。

---

## 2. 全体アーキテクチャ

```mermaid
flowchart LR
    GH["GitHub Repository / Org\nWebhook Push"]

    subgraph INGRESS["受信経路 (非ポーリング・生 HTTP 転送)"]
        DIRECT["直接 POST / Tailscale Funnel /\nCloudflare Tunnel / gh webhook forward"]
    end

    CFG["github-pr.toml\n(宣言的設定)"] --> CONF

    subgraph BOT["src/bots/github_pr (Python stdlib のみ / 単一プロセス)"]
        CONF["config.py\nTOML 検証・必須 secret・Allowlist"]
        WS["webhook_server.py\nasyncio HTTP/1.1 受信\nHMAC-SHA256 検証・接続/締切制限"]
        NORM["events.py\n7 種イベント正規化"]
        RUN["runner.py\n永続重複排除・ルール照合\nPR 単位並行制御・killpg"]
        STATE["state.py\nSQLite WAL (ACID)\nPR × head_sha CI 状態\n+ 重複排除 + pending_jobs"]
        OUT["outputs.py\nOutput Sinks"]

        CONF --> WS
        CONF --> RUN
        WS --> RUN
        RUN --> NORM
        RUN --> STATE
        RUN --> OUT
    end

    subgraph HANDLERS["ルール実行対象 (任意)"]
        AGENT["AI CLI / Script\n(local_ci / claude / codex)"]
    end

    subgraph SINKS["Output Sinks"]
        CMD["command\n(stdin JSON -> 外部 CLI / 別 Bot)"]
        WH["webhook\n(Slack / Discord / 任意 HTTP)"]
        JL["jsonl\n(監査ログ / Outbox)"]
    end

    GH --> DIRECT -->|"POST /webhook"| WS
    RUN -->|"exec/shell + stdin JSON\n+ GITHUB_PR_* env (秘密鍵自動剥奪 + pass_env)"| AGENT
    OUT --> CMD
    OUT --> WH
    OUT --> JL
```

---

## 3. Webhook 受信〜ハンドラ実行フロー

```mermaid
sequenceDiagram
    autonumber
    participant GH as GitHub Webhook / Tunnel
    participant In as WebhookServer (webhook_server.py)
    participant Bot as GitHubPRBot (runner.py)
    participant Ev as events.py
    participant St as PRStateStore (SQLite WAL)
    participant Sub as Handler Subprocess (optional)
    participant Out as Output Dispatcher (outputs.py)

    GH->>In: Webhook Push (X-GitHub-Event, X-GitHub-Delivery, X-Hub-Signature-256)
    In->>In: 重複ヘッダ拒否・ボディサイズ上限・HMAC-SHA256 定数時間検証・payload 整合検証
    In->>Bot: ingest_webhook(wait=false)
    Bot->>Ev: normalize_github_event()
    Ev-->>Bot: PullRequestEvent[] (非 PR イベントは空)
    Bot->>Bot: グローバル Allowlist & rule_matches_event() で全 [[rules]] を照合
    opt state_file 設定あり (単一 BEGIN IMMEDIATE トランザクション)
        Bot->>St: delivery_id/body 重複検査 + PR/check 更新 + pending_jobs 登録を原子的コミット
    end
    Bot-->>In: DeliveryOutcome (accepted / ignored / duplicate / ping)
    In-->>GH: 即時 HTTP 202 Accepted (または 200 OK)

    par 永続化された pending_jobs を非同期実行 (再起動時は自動再開)
        Bot->>Bot: concurrency 制御 (per_pr_queue / per_pr_skip / allow)
        opt rule.command 設定あり
            Bot->>Sub: spawn + stdin JSON + GITHUB_PR_* env (秘密 env 自動剥奪 + pass_env)
            Sub-->>Bot: stdout / stderr / returncode (or timeout -> SIGTERM -> killpg)
        end
        opt 有効な outputs あり
            Bot->>Out: dispatch_outputs(effective_outputs, result)
            Out-->>Bot: OutputDeliveryResult[]
        end
        opt state_file 設定あり
            Bot->>St: pending_jobs を done / failed へ更新
        end
    end
```

---

## 4. CI 状態トラッキング・永続化設計 (`state.py`)

`state_file`（既定 SQLite WAL データベース `pr-status.db`、標準ライブラリ `sqlite3` のみ、既存 JSON からの自動移行にも対応）と `[required_checks]` を構成すると、以下のルールで PR ごとの総合ステータス（`OverallStatus`）とジョブ耐久性を保証します。

- **単一トランザクション原子的コミット**: 1 件の Webhook 配信に対し、`seen_deliveries`（`delivery_id`＋`body:<sha256>`）、`prs` / `commit_checks` 状態更新、`pending_jobs`（`queued`）登録を単一の `BEGIN IMMEDIATE ... COMMIT` で確定します。クラッシュ後も未完了ジョブは起動時に `resume_pending_jobs()` で自動再開されます。
- **PR メタデータと `head_sha` 管理**: `pull_request`（`opened` / `synchronize` / `reopened` / `closed` 等）受信時に最新 `head_sha` と PR 状態（`open` / `closed` / `merged`）を更新します。`check_run` / `status` の先着で作られたスタブ PR（`is_stub=1`）は、最初の実 `pull_request` イベントで確実に実データへ昇格されます。また `labeled` 等の非 SHA アクションは `last_sha_action` を汚染しません。
- **ソース別チェック分離と単調遷移**: `commit_checks` は `(commit_key, source_event, check_name)` で分離保存され、`check_run` と `status` の同名チェック衝突を防ぎます。完了済みチェックが遅延した `in_progress` で巻き戻らないよう単調遷移を守り、同一チェック名の集約は `failure > pending > success` 優先で判定します。
- **未実施 (`NOT_RUN`) 検知**: `synchronize` で `head_sha` が更新されると新コミットに対して未報告の必須チェックはすべて **`not_run`** 扱いとなり、古いコミットの緑チェックと誤認しません。総合判定優先順位は `failing` > `pending` > `not_run` > `passing`。

---

## 5. セキュリティ設計

1. **署名検証とプロトコル厳格化**: 既定で `[server].secret` を必須とし（署名なし受信はループバック・コマンド非実行かつ `allow_unsigned = true` の明示指定のみ許可）、ボディ読込前の `X-Hub-Signature-256` 形式検査（未認証 401 即時拒否）と `hmac.compare_digest` による定数時間 HMAC-SHA256 検証を実施。重複ヘッダ拒否、署名付きリクエストでの `X-GitHub-Delivery` 必須化、`X-GitHub-Event` の必須／排他トップレベルキー検証（ヘッダ差し替え防止）、ボディサイズ上限・読み取り／応答書き込みタイムアウトを備えます。
2. **コマンド／オプションインジェクション防止**: シェル文字列形式の `command`、および配列形式でもシェル／インタプリタ `-c` 引数や `ssh` リモート引数へのイベントプレースホルダ埋め込みを設定時・実行時の二重チェックで拒否します。`--` より前の位置でイベント由来値が先頭 `-` を取る場合もオプションインジェクションとして拒否します。
3. **環境変数の既定秘密剥奪 (`filter_safe_child_env`)**: 子プロセス（ルール `command` および `output.command`）には既定で `GH_TOKEN` / `GITHUB_TOKEN` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `AWS_*` / `PGPASSWORD` / `DATABASE_URL` / `KUBECONFIG` / `TS_AUTHKEY` / `SSH_AUTH_SOCK` / `*_SECRET` / `*_TOKEN` / `*_API_KEY` 等の親環境秘密変数を大文字小文字非依存ですべて自動剥奪します。必要な変数だけ `pass_env = [...]` で明示許可でき、Bot 自身の Webhook 署名秘密鍵は `pass_env` に書いても絶対に渡しません。
4. **Fail-Closed 認可・行為者照合・`ok-to-test` 承認**: コマンド実行ルールでは `ignore_forks` が既定 `true` となり、許可リストがすべて空欄の場合は **0 人許可（全ブロック）** として動作します。コメント／レビュー系イベントは PR 作者ではなく行為者（`senders` / `author_associations`）の許可を必須化し、再起動時の `resume_pending_jobs()` でも現行ポリシーを再評価します。また `actions = ["labeled"]` + `labels = ["ok-to-test"]` + `senders = ["<maintainer>"]` + `ignore_forks = false` により、メンテナが目視承認した時点の SHA のみを実行する運用に対応します。

---

## 6. モジュール構成とテスト

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Events** | [events.py](../src/bots/github_pr/events.py) | `X-Hub-Signature-256` 検証、7 種イベント（`pull_request`, `pull_request_review`, `pull_request_review_comment`, `issue_comment` PR 限定, `check_run`, `check_suite`, `status`）の `PullRequestEvent` 正規化 |
| **Config** | [config.py](../src/bots/github_pr/config.py) | `tomllib` 厳格検証（未知キー拒否、`[relay]` 禁止、既定 `[server].secret` 必須化、`allow_unsigned` 検証、`pass_env` 検証、シェルプレースホルダ拒否、Allowlist 検証） |
| **State** | [state.py](../src/bots/github_pr/state.py) | 標準ライブラリ `sqlite3`（WAL/ACID）による PR × `head_sha` 単調 CI ストア、永続 `delivery_id`/body 重複排除、耐久性 `pending_jobs` キュー、`[required_checks]` 突き合わせ |
| **Runner** | [runner.py](../src/bots/github_pr/runner.py) | 原子的配信コミット、起動時 `pending_jobs` 再開、fail-closed `ignore_forks`、PR/SHA 単位並行制御、子プロセス秘密環境変数の自動剥奪＋`pass_env`、プロセスグループ kill (`killpg`) |
| **WebhookServer** | [webhook_server.py](../src/bots/github_pr/webhook_server.py) | `asyncio.start_server` ベース HTTP/1.1 受信（`/webhook`, `/healthz`, 重複ヘッダ拒否、同時接続・全体締切・書き込みタイムアウト・チャンク/トレーラ上限、起動時 secret 展開検証） |
| **Outputs** | [outputs.py](../src/bots/github_pr/outputs.py) | `github.pr.handled` JSON 生成、`when` フィルタ、`command`（秘密 env 剥奪＋`pass_env`） / `webhook`（同一オリジン 307/308 POST リダイレクト対応） / `jsonl`（`0o600`）配信 |
| **CLI** | [cli.py](../src/bots/github_pr/cli.py) / [__main__.py](../src/bots/github_pr/__main__.py) | `init` / `validate` / `list` / `status`（ANSI/制御文字サニタイズ） / `replay` / `run` サブコマンドとシグナル制御 |

### 自動テスト (`tests/bots/github_pr/`)

- `test_events.py` / `test_config.py` / `test_state.py` / `test_outputs.py` / `test_server_and_relay.py` / `test_security.py` / `test_cli.py` で正規化・CI 状態・直接 HTTP 受信・セキュリティガード・CLI を網羅。
- `test_independence.py` の AST 解析により、標準ライブラリ＋`bots.github_pr` 以外の import 禁止を保証。
