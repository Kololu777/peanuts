/** Public React SDK exports for embedding or customizing Peanuts Canban UI. */

export { CanbanApp, type CanbanAppProps } from "./App";
export { CanbanApiError, createHttpTransport, type CanbanTransport } from "./api";
export {
  CanbanSyncStore,
  diffTopLevelPayload,
  jsonEqual,
  type CardDraft,
  type ContentConflict,
  type DraftStorage,
  type MoveIntent,
  type StoreSnapshot,
  type SyncState,
} from "./sync/store";
export {
  BUILTIN_PLUGINS,
  CardPluginRegistry,
  createDefaultPluginRegistry,
  loadCustomPluginsFromConfig,
  type CardDetailProps,
  type CardPlugin,
  type CardPreviewProps,
} from "./plugins/registry";
export { MarkdownPlugin } from "./plugins/builtin/MarkdownPlugin";
export { CodeDiffPlugin } from "./plugins/builtin/CodeDiffPlugin";
export { CalendarPlugin } from "./plugins/builtin/CalendarPlugin";
export { DecisionLinksPlugin } from "./plugins/builtin/DecisionLinksPlugin";
export type * from "./types";
