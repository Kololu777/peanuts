# `artifacts_hook`（`peanuts-hook-artifacts`）

Antigravity (`agy`) / Claude Code / OpenAI Codex CLI の **`SessionStart` 専用・超軽量フック** です（Python 3.11+ 標準ライブラリのみ・外部依存ゼロ）。

## 何をするか

セッション開始時（`SessionStart`）に `artifacts.toml` を読み込み、AI へ次のルールを 1 回だけ自動注入します：

- **対象**: ユーザー向けの読み物・視覚資料（作業報告書・設計図解・仕組み解説・比較レビュー）を HTML で作るとき
- **保存先**: `<dir>/YYYYMMDD-HHMMSS-<project>-<slug>.html`（外部 CDN 依存なしの単一自己完結 HTML）
- **非対象（誤爆防止）**: React / Next / Vite 等のリポジトリのアプリコード、テスト用 HTML、ユーザーが保存先を明示したファイル

`report_hook`（`Stop` 専用）とは完全に独立しているため、`report_hook` をオフにしても汎用 HTML 成果物の保存先誘導だけを有効に保てます。

## 設定（`artifacts.toml`）

```toml
enabled = true
dir = "~/.local/share/peanuts-artifacts/artifacts"
```

## CLI 使い方

```bash
# 例ファイル生成
peanuts-hook-artifacts init -o ~/.config/peanuts/artifacts.toml

# 3 CLI 分のコントラクト検証（オフライン）
peanuts-hook-artifacts test-fire -c ~/.config/peanuts/artifacts.toml --provider all

# フック本体（CLI の SessionStart 設定から呼ばれる）
peanuts-hook-artifacts session-start -c ~/.config/peanuts/artifacts.toml --provider agy
```
