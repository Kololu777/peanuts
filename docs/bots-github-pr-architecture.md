# Peanuts GitHub PR Subscriber Bot Architecture Design

`src/bots/github_pr`（サブスクライバー型・非ポーリングの GitHub PR 監視 bot）の設計書です。

---

## 1. コンセプトと設計原則

`src/bots/cron` と同じマイクロサービス bot 原則に従います：

1. **完全独立（依存ゼロ）**: Python 3.11+ の標準ライブラリのみで構成し、`peanuts1` / `peanuts2` や他の `bots.*` に一切依存しません（`tests/bots/github_pr/test_independence.py` で AST 検証）。
2. **完全イベント駆動（非ポーリング）**: 定期 API ポーリングを行わず、**GitHub Webhook HTTP サーバー** と **アウトバウンド SSE リレー購読 (`smee.io` 等)** の 2 経路でプッシュ受信します。
3. **疎結合な処理と出力**: マッチした PR イベントに対して任意コマンド（AI CLI 含む）を実行しつつ、標準化された `github.pr.handled` JSON を `command` / `webhook` / `jsonl` Sink へ配信できます。

---

## 2. 全体アーキテクチャ

```mermaid
flowchart LR
    GH["GitHub Repository / Org\nWebhook Push"]

    subgraph INGRESS["イベント受信経路 (非ポーリング)"]
        DIRECT["直接 POST / Tunnel /\ngh webhook forward"]
        SMEE["SSE Relay\n(smee.io 等)"]
    end

    CFG["github-pr.toml\n(宣言的設定)"] --> BOT

    subgraph BOT["src/bots/github_pr (Python stdlib のみ / 単一プロセス)"]
        CONF["config.py\nTOML検証"]
        WS["webhook_server.py\nasyncio HTTP/1.1 受信\nHMAC-SHA256 検証"]
        REL["relay.py\nasyncio SSE 購読\n自動再接続"]
        NORM["events.py\nPR イベント正規化"]
        RUN["runner.py\n重複排除・ルール照合\nPR単位並行制御・実行"]
        OUT["outputs.py\nOutput Sinks"]

        CONF --> WS
        CONF --> REL
        CONF --> RUN
        WS --> RUN
        REL --> RUN
        RUN --> NORM
        RUN --> OUT
    end

    subgraph HANDLERS["ルール実行対象 (任意)"]
        AGENT["AI CLI / Script\n(claude / codex / shell)"]
    end

    subgraph SINKS["Output Sinks"]
        CMD["type=command\n(stdin JSON -> 別 Bot / Inbox)"]
        WH["type=webhook\n(Slack / Discord / 任意 HTTP)"]
        JL["type=jsonl\n(監査ログ / Outbox)"]
    end

    GH --> DIRECT -->|"POST /webhook"| WS
    GH --> SMEE -->|"Outbound SSE Stream"| REL
    RUN -->|"exec/shell + stdin JSON\n+ GITHUB_PR_* env"| AGENT
    OUT --> CMD
    OUT --> WH
    OUT --> JL
```

---

## 3. Webhook 受信〜ハンドラ実行フロー

```mermaid
sequenceDiagram
    autonumber
    participant GH as GitHub / SSE Relay
    participant In as WebhookServer / SSERelaySubscriber
    participant Bot as GitHubPRBot (runner.py)
    participant Ev as events.py
    participant Sub as Handler Subprocess (optional)
    participant Out as Output Dispatcher (outputs.py)

    GH->>In: Webhook Push (X-GitHub-Event, X-GitHub-Delivery, X-Hub-Signature-256)
    In->>In: ボディサイズ・HMAC-SHA256 検証
    In->>Bot: ingest_webhook(wait=false)
    Bot->>Bot: ping 応答 / delivery_id 重複排除 (LRU)
    Bot->>Ev: normalize_github_event()
    Ev-->>Bot: PullRequestEvent[] (非PRイベントは空)
    Bot->>Bot: rule_matches_event() で全 [[rules]] を照合
    Bot-->>In: DeliveryOutcome (accepted / ignored / duplicate / ping)
    In-->>GH: 即時 HTTP 202 Accepted (or 200 OK)

    par マッチしたルールごとに非同期実行
        Bot->>Bot: concurrency 制御 (per_pr_queue / per_pr_skip / allow)
        opt rule.command 設定あり
            Bot->>Sub: spawn + stdin JSON + GITHUB_PR_* env
            Sub-->>Bot: stdout / stderr / returncode (or timeout)
        end
        opt 有効な outputs あり
            Bot->>Out: dispatch_outputs(effective_outputs, result)
            Out-->>Bot: OutputDeliveryResult[]
        end
    end
```

---

## 4. モジュール構成

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Events** | [events.py](../src/bots/github_pr/events.py) | `X-Hub-Signature-256` 定数時間検証、GitHub 6 種イベント（`pull_request`, `pull_request_review`, `pull_request_review_comment`, `issue_comment` PR 限定, `check_run`, `check_suite`）の `PullRequestEvent` 正規化。 |
| **Config** | [config.py](../src/bots/github_pr/config.py) | `tomllib` による厳格バリデーション（未知キー検出、`[server]`/`[relay]` 最低 1 つ有効化チェック、リポジトリパターン検証、パス解決）。 |
| **Runner** | [runner.py](../src/bots/github_pr/runner.py) | `delivery_id` LRU 重複排除、ルール条件フィルタ（repo glob / action + `merged` / branch / label / draft / author / sender / review_state / check_conclusion）、PR 単位並行制御、サブプロセス実行と graceful shutdown。 |
| **WebhookServer** | [webhook_server.py](../src/bots/github_pr/webhook_server.py) | `asyncio.start_server` ベース HTTP/1.1 受信（`/webhook`, `/healthz`, `Content-Length` & `chunked`, JSON & `x-www-form-urlencoded`, ボディ上限・タイムアウト保護）。 |
| **Relay** | [relay.py](../src/bots/github_pr/relay.py) | `asyncio.open_connection` + TLS によるアウトバウンド SSE クライアント（`smee.io` 等のフラット/ネスト形式対応、chunked SSE デコード、リダイレクト追従、`Last-Event-ID`、指数バックオフ再接続）。 |
| **Outputs** | [outputs.py](../src/bots/github_pr/outputs.py) | `github.pr.handled` イベント JSON 生成、`when` フィルタ、`command` / `webhook` / `jsonl` Sink 配信、`${ENV_VAR}` 展開。 |
| **CLI** | [cli.py](../src/bots/github_pr/cli.py) / [__main__.py](../src/bots/github_pr/__main__.py) | `init` / `validate` / `list` / `replay` / `run` サブコマンドとシグナル制御。 |
