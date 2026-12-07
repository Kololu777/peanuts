# Peanuts Orchestrator 設計書 (`src/peanuts1`)

OpenAI **dots** に着想を得た、**親エージェント（Root Mediator）** が人間と複数の **子エージェント（Claude Code CLI / Codex CLI / Antigravity CLI）** を仲介するマルチエージェント・オーケストレーターの設計書です。

操作方法・CLI オプションは [Peanuts Orchestrator ガイド](orchestrator-guide.md) を参照してください。

---

## 1. アーキテクチャ概要

- **サブスク認証前提**: API キー課金ではなく、ログイン済みの `claude` / `codex` / `agy` CLI を非対話ストリーミング実行します（オフライン検証用の `mock` プロバイダ同梱）。
- **ノンブロッキング親＋再帰的委譲**: 親エージェント（`depth=0`）は複数テーマを子エージェントへ並列委譲した直後に `IDLE` へ戻り、次の依頼を継続受付できます。子エージェント（`depth>=1`）は最大深度 `MAX_DEPTH` の範囲内で孫エージェントへ再帰委譲できます。
- **SQLite 永続化マルチターン**: エージェントツリー、プロバイダ側 `session_id` / `thread_id`、会話履歴、委譲状態、質問、シーケンス番号（`seq`）付きイベントログを SQLite に永続化します。
- **TUI と Web の共通 API**: Textual TUI と React フロントエンドはバックエンド内部を import せず、同一の FastAPI REST + WebSocket 契約のみを介して接続します。

```mermaid
flowchart LR
    subgraph Clients["Clients (差し替え可能)"]
        TUI["Textual TUI\n(peanuts tui)"]
        WEB["Web + React\n(REST + WS)"]
    end

    subgraph Server["FastAPI Backend (peanuts serve)"]
        REST["REST API\n/api/v1/*"]
        WS["WebSocket Stream\n/api/v1/ws?after_seq=N"]
    end

    subgraph Core["Orchestrator Core (TLA+ 検証済み状態機械)"]
        ORCH["Orchestrator\n状態遷移・キュー・再帰深度制御"]
        DB["SQLite Repository\nagents / messages / delegations / events"]
        BUS["EventBus\n永続イベント配信"]
        GIT["GitOps / MergeQueue\nWorktree 分離・単一 Integrator"]
    end

    subgraph Runners["CLI Agent Runners (サブスク認証)"]
        CLAUDE["ClaudeRunner\nclaude -p --output-format stream-json --resume"]
        CODEX["CodexRunner\ncodex exec --json [resume]"]
        AGY["AgyRunner\nagy -p --output-format stream-json --resume"]
        MOCK["MockRunner\nオフライン / テスト用"]
    end

    TUI <-->|HTTP / WS| REST
    TUI <-->|WS Events| WS
    WEB <-->|HTTP / WS| REST
    WEB <-->|WS Events| WS

    REST --> ORCH
    WS --> BUS
    ORCH --> DB
    ORCH --> BUS
    ORCH --> GIT
    ORCH --> CLAUDE
    ORCH --> CODEX
    ORCH --> AGY
    ORCH --> MOCK
```

---

## 2. 状態遷移図 (State Transition Diagrams)

### 2.1 エージェント状態遷移 (`AgentStatus`)

すべてのエージェント（親・子・孫）は、TLA+ 仕様（[spec/PeanutsOrchestrator.tla](../spec/PeanutsOrchestrator.tla)）で検証された共通の状態機械に従います。

> **最重要不変条件 (`NoConcurrentResume`)**: 同一エージェントに対して同時に 2 つ以上の CLI ターン（`--resume`）は絶対に実行されません。

