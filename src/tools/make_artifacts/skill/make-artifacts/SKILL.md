---
name: make-artifacts
description: >-
  Generate rich, Claude-Artifacts-style self-contained HTML artifacts (work reports,
  visual architecture diagrams, security/design explainers, comparison matrices, and
  interactive dashboards) and publish them into the centralized Peanuts Artifacts Hub
  for viewing in a local browser, Scope, or a self-hosted static server (e.g., AWS S3).
  Use when the user asks for a work report (作業報告書), visual explanation (図解・解説),
  architecture walkthrough, review comparison, interactive HTML artifact, or when
  triggered by `report-hook`.
---

# Make Artifacts (`make-artifacts`)

Create a standalone, self-contained HTML artifact and publish it to the centralized
Peanuts Artifacts Hub so the user can browse it in the split-pane gallery or open its
direct HTML URL in a browser / **Scope** (or sync the hub to AWS S3 / a private server).

## When to Use

- The user asks for a work report (`作業報告書`, `サマリー`, `変更のまとめ`) after completing work.
- The user asks to explain a system, bug, security boundary, or design visually (`図解して`, `HTMLで説明して`, `Claude Artifactsみたいに作って`).
- A `Stop` hook (such as `report-hook`) instructs you to generate a human-readable report.
- You want to hand off a structured comparison, interactive calculator, or visual checklist.

## Workflow

### 1. Gather Real Context First

Before writing HTML, ground every claim in actual workspace facts:

- For **work reports (`report`)**: inspect `git status`, `git diff --stat`, recent commits, modified file paths, and actual test/lint outcomes. Never fabricate metrics or test results.
- For **explanations / architecture (`explain` / `architecture`)**: read the real source files and trace exact call flows, types, configs, and failure modes.
- **Security hygiene**: never embed secrets, API keys, tokens, cookies, or private credentials in the HTML.

### 2. Choose an Artifact Kind

Pick one `kind`:

- `report`: 作業報告書 — summary, KPI cards, changed files, verification results, risks & next steps.
- `explain`: 解説・図解 — concept walkthrough, step-by-step flow, before/after or attack/defense examples.
- `architecture`: 設計・構成図 — component diagram, state/data flow SVG, trade-offs table.
- `review`: 比較・レビュー — options matrix, pros/cons, recommendation callout.
- `dashboard`: インタラクティブツール — filterable table, simulator, calculator, or inspector.
- `note`: その他メモ・チェックリスト。

For detailed visual structure, CSS tokens, SVG diagram patterns, and interactive widgets,
read [references/html-design-guide.md](./references/html-design-guide.md).

### 3. Author a Single Self-Contained HTML File

Follow these mandatory rules so the artifact renders identically offline, inside the
hub's `<iframe>`, standalone in **Scope**, and on static hosting (AWS S3 / CloudFront):

1. **Zero external network dependencies**: inline all `<style>`, `<script>`, and `<svg>` diagrams. Do not rely on external CDNs, Google Fonts, or external JS libraries.
2. **Self-describing `<head>` metadata**: include `<title>` and `<meta name="artifact:*">` tags:
   ```html
   <title>作業報告書タイトル</title>
   <meta name="description" content="1〜2行の要約" />
   <meta name="artifact:kind" content="report" />
   <meta name="artifact:project" content="repo-name" />
   <meta name="artifact:tags" content="tag1,tag2" />
   ```
3. **Visual clarity over walls of text**:
   - Lead with a crisp header (badge, title, 1-2 sentence TL;DR, key stats).
   - Use inline SVG diagrams, comparison cards, collapsible `<details>`, tabs, or interactive toggles where they genuinely clarify the topic.
   - Support readable typography (`line-height: 1.65`, comfortable max-width `1040px`, high contrast, responsive layout from desktop down to `390px`).
4. **Safe DOM updates**: if writing inline JS, escape dynamic text (`textContent` instead of raw `innerHTML` on untrusted strings).

### 4. Publish into the Centralized Artifacts Hub

Write the HTML to a temporary file (or pipe via stdin) and register it using
`peanuts-tool-make-artifacts add`:

```bash
peanuts-tool-make-artifacts add \
  --title "<日本語または英語のタイトル>" \
  --kind "<report|explain|architecture|review|dashboard|note>" \
  --project "$(basename "$PWD")" \
  --tags "<comma,separated,tags>" \
  --summary "<1〜2文の要約>" \
  --file /tmp/artifact.html \
  --json
```

Fallback resolution if `peanuts-tool-make-artifacts` is not directly on `PATH`:

1. Try `uv run peanuts-tool-make-artifacts add ...` if inside the `peanuts` repo.
2. Otherwise try `uvx --from git+https://github.com/Kololu777/peanuts peanuts-tool-make-artifacts add ...`.
3. As a last resort, write the self-contained HTML directly into
   `${PEANUTS_ARTIFACTS_DIR:-$HOME/.local/share/peanuts-artifacts}/artifacts/<YYYYMMDD-HHMMSS>-<slug>.html`
   — the viewer auto-discovers dropped `.html` files using their `<title>` and `<meta name="artifact:*">` tags.

Remove any temporary `/tmp/artifact.html` file after publishing.

### 5. Verify & Report URLs to the User

After publishing, check that the command exited cleanly and report:

1. **Viewer URL** (`viewer_url`, e.g. `http://127.0.0.1:8787/#artifact=<id>`)
2. **Direct HTML URL** (`direct_url`, e.g. `http://127.0.0.1:8787/artifacts/<id>.html` — ready to open directly in a browser or **Scope**)
3. **Stored file path** (`file_path`)
4. A 2-3 bullet summary of what the artifact covers.

If the local viewer server is not yet running, remind the user they can start it once with:

```bash
peanuts-tool-make-artifacts serve
```
