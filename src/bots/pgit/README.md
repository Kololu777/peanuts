# PGit Bot ガイド (`pgit` / `peanuts-git` / `peanuts-bot-pgit`)

**PGit**（`bots.pgit`）は、Python 3.11+ 標準ライブラリのみで動作する **呼び出し元 Agent 記憶型の `git push` ラッパー & Push 後自律 Sub-Agent Bot** です。

Global の `AGENTS.md`（または `CLAUDE.md`）に **「`git push` の代わりに `pgit push` を使う」** と 1 行書いておくだけで、リポジトリごとの Git hook 設置なしに全リポジトリで機能します。API 従量課金や常駐サーバーは不要で、ログイン済みのサブスク AI CLI（`agy` / `claude` / `codex`）と `gh` CLI を使って push 後の監視・レビュー収集・PR 作成・修正パッチ提案／自動修正を裏で引き受けます。

内部アーキテクチャ・競合回避・Worktree 隔離仕様は [PGit Bot 設計書](../../../docs/bots-pgit-architecture.md) を参照してください。

---

## 主な機能

- **`git push` 成功時のみオンデマンド裏起動**:
  - `pgit push` はまず呼び出し元 Agent の `(provider, session_id, pid)` を記録してから本物の `git push` を実行し、push が成功した瞬間にだけバックグラウンドで `pgit-agent` をデタッチ起動します（`main` / `master` 等の保護ブランチは自動スキップ）。
  - `push` 以外のサブコマンド（`pgit status`, `pgit diff` 等）はそのまま `git` へ透過パススルーされます。
- **迷わない 3 ロール・プリセット (`messenger` / `copilot` / `autopilot`)**:
  - 設定ファイル未作成でも既定値（`role = "messenger"`）で即動作します。
  - GitHub 上の CI（CheckRuns / Commit Status）と AI Review Bot（CodeRabbit / GitHub Codex / Copilot 等）＋ローカル Sub-Agent セルフレビューを統合監視し、選択したロールに応じて **要約返却 (`messenger`) / 隔離 Worktree パッチ提案 (`copilot`) / 自動修正＆再 push (`autopilot`)** を行います。
- **3 CLI 横断のモデル & 推論レベル方言吸収 (`llm` / `[llm_tasks]`)**:
  - `"agy/carbon@high"`, `"agy/hydrogen@low"`, `"agy@low"`, `"codex@xhigh"`, `"claude/sonnet@low"` の 1 行記法で、`agy --model ... --effort ...` / `codex -m ... -c model_reasoning_effort=...` / `claude --model ... --effort ...` へ自動変換します。
  - モデル名を省略（例: `"agy@high"`）しておけば、CLI 側のデフォルトモデルが新世代に更新された際も設定変更ゼロで追従できます。
- **呼び出し元 Agent への安全な 2 段差し戻し**:
  - 元の CLI プロセスが終了済みなら `--resume <session_id>` で元の文脈を持った Agent を直接起床し、対話 TUI が開いたままの間はセッションロック競合を避けて専用 `Inbox`（＋任意の `pgit hook stop` 自動注入）へ安全に配送します。

---

## クイックスタート

### 1. Global `AGENTS.md` / `CLAUDE.md` に 1 行追加する

```markdown
- リモートへ push する際は `git push` ではなく `pgit push` を使用すること。
```

### 2. （任意）好みに合わせて `pgit.toml` を作成・検証する

設定ファイルが無くてもそのまま動きますが、ロールやモデルをカスタマイズしたい場合は以下で生成できます：

```bash
# スターター設定を生成 (~/.config/peanuts/pgit.toml)
pgit agent init --role copilot

# 設定検証と利用可能 CLI / agy モデルエイリアスの確認
pgit agent validate
pgit agent models
```

### 3. `pgit push` して裏の状況を覗く

```bash
# 通常どおり push（裏で pgit-agent が自動起動）
pgit push -u origin feat/login

# 単発でロールやモデルを上書きして push したい場合
pgit push --pgit-role autopilot --pgit-llm agy/carbon@high

# 実行中・直近のジョブ確認 / 詳細・提案パッチ表示 / パッチ適用
pgit agent status
pgit agent show
pgit agent apply
```

---

## 3 つのロール (`role`) と設定例

| `role` | 役割 | CI 失敗 / レビュー指摘時の動き | すべて通過したとき |
| --- | --- | --- | --- |
| **`"messenger"`** *(既定)* | 監視＆要約報告 | コードは触らず、原因と修正要点を圧縮要約して **元の Agent に戻す** | PR 作成・Ready 化 |
| **`"copilot"`** | 修正パッチ提案 | 隔離一時 Worktree で **`fix.patch` ＋ 要約** を生成し提案（勝手に push しない） | PR 作成・Ready 化 |
| **`"autopilot"`** | 自動修正＆完走 | 隔離一時 Worktree で **修正 commit & 非 force-push 再送**（最大 `max_autofix_rounds` 周、未解決時は元 Agent へ戻す） | PR 作成・Ready 化 |

### `~/.config/peanuts/pgit.toml` の記述例

```toml
role = "copilot"
llm  = "agy@medium"              # モデル省略時は CLI 側の最新既定モデルを使用

# 作業の重さ別にモデル & 推論レベルを分けてクォータ節約＆精度向上（任意）
[llm_tasks]
summary = "agy/hydrogen@low"     # CI/CodeRabbit 要約 & PR 本文生成は軽量・高速
review  = "codex@high"           # ローカルレビューは別モデルの目でクロスチェック
fix     = "agy/carbon@high"      # パッチ作成・自動修正は高推論モデルを使用

# リポジトリ別のロール切替（任意）
[[repos]]
match = "owner/sandbox-*"
role = "autopilot"
```

---

## サブコマンド一覧

| コマンド | 主なオプション | 用途 |
| --- | --- | --- |
| `pgit push [git args...]` | `--pgit-role`, `--pgit-llm`, `--pgit-caller`, `--pgit-no-agent`, `--pgit-wait`, `--pgit-config` | Caller Agent 記憶 → `git push` 実行 → `pgit-agent` 裏起動 |
| `pgit agent init` | `--role`, `-o/--output`, `--force` | スターター `pgit.toml` を生成 |
| `pgit agent validate` | `-c/--config` | `pgit.toml` のスキーマ・未知キー検証 |
| `pgit agent models` | `--json` | 利用可能 CLI と `agy models` 短縮名（`carbon` / `neon` / `hydrogen`）の解決確認 |
| `pgit agent status` | `-c`, `--repo`, `--limit`, `--json` | 実行中・直近の `pgit-agent` ジョブ一覧を表示 |
| `pgit agent show [run_id]` | `-c`, `--json` | 要約・レビュー指摘・提案パッチ差分を表示 |
| `pgit agent logs [run_id]` | `-c`, `-n/--lines` | ワーカーの実行ログを表示 |
| `pgit agent apply [run_id]` | `-c`, `--3way`, `--dry-run` | 生成された `fix.patch` を安全にワーキングツリーへ適用 |
| `pgit agent inbox` | `-c`, `--session`, `--all`, `--consume`, `--json` | 元の Agent 宛てに届いたフィードバックの確認・消費 |
| `pgit agent cancel [run_id]` | `-c` | 実行中の `pgit-agent` ワーカーを停止 |
| `pgit agent watch` | `-c`, `--role`, `--llm`, `--no-detach` | すでに push 済みの現ブランチに対して手動で `pgit-agent` を起動 |
| `pgit hook stop` | `-c`, `--provider` | 対話中の元 Agent がターン終了した際に未読 Inbox 要約を自動注入する `Stop` フック |
