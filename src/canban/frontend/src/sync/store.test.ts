import { describe, expect, it } from "vitest";
import { CanbanApiError, type CanbanTransport } from "../api";
import type { BoardSnapshot, CardRecord, EventRecord, OpRequest, OpResponse } from "../types";
import { CanbanSyncStore, diffTopLevelPayload, type DraftStorage } from "./store";

function makeCard(overrides: Partial<CardRecord> = {}): CardRecord {
  return {
    id: "crd_1",
    key: "CAN-1",
    stage_id: "waiting",
    rank_key: "V",
    archived: false,
    archived_at: null,
    envelope_rev: 1,
    title: "Implement Canban",
    card_type: "markdown",
    payload: { body: "v0", due: "2026-12-20" },
    content_rev: 1,
    title_rev: 1,
    payload_key_revs: { body: 1, due: 1 },
    created_at: "2026-12-08T00:00:00Z",
    updated_at: "2026-12-08T00:00:00Z",
    ...overrides,
  };
}

function makeBoard(cards: CardRecord[]): BoardSnapshot {
  return {
    config: {
      schema_version: 1,
      board: { id: "test", title: "Test Board", card_prefix: "CAN", allow_any_transition: true },
      stages: [
        { id: "waiting", label: "待ち", category: "backlog", color: "#64748b", wip_limit: 0, transitions: [], renamed_from: [] },
        { id: "designing", label: "設計中", category: "active", color: "#8b5cf6", wip_limit: 0, transitions: [], renamed_from: [] },
        { id: "done", label: "完了", category: "done", color: "#10b981", wip_limit: 0, transitions: [], renamed_from: [] },
      ],
      ui: { theme: "dark", code_theme: "github-dark", diff_mode: "split", custom_plugin: "", detail_iframe_url: "" },
    },
    stages: [
      { id: "waiting", label: "待ち", category: "backlog", color: "#64748b", wip_limit: 0, transitions: [], renamed_from: [], active_count: 1 },
      { id: "designing", label: "設計中", category: "active", color: "#8b5cf6", wip_limit: 0, transitions: [], renamed_from: [], active_count: 0 },
      { id: "done", label: "完了", category: "done", color: "#10b981", wip_limit: 0, transitions: [], renamed_from: [], active_count: 0 },
    ],
    cards,
    latest_seq: 1,
  };
}

function createMemoryStorage(): DraftStorage {
  const map = new Map<string, string>();
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => map.set(k, v),
    removeItem: (k) => map.delete(k),
  };
}

