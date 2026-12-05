# `tools.report_skill` — Human-Review Work Report Skill & Facts Collector

`src/peanuts1` / `src/peanuts2` / `src/bots` や他の `tools.*`、外部パッケージに一切依存せず、**Python 3.11+ 標準ライブラリのみ**で動作する **`report-skill` 配布・事実収集・一貫フロー検証ツール** です。

3 層パイプラインの中央（編集方針・取材レイヤー）を担います：

```text
report_hook（発火判定） ──▶ report_skill（事実取材 & レビュー観点の報告書編集） ──▶ make_artifacts（HTML Hub & Scope / S3 配信）
```

## 特徴

- **人間レビューに本当に効く報告書構成 (`skill/report-skill/SKILL.md`)**:
  - **30 秒サマリ & 意図的に触っていないこと（Out of Scope）**
  - **Review Hotspots（`HIGH` / `MED` / `LOW`）**: セキュリティ境界・破壊的変更・前提を置いた箇所を優先度付きで提示
  - **設計判断とトレードオフ（Why）**: 採用案だけでなく見送った代替案と理由を明記
  - **意味単位の変更マップ ＋ インライン SVG 影響図**
  - **正直な検証エビデンス**: 「実施して PASS したコマンド」と「**未検証・スキップした項目**」を分離して明示
  - **インタラクティブ確認チェックリスト**: `localStorage` に進捗が残るチェックボックス ＋ Scope で参照しやすい `#sec-*` アンカー
  - **Adaptive Depth**: 変更規模（`compact` / `standard` / `deep`）に応じて報告書の厚みを自動調整
  - **チャットは短く保つ**: 本体は `peanuts-tool-make-artifacts add` で Hub に登録し、チャットには 3 行サマリ＋`HIGH` 要確認箇所＋URL だけ返す
- **実測ファクト収集 CLI (`collect`)**:
  - `git status` / `git diff --numstat` / `git log` を一発で集計し、機能エリア別の変更一覧と推奨 `depth_tier` を JSON / Markdown 出力
- **一貫フロー疎通チェック (`check-flow`)**:
  - `report-skill`・`make-artifacts` スキル・Artifacts Hub・CLI の準備状態を一括診断

## クイックスタート

```bash
# 1. agy / Claude Code / Codex に `report-skill` を配置
uv run peanuts-tool-report-skill install-skill --providers agy,claude,codex --scope global

# 2. 一貫フローの準備状態をチェック
uv run peanuts-tool-report-skill check-flow --providers agy,claude,codex --scope global

# 3. 現在のワークスペースの変更ファクトを集計（スキル実行時にエージェントも利用）
uv run peanuts-tool-report-skill collect

# 4. 3 層連携（report-hook -> report-skill -> make-artifacts）の導入手順書を出力
uv run peanuts-tool-report-skill guide
```
