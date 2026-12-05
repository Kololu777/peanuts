---
name: report-skill
description: >-
  Investigate completed engineering work and produce a high-signal, human-reviewable
  work report (作業報告書) highlighting design decisions, review hotspots, honest
  verified vs. unverified checks, and interactive review checklists — published as a
  self-contained HTML artifact into the Peanuts Artifacts Hub (`make-artifacts`) for
  viewing in a browser or Scope. Use when triggered by `report-hook` or when the user
  asks for a post-task work report / handoff summary.
---

# Work Report Skill (`report-skill`)

Produce a **human-reviewable engineering work report** so the user can inspect and trust
a large or long-running AI task in 2–3 minutes without wading through thousands of diff lines.

This skill defines **what to investigate and how to structure the report**, then hands off
rendering/storage/viewing to the Peanuts Artifacts Hub (`peanuts-tool-make-artifacts`).

## Core Principles

1. **Facts only — never fabricate**: every file count, line count, command, and test result
   must come from real workspace observation.
2. **Prioritize human review signal over raw logs**: lead with *Why*, *Review Hotspots*,
   and *Not Verified* items instead of dumping flat file lists.
3. **Keep the chat clean**: publish the full visual report as a standalone HTML artifact,
   then return only a concise 3-bullet summary, top `HIGH` hotspots, and clickable URLs in chat.
4. **No secrets**: never include API keys, tokens, cookies, passwords, or private credentials.

## Workflow

### 1. Collect Real Workspace Facts

Gather accurate change facts before writing anything. Prefer the bundled collector if available:

```bash
peanuts-tool-report-skill collect --json
```

(Fallback if not on `PATH`: run `git status --short`, `git diff --numstat`, and `git log -n 5 --oneline`.)

Also review:
- Any trigger metrics passed by `report-hook` (`duration`, `tool_calls`, `changed_files`, `changed_lines`).
- Exact commands you actually ran during this task (tests, linters, typecheckers, builds) and their real outcomes.

### 2. Choose Report Depth (Adaptive Depth)

Select depth based on actual change scope (details in [references/rubric.md](./references/rubric.md)):

- **`compact`** (`<= 3 files` and `<= 120 lines`): single-screen summary, hotspots, verification table, next actions.
- **`standard`** (`4–12 files` or `121–800 lines`): full sections + logical change map + interactive review checklist.
- **`deep`** (`> 12 files` or `> 800 lines`, or architectural/security changes): full sections + inline SVG architecture/impact diagram + collapsible per-area details + ranked review hotspots.

### 3. Structure the Report Content

Every work report MUST include these sections (with stable `id="sec-*"` anchors so the user
can inspect or annotate sections in **Scope**):

1. **`#sec-summary` — 30秒サマリ & スコープ境界**
   - What was achieved (2–3 concrete sentences).
   - **意図的に触っていないこと（Out of Scope）** so the reviewer knows what is safe.
   - KPI strip: changed files, insertions/deletions, verification pass status, recommended review time.
2. **`#sec-hotspots` — Review Hotspots（人間が優先確認すべき箇所）**
   - Rank concrete areas as `HIGH` / `MED` / `LOW` (security boundaries, behavior changes,
     config/schema changes, assumptions, complex edge cases).
   - Include exact file paths, *why* it needs human eyes, and your confidence level.
3. **`#sec-decisions` — 設計判断とトレードオフ（Why）**
   - Key decisions made, chosen option, rejected alternative, and rationale.
4. **`#sec-changes` — 意味単位の変更マップ（＋影響図 SVG）**
   - Group files by functional area (not an unsorted alphabetical list).
   - For `deep` (or architectural) work, include an inline `<svg viewBox="...">` diagram
     showing module/data flow or before/after boundaries.
5. **`#sec-verification` — 検証エビデンス（実施済み vs 未実施）**
   - **実施して PASS した検証**: exact commands + observed results.
   - **未検証・スキップした項目**: explicitly list anything not tested (e.g., live browser check,
     external API/AWS deployment, migration on prod data). Never hide gaps.
6. **`#sec-checklist` — インタラクティブ確認チェックリスト**
   - Actionable checkboxes tailored to this change, persisted in `localStorage` keyed by report ID.
7. **`#sec-next` — 次のアクション（コピペ用コマンド）**
   - Ready-to-run verification, launch, or follow-up commands.

### 4. Generate Self-Contained HTML & Publish to Artifacts Hub

Use [references/report-template.html](./references/report-template.html) as the visual baseline:
- **Zero external network dependencies** (inline CSS, JS, and SVG only — works offline, in Scope, and on AWS S3).
- Include `<meta name="artifact:*">` tags (`artifact:kind="report"`, `artifact:project`, `artifact:tags`, `description`).

Publish to the centralized hub:

```bash
peanuts-tool-make-artifacts add \
  --title "<作業内容がひと目で分かる日本語タイトル>" \
  --kind report \
  --project "$(basename "$PWD")" \
  --tags "<relevant,tags,report>" \
  --summary "<1〜2文の要約>" \
  --file /tmp/work-report.html \
  --json
```

Fallback order if `peanuts-tool-make-artifacts` is not directly on `PATH`:
1. `uv run peanuts-tool-make-artifacts add ...` (inside the `peanuts` repository).
2. `uvx --from git+https://github.com/Kololu777/peanuts peanuts-tool-make-artifacts add ...`.
3. Write the HTML directly to `${PEANUTS_ARTIFACTS_DIR:-$HOME/.local/share/peanuts-artifacts}/artifacts/<YYYYMMDD-HHMMSS>-<slug>.html`.
4. If filesystem publishing is impossible, output a concise structured Markdown report directly in chat.

Delete any temporary staging file (e.g. `/tmp/work-report.html`) after publishing.

### 5. Concise Chat Handoff

Return a short, scannable message in chat (do NOT paste the entire report):
- **Viewer URL**: `http://127.0.0.1:8787/#artifact=<id>` (or configured `PEANUTS_ARTIFACTS_URL`)
- **Direct HTML URL (Scope 用)**: `http://127.0.0.1:8787/artifacts/<id>.html`
- **File Path**: stored `.html` path
- **3-bullet summary** + any **`HIGH` Review Hotspots** and **Not Verified** items the user should notice immediately.
