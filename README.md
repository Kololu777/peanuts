# Peanuts

**Peanuts** は、既存の AI エージェント CLI（`claude` / `codex` / `agy`）を **サブスクリプション認証のまま** 組み合わせて使うための、マルチエージェント・オーケストレーターと独立周辺ツール群のモノレポです。

対話しながら並列開発を進める **Orchestrator** と、単体でも組み合わせてでも使える **Python 標準ライブラリ完結の 3 系統（Bots / Hooks / Skills）** で構成されています。

```mermaid
flowchart TB
    USER["開発者 / チーム"]

    subgraph ORCH["対話オーケストレーション"]
        P1["Peanuts Orchestrator\n(peanuts)\n親-子並列委譲・Worktree統合・TUI / Web"]
    end

    subgraph MICRO["完全独立マイクロサービス群 (Python 3.11+ 標準ライブラリのみ)"]
        BOTS["Bots (常駐・イベント駆動)\npeanuts-bot-cron\npeanuts-bot-github-pr\npgit (peanuts-git)\nprss (peanuts-bot-rss)"]
        HOOKS["Hooks (ライフサイクル割込)\npeanuts-hook-artifacts\npeanuts-hook-report"]
        SKILLS["Skills (手順 + 補助 CLI)\npeanuts-skill-report\npeanuts-skill-dead-code\npeanuts-skill-gh-ci\npeanuts-skill-local-ci\nplsh (peanuts-polisher)\npter (peanuts-tester)\nswep (peanuts-sweeper)"]
    end

    CLIS["AI エージェント CLI\nClaude Code (claude) / Codex (codex) / Antigravity (agy)"]

    USER <--> P1
    P1 --> CLIS
    BOTS --> CLIS
    CLIS <--> HOOKS
    CLIS <--> SKILLS
```

---

## やりたいことから選ぶ

Peanuts は必要なコンポーネントだけを選んで導入できます。

| やりたいこと | 使うコンポーネント | CLI コマンド | ガイド | 設計書 |
| --- | --- | --- | --- | --- |
| 親エージェントから複数の子エージェントへ並列・再帰委譲し、Git Worktree で安全に統合したい | **Orchestrator** | `peanuts` | [ガイド](docs/orchestrator-guide.md) | [設計書](docs/architecture.md) |
| cron 式で定期的にコマンドや AI CLI を巡回実行したい（ジョブ別メモリ付き） | **Cron Bot** | `peanuts-bot-cron` | [ガイド](src/bots/cron/README.md) | [設計書](docs/bots-cron-architecture.md) |
| GitHub PR・レビュー・コメント・CI チェックを非ポーリングでリアルタイム監視したい | **GitHub PR Bot** | `peanuts-bot-github-pr` | [ガイド](src/bots/github_pr/README.md) | [設計書](docs/bots-github-pr-architecture.md) |
| `git push` 後の CI 監視・CodeRabbit/Codex レビュー回収・PR 作成・修正パッチ提案／自動修正を裏の Sub-Agent に任せたい | **PGit Bot** | `pgit` / `peanuts-git` | [ガイド](src/bots/pgit/README.md) | [設計書](docs/bots-pgit-architecture.md) |
| RSS/Atom/JSON Feed の安全なローカル巡回と、非 RSS サイトの巡回を Claude Cloud / Codex Cloud（専用 GitHub PR 経由）へ安全に委譲したい | **RSS Bot** | `prss` / `peanuts-bot-rss` | [ガイド](src/bots/rss/README.md) | [設計書](docs/bots-rss-architecture.md) |
| 大規模な作業が終わったら自動で人間向け HTML 報告書を作り、共通フォルダへ保存したい | **自動レポート化パイプライン**<br>(`report_hook` → `report_skill` ＋ `artifacts_hook`) | `peanuts-hook-report`<br>`peanuts-skill-report`<br>`peanuts-hook-artifacts` | [連携ガイド](docs/workflow-auto-report.md) | [全体設計](docs/overview-architecture.md) |
| Python / JS・TS / Rust の未使用コード候補を収集し、誤検知を除いて安全に削除したい | **Dead Code** | `peanuts-skill-dead-code` | [ガイド](src/skills/dead_code/README.md) | [設計書](docs/skills-dead-code-architecture.md) |
| PR の GitHub CI（Actions / Buildkite 等）のジョブ・ステップ状態と失敗ログを 1 コマンドで確認したい | **GH CI Check** | `peanuts-skill-gh-ci` | [ガイド](src/skills/gh_ci/README.md) | [設計書](docs/skills-gh-ci-architecture.md) |
| ハードニング済み Docker / VM（ローカル・GCP）で安全にローカル＆Self-Hosted CI を回し GitHub PR へ結果を返したい | **Local CI** | `peanuts-skill-local-ci` | [ガイド](src/skills/local_ci/README.md) | [設計書](docs/skills-local-ci-architecture.md) |
| Pytest / Vitest / Cargo のテスト＆カバレッジ（JUnit / Cobertura / LCOV）を統一フォーマット・PR Markdown・ベースライン差分で集計したい | **Tester** | `pter` / `peanuts-tester` | [ガイド](src/skills/tester/README.md) | - |
| Python / TS・JS / Rust の lint・型チェック・フォーマットを BYOT 統一出力で一括検証したい | **Sweeper** | `swep` / `peanuts-sweeper` | [ガイド](src/skills/sweeper/README.md) | - |
| Python ファイル内の細かな荒さ（単一呼び出し補助関数・同一出力のスマート記法）を AST ＋ 軽量モデル並列で自動整理＆エスカレーションしたい | **Polisher** | `plsh` / `peanuts-skill-polish` | [ガイド](src/skills/polisher/README.md) | [設計書](docs/skills-polisher-architecture.md) |
| 作業報告書や設計図解のスタンドアロン HTML の保存先を全 AI CLI で自動統一したい | **Artifacts Hook** | `peanuts-hook-artifacts` | [ガイド](src/hooks/artifacts_hook/README.md) | [全体設計](docs/overview-architecture.md) |

