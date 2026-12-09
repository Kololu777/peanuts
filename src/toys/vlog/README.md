# Agent Vlog Replay (`pvlog`)

AI エージェント CLI（**Antigravity (`agy`) / Claude Code (`claude`) / Codex (`codex`)**）の実行履歴 JSONL から、**x10 倍速＋ドパガキ演出付きスタンドアロン Vlog HTML プレイヤー**を生成するお遊びツールです（Python 3.11+ 標準ライブラリ完結・外部 CDN ゼロ）。

## 主な機能

- **マルチ CLI 対応**: `agy` (`transcript.jsonl`) / `claude` (`~/.claude/projects/*/*.jsonl`) / `codex` (`~/.codex/sessions/.../*.jsonl`) を自動判定して共通タイムラインに正規化
- **Sub-Agent 並列ログ自動マージ**: 兄弟の Sub-Agent ログが見つかれば自動で時系列マージ＆右パネルの **Sub-Agent Monitor** に稼働表示
- **Smart Warp（可変タイムワープ）**: 長い思考時間は自動圧縮（`⚡ WARP`）、**Sub-Agent 召喚・Skill 発動・テスト結果** の瞬間だけスポットライト減速＋演出
- **ドパガキエフェクト & Web Audio シンセ SE**:
  - **Sub-Agent 召喚**: シアン×マゼンタ斜めカットイン＋集中線＋パーティクル＋召喚チャイム
  - **Skill 発動**: ゴールド×パープル必殺技カットイン＋星パーティクル＋RPG 風アルペジオ
  - **テスト赤 / エラー**: 画面シェイク＋赤フラッシュ＋警告音
  - **テスト全パス (`ALL GREEN`)**: 紙吹雪爆散＋勝利バナー＋ファンファーレ
  - **COMBO / FEVER カウンター** & 任意トグルの右下ランナー（`🏃 RUNNER`）
- **デフォルト機密マスク**: API キー・GitHub トークン・JWT・ホームディレクトリユーザー名を自動マスク

## 使い方

```bash
# 1. まずは実ログ不要でデモ Vlog を生成して遊ぶ
uv run pvlog --demo -o /tmp/agent-vlog-demo.html --open

# 2. 手元の最新ログ（agy / claude / codex）を自動検出して Vlog 化
uv run pvlog --latest -o /tmp/agent-vlog-latest.html --open

# 3. 特定の transcript.jsonl を指定して生成
uv run pvlog ~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl -o /tmp/vlog.html

# 4. 正規化済みタイムライン JSON だけ出力する（Remotion 等への流し込み用）
uv run pvlog --demo --json -o /tmp/vlog.json
```

## プレイヤー操作キー

- `Space`: 再生 / 一時停止
- `←` / `→`: 前後のイベントへ移動
- `1`〜`5`: 速度切替 (`x1` / `x5` / `x10` / `x25` / `x50`)
- `D`: ドパガキ強度切替 (`MAX` / `CHILL`)
- `M`: Web Audio SE ミュート切替
- `B`: 右下ランナーウィジェット ON/OFF
