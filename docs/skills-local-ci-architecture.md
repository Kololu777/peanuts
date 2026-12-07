# Local / Self-Hosted CI Runner 設計書 (`src/skills/local_ci`)

`src/skills/local_ci`（ハードニング済み **Docker / VM 専用** のローカル＆Self-Hosted CI ランナーおよび `local-ci-run` スキル）のセキュリティ境界、実行フロー、モジュール構成仕様書です。

使いかた・コマンド一覧は [Local CI ガイド](../src/skills/local_ci/README.md) を参照してください。

---

## 1. セキュリティ境界と信頼モデル

Self-Hosted CI の最大のリスクは「PR のコード実行からホストの認証情報やファイルシステムへ脱出されること」です。`skills.local_ci` は **信頼領域（ホスト）** と **非信頼領域（隔離コンテナ / VM）** を厳密に分離します。

```mermaid
flowchart TB
    GH["GitHub PR Event\n(opened / synchronize)"] -->|"HMAC-SHA256 + Allowlist"| BOT["peanuts-bot-github-pr\n(Host / Trusted)"]
    BOT -->|"stdin JSON (--from-github-event)"| GATE["Security Gate (models.py)\n二重 Allowlist + ignore_forks\n(fail-closed)"]

    subgraph HOST["信頼領域 (Host)"]
        GATE --> SNAP["Clean Snapshot (sandbox.py)\ngit ls-tree + cat-file --batch\n(.git・未追跡ホスト .env 非含有・.gitattributes 影響なし)"]
        GATE --> REP["GitHub Reporter (github_reporter.py)\ngh api statuses/{sha}\npending / success / failure\n(SIGTERM マスクで終了報告保護)"]
    end

    subgraph UNTRUSTED["非信頼領域 (Isolated Execution — Docker / VM のみ)"]
        DOCKER["Docker Hardened\n--cap-drop=ALL --read-only\n--no-new-privileges --network=none\n--pids-limit --memory --cpus --name"]
        VM["Local VM (Lima mounts:[]) / GCP VM\nstdin tar -> ephemeral dir -> env -i -- -> rm -rf"]
    end

    SNAP -->|"ソースのみマウント / tar 送信\n(GH_TOKEN / ~/.ssh なし)"| DOCKER
    SNAP --> VM
    DOCKER -->|"終了コード + ログのみ"| REP
    VM -->|"終了コード + ログのみ"| REP
    REP -->|"Commit Status (peanuts-ci/<job>)"| GH
```

### 4 つの防御層

1. **入口の独立二重認証・`ok-to-test` ラベル承認・リポジトリ内設定制限（Fail-Closed）**: `peanuts-bot-github-pr` の Allowlist に加え、`--from-github-event` 実行では **リポジトリ外に置いた信頼済み設定** で `[security]` を検証し（`approval_labels = ["ok-to-test"]`＋`allow_approved_forks = true` によるメンテナ承認コミット実行にも対応）、`git fetch` の前に `gh api` で GitHub 本体の PR `head.sha` / 作者 / 付与ラベル / フォーク有無を独立照合します。さらに手動 `run` でも、リポジトリ内 `.peanuts-ci.toml` に `[vm]`・`[jobs.env]`・`pass_env`・`network != "none"`・`gpus`・`read_only_root = false`・`run_as_non_root = false`・`worktree`・カスタム `log_dir`・`--report-github` が含まれる場合は拒否します。
2. **フィルタ非依存のスナップショット切り出し＋2 パス symlink 再検証**: `checkout_mode = "snapshot"`（既定・イベント実行時必須）は `GIT_CONFIG_GLOBAL=/dev/null` / `GIT_CONFIG_NOSYSTEM=1` / `core.hooksPath=/dev/null` 下で `git ls-tree -r -z`＋ストリーミング `git cat-file --batch`（stderr 非同期ドレイン・サイズ/件数/時間上限付き）により blob を展開し、全展開後に全 symlink を 2 パス目で再解決検査して多段 symlink 連鎖脱出も遮断します。
3. **コンテナ env とホスト `docker` CLI env の完全分離**: Docker バックエンドはコンテナ用環境変数を `0o600` の一時 `--env-file` 経由で注入し、ホスト側 `docker` CLI の `proc_env`（実 `HOME`・絶対パスのみの `PATH`）とは完全分離します。VM バックエンドも `-A` / `-At` / `ForwardAgent=yes` 等を網羅拒否し、`-o ForwardAgent=no -o ClearAllForwardings=yes` を自動付与します（`SSH_AUTH_SOCK` は `use_ssh_agent = true` 明示時のみ転送）。
4. **隔離バックエンド限定（Docker / VM のみ）＋シグナル遅延配送**: `backend = "docker"`（全ケイパビリティ剥奪・Read-only ルート・非 root・`--memory-swap` 固定・デフォルト `--network=none`・タイムアウト/中断時の `docker rm -f`）と `backend = "vm"` のみを許可します。終了ステータス報告中は `pthread_sigmask(SIG_BLOCK, {SIGTERM, SIGINT})` でシグナルを破棄せず遅延配送するため、`success -> error` 上書き競合もシグナル取りこぼしも発生しません。

