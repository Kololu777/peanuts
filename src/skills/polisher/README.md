# Peanuts Polisher (`plsh` / `peanuts-skill-polish`)

**Peanuts Polisher** は、Python ファイル内の細かな荒さ（1 ファイル内に閉じた単一呼び出し補助関数、同じ出力をよりスマートに書けるループ・式、深いネストや重複分岐）を **リポジトリ全体の AST 静的契約検査 ＋ 軽量モデルの大量並列 Scout（`agy` サブスクリプション認証）** で発見し、**「明らかな改善は Hunk 単位で自動修正＆検証（失敗時は自動ロールバック）、判断を要する箇所は上位エージェントへエスカレーション」** する CLI およびスキル（`code-polish`）です（Python 3.11+ 標準ライブラリ完結）。

内部設計・安全ゲート仕様は [Polisher 設計書](../../../docs/skills-polisher-architecture.md) を参照してください。

---

## 主な特徴

- **リポジトリ横断の AST 安全ロック (`plsh inspect`)**:
  - 対象ファイル内の呼び出しグラフに加え、リポジトリ全体および `tests/` からの `import` / 属性参照 / `getattr` / `__all__` / `pyproject.toml` `[project.scripts]` を静的走査します。
  - `main()` から 1 回しか呼ばれず外部・`tests/` 参照が 0 件の補助関数（`auto_inline_safe=YES`）と、`tests/` 等から参照されているロック対象シンボル（`LOCKED`）を決定的に区別します。
- **軽量モデル × 4 観点レンズの並列 Scout (`agy` サブスク完結)**:
  - `inline-structure`（単一呼び出し補助関数・薄いラッパーの統合）、`idiom-equiv`（完全同一出力のスマート記法化）、`control-flow`（早期 return・重複分岐統合）、`micro-polish`（冗長な一時変数・配管整理）の 4 レンズで並列探索します。
  - Antigravity 内の `run_workflow`（`flash_lite` = Gemini 4 Hydrogen / `flash` = Gemini 4 Neon）用スクリプト生成と、CLI からの並列 `agy` 実行（Hydrogen + Neon + Claude Sonnet Low の異種モデルアンサンブル）の両方に対応します。
- **2 段階トリアージと Hunk 単位の自動ロールバック (`plsh triage` / `plsh apply`)**:
  - `is not None` → `or` 置換などの等価性トラップやロック対象シンボルの削除・シグネチャ変更を決定的に検知し、`auto_fix`（`P001`...）と `escalate`（`E001`...）へ自動分類します。
  - `auto_fix` はファイル末尾から 1 Hunk ずつ適用して `ruff` / `ty` / `pytest` 等で検証し、失敗した Hunk だけを即座に自動ロールバックして `escalated` へ回します。

---

## 基本的な使い方

```bash
# 1. リポジトリ横断の AST 参照ロックとファイル内の荒さアンカーを事前確認
plsh inspect --root . src/target_module.py --format md

# 2. 一気通貫実行 (AST 解析 -> 並列 agy Scout -> Triage -> Hunk 単位検証付き自動修正 + エスカレーション出力)
plsh run --root . src/target_module.py --fanout balanced --format md

# 3. 段階実行 (計画 JSON を確認してから適用したい場合)
plsh scout --root . src/target_module.py --fanout balanced -o /tmp/polish_plan.json
plsh apply --root . --plan /tmp/polish_plan.json --dry-run --format md
plsh apply --root . --plan /tmp/polish_plan.json --verify-cmd "uv run pytest -q" --format md

# 4. Antigravity (`agy`) の `run_workflow` 用スクリプトを生成して集約する場合
plsh prompts --root . src/target_module.py \
  --workflow-out /tmp/polish_wf.py \
  --results-out /tmp/polish_raw.json
# (`run_workflow` 実行後)
plsh triage --root . --raw /tmp/polish_raw.json src/target_module.py -o /tmp/polish_plan.json
plsh apply --root . --plan /tmp/polish_plan.json --format md
```

---

## 主なオプション

| サブコマンド | 主なオプション | 説明 |
| --- | --- | --- |
| `inspect` | `--root`, `--format json\|md` | AST シンボルロック表と注目アンカーを出力（LLM 呼び出しなし） |
| `prompts` | `--workflow-out`, `--results-out`, `--fanout` | 並列 Scout ジョブ JSON と `agy` `run_workflow` 用 Python スクリプトを生成 |
| `scout` | `--models`, `--lenses`, `--fanout fast\|balanced\|full`, `--workers` | 隔離一時ディレクトリで並列 `agy` Scout を実行し Triage 計画を生成 |
| `triage` | `--raw`, `--format json\|md` | Scout 生出力 JSON を重複統合・AST 契約検査して `auto_fix` / `escalate` に分類 |
| `apply` | `--plan`, `--only`, `--verify-cmd`, `--dry-run` | `auto_fix` を Hunk ごとに適用・検証（失敗 Hunk は自動ロールバック） |
| `run` | `scout` + `apply` の全オプション | 探索から検証付き自動修正・エスカレーション集計までを 1 コマンドで実行 |
