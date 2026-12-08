import { describe, expect, it } from "vitest";
import { diffTopLevelPayload } from "../sync/store";
import type { CardRecord, JsonObject } from "../types";
import {
  addBlockToPayload,
  BLOCKS_META_KEY,
  blockStorageKey,
  buildInitialPayloadForTypes,
  moveBlockInPayload,
  removeBlockFromPayload,
  resolveCardBlocks,
  updateBlockInPayload,
} from "./blocks";
import { createDefaultPluginRegistry } from "./registry";

function makeCard(card_type: string, payload: JsonObject): CardRecord {
  return {
    id: "c1",
    key: "CAN-1",
    title: "Test Card",
    stage_id: "todo",
    rank_key: "M",
    archived: false,
    archived_at: null,
    card_type,
    payload,
    envelope_rev: 1,
    content_rev: 1,
    title_rev: 1,
    payload_key_revs: {},
    created_at: "2026-12-08T00:00:00Z",
    updated_at: "2026-12-08T00:00:00Z",
  };
}

describe("Multi-block card composition (plugins/blocks.ts)", () => {
  const registry = createDefaultPluginRegistry();

  it("keeps legacy single-plugin payload backward-compatible", () => {
    const card = makeCard("markdown", { body: "hello", tags: ["spec"] });
    const blocks = resolveCardBlocks(card);
    expect(blocks).toHaveLength(1);
    expect(blocks[0].type).toBe("markdown");
    expect(blocks[0].storageKey).toBeNull();
    expect(blocks[0].payload).toEqual({ body: "hello", tags: ["spec"] });
  });

  it("lifts legacy payload cleanly when adding a second UI block", () => {
    const legacy: JsonObject = { body: "existing note", tags: ["v1"] };
    const next = addBlockToPayload(legacy, "markdown", registry.get("calendar"), "calendar", "cal1");

    const card = makeCard("markdown", next);
    const blocks = resolveCardBlocks(card);
    expect(blocks.map((b) => b.type)).toEqual(["markdown", "calendar"]);
    expect(blocks[0].payload).toEqual({ body: "existing note", tags: ["v1"] });
    expect(blocks[1].storageKey).toBe("block_cal1");
  });

  it("produces disjoint top-level payload patches when editing different blocks", () => {
    const { payload } = buildInitialPayloadForTypes(["calendar", "code_diff", "decision_links"], registry);
    const card = makeCard("calendar", payload);
    const blocks = resolveCardBlocks(card);
    expect(blocks).toHaveLength(3);

    const afterCalEdit = updateBlockInPayload(payload, blocks[0], (prev) => ({
      ...prev,
      due_date: "2026-12-20",
    }));
    const afterCodeEdit = updateBlockInPayload(payload, blocks[1], (prev) => ({
      ...prev,
      code: "print('hi')",
    }));

    const calDiff = diffTopLevelPayload(payload, afterCalEdit);
    const codeDiff = diffTopLevelPayload(payload, afterCodeEdit);

    const calKeys = Object.keys(calDiff.set_keys);
    const codeKeys = Object.keys(codeDiff.set_keys);
    expect(calKeys).toEqual([blockStorageKey(blocks[0].id)]);
    expect(codeKeys).toEqual([blockStorageKey(blocks[1].id)]);
    expect(calKeys.filter((k) => codeKeys.includes(k))).toEqual([]);
  });

  it("supports reordering and removing blocks cleanly", () => {
    const { payload } = buildInitialPayloadForTypes(["calendar", "code_diff", "decision_links"], registry);
    const card = makeCard("calendar", payload);
    const [b0, b1, b2] = resolveCardBlocks(card);

    const moved = moveBlockInPayload(payload, b2.id, -1);
    expect(resolveCardBlocks(makeCard("calendar", moved)).map((b) => b.id)).toEqual([b0.id, b2.id, b1.id]);

    const removed = removeBlockFromPayload(moved, b1.id);
    expect(resolveCardBlocks(makeCard("calendar", removed)).map((b) => b.id)).toEqual([b0.id, b2.id]);
    expect(removed[blockStorageKey(b1.id)]).toBeUndefined();
    expect(Array.isArray(removed[BLOCKS_META_KEY])).toBe(true);
  });

  it("keeps flat payload when creating with 1 type and multi-block when 2+", () => {
    const single = buildInitialPayloadForTypes(["code_diff"], registry);
    expect(single.cardType).toBe("code_diff");
    expect(single.payload[BLOCKS_META_KEY]).toBeUndefined();

    const multi = buildInitialPayloadForTypes(["calendar", "code_diff", "decision_links"], registry);
    expect(multi.cardType).toBe("calendar");
    expect(Array.isArray(multi.payload[BLOCKS_META_KEY])).toBe(true);
  });
});
