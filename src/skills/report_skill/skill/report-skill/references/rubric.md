# Work Report Editorial Rubric

Reference criteria for `report-skill` when classifying report depth, Review Hotspots,
and verification honesty.

## 1. Adaptive Depth Tiers

| Tier | Trigger Heuristic | Required Depth |
| --- | --- | --- |
| `compact` | `<= 3` files AND `<= 120` changed lines | 30s summary, KPI strip, hotspot callout (even if "None"), verification table, next steps. No diagram required. |
| `standard` | `4–12` files OR `121–800` changed lines | All 7 sections, logical file grouping, design decision table, interactive review checklist. Diagram optional. |
| `deep` | `> 12` files OR `> 800` changed lines OR cross-module / security / infra change | All 7 sections, inline SVG architecture/impact diagram, collapsible `<details>` per logical area, ranked Review Hotspots, interactive review checklist. |

## 2. Review Hotspot Severity Guide

Classify every hotspot honestly so the human knows where to spend their attention first:

- **`HIGH` (必ず目視確認)**:
  - Auth, permissions, sandboxing, path handling, shell/SQL execution, or secret boundaries
  - Breaking API/CLI/config/schema changes or migrations
  - Subtle concurrency/state-machine changes or edits to critical existing code paths
  - Unverified assumptions that affect production behavior
- **`MED` (余裕があれば確認)**:
  - New public interfaces, UX/UI flows, default config values, or non-trivial error handling
  - Performance trade-offs or new operational dependencies
- **`LOW` (参考情報)**:
  - Refactoring, formatting, documentation, or additive unit tests with straightforward logic

If there are genuinely no `HIGH` hotspots, explicitly state `"HIGH 項目なし"` rather than inventing fake risks.

## 3. Verification Honesty Rules

- **Verified (PASS / FAIL)**: list the exact command executed and concrete count/output observed in this session (e.g., `uv run pytest` -> `223 passed`).
- **Not Verified / Skipped**: always include a dedicated box listing what was NOT tested (for example: live browser rendering in Scope, real AWS S3 sync, manual end-to-end with external APIs, or pre-existing environment limits).
- Never claim "all tests pass" if only a subset ran — state the exact test scope.

## 4. Scope-Friendly HTML Anchors

Keep these deterministic section IDs so the user can review and reference sections cleanly in Scope:
- `#sec-summary`
- `#sec-hotspots`
- `#sec-decisions`
- `#sec-changes`
- `#sec-verification`
- `#sec-checklist`
- `#sec-next`
