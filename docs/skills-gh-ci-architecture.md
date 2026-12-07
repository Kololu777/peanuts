# GH CI Check 設計書 (`src/skills/gh_ci`)

`src/skills/gh_ci`（`gh` CLI ＋オプション Buildkite REST API を用いた PR CI 状況・ステップ詳細・失敗ログ抜粋ツールおよび `gh-ci-check` スキル）の内部アーキテクチャとデータフロー仕様書です。

使いかた・コマンド一覧は [GH CI Check ガイド](../src/skills/gh_ci/README.md) を参照してください。

---

## 1. 設計方針

1. **完全独立（依存ゼロ）**: Python 3.11+ 標準ライブラリのみで実装し、`peanuts1`・他カテゴリ・他スキル・外部 Python パッケージへ一切依存しません（`tests/skills/gh_ci/test_independence.py` で AST 検証）。
2. **認証は既存 `gh` CLI に委譲**: 新規の GitHub トークン管理を増やさず、開発者がログイン済みの `gh` CLI を配列形式 `exec`（シェル非経由）で安全に呼び出します。
3. **コンテキスト爆発を防ぐログ要約**: 失敗ログは ANSI エスケープを除去し、エラーキーワード周辺と末尾を優先抽出して `--max-log-lines` 以内へ収めるため、人間にも AI エージェントにも読みやすい出力になります。
4. **プロバイダ透過＋将来のローカル CI 実行への接続**: GitHub Actions（`CheckRun`）と Buildkite 等の外部 CI（`StatusContext`）を単一の `CheckItem` モデルへ正規化し、ワークフローファイルパス（`workflow_path`）も保持してローカル再現へ繋げやすくします。

---

## 2. 全体アーキテクチャ

```mermaid
flowchart LR
    subgraph CALLERS["呼び出し元"]
        USER["開発者 (手動 CLI)"]
        AGENT["AI CLI (gh-ci-check スキル)"]
    end

    subgraph SKILL["src/skills/gh_ci (Python stdlib のみ)"]
        CLI["cli.py\nstatus / list / logs /\nwatch / install-skill"]
        CLIENT["gh_client.py\ngh subprocess 実行\nURL パース・run キャッシュ\nログ要約・Buildkite API"]
        MOD["models.py\nCIReport / CheckItem /\nStepStatus / Annotation"]
        FMT["formatter.py\nBuildkite 風 Markdown 整形"]
        BUN["skill_bundle.py\ngh-ci-check スキル配布"]

        CLI --> CLIENT
        CLI --> FMT
        CLI --> BUN
        CLIENT --> MOD
        FMT --> MOD
    end

    subgraph EXT["外部 CLI / API"]
        GH["gh CLI\npr view / pr list /\nrun view / api"]
        BK["Buildkite REST API (任意)\nBUILDKITE_API_TOKEN 設定時のみ"]
    end

    USER --> CLI
    AGENT --> CLI
    CLIENT -->|"exec (配列引数)"| GH
    CLIENT -.->|"urllib GET (任意)"| BK
```

---

## 3. `status` 実行時の詳細収集フロー

```mermaid
sequenceDiagram
    autonumber
    participant CLI as peanuts-skill-gh-ci
    participant GH as gh CLI
    participant BK as Buildkite API (任意)

    CLI->>GH: gh pr view [pr] --json ...,statusCheckRollup
    GH-->>CLI: PR メタデータ + CheckRun / StatusContext 一覧
    CLI->>CLI: bucket 分類 (fail / cancel / pending / pass / skipping) & 優先ソート

    loop 失敗・実行中 (または --all-steps 指定) の GitHub Actions CheckRun
        opt run_id 未キャッシュ
            CLI->>GH: gh run view <run_id> --json workflowName,headSha,jobs (headSha 検証)
            CLI->>GH: gh api repos/<repo>/actions/runs/<run_id> --jq .path (--hostname 対応)
        end
        opt 失敗 / キャンセル (headSha & job_id 検証通過時のみ fail-closed 取得)
            CLI->>GH: gh api repos/<repo>/check-runs/<job_id>/annotations --paginate --slurp
            CLI->>GH: gh run view <run_id> --job <job_id> --log-failed (GHES HOST/OWNER/REPO 対応)
            CLI->>CLI: ANSI/bidi 除去 + エラー周辺/末尾抜粋 (trim_log_excerpt)
        end
    end

    opt Buildkite URL あり & BUILDKITE_API_TOKEN 設定済み (& BUILDKITE_ALLOWED_PIPELINES 許可)
        CLI->>BK: GET /v2/organizations/{org}/pipelines/{pipeline}/builds/{n} (SHA 完全一致検証)
        BK-->>CLI: jobs 一覧 (ステップ詳細)
        opt 失敗ジョブあり
            CLI->>BK: GET .../jobs/{job_id}/log
            BK-->>CLI: 失敗ログ抜粋 (動的フェンス・サニタイズ)
        end
    end

    CLI-->>CLI: CIReport -> Markdown / JSON 出力
```

---

## 4. モジュール構成とテスト

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Models** | [models.py](../src/skills/gh_ci/models.py) | `CIReport`, `PRSummary`, `CheckItem`, `StepStatus`, `Annotation`, `PRListEntry` と 5 段階バケット／総合判定ロジック |
| **GH / Buildkite Client** | [gh_client.py](../src/skills/gh_ci/gh_client.py) | `gh` コマンド実行（DI 可能）、Actions / Buildkite URL パース、`run_id` キャッシュ付き詳細取得、アノテーション・失敗ログ抜粋、Buildkite REST API 補完、`watch` ポーリング |
| **Formatter** | [formatter.py](../src/skills/gh_ci/formatter.py) | Buildkite 風の Markdown レポート・PR 一覧テーブル・所要時間フォーマット |
| **Skill Bundle** | [skill_bundle.py](../src/skills/gh_ci/skill_bundle.py) / [SKILL.md](../src/skills/gh_ci/skill/gh-ci-check/SKILL.md) | `agy` / `claude` / `codex`（global / project）への `gh-ci-check` スキル配布 |
| **CLI** | [cli.py](../src/skills/gh_ci/cli.py) / [__main__.py](../src/skills/gh_ci/__main__.py) | `status` / `list` / `logs` / `watch` / `install-skill` サブコマンド |

### 自動テスト (`tests/skills/gh_ci/`)

- `test_gh_client.py`: URL パース、ログ抜粋、GitHub Actions（成功・失敗・実行中・ステップ・アノテーション・ログ）、Buildkite API 補完、オープン PR 一覧、`watch` 完了待ち・タイムアウトをすべてモック注入でオフライン検証。
- `test_cli_and_skill.py`: CLI 全サブコマンド（Markdown / JSON 出力・終了コード）と `install-skill` を検証。
- `test_independence.py`: AST 解析により標準ライブラリ＋`skills.gh_ci` 以外の import 禁止を保証。