---

## 2. DAG 実行と GitHub Commit Status 書き戻しフロー

```mermaid
sequenceDiagram
    autonumber
    participant Caller as 開発者 / github_pr Bot
    participant Runner as run_ci (runner.py)
    participant Snap as sandbox.py
    participant Box as Docker / VM
    participant GH as GitHub Commit Status (gh api)

    Caller->>Runner: run [--from-github-event] [--report-github]
    opt --from-github-event
        Runner->>Runner: evaluate_trigger_security() (fail-closed)
    end
    Runner->>Runner: resolve_job_order() (DAG トポロジカル順)
    Runner->>Snap: prepare_source_directory() (git ls-tree + cat-file / clean copy)

    loop 各ジョブ (depends_on 順)
        alt 依存ジョブが失敗済み
            Runner->>GH: POST status=failure (skipped)
        else 実行可能
            Runner->>GH: POST status=pending (peanuts-ci/<job>)
            Runner->>Box: ハードニング済みコマンド実行 (timeout 付き)
            Box-->>Runner: returncode + stdout/stderr
            Runner->>Runner: ログ保存 (~/.cache/peanuts-local-ci/logs/<run_id>/<job>.log)
            Runner->>GH: POST status=success / failure (+ 140文字要約)
        end
    end

    Runner->>Snap: cleanup_source_directory() (必ず実行)
    Runner-->>Caller: RunSummary (Markdown / JSON)
```

---

## 3. モジュール構成とテスト

| モジュール | パス | 主な責務 |
| --- | --- | --- |
| **Models & Gate** | [models.py](../src/skills/local_ci/models.py) | `GitHubTriggerContext`（`bots.github_pr` stdin JSON パース）、`SecurityPolicy`、fail-closed な `evaluate_trigger_security()`、`JobResult` / `RunSummary` |
| **Config** | [config.py](../src/skills/local_ci/config.py) | `.peanuts-ci.toml` 厳格検証、DAG 循環依存・無効依存検出、禁止シークレット転送拒否、Docker/VM 限定ガード、スターター TOML 生成 |
| **Sandbox** | [sandbox.py](../src/skills/local_ci/sandbox.py) | `git ls-tree` + `git cat-file --batch` フィルタ耐性スナップショット展開（パストラバーサル／hardlink／symlink 脱出検査）、Docker ハードニング（`-e KEY` 非露出・`docker rm -f` 掃除付き）／VM（stdin tar 転送＋`exec env -i --`＋`trap` 自動掃除）コマンドビルダー |
| **GitHub Reporter** | [github_reporter.py](../src/skills/local_ci/github_reporter.py) | ホスト側 `gh api` による PR 実態検証（`verify_github_pr_trigger`）および Commit Status 投稿（固定スキーマ・140 文字トリミング） |
| **Runner** | [runner.py](../src/skills/local_ci/runner.py) | DAG トポロジカル実行、ジョブ単位のスナップショット隔離、依存失敗スキップ、タイムアウト／SIGTERM 掃除、ログ保存＆要約、Markdown 整形 |
| **Skill Bundle** | [skill_bundle.py](../src/skills/local_ci/skill_bundle.py) / [SKILL.md](../src/skills/local_ci/skill/local-ci-run/SKILL.md) | `local-ci-run` スキル配布、`github_pr` Bot ＋ Local VM / GCP VM 運用ガイド生成 |
| **CLI** | [cli.py](../src/skills/local_ci/cli.py) / [__main__.py](../src/skills/local_ci/__main__.py) | `init` / `validate` / `list` / `run` / `guide` / `install-skill` サブコマンド |

### 自動テスト (`tests/skills/local_ci/`)

- `test_config_and_security.py`: TOML 厳格検証、循環依存・無効ジョブ依存拒否、`act`/`host`/`network="host"` 禁止、禁止 `pass_env` 拒否、fail-closed な Allowlist / フォーク拒否検証。
- `test_sandbox_and_runner.py`: Docker ハードニング全フラグ・シークレット非混入・VM コマンド生成、tar パストラバーサル／hardlink／symlink 脱出拒否、DAG 依存スキップ、GitHub PR 検証・Commit Status 投稿、`--from-github-event` 統合、CLI & `install-skill` を検証。
- `test_independence.py`: AST 解析により標準ライブラリ＋`skills.local_ci` 以外の import 禁止を保証。
