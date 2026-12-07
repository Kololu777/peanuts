# Report Hook ガイド (`peanuts-hook-report`)

**Report Hook**（`hooks.report_hook`）は、AI エージェント CLI（`agy` / Claude Code / Codex CLI）の `Stop` フックとして動作し、一定規模以上の作業ターンが完了したタイミングで **指定したスキル（既定: `report-skill`）の実行へ自動誘導する** 独立ツールです。

内部構造・ターン単体計測・ループ防止機構の詳細は [Report Hook 設計書](../../../docs/hooks-report-hook-architecture.md) を参照してください。

---

## 主な機能

- **5 軸の発火条件を 1 つの TOML で一元管理**:
  - 経過時間（`min_duration_seconds`）・ツール実行回数（`min_tool_calls`）・アシスタント応答ステップ数（`min_assistant_turns`）・変更ファイル数（`min_changed_files`）・変更行数（`min_changed_lines`）を `any` (OR) または `all` (AND) で評価します（`0` にした軸は無効）。
- **ターン単体計測 (`diff_scope = "turn"` が既定)**:
  - 最新ターンの transcript 編集履歴とリポジトリ単位の git ベースライン差分を組み合わせて計測するため、過去の未コミット変更や並列動作する別エージェントの編集で誤発火しません（未コミット全体で測りたい場合は `"repo"` も選択可能）。
  - `.gitignore` 自動適用（`respect_gitignore = true`）と追加の glob / `.gitignore` 記法（`exclude_paths`）でロックファイル等のノイズを除外します。
- **3 CLI 単一対応＋サブエージェント除外＋二重の無限ループ防止**:
  - `agy`（`continuationActive` / `decision: "continue"`）と `claude` / `codex`（`stop_hook_active` / `decision: "block"`）の方言差を自動判別・吸収します。
  - サブエージェント（`agy` の委譲メッセージ起動セッション、`claude` / `codex` の `SubagentStop`・`agent_id`・`subagents/` 等）および明示的な read-only セッションは既定でスキップし（`skip_subagents = true`）、裏方ワーカーの終了ブロックを防ぎます。
  - CLI フラグに加えて `fired-turns.json` で **1 ユーザーターン最大 1 回** の発火を保証します（ユーザー入力のない transcript でもフォールバック指紋で再発火を防止）。
- **ローカルブラウザ UI (`ui`)**:
  - スライダーによる閾値調整、リアルタイム発火シミュレータ、導入手順書コピー、プリンターテスト実行、過去履歴のリプレイを依存ゼロのローカルサーバーで提供します。
- **プリンターテスト方式の実発火検証 (`test-fire` / `test-live` / `test-arm` + `test-status`)**:
  - 「設定を書いたのに本当にフックが呼ばれているか分からない」を防ぐため、オフライン契約テストと実 CLI を使ったワンショット実発火テストを備えています。

---

## クイックスタート

```bash
# 1. 設定ファイルを作成して検証
peanuts-hook-report init -o ~/.config/peanuts/report-hook.toml
peanuts-hook-report validate -c ~/.config/peanuts/report-hook.toml

# 2. ブラウザ UI で閾値を調整・シミュレーション (http://127.0.0.1:8787/)
peanuts-hook-report ui -c ~/.config/peanuts/report-hook.toml

# 3. 各 CLI の設定ファイルへ貼る導入手順書を出力
peanuts-hook-report guide -c ~/.config/peanuts/report-hook.toml

# 4. オフライン契約テスト (3 CLI × 4 シナリオ = 12 ケース)
peanuts-hook-report test-fire -c ~/.config/peanuts/report-hook.toml --provider all

# 5. 実機プリンターテスト (実際に CLI がフックを呼ぶか検証)
peanuts-hook-report test-live -c ~/.config/peanuts/report-hook.toml --provider agy
peanuts-hook-report test-live -c ~/.config/peanuts/report-hook.toml --provider claude
peanuts-hook-report test-live -c ~/.config/peanuts/report-hook.toml --provider codex

# 6. 実運用の計測値を確認して閾値を微調整
peanuts-hook-report history -c ~/.config/peanuts/report-hook.toml
```

- 環境変数 `REPORT_HOOK_CONFIG=~/.config/peanuts/report-hook.toml` を設定すると `-c` を省略できます。
- 依存ゼロのため、`PYTHONPATH=src python3 -m hooks.report_hook validate -c report-hook.toml` でも直接実行できます。

---

## 設定リファレンス (`report-hook.toml`)

```toml
enabled = true

[trigger]
mode = "any"                 # "any" (OR) | "all" (AND)
diff_scope = "turn"          # "turn" (このターンのみ) | "repo" (未コミット全体)
min_duration_seconds = 300   # 経過時間 (秒) — 0 で無効
min_tool_calls = 15          # ツール実行回数 — 0 で無効
min_assistant_turns = 0      # アシスタント応答数 — 0 で無効
min_changed_files = 4        # 変更ファイル数 — 0 で無効
min_changed_lines = 150      # 変更行数 (追加 + 削除) — 0 で無効
respect_gitignore = true
exclude_paths = ["*.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml"]
include_untracked = true
cooldown_seconds = 0         # 同一会話での再発火クールダウン秒数
skip_subagents = true        # サブエージェントの Stop では発火しない
require_changes = false      # true にすると変更ファイル 0 のターンでは発火しない

[prompt]
skill_name = "report-skill"
# template = "..."           # {skill_name}, {matched_rules}, {summary}, {duration_seconds} 等が利用可

[state]
state_dir = "~/.cache/peanuts-report-hook"
log_decisions = true
max_log_entries = 200
```

---

## 主なサブコマンド一覧

| サブコマンド | 用途 |
| --- | --- |
| `init` | スターター `report-hook.toml` を生成 |
| `validate` | TOML 検証と有効な閾値条件を表示 |
| `run` | Stop Hook 本体として実行（stdin JSON → stdout JSON） |
| `guide` | `agy` / `claude` / `codex` 向けのコピペ用導入手順書を生成（`--providers`, `--scope`, `--command` 対応） |
| `ui` | ローカル HTML チューナー UI を起動（`--host`, `--port`, `--no-open`） |
| `test-fire` | 合成ペイロードで 3 CLI × 4 シナリオのオフライン契約テストを実行 |
| `test-live` | 実 CLI をヘッドレス起動してワンショット発火レシートを自動検証 |
| `test-arm` / `test-status` | 手動セッション向けにワンショット強制発火を予約・レシート確認 |
| `history` | 直近の判定履歴と実測メトリクスを表示（`--limit`, `--fired-only`） |
