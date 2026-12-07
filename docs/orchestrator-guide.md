# Peanuts Orchestrator ガイド (`peanuts`)

**Peanuts Orchestrator** は、OpenAI **dots** に着想を得た、**親エージェント（Root Mediator）** が人間と複数の **子エージェント（Claude Code / Codex / Antigravity）** を仲介する対話型マルチエージェント・オーケストレーターです。

設計の詳細は [Peanuts Orchestrator 設計書](architecture.md) を参照してください。

---

## 主な特徴

- **サブスクリプション認証のまま利用可能**: API キー課金ではなく、ログイン済みの `claude` / `codex` / `agy` CLI をサブプロセス実行します（オフライン体験用の `mock` プロバイダ同梱）。
- **並列・再帰委譲**: 親エージェントが複数テーマを子エージェントへ並列委譲し、子エージェントも `--max-depth` の範囲内で孫エージェントへ再帰委譲できます。親エージェント自身は委譲中もノンブロッキングで次の依頼を受け付けられます。
- **Git Worktree 分離と安全な統合**: 子エージェントは個別の Worktree（`.peanuts/worktrees/<agent_id>`）で作業するため並列編集でも競合せず、完了後は単一の Integrator が順次マージします。
- **TUI と Web の状態共有**: Textual TUI と React Web UI が同一の FastAPI サーバーに接続し、会話・質問・委譲・マージキューをリアルタイムに共有します。
- **SQLite 永続化マルチターン**: セッション・エージェントツリー・プロバイダ側セッション ID・メッセージ・イベントログを SQLite に保存し、途中から再開できます。

---

## 1. 利用可能なプロバイダを確認する

```bash
peanuts providers
```

`claude`・`codex`・`agy`・`mock` のうち、実行環境で利用可能な CLI が一覧表示されます。

---

## 2. TUI で始める

作業したい Git リポジトリのルートで `peanuts` を実行すると、バックグラウンドでローカル FastAPI サーバーが自動起動し、Textual TUI が開きます。

```bash
# まずは Mock プロバイダで並列委譲・再帰・質問ループを体験
peanuts --provider mock

# 実プロバイダで起動（前回のセッション DB を再開、初回は新規作成）
peanuts --provider claude
peanuts --provider codex
peanuts --provider agy

# 親と子で別々のプロバイダを組み合わせる
peanuts --provider claude --child-provider codex
```

### Mock モードでの動作デモ入力

`peanuts --provider mock` 起動後、以下を入力すると主要機能をオフラインで確認できます：

- `auth: JWT検証を修正; docs: README更新` — 2 テーマへ並列委譲
- `recursive: 機能実装とテスト` — 親 → 子 → 孫 の再帰委譲
- `db: 確認 マイグレーション実行` — 子から人間への確認質問（`/answer はい` で再開）

### TUI スラッシュコマンド

| コマンド | 動作 |
| --- | --- |
| `/answer <回答>` / `/answer <q_id> <回答>` | `WAITING_HUMAN` の質問に回答（選択肢がある場合は `↑`/`↓` と `Enter`、番号指定、自由記述に対応） |
| `/provider <claude\|codex\|agy\|mock>` | 選択中エージェントのプロバイダを切り替え |
| `/retry [agent_id]` | `FAILED` 状態のエージェントを `IDLE` に復帰 |
| `/cancel <delegation_id>` | 進行中・待機中の委譲をキャンセル |
| `/root` | 送信先を親エージェントへ戻す |

---

## 3. Web UI で使う（TUI との同時接続も可能）

Web UI を使うには、初回およびフロントエンド変更後に一度ビルドします（Node.js 22.12 以降が必要）。

```bash
npm --prefix web ci
npm --prefix web run build
peanuts serve --host 127.0.0.1 --port 8765 --provider claude --child-provider claude
```

ブラウザで `http://127.0.0.1:8765/` を開くとワークスペースが利用できます。同じセッションに別ターミナルから TUI を追加接続することもできます：

```bash
peanuts tui --server-url http://127.0.0.1:8765
```

- **依頼と会話**: 概要から親へ依頼できるほか、送信先を切り替えて子への直接メッセージと親経由の委譲を使い分けられます。`@` でファイル補完、`Ctrl / ⌘ + Enter` で送信できます。
- **回答待ち**: 質問ごとに選択肢または自由記述で回答すると、担当エージェントが再開します。
- **委譲と統合**: 進行中の委譲の確認・キャンセル、worktree を持つ担当からのマージ依頼とマージキュー監視ができます。

---

## 4. セッション DB 管理

セッションはリポジトリごとに管理され、前回開いたセッションを既定で再開します。

```bash
peanuts --new                 # 新しいセッション DB を作成して開始
peanuts --db <path|name>      # 指定したセッション DB を開く
peanuts db-list               # 保存済みセッション一覧を表示し対話選択（新規・削除も可）
peanuts db-delete <番号|名前>  # 指定セッションを削除
```

---

## 5. 主な CLI オプション

| オプション | デフォルト | 説明 |
| --- | --- | --- |
| `--provider` | 自動検出 | 親エージェントのプロバイダ（`claude` / `codex` / `agy` / `mock`） |
| `--child-provider` | 親と同一 | 子エージェントの既定プロバイダ |
| `--max-depth` | `2` | 再帰委譲の最大深度（親=`0` → 子=`1` → 孫=`2`） |
| `--worktrees` / `--no-worktrees` | `--worktrees` | 子エージェントを個別 Git Worktree で分離実行するか |
| `--auto-merge` / `--no-auto-merge` | `--auto-merge` | 完了した子ブランチを自動で Integrator マージキューへ投入するか |
| `--claude-permission-mode` | `auto` | Claude CLI の権限モード |
| `--codex-sandbox` | `workspace-write` | Codex CLI のサンドボックスモード |
| `--agy-mode` | `bypass` | Antigravity CLI の実行モード（`bypass` / `accept-edits` / `auto` / `plan`） |

---

## 6. Web フロントエンド開発・OpenAPI 型生成

```bash
# バックエンド API を 8765 番で起動し、別ターミナルで Vite 開発サーバーを起動
peanuts serve --host 127.0.0.1 --port 8765 --provider mock
npm --prefix web run dev

# OpenAPI スキーマをファイル出力（型生成用）
peanuts openapi --out openapi.json

# Web 側の整形・検査
npm --prefix web run fmt:check
npm --prefix web run lint
npm --prefix web run typecheck
```
