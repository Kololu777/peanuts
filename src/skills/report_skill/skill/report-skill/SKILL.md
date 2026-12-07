---
name: report-skill
description: >-
  Investigate completed engineering work and produce a high-signal, human-reviewable
  work report (作業報告書) highlighting design decisions, review hotspots, honest
  verified vs. unverified checks, and interactive review checklists — written as a
  self-contained HTML artifact for viewing in a browser or Scope. Use when triggered
  by `report-hook` or when the user asks for a post-task work report / handoff summary.
---

# Work Report Skill (`report-skill`)

Produce a **human-reviewable engineering work report** so the user can inspect and trust
a large or long-running AI task in 2–3 minutes without wading through thousands of diff lines.

This skill defines **what to investigate, how to structure the report, and where to write**
the standalone self-contained HTML artifact.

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

### 4. Generate & Save Self-Contained HTML

Use [references/report-template.html](./references/report-template.html) as the visual baseline:
- **Zero external network dependencies** (inline CSS, JS, and SVG only — works offline and in Scope).
- Include `<meta name="artifact:*">` tags (`artifact:kind="report"`, `artifact:project`, `artifact:tags`, `description`).

Write the HTML directly to the shared artifacts directory:

```text
${PEANUTS_ARTIFACTS_DIR:-$HOME/.local/share/peanuts-artifacts}/artifacts/<YYYYMMDD-HHMMSS>-<project>-<slug>.html
```

- If `artifacts_hook` (SessionStart) injected an explicit output directory, follow that directory.
- Create parent directories if needed.
- If filesystem writing is impossible, output a concise structured Markdown report directly in chat.

### 5. Concise Chat Handoff

Return a short, scannable message in chat (do NOT paste the entire report):
- **File Path**: stored `.html` path (clickable `file://` link)
- **3-bullet summary** + any **`HIGH` Review Hotspots** and **Not Verified** items the user should notice immediately.
