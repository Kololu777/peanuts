# Peanuts 全体設計 (System Architecture)

Peanuts リポジトリ全体の責務分割、依存境界、CLI 規約、およびコンポーネント間連携の設計仕様です。
個別の内部設計は各コンポーネントの設計書を参照してください。

---

## 1. 2 つの実行モデルと 4 つのレイヤー

Peanuts は、人間の関与スタイルと実行形態に応じて **対話オーケストレータ（`peanuts1`）** と **完全独立マイクロサービス群（`bots` / `hooks` / `skills`）** を明確に分離しています。

```mermaid
flowchart TB
    subgraph LAYER_INTERACTIVE["対話型レイヤー (FastAPI / Textual / React / SQLite)"]
        ORCH["peanuts1\n親-子並列委譲・Worktree 分離・単一 Integrator 統合"]
    end

    subgraph LAYER_MICRO["独立マイクロサービス層 (Python 3.11+ 標準ライブラリのみ / 相互依存ゼロ)"]
        direction LR
        BOTS["src/bots/\n常駐プロセス\n時刻・Webhook 等を待受"]
        HOOKS["src/hooks/\n単発プロセス\nSessionStart / Stop で割込"]
        SKILLS["src/skills/\nSKILL.md + 補助 CLI\n事実収集と手順標準化"]
    end

    ORCH ---|"独立 (import 禁止)"| BOTS
    BOTS -.->|"stdin JSON / Webhook / JSONL"| EXT["外部サービス / 別 CLI"]
    HOOKS -.->|"stdout JSON (continue / block / inject)"| SKILLS
```

### 4 レイヤーの責務定義

| レイヤー | パス | 起動形態 | 主な責務 | 依存方針 |
| --- | --- | --- | --- | --- |
| **Orchestrator** | `src/peanuts1/` | 常駐サーバー / TUI | 人間と複数 AI CLI の並列・再帰対話、Worktree 分離、マージキュー制御 | FastAPI, Textual, SQLite, React |
| **Bots** | `src/bots/<name>/` | 常駐プロセス | 時間・GitHub Webhook 等の外部イベントをトリガーにコマンドや AI CLI を自律実行 | **Python 標準ライブラリのみ** |
| **Hooks** | `src/hooks/<name>/` | 単発プロセス | AI CLI のライフサイクルフック（`SessionStart` / `Stop` 等）でルール注入や軽量計測・割込判定 | **Python 標準ライブラリのみ** |
| **Skills** | `src/skills/<name>/` | オンデマンド | LLM が苦手な「正確な事実収集」を補助 CLI で行い、判断・編集手順を `SKILL.md` で定義 | **Python 標準ライブラリのみ** |

---

## 2. マイクロサービス層の設計原則

`src/bots`・`src/hooks`・`src/skills` の全コンポーネントは、以下の 4 原則に従います。

### 2.1 完全独立（外部依存ゼロ・コンポーネント間結合の禁止）

- 各コンポーネントは原則 `src/<category>/<name>/` 内で完結します。
- サードパーティ Python パッケージだけでなく、`peanuts1`・他カテゴリ・同一カテゴリ内の別コンポーネント（例: `bots.cron` から `bots.github_pr`）への `import` も禁止します。
- コンポーネント同士の直接参照による暗黙結合を排除するため、原則として共通ユーティリティを共有パッケージへ括り出しません。ただし、Python 標準ライブラリのみで実装された内部共通モジュール `src/skills/_common/` に限り、同一カテゴリ内（`src/skills/` 配下）での利用を許可します。
- この境界は各コンポーネント配下の `tests/<category>/<name>/test_independence.py` および `tests/skills/_common/test_independence.py` による **AST 静的検査** で継続的に強制され、stdlib-only であることが保証されます。

### 2.2 プロセス境界での疎結合契約

コンポーネント間の連携は Python 関数呼び出しではなく、標準入出力・ファイル・HTTP の明示的な契約で行います。

| 連携パターン | 契約形式 | 代表例 |
| --- | --- | --- |
| **Bot → 外部 / 別 CLI** | Output Sinks（`command` の stdin JSON / `webhook` の HTTP POST / `jsonl` 追記） | `cron` / `github_pr` → Slack・監査ログ・任意 CLI |
| **AI CLI ↔ Hook** | stdin JSON 入力 → stdout JSON 判定出力（`continue` / `block` / `{}`） | `agy` / `claude` / `codex` ↔ `report_hook` |
| **Hook → Skill → HTML 出力** | 誘導プロンプト → `collect` 事実収集 → スタンドアロン HTML 保存 | `report_hook` → `report_skill`（＋ `artifacts_hook`） |

### 2.3 宣言的設定とシークレット分離

- 設定ファイルは Python 標準の `tomllib` で読み込み、未知キーの拒否・型検証・パス解決を厳格に行います。
- Webhook URL やシークレットトークンは TOML に直書きせず `${ENV_VAR}` プレースホルダで実行時に環境変数から展開します。
- すべての設定・状態・出力パスは CLI オプションまたは環境変数で上書き可能にし、特定マシン環境に依存しないポータビリティを保ちます。

### 2.4 障害分離と運用ガード

