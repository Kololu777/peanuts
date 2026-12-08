# PGit Bot 設計書 (`src/bots/pgit`)

`src/bots/pgit`（呼び出し元 Agent 記憶型 `git push` ラッパー & Push 後自律 Sub-Agent Bot）の内部アーキテクチャ、状態遷移、競合回避、および Worktree 隔離仕様です。

使いかた・設定例は [PGit Bot ガイド](../src/bots/pgit/README.md) を参照してください。

---

## 1. 設計方針

1. **完全独立（標準ライブラリ完結）**: Python 3.11+ 標準ライブラリのみで実装し、`peanuts1`・他 Bot・外部パッケージへ一切依存しません（`tests/bots/pgit/test_independence.py` で AST 静的検証）。
2. **オンデマンド起動・常駐不要**: Webhook サーバーやトンネルを持たず、`pgit push` が成功した瞬間にのみ `start_new_session=True` でワーカーをデタッチ起動し、ジョブ完了後に自動終了します。
3. **手元ワーキングツリー非接触**: 人間や親 Agent が `git push` 直後にブランチ切り替えや別ファイル編集を続けても干渉しないよう、コミット履歴・diff は Git オブジェクトストア（`base_ref...sha`）から直接読み取り、ローカルレビュー・パッチ生成・自動修正はすべて **`~/.local/state/peanuts-pgit/worktrees/` 配下の一時 detached worktree** 内で実行して `finally` で確実に破棄します。
4. **3 CLI のモデル・推論レベル方言吸収と将来互換**: モデル名をハードコードせず、`"<provider>[/<model>][@<effort>]"` を `agy` / `claude` / `codex` の非対話フラグへ変換します。`agy` のファミリー短縮名（`carbon` / `neon` / `hydrogen` 等）は `agy models` 出力から動的解決します。

---

## 2. シーケンスとパイプライン制御

```mermaid
sequenceDiagram
    autonumber
    participant Caller as 元 Agent (agy / claude / codex)
    participant CLI as pgit push
    participant Worker as pgit-agent (worker.py)
    participant GH as GitHub (PR / CI / CodeRabbit / Codex)

    Caller->>CLI: pgit push -u origin feat/x
    CLI->>CLI: CallerIdentity (provider, session_id, cli_pid) 検出
    CLI->>GH: git push 実行 (失敗時はその場で終了コード返却)
    CLI-->>Worker: SQLite Run 作成 & 旧 SHA ワーカー SIGTERM 中断 & デタッチ起動
    CLI-->>Caller: 即 exit 0

    opt PR 未作成 & (pr="draft" or github レビュー有効 or pull_request CI 検出)
        Worker->>GH: 初期 Draft PR 作成 (+ summon コメント任意投稿)
    end

    loop ラウンド 0 .. max_autofix_rounds
        par 並列監視・レビュー
            Worker->>GH: CheckRuns / CommitStatus & PR Review Bot 完了待機
        and
            Worker->>Worker: 一時 detached worktree で読取専用ローカルレビュー
        end

        alt CI 通過 & 要対応指摘なし
            Worker->>GH: PR タイトル・本文仕上げ & Ready 昇格 (pr="auto" 時)
            Worker-->>Caller: Inbox 完了記録 & Output Sinks 配信
        else CI 失敗 or 要対応指摘あり
            alt action = "autofix" (ラウンド上限未満)
                Worker->>Worker: 隔離 Worktree で修正 commit
                Worker->>GH: PEANUTS_PGIT_INTERNAL=1 で非 force-push 再送 (次ラウンドへ)
            else action = "patch" または "report" (上限到達時フォールバック含む)
                Worker->>Worker: 要約生成 (+ patch 時は fix.patch 保存 & Worktree 削除)
                Worker-->>Caller: CLI 終了済みなら --resume 起床 / TUI 生存中なら Inbox 配送
            end
        end
    end
```

---

