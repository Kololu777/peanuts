# RSS Bot 設計書 (`src/bots/rss`)

`src/bots/rss`（`peanuts-bot-rss` / `prss`）の内部アーキテクチャ、ローカル Core とクラウド隔離巡回（Claude Cloud / Codex Cloud / 専用 GitHub PR リポ）の責務分離、セキュリティ境界、および `bots/cron` との連携仕様です。

使いかた・コマンドリファレンスは [RSS Bot ガイド](../src/bots/rss/README.md) を参照してください。

---

## 1. 設計方針

1. **完全独立（依存ゼロ）**: Python 3.11+ 標準ライブラリのみで実装し、`peanuts1`・他 Bot・外部ライブラリへ一切依存しません（`tests/bots/rss/test_independence.py` で AST 検証）。
2. **信頼境界の明確な二層分離**:
   - **ローカル Core（安全・決定的）**: RSS 2.0 / Atom 1.0 / JSON Feed 1.1 の純粋な取得・XML/JSON パース・重複排除・フィルタ・出力配信のみを担当します。外部 HTML の JavaScript 実行やブラウザ操作は一切行いません。
   - **クラウド隔離巡回（Untrusted Web 担当）**: 非 RSS サイトの閲覧やテーマ巡回など、不特定多数の Web ページを踏む処理はすべて **Claude Cloud** / **Codex Cloud** の隔離サンドボックスへ委譲します。
3. **統一データモデル（擬似フィード抽象化）**: クラウド巡回の出力を **JSON Feed 1.1 互換の単一 JSON ファイル（`feeds/<source>.json`）** に統一することで、重複排除・キーワードフィルタ・Output Sinks・ダイジェスト出力を通常 RSS と 100% 共通化します。
4. **`bots/cron` との疎結合連携**: 自前スケジューラを重複実装せず、ステートフルなワンショット CLI として設計し、定期実行・重複制御は [Cron Bot 設計書](bots-cron-architecture.md)（`peanuts-bot-cron`）に委譲します。

---

## 2. 全体アーキテクチャ

```mermaid
flowchart LR
    CRON["peanuts-bot-cron\n(定期起動・スケジュール管理)"] -->|"fetch / cloud dispatch / collect / digest"| CLI
    CFG["rss.toml\n(宣言的設定)"] --> CONFIG

    subgraph BOT["src/bots/rss (Python stdlib のみ / ローカル安全領域)"]
        CLI["cli.py\npeanuts-bot-rss / prss"]
        CONFIG["config.py\nTOML 厳格検証"]
        RUNNER["runner.py\nオーケストレーション"]
        SEC["security.py\nSSRF防御 / パス検証 / サニタイズ"]
        PARSER["parser.py\nRSS / Atom / JSON Feed 検証"]
        CLOUD["cloud.py\nClaude / Codex / GitHub PR アダプタ"]
        FILTER["filters.py\nキーワード抽出・除外"]
        STATE["state.py (SQLite)\n既読 / カーソル / PR・タスク追跡"]
        OUT["outputs.py\nwebhook / jsonl / command"]

        CLI --> CONFIG --> RUNNER
        RUNNER --> SEC
        RUNNER --> PARSER
        RUNNER --> CLOUD
        CLOUD --> SEC
        CLOUD --> PARSER
        RUNNER --> FILTER --> STATE --> OUT
    end

    subgraph CLOUD_SANDBOX["クラウド隔離環境 (外部サイト巡回はここだけ)"]
        CLAUDE["Claude Cloud\nCloud Scheduled Tasks"]
        CODEX["Codex Cloud\ncodex cloud exec/status/diff"]
        GHREPO["専用 GitHub Feed リポ\nPR (feeds/<name>.json のみ)"]
        CLAUDE -->|"PR作成"| GHREPO
        CODEX -->|"PR作成 or diff"| GHREPO
    end

    CLOUD -->|"APIトリガー / codex cloud exec"| CLAUDE
    CLOUD -->|"codex cloud exec"| CODEX
    GHREPO -.->|"GitHub API / gh api で\n指定 JSON blob のみ読取"| CLOUD
```

