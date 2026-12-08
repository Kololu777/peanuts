import type React from "react";
import type { CardRecord, JsonObject, StageStatus, UIConfig } from "../types";
import { CalendarPlugin } from "./builtin/CalendarPlugin";
import { CodeDiffPlugin } from "./builtin/CodeDiffPlugin";
import { DecisionLinksPlugin } from "./builtin/DecisionLinksPlugin";
import { MarkdownPlugin } from "./builtin/MarkdownPlugin";

export interface CardPreviewProps<TPayload extends object = JsonObject> {
  card: CardRecord;
  payload: TPayload;
  stage: StageStatus;
  uiConfig: UIConfig;
}

export interface CardDetailProps<TPayload extends object = JsonObject> {
  card: CardRecord;
  payload: TPayload;
  stage: StageStatus;
  uiConfig: UIConfig;
  updatePayload: (updater: (prev: TPayload) => TPayload) => void;
}

export interface CardPlugin<TPayload extends object = JsonObject> {
  type: string;
  label: string;
  description?: string;
  defaultPayload: () => TPayload;
  BoardPreview?: React.ComponentType<CardPreviewProps<TPayload>>;
  DetailView: React.ComponentType<CardDetailProps<TPayload>>;
}

export class CardPluginRegistry {
  private readonly plugins = new Map<string, CardPlugin<JsonObject>>();

  constructor(initial: CardPlugin<JsonObject>[] = []) {
    for (const p of initial) this.register(p);
  }

  register<TPayload extends object>(plugin: CardPlugin<TPayload>): void {
    this.plugins.set(plugin.type, plugin as unknown as CardPlugin<JsonObject>);
  }

  get(type: string): CardPlugin<JsonObject> | undefined {
    return this.plugins.get(type);
  }

  list(): CardPlugin<JsonObject>[] {
    return Array.from(this.plugins.values());
  }
}

/**
 * Built-in disposable card plugins.
 * To remove any plugin, delete its file pair in `./builtin/` and drop its line here.
 */
export const BUILTIN_PLUGINS: CardPlugin<JsonObject>[] = [
  MarkdownPlugin as unknown as CardPlugin<JsonObject>,
  CodeDiffPlugin as unknown as CardPlugin<JsonObject>,
  CalendarPlugin as unknown as CardPlugin<JsonObject>,
  DecisionLinksPlugin as unknown as CardPlugin<JsonObject>,
];

export function createDefaultPluginRegistry(extra: CardPlugin<JsonObject>[] = []): CardPluginRegistry {
  const registry = new CardPluginRegistry(BUILTIN_PLUGINS);
  for (const p of extra) registry.register(p);
  return registry;
}

/**
 * Dynamically load an optional user/tool-provided ESM CardPlugin bundle configured in
 * `canban.toml` under `[ui].custom_plugin = "./ui/cards.js"`.
 */
export async function loadCustomPluginsFromConfig(
  uiConfig: UIConfig,
  registry: CardPluginRegistry,
  baseUrl = "",
): Promise<string | null> {
  const raw = uiConfig.custom_plugin.trim();
  if (!raw) return null;

  const normalized = raw.replace(/^\.\/+/, "").replace(/^ui\//, "");
  const assetUrl = `${baseUrl}/api/v1/ui-assets/${normalized}`;
  try {
    const mod = (await import(/* @vite-ignore */ assetUrl)) as {
      default?: CardPlugin<JsonObject> | CardPlugin<JsonObject>[];
      plugins?: CardPlugin<JsonObject>[];
    };
    const loaded = mod.plugins ?? (Array.isArray(mod.default) ? mod.default : mod.default ? [mod.default] : []);
    for (const plugin of loaded) {
      if (plugin && typeof plugin.type === "string" && typeof plugin.DetailView === "function") {
        registry.register(plugin);
      }
    }
    return null;
  } catch (err) {
    return err instanceof Error ? err.message : String(err);
  }
}
