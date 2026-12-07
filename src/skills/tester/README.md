# Peanuts Tester (`pter` / `peanuts-tester`)

**Peanuts Tester** は、`sweeper` (`swep`) の兄弟ツールとして設計された **BYOT（Bring Your Own Tools）なテスト＆カバレッジ実行ランナー兼 Unified Output Converter** です（Python 3.11+ 標準ライブラリ完結、POSIX 環境向け）。

- テスト・カバレッジツール本体（`pytest` / `pytest-cov` / `coverage.py` / `vitest` / `cargo test` / `cargo-llvm-cov`）や既存成果物（Cobertura `coverage.xml` / JUnit XML / `lcov.info` / `coverage.json`）をそのまま利用します。
- `pter` は **テスト・カバレッジ実行（または既存レポート取り込み）→ Peanuts Unified Test Format (`peanuts.tester.v1`) 変換＆キャッシュ → `json` / `compact` / `md` 出力・`--diff` 差分カバレッジ・ベースライン比較（`±X.XX%`）・終了コード統一 (`0/1/2`)** を担います。

## 基本的な使い方

```bash
# 1. pytest の直叩き（任意の pytest 引数をそのまま渡して Unified JSON / compact / md 化）
pter pytest tests/skills/sweeper -k test_timeout --format compact
pter pytest tests/ --format md

# 2. カバレッジ計測（pytest-cov、未導入時は coverage.py へ自動フォールバック）
pter coverage tests/skills/sweeper --scope src/skills/sweeper --format compact

# 3. 既存の coverage.xml / lcov.info / junit.xml を再実行なしで取り込み（Docker / local-ci 回収物の再利用）
pter coverage --from coverage.xml --format compact --scope src/
pter coverage --from coverage.xml --junit junit.xml --diff main --format md

# 4. main ブランチのベースライン保存＆ PR ブランチでの差分比較（Line / Branch ±X.XX%）
pter coverage --from coverage.xml --save-baseline main
pter coverage --from coverage.xml --diff main --compare-baseline main --format md
pter baseline list

# 5. 直近キャッシュから再実行なしで別形式・別スコープ・差分へスライス
pter format --to compact --scope src/skills/tester --only-uncovered
pter format --coverage-cache --to md --diff main --compare-baseline main

# 6. マルチ言語タスク実行（Py / TS / Rust）＆診断・信頼管理
pter run test --py --format compact
pter run coverage --rs --format compact
pter list
pter doctor
pter trust
```

## 設定の 4 層優先順位と信頼モデル

1. **Builtin プリセット**（`pytest`, `pytest-cov`, `vitest`, `vitest-cov`, `cargo-test`, `cargo-llvm-cov`）
2. **Global**: `$XDG_CONFIG_HOME/peanuts/tester.toml` または `~/.config/peanuts/tester.toml`（`PEANUTS_TESTER_CONFIG` 指定時は存在必須）
3. **Repo**: `<root>/peanuts-tester.toml` または `<root>/.peanuts-tester.toml`（**SHA-256 信頼ゲート付き**。`pter trust` で事前承認、`--trust-repo-config` で単発許可、または `--no-repo-config` で無視）
4. **Explicit**: `-c <file>`

## 終了コード

- `0`: `passed` または `skipped`（テスト全通過かつ `--fail-under` / `--diff-fail-under` 達成）
- `1`: `failed`（テスト失敗あり、またはカバレッジ閾値未達）
- `2`: `error`（設定・信頼エラー、必須バイナリ未導入、起動失敗、タイムアウト、収集クラッシュ、テスト 0 件収集、パース失敗、内部例外）
- `130`: `SIGINT` / `SIGTERM` による中断（子プロセスグループ回収後）