---

## 3. クラウド巡回と専用 GitHub PR 回収フロー

専用 GitHub リポジトリを仲介に使うことで、開発用リポジトリやローカルファイルシステムから完全に隔離されたまま、Claude Cloud / Codex Cloud の巡回結果を取り込めます。

```mermaid
sequenceDiagram
    autonumber
    participant Cron as peanuts-bot-cron
    participant Rss as peanuts-bot-rss (prss)
    participant Cloud as Claude Cloud / Codex Cloud
    participant Repo as 専用 GitHub Feed リポ
    participant DB as SQLite (state.py)

    Cron->>Rss: prss cloud dispatch
    Rss->>Cloud: 巡回ジョブ投入 (URL/テーマ + 厳格JSONスキーマ指示)
    Rss->>DB: cloud_tasks (status=pending) 保存

    Note over Cloud: 隔離サンドボックス内で対象サイトを巡回
    Cloud->>Repo: ブランチ rss/<name> に feeds/<name>.json のみ作成し PR オープン

    Cron->>Rss: prss cloud collect
    Rss->>Repo: GitHub API / gh api で PR 一覧 & 変更ファイル確認
    Rss->>Repo: head_sha の feeds/<name>.json blob のみ取得 (checkout/apply しない)
    Rss->>Rss: strict JSON Feed 検証 + URLスキーム検査 + HTML/制御文字サニタイズ
    Rss->>DB: items 重複排除保存 + processed_prs 記録 + cloud_tasks 完了更新
    Rss->>Rss: Output Sinks (per_item / digest) 配信
```

### 回収方式の優先順位 (`cloud_watch`)

1. **`github_repo` 設定時（推奨）**: 専用リポジトリの PR（`pr_state` / `pr_branch_prefix` / `pr_label` で絞り込み）から `output_file` の blob だけを GitHub REST API（または `gh api`）経由で読み取ります。ローカルへの `git checkout` やパッチ適用は一切行いません。
2. **`result_feed_url` 設定時**: HTTP(S) 上の JSON Feed を SSRF 検査＋条件付き GET（`ETag` / `Last-Modified`）付きで取得します。
3. **`provider = "codex_cloud"` 単体時**: `codex cloud status <TASK_ID>` で完了を検知し、`codex cloud diff <TASK_ID>` のユニファイド差分から **`output_file` 1 ファイル分の完全 JSON テキストのみ** をメモリ上で抽出します（`codex cloud apply` は実行しません）。

---

## 4. セキュリティ設計（二段防御）

| 脅威 | 対策 | 実装箇所 |
| --- | --- | --- |
| **Indirect Prompt Injection（外部 Web ページ経由の指示注入）** | 巡回プロンプトで未信頼データ扱いを明示し、`output_file` 以外の改変を禁止。さらにローカル側で厳格 JSON スキーマ検証・件数上限（200件）・文字数上限・HTML/制御文字除去を実施 | [cloud.py](../src/bots/rss/cloud.py), [parser.py](../src/bots/rss/parser.py), [security.py](../src/bots/rss/security.py) |
| **悪意あるパッチによるローカル汚染** | `codex cloud apply` や PR のローカル `git checkout` を禁止。単一相対 `.json` パスのみ許可（`..`・隠しディレクトリ・`.github/` を拒否） | [security.py](../src/bots/rss/security.py), [cloud.py](../src/bots/rss/cloud.py) |
| **SSRF（ローカル/クラウドメタデータへのアクセス）** | `http/https` のみ許可、DNS 解決後の loopback / private / link-local / multicast / reserved IP を拒否、リダイレクト先もホップ毎に再検証（上限 5 回）、レスポンス上限バイト数（既定 5MiB） | [security.py](../src/bots/rss/security.py) |
| **コマンドインジェクション** | Output Sink の `command` は配列形式 `exec` のみ許可（シェル文字列を拒否）。未信頼記事データは標準入力（stdin JSON）としてのみ渡す | [config.py](../src/bots/rss/config.py), [outputs.py](../src/bots/rss/outputs.py) |
| **シークレット漏洩** | Webhook URL・Routine トークン・Codex `env_id`・GitHub トークンは `${ENV_VAR}` 展開または環境変数名参照とし、TOML に直書きしない | [config.py](../src/bots/rss/config.py), [security.py](../src/bots/rss/security.py) |

