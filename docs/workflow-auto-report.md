# 自動レポート化パイプライン連携ガイド

Peanuts の **Hook (`report_hook` / `artifacts_hook`)** と **Skill (`report_skill`)** を組み合わせると、AI エージェントが一定規模以上の作業を終えた瞬間に、**自動で人間レビュー用のスタンドアロン作業報告書 HTML を作成し、共通の成果物フォルダへ保存する** ワークフローを構築できます。

チャット欄に長大な作業報告が流れるのを防ぎつつ、「変更の影響範囲」「要確認ホットスポット」「設計判断の理由」「未検証項目」をブラウザや Scope で素早くレビューできるのが狙いです。

---

## 1. 全体フローと責務分担

```mermaid
sequenceDiagram
    autonumber
    actor Human as 開発者
    participant CLI as AI CLI (agy / claude / codex)
    participant AHook as artifacts_hook<br/>(SessionStart 保存先注入)
    participant Hook as report_hook<br/>(Stop 発火判定)
    participant Skill as report_skill<br/>(事実収集 + 編集指針)
    participant Dir as 共通保存フォルダ<br/>(~/.local/share/peanuts-artifacts/artifacts/)

    CLI->>AHook: SessionStart (任意)
    AHook-->>CLI: 共通 HTML 保存先ルールを注入
    Human->>CLI: 実装・リファクタ等の依頼
    CLI->>CLI: ツール実行・コード変更を完了
    CLI->>Hook: Stop Hook 発火 (stdin JSON)
    Hook->>Hook: ターン単体の経過時間・ツール回数・変更規模を計測

    alt 閾値未満 / 既に発火済み
        Hook-->>CLI: {} (通常終了)
    else 閾値超過 (FIRE)
        Hook-->>CLI: decision=continue/block + report-skill 誘導
        CLI->>Skill: peanuts-skill-report collect (git 事実集計)
        Skill-->>CLI: 変更エリア・行数・推奨深度 (compact/standard/deep)
        CLI->>Dir: SKILL.md + テンプレートに従いスタンドアロン HTML を直接保存
        CLI-->>Human: 3 行サマリ + HIGH Hotspots + 保存パスを返答
    end

    Human->>Dir: ブラウザ / Scope で作業報告書をレビュー
```

| 役割 | コンポーネント | 責務 | 単体でも使えるか |
| --- | --- | --- | --- |
| **発火判定 (`Stop`)** | `hooks.report_hook` | ターン完了時に作業規模を計測し、報告書を出すべきか判定してスキルへ誘導する | 任意のスキルへの誘導フックとして単体利用可 |
| **保存先誘導 (`SessionStart`)** | `hooks.artifacts_hook` | HTML 成果物の共通保存先ルールをセッション開始時に 1 回注入する | 汎用図解・解説 HTML の保存先統一として単体利用可 |
| **取材・編集 (`Skill`)** | `skills.report_skill` | Git から正確な変更事実を集計し、人間レビューに効く構成でスタンドアロン HTML 報告書を書かせる | 手動で「作業報告書を作って」と頼むだけで利用可 |

---

## 2. 最短セットアップ（5 ステップ）

前提として `uv tool install .`（または `pipx install .`）で CLI コマンドを導入済みとします。

### ステップ 1: 成果物の保存先ディレクトリと `artifacts_hook` を準備する

HTML の保存先ディレクトリ（既定: `~/.local/share/peanuts-artifacts/artifacts`）を作成し、任意で `artifacts_hook` の設定ファイルを用意します。

```bash
mkdir -p ~/.local/share/peanuts-artifacts/artifacts
peanuts-hook-artifacts init -o ~/.config/peanuts/artifacts.toml
```

### ステップ 2: `report-skill` を各 CLI へ配置する

```bash
peanuts-skill-report install-skill --providers agy,claude,codex --scope global
```

> 特定の CLI のみ使う場合は `--providers claude` のように絞れます。特定リポジトリ内だけで有効にしたい場合は `--scope project` を指定してください。

### ステップ 3: `report_hook` の設定ファイルを作成する

```bash
peanuts-hook-report init -o ~/.config/peanuts/report-hook.toml
peanuts-hook-report validate -c ~/.config/peanuts/report-hook.toml
```

既定の閾値（OR 判定・ターン単体計測）は「5 分以上」「ツール実行 15 回以上」「4 ファイル以上変更」「150 行以上変更」のいずれかです。ブラウザ UI を使ってスライダーで直感的に調整・シミュレーションすることもできます。

```bash
peanuts-hook-report ui -c ~/.config/peanuts/report-hook.toml --port 8788
```

### ステップ 4: 各 AI CLI の Stop Hook へ登録する

以下のコマンドで、対象 CLI（`agy` / `claude` / `codex`）の設定ファイルに貼り付ける手順書を生成します。

```bash
peanuts-hook-report guide -c ~/.config/peanuts/report-hook.toml
```

生成されたガイドに従い、お使いの CLI のフック設定へ登録してください。

### ステップ 5: 疎通と実発火を確認する

```bash
# 1. スキル・保存先ディレクトリ・CLI の準備状態を一括診断
peanuts-skill-report check-flow --providers agy,claude,codex --scope global

# 2. フックのオフライン契約テスト (3 CLI × 4 シナリオ)
peanuts-hook-report test-fire -c ~/.config/peanuts/report-hook.toml --provider all

# 3. 実機プリンターテスト (例: claude で実際に Stop Hook が発火するか検証)
peanuts-hook-report test-live -c ~/.config/peanuts/report-hook.toml --provider claude
```

---

## 3. 日常の使い方

- **自動発火のとき**: 大きな作業ターンが終わると `report_hook` が自動で `report-skill` を起動し、スタンドアロン HTML が保存されてチャットに短いサマリとファイルパスが返ります。
- **手動で報告書を出したいとき**: エージェントに「`report-skill` で今回の作業報告書を作って」と伝えるだけで同じフォーマットで保存されます。
- **閾値を実測ベースで見直したいとき**: `peanuts-hook-report history -c ~/.config/peanuts/report-hook.toml` で過去のターン実測値（所要時間・ツール回数・変更規模）を確認できます。

---

## 4. よくあるつまずき

- **ポート `8787` が競合する**: `peanuts-bot-github-pr` と `peanuts-hook-report ui` はどちらも既定ポートが `8787` です。同時起動時は片方に `--port 8788` を指定してください。
- **過去の未コミット変更で毎回発火してしまう**: `report-hook.toml` の `diff_scope` が `"turn"`（既定）になっているか確認してください。`"turn"` では最新ターンの変更のみを計測します。
- **設定ファイルや保存先を変えたい**: 環境変数 `REPORT_HOOK_CONFIG` や `PEANUTS_ARTIFACTS_DIR` を設定すると、コマンドごとの `-c` / `--artifacts-dir` 指定を省略できます。

---

## 関連ドキュメント

- [Artifacts Hook ガイド](../src/hooks/artifacts_hook/README.md)
- [Report Hook ガイド](../src/hooks/report_hook/README.md) / [設計書](hooks-report-hook-architecture.md)
- [Report Skill ガイド](../src/skills/report_skill/README.md) / [設計書](skills-report-skill-architecture.md)
