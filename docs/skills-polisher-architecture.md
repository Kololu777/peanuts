# Polisher 設計書 (`src/skills/polisher`)

`src/skills/polisher`（AST ガイド付き並列マイクロリファクタリング CLI `plsh` / `peanuts-skill-polish`）および同梱エキスパートスキル `code-polish` の内部アーキテクチャ仕様書です。

使いかた・コマンド例は [Polisher ガイド](../src/skills/polisher/README.md) を参照してください。

---

## 1. 設計背景と責務分離

上位モデル（Gemini Carbon / Claude Opus 等）が単一パスで 1 ファイルをレビューすると、注意の希釈により「その 1 ファイルに閉じた `main()` 補助関数の過剰分割」や「完全に同じ出力をよりスマートに書ける局所ループ」を見落としがちです。一方、軽量モデルを無秩序に並列編集させると、行番号競合や `tests/` 参照シンボルの誤削除、`is not None` → `or` 置換といった微妙な非等価バグを招きます。

Polisher は以下の **3 層分離** により、高い発見率と壊れない自動修正を両立します。

1. **上位エージェント（Parent Agent）**: `code-polish` スキルを介して独立した **Polisher Expert Sub-Agent** へ対象スコープを委譲し、完了後にエスカレーション項目（`ちょいむず`）の設計判断のみを行います。
2. **並列 Read-Only Scouts（`agy` サブスク軽量モデル群）**: 4 つの専門レンズ × 複数軽量モデル（Gemini 4 Hydrogen / Neon / Claude Sonnet Low）で読み取り専用に候補 JSON を大量収集します（ワークスペースへの書き込み権限ゼロ）。
3. **決定的 AST ゲート＆単一 Hunk Applier（`skills.polisher` CLI）**: Python 標準ライブラリ `ast` によるリポジトリ全体＋`tests/` 参照ロック判定、等価性トラップ検出、コンセンサス重複統合を行い、`auto_fix` のみを 1 Hunk ずつ検証・自動ロールバック付きで適用します。

---

## 2. 全体アーキテクチャ

```mermaid
flowchart TB
    PARENT["上位エージェント / ユーザー\n(例: Gemini Carbon)"] -->|"サブエージェント委譲"| EXPERT

    subgraph EXPERT_LAYER["Code Polisher Expert Sub-Agent (code-polish SKILL.md)"]
        EXPERT["Expert Worker\n進行制御・ドメイン最終確認"]
    end

    subgraph CLI_LAYER["src/skills/polisher (Python 3.11+ stdlib のみ)"]
        INSPECT["ast_inspector.py\nリポジトリ＆tests横断参照インデックス\n1ファイル完結補助関数・ロック判定"]
        LENSES["lenses.py\n4観点レンズ × チャンク分割\nrun_workflow スクリプト生成"]
        RUNNER["scout_runner.py\n隔離tmpdirでの並列 agy -p 実行"]
        TRIAGE["triage.py\n重複クラスタリング・AST契約検査\n等価性トラップ検知 (auto_fix vs escalate)"]
        APPLY["applier.py\n下から上への単一Hunk適用\nruff / ty / pytest 検証 & 自動ロールバック"]
    end

    subgraph SCOUTS["並列 Read-Only Scouts (agy サブスクリプション)"]
        WF["agy run_workflow\nflash_lite (Hydrogen) / flash (Neon)"]
        SUB["並列 agy CLI\nHydrogen + Neon + Claude Sonnet Low"]
    end

    EXPERT --> INSPECT --> LENSES
    LENSES --> WF
    LENSES --> RUNNER --> SUB
    WF --> TRIAGE
    SUB --> TRIAGE
    TRIAGE -->|"P001.. (auto_fix)"| APPLY
    TRIAGE -->|"E001.. (escalate)"| REPORT["実行サマリ + エスカレーション一覧"]
    APPLY -->|"検証通過 / 失敗Hunkロールバック"| REPORT
    REPORT --> PARENT
```

---

## 3. 処理シーケンスと安全不変条件

```mermaid
sequenceDiagram
    autonumber
    participant Parent as 上位エージェント
    participant Expert as Polisher Expert Sub-Agent
    participant CLI as plsh (skills.polisher)
    participant Scouts as 並列軽量モデル群 (Hydrogen / Neon / Sonnet Low)
    participant Gate as ruff / ty / pytest

    Parent->>Expert: 対象ファイルのポリッシュを委譲
    Expert->>CLI: plsh inspect --root . <target>
    CLI-->>Expert: SymbolLock表 (auto_inline_safe vs LOCKED) + ASTアンカー
    Expert->>CLI: plsh scout (または prompts + run_workflow + triage)
    par 4 レンズ × 複数モデルの並列 Read-Only 探索
        CLI->>Scouts: inline-structure / idiom-equiv / control-flow / micro-polish
        Scouts-->>CLI: 構造化 JSON 候補 (original_code, replacement_code, risk)
    end
    CLI->>CLI: AST構文検証・未import識別子除外・SymbolLock検査・等価性トラップ検査
    CLI-->>Expert: Triaged Plan (P*: auto_fix / E*: escalate)
    Expert->>CLI: plsh apply --plan plan.json
    loop ファイル末尾から 1 Hunk ずつ順次適用
        CLI->>CLI: 単一 Hunk 書き換え + ast.parse 検査
        CLI->>Gate: lint / 型検査 / 対象テスト実行
        alt 検証成功
            Gate-->>CLI: exit 0 -> Hunk 確定 (applied)
        else 検証失敗
            Gate-->>CLI: exit != 0 -> 直前テキストへ即時復元し E* (rolled_back) へ昇格
        end
    end
    CLI-->>Expert: 自動修正完了リスト + エスカレーション差分リスト
    Expert-->>Parent: 簡潔な完了報告 + ちょいむず項目の判断依頼
```

### 主要な安全ガード

1. **リポジトリ横断ロック (`_RepoReferenceIndex`)**:
   - `from mod import sym`（相対 import 解決込み）、`mod_alias.sym`、`getattr(..., "sym")`、`__all__`、`pyproject.toml` の `[project.scripts]` / `[project.entry-points]`、およびモジュールレベル辞書登録（`HOOKS = {"x": _fn}`）をすべて追跡します。
   - ロック対象シンボルは「関数内部の式簡潔化」のみ `auto_fix` を許可し、シンボルの削除・リネーム・引数シグネチャ変更を含む提案は自動的に `escalate` へ振り分けます。
2. **等価性トラップ検出 (`_detect_equivalence_traps`)**:
   - `is None` / `is not None` から `or`（truthiness 判定）への置換（`0` / `""` / `[]` / `False` で挙動が壊れる典型バグ）、例外送出・捕捉構造の変化、`await` / `yield` 構造の変化、未 import シンボル参照や新規サードパーティ依存追加を AST レベルで阻止・エスカレーションします。
3. **非重複かつ下から上への Hunk 適用**:
   - `auto_fix` 候補同士の行範囲重複はコンセンサス数と変更行数の小ささで貪欲解消し、ファイル末尾（降順 `start_line`）から 1 件ずつ適用・検証するため、行番号ずれによる誤置換が起きません。
