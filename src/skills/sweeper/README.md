# Peanuts Sweeper (`swep` / `peanuts-sweeper`)

**Peanuts Sweeper** は、BYOT（Bring Your Own Tools）な静的解析タスクランナー兼 Unified Output Converter です（Python 3.11+ 標準ライブラリ完結、POSIX 環境向け）。

- 解析ツール本体（`ruff` / `ty` / `vulture` / `skylos` / `deptry` / `oxlint` / `oxfmt` / `tsc` / `knip` / `cargo` / `cargo-shear` / `zizmor` / `actionlint` / `shellcheck` / `hadolint` / `taplo` / `gitleaks` / `osv-scanner` / `typos` / `lychee` 等、組み込み 23 チェック / 18 コンバータ / 4 タスク）とその設定はリポジトリ側のものをそのまま使います。
- `swep` は **ツール実行 → Peanuts Unified Format (`peanuts.sweeper.v1`) への変換 → `json` / `compact` / `md` 出力と終了コード統一 (`0/1/2`)** のみに責務を絞ります。
- 状態遷移と安全不変条件は [`spec/PeanutsSweeper.tla`](../../../spec/PeanutsSweeper.tla) で形式化・TLC 検証されています。

## 基本的な使い方

```bash
# デフォルトは lint タスク・Unified JSON 出力
swep run lint --py

# AI 修正ループや人間確認向けの省トークン compact 形式
swep run lint --py --format compact --scope src/skills/sweeper

# dead-code タスク（fail_on = "never" のためツール異常時のみ exit 2）
swep run dead-code --py --format compact

# 単発チェック実行
swep run --check ruff-lint --format compact

# 直近のリポジトリキャッシュやパイプ入力から別形式へ変換・絞り込み（再実行不要）
swep format --to compact --severity error
swep format --to md --scope src/
swep run lint --py | swep format - --to compact

# リポジトリの .peanuts-sweeper.toml を確認した上で SHA-256 信頼登録 / 解除
swep trust
swep untrust

# 未信頼リポジトリを安全に実行（repo 設定と repo ローカル bin を無効化）
swep run lint --no-repo-config --format compact

# 定義済みタスク・チェック一覧 / バイナリ＆バージョン診断
swep list
swep doctor
```

## 設定の 4 層優先順位と信頼モデル

1. **Builtin プリセット**（設定ファイルなしでも即動作）
2. **Global**: `$XDG_CONFIG_HOME/peanuts/sweeper.toml` または `~/.config/peanuts/sweeper.toml`（環境変数 `PEANUTS_SWEEPER_CONFIG` 指定時は存在必須）
3. **Repo**: `<root>/peanuts-sweeper.toml` または `<root>/.peanuts-sweeper.toml`（**SHA-256 信頼ゲート付き**。`swep trust` で事前承認、`--trust-repo-config` で単発許可、または `--no-repo-config` で無視）
4. **Explicit**: `-c <file>`

- **リポジトリ設定の安全性**: `<root>/.peanuts-sweeper.toml` は SHA-256 をローカル trust store（`$PEANUTS_SWEEPER_STATE_DIR/trusted.json` / `$XDG_STATE_HOME/peanuts-sweeper/trusted.json` / `~/.local/state/peanuts-sweeper/trusted.json`）で検証します。ファイルが改変された場合は再承認が必要です。
- **ローカルバイナリ解決**: `.venv/bin` は Python チェック（`py`）のみ、`node_modules/.bin` は JS/TS チェック（`ts`/`js`）のみ探索し、`--no-local-bin` または `--no-repo-config` 指定時は `PATH` のみを探索します。
- `[tasks.<name>]`: キー単位置換（例：`fail_on` のみ上書きすれば `checks` は継承）
- `[checks.<id>]`: テーブル丸ごと置換（`cmd` と `converter` の不整合を防止）

## 終了コード

- `0`: `passed` または `skipped`（`fail_on` 閾値未満を含む）
- `1`: `failed`（`fail_on` 閾値以上の指摘あり）
- `2`: `error`（設定エラー、未信頼 repo 設定、必須バイナリ未導入、起動失敗 `launch_failed`、タイムアウト、想定外終了コード、`exit_mismatch`、パース失敗、明示フィルタ／`--require-executed` 指定時の実行 0 本、内部例外）
- `130`: `SIGINT` / `SIGTERM` による中断（子プロセスグループ終了後）
