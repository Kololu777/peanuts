# Skills ガイド (`src/skills`)

`src/skills/` は、AI エージェント（`agy` / Claude Code / Codex CLI）に手順や品質基準を教える **スキル定義（`SKILL.md` ＋リファレンス）** と、LLM が苦手な客観的事実収集を担う **専用補助 CLI** を 1 セットで管理するパッケージ群です。

- **決定的な収集は CLI、文脈判断は LLM**: `git diff` 集計や静的解析ツール実行を補助 CLI に任せ、エージェントは解釈・編集・安全な判断に集中します。
- **依存ゼロ**: すべての補助 CLI は Python 3.11+ 標準ライブラリのみで動作します。
- システム全体の設計原則とマルチ CLI 配布規約は [全体設計 (System Architecture)](../../docs/overview-architecture.md) を参照してください。

---

## 提供中の Skill パッケージ

| Skill パッケージ | CLI コマンド | 役割 | ガイド | 設計書 |
| --- | --- | --- | --- | --- |
| **Report Skill** | `peanuts-skill-report` | 人間レビュー向け作業報告書 HTML を書く `report-skill` 配布・Git 変更事実収集（`collect`）・フロー疎通診断（`check-flow`） | [Report Skill ガイド](report_skill/README.md) | [Report Skill 設計書](../../docs/skills-report-skill-architecture.md) |
| **Dead Code** | `peanuts-skill-dead-code` | Python / JS・TS / Rust のデッドコード候補収集 CLI ＋ 誤検知精査＆安全削除スキル `dead-code-sweep` | [Dead Code ガイド](dead_code/README.md) | [Dead Code 設計書](../../docs/skills-dead-code-architecture.md) |
| **GH CI Check** | `peanuts-skill-gh-ci` | `gh` CLI（＋任意 Buildkite API）で PR の CI ステータス・ステップ・アノテーション・失敗ログ抜粋を確認する CLI ＋ `gh-ci-check` スキル | [GH CI Check ガイド](gh_ci/README.md) | [GH CI Check 設計書](../../docs/skills-gh-ci-architecture.md) |
| **Local CI** | `peanuts-skill-local-ci` | ハードニング済み Docker / `act` / VM（ローカル・GCP）で隔離 CI 実行＋GitHub Commit Status 書き戻しを行う CLI ＋ `local-ci-run` スキル | [Local CI ガイド](local_ci/README.md) | [Local CI 設計書](../../docs/skills-local-ci-architecture.md) |
| **Sweeper** | `swep` / `peanuts-sweeper` | BYOT 静的解析タスクランナー兼 Unified Output Converter（`peanuts.sweeper.v1`） | [Sweeper ガイド](sweeper/README.md) | - |
| **Tester** | `pter` / `peanuts-tester` | BYOT テスト＆カバレッジ実行ランナー兼 Unified Output Converter（`pytest` / Cobertura XML / LCOV / Vitest / Cargo、`--diff`・ベースライン比較対応） | [Tester ガイド](tester/README.md) | - |
| **Polisher** | `plsh` / `peanuts-skill-polish` | AST 参照ロック＋軽量モデル並列 Scout（`agy` サブスク）で 1 ファイル完結の細かな荒さを Hunk 検証付き自動修正＆上位エスカレーションする CLI ＋ `code-polish` スキル | [Polisher ガイド](polisher/README.md) | [Polisher 設計書](../../docs/skills-polisher-architecture.md) |

---

## 最短スタート

### 1. `report_skill` を 3 CLI へ導入＆確認する

```bash
# agy / Claude Code / Codex へ report-skill を配置
peanuts-skill-report install-skill --providers agy,claude,codex --scope global

# report_hook -> report_skill と出力ディレクトリの準備状態を一括診断
peanuts-skill-report check-flow --providers agy,claude,codex --scope global

# 現在のワークスペースの変更ファクトを集計
peanuts-skill-report collect
```

### 2. `dead_code` で未使用コード候補を洗い出す

```bash
# リポジトリ全体を自動言語判定して Markdown 一覧を出力
peanuts-skill-dead-code --root . --format markdown

# 特定ディレクトリを素早くスキャン (2 パス目の test_only 差分を省略)
peanuts-skill-dead-code --root . --scope src/ --fast --format markdown
```

### 3. `gh_ci` で PR の CI 状況・失敗ログを確認する

```bash
# 現在のブランチの PR の CI 状況（失敗ステップ・アノテーション・ログ抜粋付き）
peanuts-skill-gh-ci status

# リポジトリ内の失敗中 PR 一覧
peanuts-skill-gh-ci list --only failing
```

### 4. `local_ci` で隔離ローカル / Self-Hosted CI を回す

```bash
# スターター `.peanuts-ci.toml` を作成し、ハードニング済みコマンドを確認
peanuts-skill-local-ci init --allowed-user Kololu777
peanuts-skill-local-ci run --dry-run

# 隔離 Docker で実行し、任意で GitHub PR へ Commit Status を書き戻す
peanuts-skill-local-ci run --from-working-tree
```
