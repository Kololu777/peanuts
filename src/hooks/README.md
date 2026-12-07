# Hooks ガイド (`src/hooks`)

`src/hooks/` は、AI エージェント CLI（`agy` / Claude Code / Codex CLI）のライフサイクルイベント（`Stop` 等）に自動で割り込んで発火する **独立マイクロサービス型フック群** です。

- **発火判定に専念**: フック自体は重い生成処理を抱えず、stdin JSON とローカル軽量計測から「追加アクションを起こすべきか」を高速に判定し、続きの作業を `src/skills/` などのスキルへ誘導します。
- **依存ゼロ**: Python 3.11+ の標準ライブラリのみで動作し、`peanuts1` や他パッケージへ依存しません。
- システム全体の設計原則や 3 CLI 方言吸収の仕様は [全体設計 (System Architecture)](../../docs/overview-architecture.md) を参照してください。

---

## 提供中の Hook

| Hook | CLI コマンド | 役割 | ガイド | 設計書 |
| --- | --- | --- | --- | --- |
| **Artifacts Hook** | `peanuts-hook-artifacts` | `SessionStart` で `artifacts.toml` の共通 HTML 保存先ルールを 1 回注入（超軽量・単独稼働） | [Artifacts Hook ガイド](artifacts_hook/README.md) | — |
| **Report Hook** | `peanuts-hook-report` | 大規模な作業ターン完了時に `Stop` フックで自動発火し、指定スキル（`report-skill` 等）へ誘導 | [Report Hook ガイド](report_hook/README.md) | [Report Hook 設計書](../../docs/hooks-report-hook-architecture.md) |

---

## 最短スタート（`report_hook`）

```bash
# 1. 設定ファイルを作成して検証
peanuts-hook-report init -o ~/.config/peanuts/report-hook.toml
peanuts-hook-report validate -c ~/.config/peanuts/report-hook.toml

# 2. ブラウザ UI で閾値をチューニング＆シミュレート (http://127.0.0.1:8787/)
peanuts-hook-report ui -c ~/.config/peanuts/report-hook.toml

# 3. 対象 CLI (agy / claude / codex) 向けの導入手順書を出力
peanuts-hook-report guide -c ~/.config/peanuts/report-hook.toml

# 4. オフライン契約テスト & 実機プリンターテスト
peanuts-hook-report test-fire -c ~/.config/peanuts/report-hook.toml --provider all
peanuts-hook-report test-live -c ~/.config/peanuts/report-hook.toml --provider claude
```

`report_hook` → `report_skill`（＋ `artifacts_hook`）を通して導入したい場合は [自動レポート化パイプライン連携ガイド](../../docs/workflow-auto-report.md) を参照してください。
