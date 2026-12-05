# `tools.make_artifacts` — Standalone Artifacts Hub, Viewer & Agent Skill

`src/peanuts1` / `src/peanuts2` / `src/bots` や外部パッケージに一切依存せず、**Python 3.11+ 標準ライブラリのみ**で動作するマイクロサービス型の **Claude Artifacts 風 HTML 一括管理ツール＋スキル配布パッケージ** です。

作業報告書・設計図解・セキュリティ解説・比較レビュー・インタラクティブ HTML などを **1 つの Artifacts Hub に集約** し、ローカルブラウザ / **Scope** / 自前サーバー（AWS S3・CloudFront・nginx 等）からいつでも見返せます。

## 特徴

- **依存ゼロ**: Python 3.11+ 標準ライブラリのみ（`http.server`, `html.parser`, `tomllib`, `json`, `argparse` 等）
- **1 箇所に HTML をぶち込むだけで一括管理**:
  - CLI (`add`) で登録しても、`artifacts/` フォルダに `.html` ファイルを直接ドロップしても自動認識（`<title>`, `<h1>`, `<meta name="artifact:*">` からメタデータを自動抽出）
  - ギャラリー画面へのドラッグ＆ドロップ追加にも対応（ローカルサーバー起動時）
- **Claude Artifacts 風の分割ビューア UI（ローカル & 静的ホスティング両対応）**:
  - 検索・種別フィルタ（`report` / `explain` / `architecture` / `review` / `dashboard` / `note`）・プロジェクト絞り込み・ピン留め・ビューポート切替（`Full` / `1280` / `820` / `390`）
  - **ライブ自動更新**: エージェントが HTML を追加した瞬間に開いているブラウザ / Scope が自動で最新を反映
  - **Scope 連携しやすい直リンク**: すべての Artifact が `/artifacts/<id>.html` として単体配信されるため、**Standalone ↗** や **Copy URL** から Scope にそのまま渡して確認・レビュー可能
  - **AWS S3 / 静的サーバーにそのまま公開可能**: `build` で生成される `index.html` + `manifest.json` + `artifacts/*.html` はバックエンド不要の Static Mode で動作するため、`aws s3 sync` だけで自分専用の Artifacts サーバーにできます
- **3 つの CLI 向け `make-artifacts` スキルを同梱**:
  - **Antigravity (`agy`)** / **Claude Code (`claude`)** / **Codex CLI (`codex`)** へ `install-skill` 1 コマンドで配置可能
  - `report-hook` の `skill_name = "make-artifacts"` に指定すれば、大規模作業の完了時に自動で作業報告書 HTML が Hub に登録されます

## クイックスタート

```bash
# 1. Artifacts Hub を初期化（デフォルト保存先: ~/.local/share/peanuts-artifacts）
uv run peanuts-tool-make-artifacts init

# 2. agy / Claude Code / Codex に `make-artifacts` スキルを導入
uv run peanuts-tool-make-artifacts install-skill --providers agy,claude,codex --scope global

# 3. ローカルビューアを起動（http://127.0.0.1:8787/）
uv run peanuts-tool-make-artifacts serve

# 4. HTML を追加（または ~/.local/share/peanuts-artifacts/artifacts/ に .html を直接置く）
uv run peanuts-tool-make-artifacts add \
  --title "GitHub PR Bot セキュリティ図解" \
  --kind explain \
  --project peanuts \
  --tags "security,github-pr" \
  --file docs/bots-github-pr-security.html

# 5. AI エージェントへコピペできる導入手順書（Scope / report-hook / AWS S3 含む）を出力
uv run peanuts-tool-make-artifacts guide
```

外部依存がないため、システム標準の Python だけでも直接起動できます：

```bash
PYTHONPATH=src python3 -m tools.make_artifacts serve
```

## 保存先レイアウト（そのまま AWS S3 等へ同期可能）

```text
~/.local/share/peanuts-artifacts/
├── index.html          # ギャラリー＆分割ビューア（Static Mode / Live Server 両対応）
├── manifest.json       # 検索・フィルタ用カタログ
└── artifacts/
    ├── 20261205-004500-auth-refactor-report.html
    └── my-dropped-diagram.html
```

静的ホスティング（AWS S3 + CloudFront 等）へ反映する場合：

```bash
uv run peanuts-tool-make-artifacts build
aws s3 sync ~/.local/share/peanuts-artifacts s3://<your-private-bucket>/ --delete
```

## 環境変数

| 変数 | 説明 |
| --- | --- |
| `PEANUTS_ARTIFACTS_DIR` | Artifacts Hub の保存ディレクトリ（既定: `~/.local/share/peanuts-artifacts`） |
| `PEANUTS_ARTIFACTS_CONFIG` | `make-artifacts.toml` のパス |
| `PEANUTS_ARTIFACTS_URL` | 出力 URL のベース（例: `https://artifacts.example.com`） |
