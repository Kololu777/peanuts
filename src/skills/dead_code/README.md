# Dead Code ガイド (`peanuts-skill-dead-code`)

**Dead Code**（`skills.dead_code`）は、Python・JavaScript / TypeScript・Rust リポジトリから未使用コード候補を収集・正規化する **独立 CLI** と、誤検知を精査して安全に削除を進めるための **エージェントスキル（`dead-code-sweep`）** のセットです。

内部構造・2 パス `test_only` 判定・モジュール構成は [Dead Code 設計書](../../../docs/skills-dead-code-architecture.md) を参照してください。

---

## 主な機能

- **依存ゼロのコレクター本体**: Python 3.11+ 標準ライブラリのみで動作します。対象環境にインストール済みの静的解析ツール（`vulture` / `ruff` / `knip` / `cargo`）を自動検出して実行し、未導入の検出器は `missing` として安全にスキップします。
- **組み込みヒューリスティック検出**: 静的解析ツールに加え、コメントアウトされたコード塊・`@deprecated` マーカー・古いバージョンガードを言語横断で抽出します。
- **テスト専用（`test_only`）の自動切り分け**: 「本番＋テスト全体スキャン」と「テスト除外スキャン」の 2 パス差分から、**テストからしか参照されていない死蔵コード** を最優先カテゴリとして検出します（`--fast` で省略可）。
- **Git 鮮度（`last_touched_days`）付与**: 各候補ファイルが最後に変更されてからの経過日数を自動付与し、放置期間の長いコードから優先判断できます（`--no-git` で無効化可）。
- **誤検知精査スキル同梱**: [dead-code-sweep/SKILL.md](skill/dead-code-sweep/SKILL.md) と [false_positives.md](skill/dead-code-sweep/references/false_positives.md) をエージェントに読ませることで、動的呼び出しや公開 API などの誤検知を除外しながら安全に削除できます。

---

## クイックスタート

```bash
# 1. リポジトリ全体を自動言語判定して Markdown 一覧を出力
peanuts-skill-dead-code --root . --format markdown

# 2. 特定ディレクトリだけ高速スキャン (2 パス目の test_only 差分を省略)
peanuts-skill-dead-code --root . --scope src/ --fast --format markdown

# 3. 言語を明示して JSON ファイルへ保存 (エージェントやスクリプト向け)
peanuts-skill-dead-code --root . --lang python,js --format json --output /tmp/dead-code.json
```

依存ゼロのため、インストールせず標準 Python から直接動かすこともできます：

```bash
PYTHONPATH=src python3 -m skills.dead_code.cli --root . --format markdown
```

---

## オプション一覧

| オプション | デフォルト | 説明 |
| --- | --- | --- |
| `--root <dir>` | `.` | 解析対象リポジトリのルートディレクトリ |
| `--scope <path>` | なし | 出力結果を特定のサブディレクトリ・ファイル配下に絞り込み |
| `--lang <list>` | `auto` | 対象言語をカンマ区切りで指定（`auto`, `python`, `js`, `rust`） |
| `--format <fmt>` | `json` | 出力形式（`json` または `markdown`） |
| `--output <file>` | stdout | 出力先のファイルパス |
| `--min-confidence <int>` | `60` | Python `vulture` の最小信頼度（%） |
| `--fast` | `false` | `test_only` 判定用の 2 パス目差分スキャンを省略して高速化 |
| `--no-git` | `false` | `git log` による最終更新経過日数（`last_touched_days`）付与をスキップ |
