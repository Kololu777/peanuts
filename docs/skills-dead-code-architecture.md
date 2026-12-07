# Dead Code 設計書 (`src/skills/dead_code`)

`src/skills/dead_code`（Python / JS・TS / Rust 横断のデッドコード候補収集 CLI）および同梱スキル `dead-code-sweep` の内部アーキテクチャと処理フローの仕様書です。

使いかた・オプション一覧は [Dead Code ガイド](../src/skills/dead_code/README.md) を参照してください。

---

## 1. 設計方針

LLM にいきなりリポジトリ全体を読ませて未使用コードを探させるとトークン消費が大きく見落としや誤削除を招きやすいため、**決定的な静的解析フェーズ（`skills.dead_code` CLI）** と **AI による誤検知精査＆安全削除フェーズ（`dead-code-sweep` スキル）** を明確に分離します。

1. **完全独立（依存ゼロ）**: コレクター本体は Python 3.11+ 標準ライブラリのみで実装し、`peanuts1`・他カテゴリ・他スキルへ依存しません（`tests/skills/dead_code/test_independence.py` で AST 検証）。外部解析ツール（`vulture` / `ruff` / `knip` / `cargo`）は対象環境にあればサブプロセス実行し、無ければ `missing` として安全にスキップします。
2. **2 パス差分による `test_only` 検出**: 本番＋テスト全体スキャンとテスト除外スキャンを比較し、「テストからしか参照されていない死蔵コード」を最優先カテゴリ（`KIND_PRIORITY = 0`）として抽出します。
3. **優先度・鮮度つきの正規化スキーマ**: 言語・ツールごとの出力差異を単一の `Finding` スキーマへ統一し、Git 最終更新経過日数（`last_touched_days`）を付与して優先順位付けします。

---

## 2. 全体アーキテクチャ

```mermaid
flowchart LR
    REPO["対象リポジトリ\n(--root / --scope)"] --> DETECT

    subgraph SKILL_CLI["src/skills/dead_code (Python stdlib のみ)"]
        CLI["cli.py\n引数解析・JSON / MD 出力"]
        DETECT["detect_languages()\n言語自動判定"]

        subgraph DETECTORS["言語別コレクター (collector.py)"]
            PY["collect_python()\nvulture (2-pass test_only)\nruff / ヒューリスティック"]
            JS["collect_js()\nknip (--reporter json)\nヒューリスティック"]
            RS["collect_rust()\ncargo check --message-format=json\n(dead_code / unused_* 等)"]
        end

        NORM["Finding 正規化 +\nfilter_and_sort()\n優先度順ソート"]
        GIT["enrich_git_age()\ngit log で last_touched_days 付与"]

        CLI --> DETECT
        DETECT --> PY
        DETECT --> JS
        DETECT --> RS
        PY --> NORM
        JS --> NORM
        RS --> NORM
        NORM --> GIT --> CLI
    end

    subgraph AI_PHASE["AI 精査フェーズ"]
        SWEEP["skill/dead-code-sweep/\nSKILL.md + false_positives.md\n誤検知除外 -> 安全な削除"]
    end

    CLI -->|"JSON / Markdown"| SWEEP
```

---

## 3. 収集・2 パス `test_only` 判定フロー

```mermaid
sequenceDiagram
    autonumber
    participant Caller as ユーザー / dead-code-sweep Skill
    participant CLI as cli.py
    participant Col as collector.py
    participant Ext as vulture / ruff / knip / cargo
    participant Git as git log

    Caller->>CLI: peanuts-skill-dead-code --root . --format markdown
    CLI->>Col: collect_report(root, scope, languages, fast, use_git)
    Col->>Col: detect_languages(root) (python / js / rust)
    par 各言語の検出実行
        Col->>Ext: Pass 1: プロジェクト全体スキャン
        Ext-->>Col: unused_symbol / unused_file / unused_dep 等
        opt not fast (差分スキャン有効)
            Col->>Ext: Pass 2: テスト除外スキャン
            Ext-->>Col: テスト除外でのみ未使用になるシンボル = test_only
        end
        Col->>Col: 組み込みヒューリスティック (コメントアウト / deprecated / version_guard)
    end
    Col->>Col: filter_and_sort() (KIND_PRIORITY 順・重複統合)
    opt use_git
        Col->>Git: 各候補ファイルの最終コミット日時取得
        Git-->>Col: last_touched_days 付与
    end
    Col-->>CLI: 正規化レポート dict (summary / detectors / findings)
    CLI-->>Caller: JSON or Markdown 出力
```

---

## 4. モジュール構成とテスト

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Collector** | [collector.py](../src/skills/dead_code/collector.py) | 言語自動判定、`vulture` / `ruff` / `knip` / `cargo` 検出＆出力パーサ、2 パス `test_only` 差分判定、コメントアウト／deprecated／version guard ヒューリスティック、Git 最終更新日取得、優先度ソート＆Markdown 描画 |
| **CLI** | [cli.py](../src/skills/dead_code/cli.py) | `--root` / `--scope` / `--lang` / `--format` / `--output` / `--min-confidence` / `--fast` / `--no-git` 引数処理 |
| **Skill Assets** | [SKILL.md](../src/skills/dead_code/skill/dead-code-sweep/SKILL.md) / [false_positives.md](../src/skills/dead_code/skill/dead-code-sweep/references/false_positives.md) | 収集結果を基に動的ディスパッチ・フレームワークフック・公開 API 等の誤検知を除外し、安全に削除する AI ワークフロー |

### 自動テスト (`tests/skills/dead_code/`)

- `test_collector.py` で言語判定・パーサ・2 パス `test_only` 差分・ヒューリスティック・優先度ソート・Markdown 出力を検証。
- `test_independence.py` の AST 解析により、標準ライブラリ＋`skills.dead_code` 以外の import 禁止を保証。
