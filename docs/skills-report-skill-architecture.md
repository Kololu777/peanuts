# Report Skill 設計書 (`src/skills/report_skill`)

`src/skills/report_skill`（人間レビュー向け作業報告書スキル `report-skill` 配布・Git ファクト収集・フロー疎通診断ツール）の内部アーキテクチャと処理フローの仕様書です。

使いかた・コマンド一覧は [Report Skill ガイド](../src/skills/report_skill/README.md) を参照してください。

---

## 1. 設計方針

自動レポート化パイプライン（`report_hook` → **`report_skill`** ＋ `artifacts_hook`）の中核として、客観的事実の収集と人間向け編集品質の標準化を担います。

1. **完全独立（依存ゼロ）**: Python 3.11+ 標準ライブラリのみで実装し、`peanuts1`・他カテゴリ・他スキル・外部パッケージへ一切依存しません（`tests/skills/report_skill/test_independence.py` で AST 検証）。
2. **一次ファクトと編集判断の分離**: エージェントの記憶頼みによる漏れやハルシネーションを防ぐため、`collect` が `git status` / `git diff --numstat` / `git log` から事実を機械集計し、エージェントは `SKILL.md` と `rubric.md` に従ってレビュー観点の編集へ集中します。
3. **変更規模に応じた適応的詳細度（Adaptive Depth）**: 変更ファイル数・変更行数から `compact` / `standard` / `deep` を自動判定し、小変更に対する過剰な長文報告や大変更に対する情報不足を防ぎます。

---

## 2. 全体アーキテクチャ

```mermaid
flowchart LR
    subgraph TRIG["起動元"]
        RH["hooks.report_hook 誘導\nまたはユーザー手動依頼"]
        CLI["AI CLI\n(agy / claude / codex)"]
    end

    subgraph SKILL["src/skills/report_skill (Python stdlib のみ)"]
        COL["collector.py\ngit status / diff / log 集計\n機能エリア分類・depth_tier 算出"]
        BUN["skill_bundle.py\nSKILL.md + references 配布\ncheck-flow 診断 / guide 生成"]
        CLI_MOD["cli.py\ncollect / install-skill /\ncheck-flow / guide"]
        ASSETS["skill/report-skill/\nSKILL.md\nreferences/report-template.html\nreferences/rubric.md"]

        CLI_MOD --> COL
        CLI_MOD --> BUN
        ASSETS --> BUN
    end

    subgraph TARGETS["配置先 / 出力先"]
        DIR["各 CLI スキルディレクトリ\n~/.gemini/config/skills/\n~/.claude/skills/\n~/.codex/skills/"]
        OUT["HTML 出力ディレクトリ\n~/.local/share/peanuts-artifacts/artifacts/"]
    end

    RH --> CLI
    CLI -->|"peanuts-skill-report collect"| CLI_MOD
    BUN -->|"install-skill"| DIR
    CLI -->|"スタンドアロン HTML 直接保存"| OUT
```

---

## 3. 報告書生成フロー

```mermaid
sequenceDiagram
    autonumber
    participant Agent as AI CLI (report-skill 実行中)
    participant RS as peanuts-skill-report
    participant Git as Workspace Git Repo
    participant OUT as Artifacts 出力フォルダ

    Agent->>RS: collect --cwd .
    RS->>Git: git status / diff --numstat / diff --name-status / log
    Git-->>RS: 変更ファイル・追加/削除行数・直近コミット
    RS->>RS: 機能エリア分類 + depth_tier 判定 (compact / standard / deep)
    RS-->>Agent: WorkspaceFacts (Markdown / JSON)
    Agent->>Agent: SKILL.md + rubric.md + report-template.html に従いスタンドアロン HTML 作成
    Agent->>OUT: YYYYMMDD-HHMMSS-<project>-<slug>.html を直接保存
    Agent-->>Agent: チャットへは 3 行サマリ + HIGH Hotspots + 保存パスのみ返答
```

---

## 4. モジュール構成とテスト

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Collector** | [collector.py](../src/skills/report_skill/collector.py) | `git status` / `git diff --numstat` / `git diff --name-status` / `git log` の集計、機能エリア別グルーピング、変更規模に応じた `depth_tier` 判定、JSON / Markdown 整形 |
| **Skill Bundle** | [skill_bundle.py](../src/skills/report_skill/skill_bundle.py) | `agy` / `claude` / `codex`（global / project）への `report-skill` 配置、`check-flow` 一括診断、導入ガイド生成 |
| **Skill Assets** | [SKILL.md](../src/skills/report_skill/skill/report-skill/SKILL.md) / [report-template.html](../src/skills/report_skill/skill/report-skill/references/report-template.html) / [rubric.md](../src/skills/report_skill/skill/report-skill/references/rubric.md) | 報告書作成の行動指針・品質ルーブリック・インタラクティブ HTML テンプレート |
| **CLI** | [cli.py](../src/skills/report_skill/cli.py) / [__main__.py](../src/skills/report_skill/__main__.py) | `collect` / `install-skill` / `check-flow` / `guide` サブコマンド |

### 自動テスト (`tests/skills/report_skill/`)

- `test_collector.py` / `test_skill_and_cli.py` で Git 事実収集・エリア分類・スキルインストール・フロー診断・CLI を検証。
- `test_independence.py` の AST 解析により、標準ライブラリ＋`skills.report_skill` 以外の import 禁止を保証。