---

## 5. モジュール構成とテスト

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Models** | [models.py](../src/bots/rss/models.py) | `FeedItem`・`SourceConfig`・`FetchResult`・`CloudTaskRecord` と決定的重複キー生成 |
| **Security** | [security.py](../src/bots/rss/security.py) | SSRF 防御付き HTTP クライアント、手動リダイレクト検証、`output_file` パス検証、HTML/制御文字サニタイズ、`${ENV_VAR}` 展開 |
| **Parser** | [parser.py](../src/bots/rss/parser.py) | RSS 2.0 / RSS 1.0 (RDF) / Atom 1.0 / JSON Feed 1.1 パーサ、クラウド出力向け `strict` スキーマ検証 |
| **Filters** | [filters.py](../src/bots/rss/filters.py) | 大文字小文字非依存の `include_keywords` / `exclude_keywords` フィルタ |
| **State** | [state.py](../src/bots/rss/state.py) | SQLite ストア（`sources`, `items`, `cloud_tasks`, `processed_prs`）、初回 `seed` モード、既読管理、検索クエリ |
| **Cloud** | [cloud.py](../src/bots/rss/cloud.py) | セキュリティ強化プロンプト生成、Codex Cloud (`exec`/`status`/`diff` 抽出)、Claude Cloud (API トリガー / pull-only)、GitHub PR blob 回収 |
| **Outputs** | [outputs.py](../src/bots/rss/outputs.py) | `rss.item.new` / `rss.digest` / `rss.source.error` の `webhook` / `jsonl` / `command` 配信 |
| **OPML** | [opml.py](../src/bots/rss/opml.py) | OPML 2.0 インポート（TOML 変換）・エクスポート |
| **Runner** | [runner.py](../src/bots/rss/runner.py) | `fetch` / `cloud dispatch` / `cloud collect` / Markdown・JSON ダイジェスト描画 / `cron-snippet` 生成 |
| **UI Server / Frontend** | [server.py](../src/bots/rss/server.py) / [frontend](../src/bots/rss/frontend) | Python stdlib `ThreadingHTTPServer` による `/api/v1/*` JSON API ＋ React/TypeScript SPA 配信（`prss ui`） |
| **Config / CLI** | [config.py](../src/bots/rss/config.py) / [cli.py](../src/bots/rss/cli.py) | `tomllib` 厳格読込、`peanuts-bot-rss` / `prss` サブコマンド群 |

### 自動テスト (`tests/bots/rss/`)

- `test_independence.py`: AST 解析により Python 標準ライブラリ＋`bots.rss` 以外の import 禁止を保証。
- `test_security.py`: SSRF（private/loopback IP・リダイレクト先・スキーム・サイズ上限）、`output_file` パストラバーサル防止、サニタイズ検証。
- `test_parser.py`: RSS 2.0 / RDF / Atom / JSON Feed・不正スキーム除去・`strict` クラウド検証。
- `test_config.py`: TOML 検証・未知キー拒否・プロバイダ別必須項目・シェルコマンド拒否。
- `test_cloud.py`: プロンプト生成、ユニファイド diff 単一ファイル抽出（部分 diff 拒否）、Codex Cloud / Claude Cloud / GitHub PR 回収フロー。
- `test_state_runner_cli.py`: SQLite シード・重複排除・ETag 304・実ローカル HTTP フィード取得・Output Sinks（Webhook/JSONL/Command）・OPML・`cron-snippet`・CLI エンドツーエンド検証。