---

## 動作要件とインストール

### 前提条件

- **Python**: 3.11 以上（開発・推奨は 3.12）
- **AI CLI**（利用するプロバイダのみ・事前ログイン済みであること）:
  - Claude Code CLI (`claude`)
  - OpenAI Codex CLI (`codex`)
  - Antigravity CLI (`agy`)
  - ※ Orchestrator はオフライン検証用の `mock` プロバイダを同梱しています。
- **Node.js**（Orchestrator の Web UI をビルドする場合のみ）: 22.12 以降（22 系 / 24 系）

### インストール方法

`pyproject.toml` にすべての CLI エントリーポイントを定義しているため、`uv` または `pipx` でまとめて導入できます。

```bash
# 1. uv で常駐インストール（推奨）
uv tool install .

# 2. 開発中の変更を即反映したい場合（editable インストール）
uv tool install --editable .

# 3. pipx を使う場合
pipx install .

# 4. インストールせずに単発実行したい場合（uvx）
uvx --from . peanuts --provider mock
```

> **依存ゼロで動かす場合（Bots / Hooks / Skills）**:
> `src/bots`・`src/hooks`・`src/skills` 配下は **Python 3.11+ の標準ライブラリのみ** で動作します。外部パッケージを入れずに、`PYTHONPATH=src python3 -m bots.cron --help` のように直接実行することもできます。

---

## 設定ファイルとデータの標準配置

Peanuts の各ツールは、OS 標準の XDG 規約に沿った配置を前提に設計されています（すべて `-c` / `--dir` オプションや環境変数で任意に変更可能です）。

| 種別 | 推奨パス | 用途 |
| --- | --- | --- |
| 設定ファイル | `~/.config/peanuts/<name>.toml` | Bot / Hook / App の TOML 設定（シークレットは `${ENV_VAR}` で参照） |
| 実行状態・キャッシュ | `~/.cache/peanuts-report-hook/` 等 | 発火履歴、プリンターテストのレシート、重複排除・CI 状態ファイル |
| ユーザーデータ | `~/.local/share/peanuts-artifacts/artifacts/` | 作業報告書や図解などのスタンドアロン HTML 成果物の保存先 |
| リポジトリ単位データ | `<repo>/.peanuts/` | Orchestrator の SQLite セッション DB・子エージェント用 Git Worktree |

---

## リポジトリ構成

```text
peanuts/
├── src/
│   ├── peanuts1/        # 対話型マルチエージェント・オーケストレーター本体 (FastAPI + Textual TUI + Web)
│   ├── bots/            # 常駐・イベント駆動 Bot 群 (cron, github_pr)
│   ├── hooks/           # AI CLI ライフサイクル自動割込 Hook 群 (artifacts_hook, report_hook)
│   └── skills/          # エージェントスキル (SKILL.md) + 補助 CLI 群 (report_skill, dead_code, gh_ci, local_ci, tester, sweeper)
├── web/                 # Orchestrator 用 React / TypeScript フロントエンド
├── spec/                # TLA+ 形式仕様とモデル検査設定 (Orchestrator / MergeQueue / Completion)
├── docs/                # 全体設計書・個別設計書・ガイド・MkDocs フック
└── tests/               # ユニット・結合・独立性 (AST) テスト群
```

設計思想・依存境界・CLI 命名規約・コンポーネント間契約の全体像は [全体設計 (System Architecture)](docs/overview-architecture.md) を参照してください。

---

## 開発・検証コマンド

```bash
# 開発依存を同期
uv sync --python 3.12

# Lint & 型チェック
uv run ruff check src tests
uv run ty check

# テスト実行
uv run pytest

# ドキュメントポータルをローカルプレビュー (http://127.0.0.1:8000/)
uv run --group docs mkdocs serve
```