- 外部コマンドの失敗・タイムアウト・ネットワーク障害が発生しても、常駐プロセスやホスト CLI をクラッシュさせず構造化ログ・状態ファイルへ記録して安全に継続または終了します。
- 外部入力（GitHub PR タイトル等）を含むコマンド実行では配列形式による直接 `exec` を強制し、シェルインジェクションを防ぎます。
- 常駐プロセスは `SIGINT` / `SIGTERM` を受けた際に実行中タスクの完了を待つ Graceful Shutdown を実装します。

---

## 3. CLI 命名規約と環境変数

すべてのコンポーネントは一貫したコマンド体系とモジュール実行方式（`python3 -m <category>.<name>`）を提供します。

| カテゴリ | 正式コマンド | Python モジュール | 設定環境変数 | デフォルトポート |
| --- | --- | --- | --- | --- |
| **Orchestrator** | `peanuts` (`peanuts1`) | `peanuts1.cli` | — | `8765` |
| **Bots** | `peanuts-bot-cron` | `bots.cron` | `CRON_BOT_CONFIG` | — |
| **Bots** | `peanuts-bot-github-pr` | `bots.github_pr` | `GITHUB_PR_BOT_CONFIG` | `8787` |
| **Bots** | `peanuts-bot-pgit` (`pgit` / `peanuts-git`) | `bots.pgit` | `PGIT_CONFIG`（任意） | — |
| **Bots** | `peanuts-bot-rss` (`prss`) | `bots.rss` | `RSS_BOT_CONFIG`（任意） | — |
| **Hooks** | `peanuts-hook-artifacts` | `hooks.artifacts_hook` | `PEANUTS_ARTIFACTS_CONFIG` | — |
| **Hooks** | `peanuts-hook-report` | `hooks.report_hook` | `REPORT_HOOK_CONFIG` | — |
| **Skills** | `peanuts-skill-report` | `skills.report_skill` | `PEANUTS_ARTIFACTS_DIR` | — |
| **Skills** | `peanuts-skill-dead-code` | `skills.dead_code` | — | — |
| **Skills** | `peanuts-skill-gh-ci` | `skills.gh_ci` | `BUILDKITE_API_TOKEN`（任意） | — |
| **Skills** | `peanuts-skill-local-ci` | `skills.local_ci` | `PEANUTS_LOCAL_CI_CONFIG`（任意） | — |
| **Skills** | `peanuts-skill-polish` (`plsh`) | `skills.polisher` | — | — |

> **後方互換エイリアス**:
> 旧ディレクトリ構成（`src/tools/`）からの移行互換として、`peanuts-tool-report-hook`・`peanuts-tool-report-skill`・`peanuts-tool-dead-code` も引き続き `pyproject.toml` に定義されています。新規設定では上記の正式コマンドを使用してください。

---

## 4. マルチ AI CLI 対応マトリクス

Peanuts は `claude`（Claude Code CLI）・`codex`（OpenAI Codex CLI）・`agy`（Antigravity CLI）の 3 プロバイダを横断サポートします。方言差は各コンポーネント内のアダプタ層で吸収します。

| 項目 | Antigravity (`agy`) | Claude Code (`claude`) | Codex CLI (`codex`) |
| --- | --- | --- | --- |
| **非対話実行** | `agy -p --output-format stream-json [--resume]` | `claude -p --output-format stream-json [--resume]` | `codex exec --json [resume]` |
| **Stop Hook 継続判定** | `decision: "continue"` | `decision: "block"` | `decision: "block"` |
| **Stop Hook ループ防止キー** | `continuationActive` | `stop_hook_active` | `stop_hook_active` |
| **グローバルスキル配置先** | `~/.gemini/config/skills/<skill>/` | `~/.claude/skills/<skill>/` | `~/.codex/skills/<skill>/` |

---

## 5. 新規コンポーネント追加チェックリスト

`bots` / `hooks` / `skills` に新しいコンポーネントを追加する際は、以下を満たすように実装します。

1. `src/<category>/<name>/` 配下に全コードを収め、Python 標準ライブラリ以外を import しない。
2. `pyproject.toml` の `[project.scripts]` に `peanuts-<singular>-<name> = "<category>.<name>.cli:main"` を登録する。
3. `tests/<category>/<name>/test_independence.py` を配置し、AST 解析で依存ゼロを検証する。
4. ユーザー向けガイドを `src/<category>/<name>/README.md`、設計書を `docs/<category>-<name>-architecture.md` に作成する。
5. `docs/_mkdocs_hook.py` と `mkdocs.yml` にページを登録し、`uv run --group docs mkdocs build --strict` でリンク切れがないことを確認する。

---

## 6. 個別設計書一覧

- **Orchestrator**: [Peanuts Orchestrator 設計書](architecture.md)
- **Bots**:
  - [Cron Bot 設計書](bots-cron-architecture.md)
  - [GitHub PR Bot 設計書](bots-github-pr-architecture.md)
  - [PGit Bot 設計書](bots-pgit-architecture.md)
  - [RSS Bot 設計書](bots-rss-architecture.md)
- **Hooks**:
  - [Report Hook 設計書](hooks-report-hook-architecture.md)
- **Skills**:
  - [Report Skill 設計書](skills-report-skill-architecture.md)
  - [Dead Code 設計書](skills-dead-code-architecture.md)
  - [GH CI Check 設計書](skills-gh-ci-architecture.md)
  - [Local / Self-Hosted CI 設計書](skills-local-ci-architecture.md)
  - [Polisher 設計書](skills-polisher-architecture.md)
