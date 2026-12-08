# Peanuts Canban Frontend (`src/canban/frontend`)

React + TypeScript UI for `peanuts canban`, built directly on top of the formally verified `CanbanSaveSync.tla` protocol.

## Features

- **Click-to-Move & Click-to-Reorder**: Move cards between stages via quick `←` / `→` buttons, the stage pill popover, or the detail page's Stage Stepper Bar. Reorder within a stage using `↑` / `↓`.
- **Linear-Style Detail Page (`/cards/:cardKey`)**: Click any card to navigate to a deep-linkable detail page (`Esc` returns to the board, `J` / `K` step to next/previous card).
- **TLA+-Aligned `CanbanSyncStore`**: Lives above the Router so navigating away never drops unsaved edits. Uses per-card single-flight coalescing move queues, localStorage draft WAL, Flush-on-Navigate, top-level JSON key diffing, and gapless `WS /api/v1/ws?after_seq=N` catch-up.
- **Pluggable Card Content (`CardPlugin`)**: Replace only the card's `DetailView` (and optional `BoardPreview`) while reusing the engine's persistence, stage controls, and sync guarantees. Ships with 3 built-in plugins: `markdown`, `code-diff`, and `calendar`.

## Development & Build

```bash
cd src/canban/frontend
npm install
npm test          # Vitest unit tests for CanbanSyncStore
npm run typecheck # TypeScript strict check
npm run lint      # oxlint
npm run build     # Builds static bundle into src/canban/frontend/dist/
```

Once built, `uv run canban serve --path <save_path>` automatically serves the UI on `http://127.0.0.1:8790/`.

## Customizing Card UI Only

Option 1 — Embed `<CanbanApp />` in React with your own `CardPlugin`:

```tsx
import { CanbanApp, type CardPlugin } from "./index";

const MyCustomPlugin: CardPlugin<{ score?: number }> = {
  type: "my-card",
  label: "My Custom Card",
  defaultPayload: () => ({ score: 0 }),
  DetailView: ({ payload, updatePayload }) => (
    <button onClick={() => updatePayload((p) => ({ ...p, score: (p.score ?? 0) + 1 }))}>
      Score: {payload.score ?? 0}
    </button>
  ),
};

export function App() {
  return <CanbanApp plugins={[MyCustomPlugin]} />;
}
```

Option 2 — Drop an ESM plugin into `<save_path>/ui/cards.js` and reference it in `<save_path>/canban.toml`:

```toml
[ui]
custom_plugin = "./ui/cards.js"
```
