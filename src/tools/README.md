# Peanuts Tools (`src/tools`)

`src/peanuts1` / `src/peanuts2` / `src/bots` とは完全に独立した、**マイクロサービス型の単機能 CLI ツール**を配置するディレクトリです。

## 設計原則

1. **完全独立（依存なし）**
   - 各ツールは `src/tools/<tool_name>/` に完結します。
   - `peanuts1` / `peanuts2` / `bots` に依存しません。
   - 他の `tools.<other>` にも依存しません（共通ライブラリによる暗黙結合を作らない）。
   - Python 3.11+ の標準ライブラリのみで動作することを基本とします。
2. **単一プロセスでそのまま起動可能**
   - `python -m tools.<tool_name>` または対応する CLI スクリプト（`peanuts-tool-<tool_name>`）で単独起動できます。
   - 外部ライブラリが不要なため、このリポジトリの `src` に `PYTHONPATH` を通すだけでシステム標準の `python3`（3.11+）から直接動かせます。

## 提供中の Tool

| Tool | パス | 説明 |
| --- | --- | --- |
| `report_hook` | [src/tools/report_hook](report_hook/README.md) | 発火条件を TOML で調整でき、Claude Code / Codex / AGY 向け導入手順書出力とプリンターテスト（実発火検証）を備えた `Stop` フック発火ツール |
| `make_artifacts` | [src/tools/make_artifacts](make_artifacts/README.md) | 作業報告書や図解などのスタンドアロン HTML を一括管理し、ローカル（ブラウザ / Scope）でも AWS S3 等の静的サーバーでも閲覧できる Artifacts Hub ＆ `make-artifacts` スキル配布ツール |
| `report_skill` | [src/tools/report_skill](report_skill/README.md) | `report_hook` から誘導されて人間レビュー向けの作業報告書 HTML（Review Hotspots・設計判断・未検証明示・確認チェックリスト付き）を作成し `make_artifacts` へ登録する `report-skill` ＆ Git ファクト収集ツール |
