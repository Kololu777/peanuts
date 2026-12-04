# `tools.report_hook` — Standalone Report-Hook Trigger Tool

`src/peanuts1` / `src/peanuts2` / `src/bots` や外部パッケージに一切依存せず、**Python 標準ライブラリのみ**で動作するマイクロサービス型の `Stop` フック発火ツールです。

大規模・複雑な作業が完了したタイミングで **「発火させて指定の `report-skill` へ誘導する」** ことに特化しています。

## 特徴

- **依存ゼロ**: Python 3.11+ の標準ライブラリのみ（`tomllib`, `json`, `subprocess`, `argparse` 等）
- **1 つの TOML で発火条件を一元調整**:
  - 経過時間（`min_duration_seconds`）
  - ツール実行回数（`min_tool_calls`）
  - アシスタント応答数（`min_assistant_turns`）
  - Git 変更ファイル数（`min_changed_files`）
  - Git 変更行数（`min_changed_lines`）
  - 判定モード `mode = "any"`（OR） / `"all"`（AND）、lockfile 除外（`exclude_paths`）、クールダウン（`cooldown_seconds`）
- **3 つの CLI に単一コマンドで対応**:
  - **Antigravity (`agy`)**: `continuationActive` ガード + `{"decision": "continue", "reason": "..."}`
  - **Claude Code (`claude`)**: `stop_hook_active` ガード + `{"decision": "block", "reason": "..."}`
  - **OpenAI Codex CLI (`codex`)**: `stop_hook_active` ガード + `{"decision": "block", "reason": "..."}`
- **AI エージェントへそのままコピペできる導入手順書 (`guide`)**:
  - dotfiles 管理環境を意識し、「シンボリックリンク先（dotfiles 実体）を既存フックを壊さずマージする」手順＋プリンターテストコマンドまで Markdown で出力
- **プリンターテスト方式の導入検証 (`test-fire` / `test-live` / `test-arm` + `test-status`)**:
  - **オフライン契約テスト (`test-fire`)**: 小規模パス / 大規模発火 / 無限ループ防止 / ワンショット発火を 3 CLI 分一括検証
  - **実機プリンターテスト (`test-live` または `test-arm` → `test-status`)**: ワンショット発火を仕込んで実際の CLI がフックを呼び出しレシートを書いたことを証明
- **チューニング用の計測履歴 (`history`)**:
  - 毎ターンの実測値（経過時間・ツール回数・変更ファイル数・行数）を `decisions.jsonl` に記録し、閾値調整の判断材料にできる

## クイックスタート

```bash
# 1. スターター設定を作成して発火条件を調整
uv run peanuts-tool-report-hook init -o report-hook.toml
uv run peanuts-tool-report-hook validate -c report-hook.toml

# 2. Claude Code / Codex / AGY 向けの導入手順書を出力（このまま agy にコピペできる）
uv run peanuts-tool-report-hook guide -c report-hook.toml

# 3. 導入前後のオフライン契約テスト
uv run peanuts-tool-report-hook test-fire -c report-hook.toml

# 4. 実機プリンターテスト（実際に CLI がフックを呼ぶか検証）
uv run peanuts-tool-report-hook test-live -c report-hook.toml --provider agy
# または対話セッションで確認したい場合:
uv run peanuts-tool-report-hook test-arm -c report-hook.toml --ttl 120
# -> 対象 CLI で「ping」など短いメッセージを1回送る
uv run peanuts-tool-report-hook test-status -c report-hook.toml

# 5. 実運用での実測値を見て閾値を調整
uv run peanuts-tool-report-hook history -c report-hook.toml

# 6. HTML チューナー UI (PoC) を起動してブラウザで調整・シミュレート・手順書コピー・プリンターテスト
uv run peanuts-tool-report-hook ui -c report-hook.toml
```

外部依存がないため、システム標準の Python だけでも直接起動できます：

```bash
PYTHONPATH=src python3 -m tools.report_hook guide -c src/tools/report_hook/report-hook.example.toml
```

環境変数 `REPORT_HOOK_CONFIG` を設定しておけば `-c` オプションを省略できます。
