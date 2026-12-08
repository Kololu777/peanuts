import type { CardRecord, JsonObject, JsonValue } from "../types";
import type { CardPlugin, CardPluginRegistry } from "./registry";

export const BLOCKS_META_KEY = "_blocks";
export const BLOCK_KEY_PREFIX = "block_";

export interface CardBlockMeta {
  id: string;
  type: string;
  title?: string;
}

export interface ResolvedCardBlock {
  id: string;
  type: string;
  title?: string;
  storageKey: string | null; // null => legacy single-plugin root payload
  payload: JsonObject;
}

function isPlainObject(v: unknown): v is JsonObject {
  return Boolean(v) && typeof v === "object" && !Array.isArray(v);
}

export function blockStorageKey(blockId: string): string {
  return `${BLOCK_KEY_PREFIX}${blockId}`;
}

export function generateBlockId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID().replace(/-/g, "").slice(0, 8);
  }
  return `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
}

/**
 * Parse `_blocks` metadata from a card payload, if present and valid.
 */
export function getBlocksMeta(payload: JsonObject): CardBlockMeta[] | null {
  const raw = payload[BLOCKS_META_KEY];
  if (!Array.isArray(raw)) return null;
  const out: CardBlockMeta[] = [];
  for (const item of raw) {
    if (!isPlainObject(item)) continue;
    const id = typeof item.id === "string" && item.id.trim() ? item.id.trim() : null;
    const type = typeof item.type === "string" && item.type.trim() ? item.type.trim() : null;
    if (!id || !type) continue;
    const title = typeof item.title === "string" && item.title.trim() ? item.title.trim() : undefined;
    out.push(title ? { id, type, title } : { id, type });
  }
  return out;
}

export function isMultiBlockPayload(payload: JsonObject): boolean {
  return getBlocksMeta(payload) !== null;
}

/**
 * Resolve the list of UI blocks to render for a card.
 * - If `_blocks` exists, each block reads its own top-level key `block_<id>`.
 *   (Using distinct top-level keys allows TLA+/Lean-verified concurrent key merge!)
 * - Otherwise, falls back cleanly to the legacy single-plugin root payload.
 */
export function resolveCardBlocks(card: CardRecord): ResolvedCardBlock[] {
  const meta = getBlocksMeta(card.payload);
  if (meta) {
    return meta.map((m) => {
      const key = blockStorageKey(m.id);
      const raw = card.payload[key];
      return {
        id: m.id,
        type: m.type,
        title: m.title,
        storageKey: key,
        payload: isPlainObject(raw) ? raw : {},
      };
    });
  }
  return [
    {
      id: "legacy",
      type: card.card_type,
      storageKey: null,
      payload: card.payload,
    },
  ];
}

function serializeBlocksMeta(meta: CardBlockMeta[]): JsonValue {
  return meta.map((m): JsonObject => {
    const obj: JsonObject = { id: m.id, type: m.type };
    if (m.title) obj.title = m.title;
    return obj;
  });
}

/**
 * Lift a legacy single-plugin payload into `_blocks` + `block_<id>` form
 * so additional blocks can be added without losing existing data.
 */
export function liftLegacyPayloadToBlocks(
  prev: JsonObject,
  currentCardType: string,
  primaryId = "primary",
): { payload: JsonObject; meta: CardBlockMeta[] } {
  const existing = getBlocksMeta(prev);
  if (existing) {
    return { payload: { ...prev }, meta: existing };
  }
  const legacyData: JsonObject = {};
  for (const [k, v] of Object.entries(prev)) {
    if (k === BLOCKS_META_KEY) continue;
    legacyData[k] = v;
  }
  const meta: CardBlockMeta[] = [{ id: primaryId, type: currentCardType }];
  return {
    meta,
    payload: {
      [BLOCKS_META_KEY]: serializeBlocksMeta(meta),
      [blockStorageKey(primaryId)]: legacyData,
    },
  };
}

/**
 * Build an initial payload for a newly created card from 1 or more selected plugin types.
 * - 1 plugin: keeps flat single-plugin payload (backward compatible).
 * - 2+ plugins: creates `_blocks` + per-block top-level keys (`block_<id>`).
 */
export function buildInitialPayloadForTypes(types: string[], registry: CardPluginRegistry): {
  cardType: string;
  payload: JsonObject;
} {
  const cleanTypes = types.filter((t) => Boolean(t.trim()));
  const firstType = cleanTypes[0] ?? "markdown";
  const firstPlugin = registry.get(firstType);

  if (cleanTypes.length <= 1) {
    return {
      cardType: firstType,
      payload: firstPlugin ? firstPlugin.defaultPayload() : {},
    };
  }

  const meta: CardBlockMeta[] = [];
  const payload: JsonObject = {};
  for (const t of cleanTypes) {
    const id = generateBlockId();
    const plugin = registry.get(t);
    meta.push({ id, type: t });
    payload[blockStorageKey(id)] = plugin ? plugin.defaultPayload() : {};
  }
  payload[BLOCKS_META_KEY] = serializeBlocksMeta(meta);
  return {
    cardType: firstType,
    payload,
  };
}

export function addBlockToPayload(
  prev: JsonObject,
  currentCardType: string,
  plugin: CardPlugin<JsonObject> | undefined,
  blockType: string,
  newId = generateBlockId(),
): JsonObject {
  const lifted = liftLegacyPayloadToBlocks(prev, currentCardType);
  const nextMeta: CardBlockMeta[] = [...lifted.meta, { id: newId, type: blockType }];
  return {
    ...lifted.payload,
    [BLOCKS_META_KEY]: serializeBlocksMeta(nextMeta),
    [blockStorageKey(newId)]: plugin ? plugin.defaultPayload() : {},
  };
}

export function updateBlockInPayload(
  prev: JsonObject,
  block: ResolvedCardBlock,
  updater: (blockPrev: JsonObject) => JsonObject,
): JsonObject {
  if (block.storageKey === null) {
    return updater(prev);
  }
  const current = isPlainObject(prev[block.storageKey]) ? (prev[block.storageKey] as JsonObject) : {};
  return {
    ...prev,
    [block.storageKey]: updater(current),
  };
}

export function removeBlockFromPayload(prev: JsonObject, blockId: string): JsonObject {
  const meta = getBlocksMeta(prev);
  if (!meta) return prev;
  const nextMeta = meta.filter((m) => m.id !== blockId);
  const next: JsonObject = { ...prev };
  delete next[blockStorageKey(blockId)];
  next[BLOCKS_META_KEY] = serializeBlocksMeta(nextMeta);
  return next;
}

export function moveBlockInPayload(prev: JsonObject, blockId: string, direction: -1 | 1): JsonObject {
  const meta = getBlocksMeta(prev);
  if (!meta) return prev;
  const idx = meta.findIndex((m) => m.id === blockId);
  if (idx < 0) return prev;
  const targetIdx = idx + direction;
  if (targetIdx < 0 || targetIdx >= meta.length) return prev;
  const nextMeta = [...meta];
  const [moved] = nextMeta.splice(idx, 1);
  nextMeta.splice(targetIdx, 0, moved);
  return {
    ...prev,
    [BLOCKS_META_KEY]: serializeBlocksMeta(nextMeta),
  };
}