```mermaid
stateDiagram-v2
    [*] --> IDLE : AgentCreated (depth <= MAX_DEPTH)

    IDLE --> RUNNING : DequeueTurn\n(inbox非空・ロック獲得)

    RUNNING --> IDLE : Action=reply\nまたは Root の Action=delegate\n(親はノンブロッキングで IDLE へ戻る)
    RUNNING --> WAITING_CHILD : 非 Root 子の Action=delegate\n(孫委譲の完了待ち)
    RUNNING --> WAITING_HUMAN : Action=ask_human\n(人間への確認質問を発行)
    RUNNING --> FAILED : RunnerError / Timeout

    WAITING_CHILD --> IDLE : AllGrandchildrenSettled\n(全孫タスク完了を inbox へ集約)

    WAITING_HUMAN --> IDLE : HumanAnswered\n(回答を inbox に投入)
    WAITING_HUMAN --> WAITING_CHILD : HumanAnsweredForChild\n(子へ回答を転送し完了待ちへ戻る)

    FAILED --> IDLE : RetryOrReset\n(人間または親による再試行)
```

### 2.2 委譲タスク状態遷移 (`DelegationStatus`)

親→子、子→孫の委譲 1 件ごとのライフサイクルです。

```mermaid
stateDiagram-v2
    [*] --> PENDING : CreateDelegation\n(depth[caller] < depth[callee] <= MAX_DEPTH)

    PENDING --> IN_PROGRESS : CalleeStartsTurn
    IN_PROGRESS --> NEEDS_HUMAN : CalleeAsksHuman\n(親経由で人間にエスカレーション)
    NEEDS_HUMAN --> IN_PROGRESS : HumanAnswers\n(回答を受け取り再開)

    IN_PROGRESS --> DONE : CalleeReplies\n(結果を caller の inbox へ通知)
    IN_PROGRESS --> FAILED : CalleeErrors\n(エラーを caller の inbox へ通知)

    PENDING --> CANCELLED : CancelRequested
    IN_PROGRESS --> CANCELLED : CancelRequested
    NEEDS_HUMAN --> CANCELLED : CancelRequested

    DONE --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
```

---

## 3. シーケンス図 (Sequence Diagrams)

### 3.1 並列委譲＋子から孫への再帰委譲＋非同期集約

```mermaid
sequenceDiagram
    actor Human as 人間 (TUI / React)
    participant API as FastAPI + EventBus
    participant DB as SQLite DB
    participant Root as 親 Agent (depth=0, Claude)
    participant ChildA as 子 Agent A (depth=1, Codex / theme:auth)
    participant ChildB as 子 Agent B (depth=1, Claude / theme:docs)
    participant Grand as 孫 Agent (depth=2, Codex / theme:auth-test)

    Human->>API: POST /api/v1/messages ("認証バグ修正と API ドキュメント更新")
    API->>DB: Save message & append Event(seq=1)
    API-->>Human: WS Event: human_message_received
    API->>Root: Enqueue turn (IDLE -> RUNNING)

    Root->>Root: claude -p ... --output-format stream-json [--resume sid]
    Root-->>API: Action: delegate([theme:auth -> codex, theme:docs -> claude])
    API->>DB: Create ChildA, ChildB & Delegations (Root: RUNNING -> IDLE)
    API-->>Human: WS Event: delegation_created (ChildA, ChildB)

    par 並列実行 (各 Agent は独立 CLI プロセス + 独立 Worktree)
        API->>ChildA: codex exec --json (auth バグ調査)
        ChildA-->>API: Action: delegate([theme:auth-test -> codex])
        API->>DB: Create Grand (depth=2 <= MAX_DEPTH), ChildA -> WAITING_CHILD
        API->>Grand: codex exec --json (回帰テスト作成)
        Grand-->>API: Action: reply("テスト作成完了")
        API->>DB: Save thread_id & Delegation DONE
        API->>ChildA: codex exec --json resume <tid> (孫の結果を統合)
        ChildA-->>API: Action: reply("認証バグ修正＋テスト通過")
    and
        API->>ChildB: claude -p --output-format stream-json (ドキュメント更新)
        ChildB-->>API: Action: reply("API ドキュメント更新完了")
    end

    Note over API,Root: 完了通知を Root の inbox へ投入 -> Root が順次統合報告
    API->>Root: claude -p --resume <root_sid> (ChildA / ChildB の結果を統合)
    Root-->>API: Action: reply("両方完了しました: ...")
    API->>DB: Save reply & Root -> IDLE
    API-->>Human: WS Event: agent_message (統合レポート)
```