describe("CanbanSyncStore (CanbanSaveSync.tla conformance)", () => {
  it("coalesces rapid stage clicks into single-flight serialized moves (no out-of-order overwrite)", async () => {
    let serverCard = makeCard();
    let seq = 1;
    const sentOps: OpRequest[] = [];
    const resolvers: Array<() => void> = [];

    const transport: CanbanTransport = {
      async fetchBoard() {
        return makeBoard([serverCard]);
      },
      async fetchCard() {
        return serverCard;
      },
      async fetchEvents() {
        return [];
      },
      applyOp(op) {
        sentOps.push(op);
        return new Promise<OpResponse>((resolve) => {
          resolvers.push(() => {
            if (op.op === "move_card") {
              expect(op.expected_envelope_rev).toBe(serverCard.envelope_rev);
              seq += 1;
              serverCard = {
                ...serverCard,
                stage_id: op.target_stage_id,
                envelope_rev: serverCard.envelope_rev + 1,
              };
            }
            resolve({ card: serverCard, event: null, noop: false, deduplicated: false, latest_seq: seq });
          });
        });
      },
    };

    const store = new CanbanSyncStore(transport, { storage: createMemoryStorage(), debounceMs: 50 });
    await store.init();

    // User clicks "designing" then 10ms later clicks "done" BEFORE Op1 settles!
    store.moveCard("crd_1", { targetStageId: "designing" });
    store.moveCard("crd_1", { targetStageId: "done" });

    // Optimistic UI already shows final click ("done"), while ONLY 1 HTTP request is in flight!
    expect(store.getSnapshot().cards[0].stage_id).toBe("done");
    expect(sentOps).toHaveLength(1);
    expect(sentOps[0].op === "move_card" && sentOps[0].target_stage_id).toBe("designing");

    // Settle Op1 -> Store automatically dispatches coalesced Op2 with envelope_rev=2!
    resolvers[0]();
    await Promise.resolve();
    await Promise.resolve();

    expect(sentOps).toHaveLength(2);
    expect(sentOps[1].op === "move_card" && sentOps[1].expected_envelope_rev).toBe(2);
    expect(sentOps[1].op === "move_card" && sentOps[1].target_stage_id).toBe("done");

    resolvers[1]();
    await Promise.resolve();
    await Promise.resolve();

    expect(serverCard.stage_id).toBe("done");
    expect(store.getSnapshot().cards[0].stage_id).toBe("done");
    expect(store.getSnapshot().cards[0].envelope_rev).toBe(3);
  });

  it("diffs only touched top-level payload keys and flushes immediately on navigate without losing edits", async () => {
    let serverCard = makeCard();
    const sentOps: OpRequest[] = [];
    const storage = createMemoryStorage();

    const transport: CanbanTransport = {
      async fetchBoard() {
        return makeBoard([serverCard]);
      },
      async fetchCard() {
        return serverCard;
      },
      async fetchEvents() {
        return [];
      },
      async applyOp(op) {
        sentOps.push(op);
        if (op.op === "patch_content") {
          serverCard = {
            ...serverCard,
            content_rev: serverCard.content_rev + 1,
            payload: { ...serverCard.payload, ...op.set_keys },
          };
        }
        return { card: serverCard, event: null, noop: false, deduplicated: false, latest_seq: 2 };
      },
    };

    const store = new CanbanSyncStore(transport, { storage, debounceMs: 5000 });
    await store.init();

    // Edit only "body" (leaving "due" untouched)
    store.updatePayload("crd_1", (prev) => ({ ...prev, body: "v1-edited" }));
    expect(store.getSnapshot().cards[0].payload.body).toBe("v1-edited");
    expect(sentOps).toHaveLength(0); // still debounced

    // Simulate navigating Detail -> Board (immediate flush!)
    await store.flushCardDraft("crd_1");
    expect(sentOps).toHaveLength(1);
    expect(sentOps[0]).toMatchObject({
      op: "patch_content",
      base_content_rev: 1,
      set_keys: { body: "v1-edited" },
      unset_keys: [],
    });
    expect(serverCard.payload).toEqual({ body: "v1-edited", due: "2026-12-20" });
  });

  it("surfaces 409 content_key_conflict and supports resolving with 'mine' or 'server'", async () => {
    let serverCard = makeCard({ content_rev: 2, payload: { body: "other-tab", due: "2026-12-20" }, payload_key_revs: { body: 2, due: 1 } });
    const initialCard = makeCard();
    let failOnce = true;

    const transport: CanbanTransport = {
      async fetchBoard() {
        return makeBoard([initialCard]);
      },
      async fetchCard() {
        return serverCard;
      },
      async fetchEvents() {
        return [];
      },
      async applyOp(op) {
        if (op.op === "patch_content" && failOnce) {
          failOnce = false;
          throw new CanbanApiError(409, {
            code: "content_key_conflict",
            message: "Concurrent edits to the same fields",
            details: { conflicting_keys: ["body"], current_card: serverCard, latest_seq: 2 },
          });
        }
        if (op.op === "patch_content") {
          expect(op.base_content_rev).toBe(2);
          serverCard = {
            ...serverCard,
            content_rev: 3,
            payload: { ...serverCard.payload, ...op.set_keys },
          };
        }
        return { card: serverCard, event: null, noop: false, deduplicated: false, latest_seq: 3 };
      },
    };

    const store = new CanbanSyncStore(transport, { storage: createMemoryStorage(), debounceMs: 5000 });
    await store.init();

    store.updatePayload("crd_1", (prev) => ({ ...prev, body: "my-edit" }));
    await store.flushCardDraft("crd_1");

    expect(store.getSnapshot().syncState).toBe("conflict");
    expect(store.getSnapshot().conflicts["crd_1"]?.conflictingKeys).toEqual(["body"]);

    // Resolve choosing "mine" -> rebases onto rev 2 and commits cleanly!
    await store.resolveConflict("crd_1", "mine");
    expect(store.getSnapshot().conflicts["crd_1"]).toBeUndefined();
    expect(serverCard.payload.body).toBe("my-edit");
    expect(store.getSnapshot().cards[0].content_rev).toBe(3);
  });

  it("merges orthogonal WS events monotonically without regressing newer envelope_rev or content_rev", async () => {
    const initialCard = makeCard();
    const wsHandlers: Array<(ev: EventRecord) => void> = [];

    const transport: CanbanTransport = {
      async fetchBoard() {
        return makeBoard([initialCard]);
      },
      async fetchCard() {
        return initialCard;
      },
      async fetchEvents() {
        return [];
      },
      async applyOp() {
        return {
          card: makeCard({ stage_id: "designing", envelope_rev: 2, content_rev: 1 }),
          event: null,
          noop: false,
          deduplicated: false,
          latest_seq: 2,
        };
      },
      connectWebSocket(_seq, onEvent, onStatus) {
        wsHandlers.push(onEvent);
        onStatus(true);
        return () => {};
      },
    };

    const store = new CanbanSyncStore(transport, { storage: null });
    await store.init();

    // WS pushes a concurrent content update (env=1, content=2)
    for (const h of wsHandlers) {
      h({
        seq: 2,
        type: "card_content_patched",
        op_id: "other",
        card: makeCard({ stage_id: "waiting", envelope_rev: 1, content_rev: 2, payload: { body: "remote", due: "2026-12-20" } }),
        created_at: "2026-12-08T00:01:00Z",
      });
    }

    // Local move completes with (env=2, content=1) — MUST NOT regress content back to rev 1!
    store.moveCard("crd_1", { targetStageId: "designing" });
    await Promise.resolve();
    await Promise.resolve();

    const projected = store.getSnapshot().cards[0];
    expect(projected.stage_id).toBe("designing");
    expect(projected.envelope_rev).toBe(2);
    expect(projected.content_rev).toBe(2);
    expect(projected.payload.body).toBe("remote");
  });

  it("diffTopLevelPayload distinguishes boolean vs number and tracks unset_keys", () => {
    const diff = diffTopLevelPayload(
      { flag: false, keep: 1, removed: "bye" },
      { flag: 0, keep: 1, added: [1, 2] },
    );
    expect(diff).toEqual({
      set_keys: { flag: 0, added: [1, 2] },
      unset_keys: ["removed"],
    });
  });
});
