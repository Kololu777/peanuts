# HTML Artifact Design Guide

Use this reference when building standalone HTML artifacts for the Peanuts Artifacts Hub.

## Core Layout & Visual System

- **Container**: `max-width: 1040px; margin: 0 auto; padding: 32px 20px 80px;`
- **Palette (Dark editorial default — legible in both standalone browser and Scope)**:
  ```css
  :root {
    --bg: #0f172a;
    --surface: #1e293b;
    --surface-2: #273549;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --blue: #38bdf8;
    --green: #22c55e;
    --amber: #f59e0b;
    --red: #ef4444;
    --purple: #a78bfa;
  }
  ```
- **Typography**:
  - Sans: `-apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Kaku Gothic ProN", "Yu Gothic", sans-serif`
  - Mono: `ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace`
- **No external dependencies**: inline all styles, scripts, and SVG illustrations so files work offline, inside `<iframe>`, in Scope, and on static S3 hosting.

## Archetype Blueprints

### `report` (作業報告書)
1. **Header**: Category badge + clear title + date/branch/repo subtitle + 1-2 sentence executive summary.
2. **KPI Strip** (3-4 metric cards): Changed files, insertions/deletions, tests passed, key outcome.
3. **What Changed**: Grouped by logical area (not just a raw file dump), with file paths in `<code>` and concise explanations of *why*.
4. **Architecture / Flow Diagram (inline SVG)**: Show before/after or how the new component interacts with existing pieces.
5. **Verification Evidence**: Exact commands run (lint, typecheck, tests) with pass/fail badges and concrete counts.
6. **Risks, Trade-offs & Next Steps**: Honest callout cards for follow-ups or caveats.

### `explain` (解説・図解)
1. **TL;DR Callout**: Answer the core question in 3 lines at the top.
2. **Mental Model Diagram (inline SVG)**: Visual flow with color-coded actors/boundaries (safe=green, warning=amber, danger=red, info=blue).
3. **Interactive Scenario Switcher or Stepper**: Buttons/tabs that toggle between concrete scenarios (e.g., "Normal Flow" vs "Failure / Attack Case") so the reader actively sees the difference.
4. **Concrete Examples**: Side-by-side cards comparing bad vs good or old vs new.
5. **Quick Reference Table**: Dense lookup table at the bottom.

### `architecture` (設計・構成図)
1. **System Context SVG**: Boxes with rounded corners, directional arrows with `<marker>`, clear layer labels.
2. **Component Responsibilities Grid**: 2-3 column cards per module/service.
3. **Sequence / State Transition Walkthrough**: Numbered steps showing exact payloads or state changes.
4. **Design Decisions & Trade-offs**: Table with Decision / Chosen Option / Alternative / Rationale.

### `review` (比較・レビュー)
1. **Recommendation Banner**: Clear verdict up front.
2. **Comparison Matrix**: Feature/criteria rows with visual check/warn/cross chips.
3. **Deep-Dive Cards**: Pros, cons, migration effort, and risk per option.

### `dashboard` (インタラクティブツール)
1. **Controls Bar**: Filter inputs, sliders, or toggles at the top.
2. **Live Output Panel**: Instant calculation / filtered table / SVG chart updated via vanilla JS.
3. **Copy / Export Button**: Allow copying generated config, JSON, or summary text to clipboard.

## Inline SVG Tips

- Always set `viewBox="0 0 <w> <h>"` and `style="width:100%;height:auto;display:block;"` so diagrams scale cleanly at desktop (`1280px`), tablet (`820px`), and mobile (`390px`).
- Define reusable `<defs><marker id="arrow" ...>` for clean directional arrows.
- Keep text readable (`font-size="13"` to `15`) and give nodes generous padding so Japanese text never clips.

## Starter Skeleton

```html
<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>タイトル</title>
  <meta name="description" content="1〜2文の要約" />
  <meta name="artifact:kind" content="report" />
  <meta name="artifact:project" content="project-name" />
  <meta name="artifact:tags" content="report,summary" />
  <style>
    :root {
      --bg: #0f172a; --surface: #1e293b; --border: #334155;
      --text: #f1f5f9; --muted: #94a3b8; --accent: #38bdf8;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 32px 20px 80px;
      background: var(--bg); color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Kaku Gothic ProN", sans-serif;
      line-height: 1.7;
    }
    .container { max-width: 1040px; margin: 0 auto; }
  </style>
</head>
<body>
  <div class="container">
    <!-- Header, KPI cards, inline SVG diagrams, sections -->
  </div>
</body>
</html>
```