### 3.2 子エージェントからの人間への確認（仲介ループ）

```mermaid
sequenceDiagram
    actor Human as 人間 (TUI / React)
    participant API as FastAPI + Orchestrator
    participant Root as 親 Agent (depth=0)
    participant Child as 子 Agent (depth=1)

    Child-->>API: Action: ask_human("DB マイグレーションの破壊的変更を許可しますか？", options)
    API->>API: Child: RUNNING -> WAITING_HUMAN\nDelegation: IN_PROGRESS -> NEEDS_HUMAN
    API-->>Human: WS Event: human_question_created (question_id, agent_id, options)

    Human->>API: POST /api/v1/questions/{id}/answer ("はい、開発 DB なので OK")
    API->>API: Question RESOLVED\nChild: WAITING_HUMAN -> IDLE -> RUNNING\nDelegation: NEEDS_HUMAN -> IN_PROGRESS
    API->>Child: --resume <child_sid> ("人間の回答: はい、開発 DB なので OK")
    Child-->>API: Action: reply("マイグレーション完了しました")
    API->>Root: 子の完了結果を通知 -> 親が人間へ最終報告
    API-->>Human: WS Event: agent_message
```

---

## 4. TLA+ による形式検証

並行実行・再帰委譲・Worktree マージの安全性を担保するため、実装前に TLC モデルチェッカーで全状態探索を行っています。

### 4.1 オーケストレータ状態機械 (`spec/PeanutsOrchestrator.tla`)

| プロパティ | 種別 | 保証する内容 |
| --- | --- | --- |
| `TypeOK` | Safety | 全エージェント・委譲・キュー・質問の状態が定義域内に収まる |
| `DepthBound` | Safety | すべてのアクティブエージェントは `depth <= MaxDepth` を満たす（無限再帰防止） |
| `StrictTreeHierarchy` | Safety | すべての委譲は `depth[caller] < depth[callee]` かつ非巡回（デッドロック防止） |
| `NoConcurrentResume` | Safety | 同一エージェントに同時に実行中のターンは最大 1 つ（`--resume` 競合防止） |
| `WaitingChildConsistency` | Safety | `WAITING_CHILD` 状態と未完了の子委譲の存在が同値（永久ハング防止） |
| `WaitingHumanConsistency` | Safety | `WAITING_HUMAN` 状態と未回答の質問の存在が同値 |
| `RootNeverBlockedOnChildren` | Safety | 親エージェント（`root`）は子委譲でブロックされず常に新テーマを受付可能 |
| `ChildCallerWaitsForGrandchildren` | Safety | 非ルート子エージェントが孫に委譲中は必ず `WAITING_CHILD`（不完全な中間返信を防止） |
| `AtMostOneActiveIncomingDelegation` | Safety | 同一子エージェントが同時に複数のアクティブ委譲を持たない |
| `AllDelegationsEventuallySettle` | Liveness | 弱公平性のもと、すべてのアクティブ委譲は最終的に `DONE` / `FAILED` / `CANCELLED` へ収束 |
| `AllQuestionsEventuallyResolved` | Liveness | すべての未回答質問は最終的に解消される |
| `WaitingParentEventuallyWakes` | Liveness | `WAITING_CHILD` の子エージェントは全孫委譲完了後に必ず起床する |

> **TLC 検証実績**: `MaxDepth=2`, `MaxDelegations=2`, `MaxHumanRequests=2`, `MaxQuestionsPerTurn=1` で **16,821 状態生成 / 5,505 独立状態** を全探索し、エラー 0 件で通過。

