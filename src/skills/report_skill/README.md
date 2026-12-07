# Report Skill ガイド (`peanuts-skill-report`)

**Report Skill**（`skills.report_skill`）は、AI エージェントが人間にとってレビューしやすい作業報告書 HTML を作成するための **スキル定義（`report-skill`）** と、**Git 変更ファクト収集 CLI（`collect`）**、および **連携フロー診断 CLI（`check-flow`）** を提供する独立パッケージです。

自動レポート化パイプラインの取材・編集レイヤーを担いますが、単体でも「今回の作業報告書を作って」とエージェントへ依頼するだけで利用できます。

- 連携セットアップ手順: [自動レポート化パイプライン連携ガイド](../../../docs/workflow-auto-report.md)
- 内部構造と詳細設計: [Report Skill 設計書](../../../docs/skills-report-skill-architecture.md)

---

## 主な特徴

- **人間レビューに効く報告書構成（`skill/report-skill/SKILL.md`）**:
  - **30 秒サマリ & Out of Scope**: 何を変え、何を意図的に触っていないかを冒頭で明示。
  - **Review Hotspots（`HIGH` / `MED` / `LOW`）**: セキュリティ境界・破壊的変更・前提を置いた箇所を優先度付きで抽出。
  - **設計判断とトレードオフ（Why）**: 採用案だけでなく見送った代替案とその理由を明記。
  - **意味単位の変更マップ ＋ インライン SVG 影響図**: 単なるファイル羅列ではなく機能エリア単位で整理。
  - **正直な検証エビデンス**: 「実施して PASS した項目」と「**未検証・スキップした項目**」を分離して明示。
  - **インタラクティブ確認チェックリスト**: `localStorage` に進捗が残るチェックボックスと `#sec-*` セクションアンカー付き。
  - **Adaptive Depth**: 変更規模（`compact` / `standard` / `deep`）に応じて報告書の詳細度を自動調整。
  - **チャットは簡潔に保つ**: HTML 本体は共通の成果物フォルダへ直接保存し、チャットには 3 行サマリ＋`HIGH` 要確認箇所＋ファイルパスのみを返答。
- **実測ファクト収集 (`collect`)**:
  - `git status` / `git diff --numstat` / `git log` を集計し、機能エリア別の変更一覧と推奨 `depth_tier` を Markdown または JSON で出力します。
- **連携フロー診断 (`check-flow`)**:
  - `report-skill`・成果物出力ディレクトリ・`report-hook` CLI の準備状態を一括診断します。

---

## クイックスタート

```bash
# 1. agy / Claude Code / Codex に `report-skill` を配置
peanuts-skill-report install-skill --providers agy,claude,codex --scope global

# 2. 自動レポート化フローの準備状態をチェック
peanuts-skill-report check-flow --providers agy,claude,codex --scope global

# 3. 現在のリポジトリの変更ファクトを手動で確認（エージェントも内部で利用）
peanuts-skill-report collect

# 4. 連携の導入ガイドを Markdown で出力
peanuts-skill-report guide
```

> 依存ゼロのため、`PYTHONPATH=src python3 -m skills.report_skill collect` でも直接実行できます。

---

## サブコマンド一覧

| サブコマンド | 主なオプション | 用途 |
| --- | --- | --- |
| `collect` | `--cwd`, `--base`, `--no-untracked`, `--json` | Git 変更ファクトを集計し機能エリア分類と推奨 `depth_tier` を出力 |
| `install-skill` | `--providers`, `--scope (global\|project)`, `--project-root`, `--symlink`, `--force`, `--dry-run`, `--json` | 同梱の `report-skill` を各 AI CLI のスキルディレクトリへ配置 |
| `check-flow` | `--providers`, `--scope`, `--project-root`, `--artifacts-dir`, `--json` | `report-hook` → `report-skill` と出力ディレクトリの準備状態を一括診断 |
| `guide` | `--providers`, `--scope`, `--repo`, `--ref`, `--command`, `-o` | 自動レポート化パイプラインの導入手順書を Markdown 出力 |
