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