### 4.2 Worktree 分離 + 単一 Integrator (`spec/PeanutsMergeQueue.tla`)

並列コーディング時のファイル競合を防ぐため、以下を [spec/PeanutsMergeQueue.tla](../spec/PeanutsMergeQueue.tla) で検証しています：

- **起動時ブランチ排他ロック (`flock`)**: `<git-common-dir>/peanuts-locks/<branch-hash>.lock` により、同一リポジトリ・同一ブランチでの二重起動を拒否。
- **開いたブランチ＝親ブランチ**: 子エージェントは `.peanuts/worktrees/<agent_id>`（ブランチ `peanuts/<theme>-<id>`）で独立作業し、ターン終了時に自動コミットして `merge_jobs` キューへ投入。
- **単一 Integrator（Single-Writer）**: 親ブランチへ書き込むのは専用 `integrator` 1 体のみ。ベース作業ツリーが dirty な間は `WAITING_CLEAN_BASE` で待機し、コンフリクト時は AI が解消を試み、失敗時は `git merge --abort` でロールバック。

> **TLC 検証実績**: **759 状態生成 / 378 独立状態** を全探索し、`SingleIntegratorWriter`・`NeverMergeIntoDirtyBase`・`CleanBaseWhenIntegratorIdle`・`DisjointWorkerBranches` および活性条件 2 件をエラー 0 件で通過。

---

## 5. REST + WebSocket API 契約

TUI と Web フロントエンドは以下の HTTP / WebSocket 契約のみを利用します。

| エンドポイント | 用途 |
| --- | --- |
| `GET /api/v1/health` | サーバー疎通・利用可能 CLI プロバイダ一覧の確認 |
| `GET /api/v1/state` | 全エージェントツリー・テーマ一覧・未回答質問・最新 `seq` のスナップショット取得 |
| `POST /api/v1/messages` | 人間から親エージェント（または特定エージェント）へメッセージ送信 |
| `GET /api/v1/agents/{agent_id}/messages` | 指定エージェントのマルチターン会話履歴取得 |
| `POST /api/v1/questions/{question_id}/answer` | `WAITING_HUMAN` の質問へ回答 |
| `POST /api/v1/agents/{agent_id}/retry` | `FAILED` エージェントの再試行 |
| `POST /api/v1/delegations/{delegation_id}/cancel` | 実行中・待機中委譲のキャンセル |
| `WS /api/v1/ws?after_seq=N` | シーケンス番号付きイベントストリーム（再接続時の取りこぼしなし） |
| `GET /openapi.json` | OpenAPI スキーマ（`openapi-typescript` 等によるフロントエンド型生成に対応） |

---

## 6. 主要モジュール構成

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Orchestrator / StateMachine** | [orchestrator.py](../src/peanuts1/orchestrator.py) / [state_machine.py](../src/peanuts1/state_machine.py) | 状態遷移ルール、イベントループ、並列・再帰委譲、質問仲介 |
| **GitOps** | [git_ops.py](../src/peanuts1/git_ops.py) | ブランチ排他ロック、子エージェント用 Worktree 作成、単一 Integrator マージ制御 |
| **DB / Sessions** | [db.py](../src/peanuts1/db.py) / [sessions.py](../src/peanuts1/sessions.py) | SQLite 永続化・イベント `seq` 管理・複数セッション DB 切替 |
| **Runners** | [src/peanuts1/runners/](../src/peanuts1/runners) | `claude` / `codex` / `agy` / `mock` の CLI 起動とストリーミング解析 |
| **Server / Client / TUI** | [server.py](../src/peanuts1/server.py) / [client.py](../src/peanuts1/client.py) / [tui.py](../src/peanuts1/tui.py) | FastAPI バックエンド、REST/WS クライアント、Textual TUI |
| **Web Frontend** | [web/](../web) | React / TypeScript ワークスペース UI（ビルド済み成果物は `src/peanuts1/_web/` に同梱） |
