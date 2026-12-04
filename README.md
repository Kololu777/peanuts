# Peanuts

OpenAI **dots** に着想を得た、**親エージェント（Root Mediator）** が人間と複数の **子エージェント（Claude Code CLI / Codex CLI / Antigravity CLI）** を仲介するマルチエージェント・オーケストレーターです。

- **サブスク認証のまま動作**: APIキー課金ではなく、ログイン済みの `claude` CLI (`claude -p --output-format stream-json --resume`)、`codex` CLI (`codex exec --json` / `resume`)、`agy` CLI (`agy -p --output-format stream-json --resume`) をサブプロセス実行します（オフライン検証用の `mock` プロバイダ同梱）。
- **再帰的なエージェント間委譲**: 親（Claude/Codex/AGY）が複数テーマを子（Claude/Codex/AGY）へ並列振り分けし、子も最大深度 `--max-depth` の範囲内でさらに孫エージェントを呼べます。
- **SQLite 永続化マルチターン**: エージェントツリー、プロバイダの `session_id` / `thread_id`、会話履歴、委譲状態、質問、イベントログ（`seq` 付き）を SQLite に保存します。
- **Web と TUI で作業を共有**: React 製ワークスペースと Textual TUI が同じ FastAPI に接続し、会話・質問・委譲・マージの状態をリアルタイムで共有します。
- **TLA+ による事前検証**: 状態機械と並行制御を [spec/PeanutsOrchestrator.tla](spec/PeanutsOrchestrator.tla) でモデル検査（TLC）済みです。

設計の詳細は [docs/architecture.md](docs/architecture.md)（状態遷移図・シーケンス図・TLA+ 検証結果）を参照してください。

---

## インストール（`pipx` / `uvx` / `uv tool`）

`pyproject.toml` に `[project.scripts] peanuts = "peanuts.cli:main"` を定義しているため、以下いずれでも利用できます。

```bash
# 1. pipx でインストール（ローカルリポジトリから）
pipx install .

# 2. uv を使う場合（uv tool install は pipx 相当の常駐インストール）
uv tool install .

# 3. インストールせず一時実行したい場合（uvx）
uvx --from . peanuts --provider mock
```

> **`pipx` vs `uvx` / `uv tool install` の使い分け**:
> すでに `uv` を使っているなら、常駐インストールは **`uv tool install`**（`pipx install` と同等かつ高速）、ワンショット試用は **`uvx`** がもっとも快適です。配布パッケージとしては `pyproject.toml` の標準形式なので `pipx` でも `uvx` でもそのまま動きます。

---

## クイックスタート

```bash
# 利用可能な CLI プロバイダ確認 (claude / codex / agy / mock)
peanuts providers

# 1. TUI を起動（バックグラウンドでローカル FastAPI サーバーを自動起動）
peanuts                          # 前回のセッション DB を再開（初回は新規作成）
peanuts --new                    # 新しいセッション DB を作って開始
peanuts --db <path|name>         # 指定したセッション DB を開く
peanuts db-list                  # 保存済みセッション DB を一覧表示し、番号を選んで開く（新規/削除も可）
peanuts db-delete <番号|名前>    # 指定したセッション DB を削除
peanuts --provider mock          # まずは Mock で複数テーマ並列委譲・再帰・質問ループを体験
peanuts --provider claude        # 親に Claude Code CLI を使用
peanuts --provider codex         # 親に OpenAI Codex CLI を使用
peanuts --provider agy           # 親に Antigravity CLI を使用

# 2. サーバー単体起動（Web + React 開発時や、別ターミナルの TUI から接続したい時）
peanuts serve --host 127.0.0.1 --port 8765 --provider claude
peanuts tui --server-url http://127.0.0.1:8765

# 3. React 側で型生成するための OpenAPI スキーマ出力
peanuts openapi --out openapi.json
```

### TUI でのコマンド例

- 通常入力: 選択中のエージェント（デフォルトは `root` 親エージェント）へ送信
- Mock モードでの動作デモ:
  - `auth: JWT検証を修正; docs: README更新` → 複数テーマへ並列委譲
  - `recursive: 機能実装とテスト` → 親 → 子 → 孫 の再帰委譲
  - `db: 確認 マイグレーション実行` → 子から人間への確認質問（`/answer はい` で再開）
- `/answer <回答>` / `/answer <q_id> <回答>`: `WAITING_HUMAN` の質問に回答
  - エージェントが `ask_human` に `options`（`label` / `description` / `recommended`）を付けた場合は選択肢リストを表示。入力欄が空のとき `↑`/`↓` で選び `Enter` で回答（おすすめには ★ 印。`/answer 2` の番号指定・クリック・自由記述も可）
- `/provider <claude|codex|agy|mock>`: 選択中エージェントのプロバイダ切替
- `/retry [agent_id]`: `FAILED` エージェントを `IDLE` に復帰
- `/cancel <delegation_id>`: 委譲をキャンセル
- `/root`: 送信先を親エージェントに戻す

### Web アプリを起動

リポジトリのルートで次を実行し、ブラウザで [ローカルのワークスペース](http://127.0.0.1:8765/) を開きます。フロントエンドのビルドには Node.js 22.12 以降の 22 系または 24 系が使えます。

```bash
npm --prefix web ci
npm --prefix web run build
uv run peanuts serve --provider claude --child-provider claude
```

ビルドは初回と Web 側の変更後に必要です。上の起動例ではログイン済みの Claude Code が親と子の依頼を処理します。Codex を使う場合は両方の `claude` を `codex` に置き換えます。TUI を同じセッションに追加するには `peanuts tui --server-url http://127.0.0.1:8765` を実行します。

- **依頼と会話**　概要から親に依頼します。各会話では送信先を選べるので、子への追加メッセージと、親を経由する正式な委譲を使い分けられます。`@` でファイルを補完し、改行を含む依頼は送信ボタンか Ctrl / ⌘ + Enter で送れます。
- **回答待ち**　質問ごとに選択肢か自由記述で回答すると、担当エージェントが作業を再開します。
- **委譲と統合**　進行中の依頼を確認・キャンセルでき、完了済みの結果も参照できます。worktree を持つ担当の会話からマージを依頼し、マージキューで進捗を追えます。

開発時は API を 8765 番で起動し、別の端末で `npm --prefix web run dev` を実行します。Vite は REST と WebSocket の両方を API に転送します。整形は `npm --prefix web run fmt`、検査は `fmt:check`、`lint`、`typecheck` で実行できます。

---

## 開発・検証コマンド

```bash
# 依存同期
uv sync --python 3.12

# 型チェック (ty)
ty check

# テスト実行 (pytest)
uv run pytest

# TLA+ モデル検査 (tla2tools.jar が手元にある場合)
java -cp /tmp/tla2tools.jar tlc2.TLC -config spec/PeanutsOrchestrator.cfg spec/PeanutsOrchestrator.tla
```