## 3. 安全ガードの内部仕様

### 3.1 `NoConcurrentResume` に基づく 2 段差し戻し (`caller.py`)
対話セッションを開いたままの AI CLI に対して外部プロセスから同一 `session_id` で `--resume` を実行すると、セッションロック衝突や履歴不整合を招く恐れがあります。そのため `deliver_to_caller()` は以下の順序で配送します：

1. すべてのフィードバックをまず SQLite WAL の `inbox` テーブルへ原子的に永続化します（ロスト防止）。
2. `caller_pid` が生存中（非ゾンビ）の場合は直接 `--resume` を実行せず `inbox_only` とし、`pgit hook stop`（`Stop` フック時の未読自動注入）または `pgit agent inbox` で安全に受け渡します。
3. `caller_pid` がすでに終了している場合のみ、`agy` / `claude` / `codex` の非対話 `--resume <session_id>` を起動し、成功時に `inbox.consumed = 1` を記録します。

### 3.2 非破壊 Fast-Forward Push と無限ループ防止 (`git_worktree.py`, `worker.py`)
- `autopilot`（`autofix`）による再 push は `git push <remote> HEAD:refs/heads/<branch>`（**`--force` 禁止**）のみを使用します。監視中に人間や別エージェントが新しいコミットを push していた場合、non-fast-forward で安全に拒否され上書き事故を防ぎます。
- 内部 push には環境変数 `PEANUTS_PGIT_INTERNAL=1` を付与し、`pgit` が再帰的に別ワーカーを増殖させないよう制御します。
- `round >= max_autofix_rounds`（既定 `2`）に達した場合は自動的に `report` アクションへ降格し、元の Agent へ要約エスカレーションして終了します。

### 3.3 GitHub Review Bot 判定と CI 分離 (`gh_ops.py`)
- `commits/<sha>/check-runs` のうち、CodeRabbit・GitHub Codex・Copilot 等の Review Bot 名義の CheckRun はビルド CI とは分離して集計します。
- これにより、Review Bot が解析中（`in_progress`）の間はレビュー完了まで適切に待機しつつ、テスト・ビルド CI の成否判定と混同しない構造を保ちます。

---

## 4. モジュール構成

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Config** | [config.py](../src/bots/pgit/config.py) | `pgit.toml` 検証、3 ロールプリセット、`"<provider>[/<model>][@<effort>]"` 解析、`[[repos]]` 上書き |
| **State** | [state.py](../src/bots/pgit/state.py) | SQLite WAL (`0o600`) による Run 状態・旧 SHA Supersede・Caller Inbox 永続化 |
| **Caller** | [caller.py](../src/bots/pgit/caller.py) | 呼び出し元 Agent Session ID / PID 検出、`--resume` と `Inbox` の競合回避配送、`Stop` フック応答 |
| **Git / Worktree** | [git_worktree.py](../src/bots/pgit/git_worktree.py) | `git` 透過実行、`base...sha` 差分抽出、隔離一時 Worktree 管理、`fix.patch` 抽出・適用 |
| **GitHub Ops** | [gh_ops.py](../src/bots/pgit/gh_ops.py) | `gh` CLI 経由の Draft/Ready PR 操作、CI ポーリング、失敗ログ抜粋、PR Review Bot コメント収集 |
| **Sub-Agents** | [subagents.py](../src/bots/pgit/subagents.py) | 3 CLI モデル・推論レベル方言変換、`agy models` 動的解決、Reviewer / Writer / Summarizer / Fixer |
| **Outputs** | [outputs.py](../src/bots/pgit/outputs.py) | OS デスクトップ通知および共通 Output Sinks (`webhook` / `jsonl` / `command`) |
| **Worker / CLI** | [worker.py](../src/bots/pgit/worker.py) / [cli.py](../src/bots/pgit/cli.py) | 多段ラウンド実行パイプラインと `pgit` CLI エントリポイント |
