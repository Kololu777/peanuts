/**
 * Router-external CanbanSyncStore implementing the formally verified
 * `spec/CanbanSaveSync.tla` protocol:
 *  - Per-card Single-Flight Coalescing Move Queue (prevents out-of-order overwrites)
 *  - Per-card Draft WAL (localStorage persistence + Flush-on-Navigate + top-level JSON key diffing)
 *  - Independent monotonic merging of envelope_rev & content_rev across HTTP and WS `after_seq`
 *  - Deterministic 409 ContentKeyConflict reconciliation
 */

import { CanbanApiError, type CanbanTransport } from "../api";
import type {
  BoardSnapshot,
  CanbanConfig,
  CardRecord,
  EventRecord,
  JsonObject,
  JsonValue,
  OpRequest,
  StageStatus,
} from "../types";

export interface MoveIntent {
  targetStageId: string;
  beforeCardRef?: string | null;
  afterCardRef?: string | null;
}

export interface CardDraft {
  baseContentRev: number;
  baseTitle: string;
  baseCardType: string;
  basePayload: JsonObject;
  title: string;
  cardType: string;
  payload: JsonObject;
}

export interface ContentConflict {
  cardId: string;
  conflictingKeys: string[];
  serverCard: CardRecord;
  localDraft: CardDraft;
  message: string;
}

export type SyncState = "idle" | "syncing" | "saved" | "conflict" | "error";

export interface ToastMessage {
  id: string;
  kind: "info" | "error";
  text: string;
}

export interface StoreSnapshot {
  loading: boolean;
  connected: boolean;
  config: CanbanConfig | null;
  stages: StageStatus[];
  cards: CardRecord[];
  lastSeq: number;
  includeArchived: boolean;
  syncState: SyncState;
  conflicts: Record<string, ContentConflict>;
  toasts: ToastMessage[];
  loadError: string | null;
}

export interface DraftStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

function defaultStorage(): DraftStorage | null {
  try {
    return typeof window !== "undefined" && window.localStorage ? window.localStorage : null;
  } catch {
    return null;
  }
}

function newOpId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `op_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

export function jsonEqual(a: unknown, b: unknown): boolean {
  if (typeof a === "boolean" || typeof b === "boolean") {
    return a === b;
  }
  if (a === b) return true;
  if (a === null || b === null || typeof a !== "object" || typeof b !== "object") {
    return false;
  }
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    return a.every((v, idx) => jsonEqual(v, b[idx]));
  }
  const ao = a as Record<string, unknown>;
  const bo = b as Record<string, unknown>;
  const aKeys = Object.keys(ao);
  const bKeys = Object.keys(bo);
  if (aKeys.length !== bKeys.length) return false;
  return aKeys.every((k) => Object.prototype.hasOwnProperty.call(bo, k) && jsonEqual(ao[k], bo[k]));
}

export function diffTopLevelPayload(
  basePayload: JsonObject,
  nextPayload: JsonObject,
): { set_keys: JsonObject; unset_keys: string[] } {
  const set_keys: JsonObject = {};
  const unset_keys: string[] = [];

  for (const [k, v] of Object.entries(nextPayload)) {
    if (!Object.prototype.hasOwnProperty.call(basePayload, k) || !jsonEqual(basePayload[k], v)) {
      set_keys[k] = v;
    }
  }
  for (const k of Object.keys(basePayload)) {
    if (!Object.prototype.hasOwnProperty.call(nextPayload, k)) {
      unset_keys.push(k);
    }
  }
  return { set_keys, unset_keys };
}

function mergeServerCard(existing: CardRecord | undefined, incoming: CardRecord): CardRecord {
  if (!existing) return incoming;
  const takeEnv = incoming.envelope_rev >= existing.envelope_rev;
  const takeContent = incoming.content_rev >= existing.content_rev;
  return {
    id: incoming.id,
    key: incoming.key,
    stage_id: takeEnv ? incoming.stage_id : existing.stage_id,
    rank_key: takeEnv ? incoming.rank_key : existing.rank_key,
    archived: takeEnv ? incoming.archived : existing.archived,
    archived_at: takeEnv ? incoming.archived_at : existing.archived_at,
    envelope_rev: takeEnv ? incoming.envelope_rev : existing.envelope_rev,
    title: takeContent ? incoming.title : existing.title,
    card_type: takeContent ? incoming.card_type : existing.card_type,
    payload: takeContent ? incoming.payload : existing.payload,
    content_rev: takeContent ? incoming.content_rev : existing.content_rev,
    title_rev: takeContent ? incoming.title_rev : existing.title_rev,
    payload_key_revs: takeContent ? incoming.payload_key_revs : existing.payload_key_revs,
    created_at: incoming.created_at,
    updated_at: incoming.updated_at > existing.updated_at ? incoming.updated_at : existing.updated_at,
  };
}

export class CanbanSyncStore {
  private readonly transport: CanbanTransport;
  private readonly storage: DraftStorage | null;
  private readonly debounceMs: number;
  private readonly listeners = new Set<() => void>();

  private loading = true;
  private connected = false;
  private config: CanbanConfig | null = null;
  private syncedCards = new Map<string, CardRecord>();
  private lastSeq = 0;
  private includeArchived = false;
  private loadError: string | null = null;
  private toasts: ToastMessage[] = [];

  // Single-flight move state per card (matches CanbanSaveSync.tla)
  private inFlightMoves = new Map<string, { opId: string; intent: MoveIntent }>();
  private queuedMoves = new Map<string, MoveIntent>();

  // Draft WAL & single-flight content patch state per card
  private drafts = new Map<string, CardDraft>();
  private inFlightPatches = new Map<string, { opId: string; draft: CardDraft }>();
  private patchTimers = new Map<string, ReturnType<typeof setTimeout>>();
  private conflicts = new Map<string, ContentConflict>();

  private disconnectWs: (() => void) | null = null;
  private cachedSnapshot: StoreSnapshot | null = null;
  private savedFlashTimer: ReturnType<typeof setTimeout> | null = null;
  private recentlySaved = false;

  constructor(
    transport: CanbanTransport,
    options?: { storage?: DraftStorage | null; debounceMs?: number },
  ) {
    this.transport = transport;
    this.storage = options?.storage === undefined ? defaultStorage() : options.storage;
    this.debounceMs = options?.debounceMs ?? 350;
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  getSnapshot = (): StoreSnapshot => {
    if (this.cachedSnapshot) return this.cachedSnapshot;

    const cards = this.projectCards();
    const stageCounts = new Map<string, number>();
    for (const card of cards) {
      if (!card.archived) {
        stageCounts.set(card.stage_id, (stageCounts.get(card.stage_id) ?? 0) + 1);
      }
    }

    const stages: StageStatus[] = (this.config?.stages ?? []).map((s) => ({
      ...s,
      active_count: stageCounts.get(s.id) ?? 0,
    }));

    const hasPending =
      this.inFlightMoves.size > 0 ||
      this.queuedMoves.size > 0 ||
      this.inFlightPatches.size > 0 ||
      this.drafts.size > 0;

    let syncState: SyncState = "idle";
    if (this.conflicts.size > 0) {
      syncState = "conflict";
    } else if (hasPending) {
      syncState = "syncing";
    } else if (this.loadError) {
      syncState = "error";
    } else if (this.recentlySaved) {
      syncState = "saved";
    }

    const conflictObj: Record<string, ContentConflict> = {};
    for (const [k, v] of this.conflicts.entries()) conflictObj[k] = v;

    this.cachedSnapshot = {
      loading: this.loading,
      connected: this.connected,
      config: this.config,
      stages,
      cards,
      lastSeq: this.lastSeq,
      includeArchived: this.includeArchived,
      syncState,
      conflicts: conflictObj,
      toasts: this.toasts,
      loadError: this.loadError,
    };
    return this.cachedSnapshot;
  };

  private emit(): void {
    this.cachedSnapshot = null;
    for (const l of this.listeners) l();
  }

  private markSaved(): void {
    this.recentlySaved = true;
    if (this.savedFlashTimer) clearTimeout(this.savedFlashTimer);
    this.savedFlashTimer = setTimeout(() => {
      this.recentlySaved = false;
      this.emit();
    }, 1800);
  }

  private pushToast(kind: ToastMessage["kind"], text: string): void {
    const id = newOpId();
    this.toasts = [...this.toasts.slice(-3), { id, kind, text }];
    this.emit();
    setTimeout(() => {
      this.toasts = this.toasts.filter((t) => t.id !== id);
      this.emit();
    }, 4500);
  }

  dismissToast(id: string): void {
    this.toasts = this.toasts.filter((t) => t.id !== id);
    this.emit();
  }

  private draftKey(cardId: string): string {
    return `canban:draft:${this.config?.board.id ?? "default"}:${cardId}`;
  }

  private persistDraft(cardId: string, draft: CardDraft | null): void {
    if (!this.storage) return;
    const key = this.draftKey(cardId);
    try {
      if (draft) {
        this.storage.setItem(key, JSON.stringify(draft));
      } else {
        this.storage.removeItem(key);
      }
    } catch {
      // Ignore storage quota errors
    }
  }

  private hydrateDrafts(): void {
    if (!this.storage || !this.config) return;
    for (const card of this.syncedCards.values()) {
      const raw = this.storage.getItem(this.draftKey(card.id));
      if (!raw) continue;
      try {
        const parsed = JSON.parse(raw) as CardDraft;
        if (parsed && typeof parsed.baseContentRev === "number" && parsed.payload) {
          this.drafts.set(card.id, parsed);
        }
      } catch {
        this.storage.removeItem(this.draftKey(card.id));
      }
    }
  }

  private projectCard(card: CardRecord): CardRecord {
    const queuedMove = this.queuedMoves.get(card.id);
    const inFlightMove = this.inFlightMoves.get(card.id);
    const draft = this.drafts.get(card.id);
    const inFlightPatch = this.inFlightPatches.get(card.id);

    const stage_id = queuedMove?.targetStageId ?? inFlightMove?.intent.targetStageId ?? card.stage_id;
    const contentSource = draft ?? inFlightPatch?.draft;

    if (stage_id === card.stage_id && !contentSource) {
      return card;
    }
    return {
      ...card,
      stage_id,
      title: contentSource ? contentSource.title : card.title,
      card_type: contentSource ? contentSource.cardType : card.card_type,
      payload: contentSource ? contentSource.payload : card.payload,
    };
  }

  private projectCards(): CardRecord[] {
    const stageRank = new Map<string, number>();
    (this.config?.stages ?? []).forEach((s, i) => stageRank.set(s.id, i));

    const result: CardRecord[] = [];
    for (const raw of this.syncedCards.values()) {
      if (!this.includeArchived && raw.archived) continue;
      result.push(this.projectCard(raw));
    }

    result.sort((a, b) => {
      const sa = stageRank.get(a.stage_id) ?? 999;
      const sb = stageRank.get(b.stage_id) ?? 999;
      if (sa !== sb) return sa - sb;
      if (a.rank_key < b.rank_key) return -1;
      if (a.rank_key > b.rank_key) return 1;
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    });
    return result;
  }

  findCardByRef(cardRef: string): CardRecord | undefined {
    const lower = cardRef.toLowerCase();
    for (const card of this.syncedCards.values()) {
      if (card.id === cardRef || card.key.toLowerCase() === lower) {
        return this.projectCard(card);
      }
    }
    return undefined;
  }

  async init(includeArchived = false): Promise<void> {
    this.includeArchived = includeArchived;
    this.loading = true;
    this.loadError = null;
    this.emit();

    try {
      const snap: BoardSnapshot = await this.transport.fetchBoard(includeArchived);
      this.config = snap.config;
      this.lastSeq = Math.max(this.lastSeq, snap.latest_seq);
      this.syncedCards.clear();
      for (const card of snap.cards) {
        this.syncedCards.set(card.id, card);
      }
      this.hydrateDrafts();
      this.loading = false;
      this.emit();

      // Resume flushing any drafts recovered from localStorage after a reload
      for (const cardId of this.drafts.keys()) {
        void this.flushCardDraft(cardId);
      }

      if (this.disconnectWs) this.disconnectWs();
      if (this.transport.connectWebSocket) {
        this.disconnectWs = this.transport.connectWebSocket(
          this.lastSeq,
          (ev) => this.handleIncomingEvent(ev),
          (status) => {
            this.connected = status;
            this.emit();
          },
        );
      }
    } catch (err) {
      this.loading = false;
      this.loadError = err instanceof Error ? err.message : String(err);
      this.emit();
    }
  }

  async setIncludeArchived(includeArchived: boolean): Promise<void> {
    if (this.includeArchived === includeArchived) return;
    await this.init(includeArchived);
  }

  dispose(): void {
    if (this.disconnectWs) {
      this.disconnectWs();
      this.disconnectWs = null;
    }
    for (const timer of this.patchTimers.values()) clearTimeout(timer);
    this.patchTimers.clear();
    if (this.savedFlashTimer) clearTimeout(this.savedFlashTimer);
  }

  private handleIncomingEvent(ev: EventRecord): void {
    if (ev.seq <= this.lastSeq && this.syncedCards.has(ev.card.id)) {
      // Still merge card monotonically in case HTTP returned earlier
      const merged = mergeServerCard(this.syncedCards.get(ev.card.id), ev.card);
      this.syncedCards.set(ev.card.id, merged);
      this.emit();
      return;
    }
    this.lastSeq = Math.max(this.lastSeq, ev.seq);
    const merged = mergeServerCard(this.syncedCards.get(ev.card.id), ev.card);
    this.syncedCards.set(ev.card.id, merged);
    this.emit();
  }

  async createCard(input: {
    title: string;
    stageId?: string;
    cardType?: string;
    payload?: JsonObject;
  }): Promise<CardRecord | null> {
    const op: OpRequest = {
      op: "create_card",
      op_id: newOpId(),
      title: input.title.trim(),
      stage_id: input.stageId ?? null,
      card_type: input.cardType ?? "markdown",
      payload: input.payload ?? {},
    };
    try {
      const res = await this.transport.applyOp(op);
      this.lastSeq = Math.max(this.lastSeq, res.latest_seq);
      this.syncedCards.set(res.card.id, mergeServerCard(this.syncedCards.get(res.card.id), res.card));
      this.markSaved();
      this.emit();
      return res.card;
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      this.pushToast("error", msg);
      return null;
    }
  }

  /**
   * Click-to-Move / Click-to-Reorder using TLA+ verified Single-Flight Coalescing Queue.
   */
  moveCard(cardId: string, intent: MoveIntent): void {
    const synced = this.syncedCards.get(cardId);
    if (!synced) return;

    const currentShown = this.projectCard(synced);
    const isAnchorlessSameStage =
      intent.targetStageId === currentShown.stage_id && !intent.beforeCardRef && !intent.afterCardRef;
    if (isAnchorlessSameStage) return;

    if (this.inFlightMoves.has(cardId)) {
      // Single-flight: coalesce rapid clicks instead of sending racing parallel HTTP requests!
      this.queuedMoves.set(cardId, intent);
      this.emit();
      return;
    }

    void this.dispatchMove(cardId, intent);
  }

  private async dispatchMove(cardId: string, intent: MoveIntent): Promise<void> {
    const synced = this.syncedCards.get(cardId);
    if (!synced) return;

    const opId = newOpId();
    this.inFlightMoves.set(cardId, { opId, intent });
    this.emit();

    const op: OpRequest = {
      op: "move_card",
      op_id: opId,
      card_ref: cardId,
      expected_envelope_rev: synced.envelope_rev,
      target_stage_id: intent.targetStageId,
      before_card_ref: intent.beforeCardRef ?? null,
      after_card_ref: intent.afterCardRef ?? null,
    };

    try {
      const res = await this.transport.applyOp(op);
      this.lastSeq = Math.max(this.lastSeq, res.latest_seq);
      const updated = mergeServerCard(this.syncedCards.get(cardId), res.card);
      this.syncedCards.set(cardId, updated);
      this.inFlightMoves.delete(cardId);

      const nextQueued = this.queuedMoves.get(cardId);
      if (nextQueued) {
        this.queuedMoves.delete(cardId);
        const alreadyThere =
          nextQueued.targetStageId === updated.stage_id && !nextQueued.beforeCardRef && !nextQueued.afterCardRef;
        if (!alreadyThere) {
          this.emit();
          await this.dispatchMove(cardId, nextQueued);
          return;
        }
      }
      this.markSaved();
      this.emit();
    } catch (err) {
      this.inFlightMoves.delete(cardId);
      this.queuedMoves.delete(cardId);
      if (err instanceof CanbanApiError) {
        if (err.details.current_card) {
          this.syncedCards.set(cardId, mergeServerCard(this.syncedCards.get(cardId), err.details.current_card));
        }
        if (typeof err.details.latest_seq === "number") {
          this.lastSeq = Math.max(this.lastSeq, err.details.latest_seq);
        }
        this.pushToast("error", err.message);
      } else {
        this.pushToast("error", err instanceof Error ? err.message : String(err));
      }
      this.emit();
    }
  }

  async archiveCard(cardId: string): Promise<void> {
    const synced = this.syncedCards.get(cardId);
    if (!synced) return;
    await this.flushCardDraft(cardId);
    try {
      const res = await this.transport.applyOp({
        op: "archive_card",
        op_id: newOpId(),
        card_ref: cardId,
        expected_envelope_rev: synced.envelope_rev,
      });
      this.lastSeq = Math.max(this.lastSeq, res.latest_seq);
      this.syncedCards.set(cardId, mergeServerCard(this.syncedCards.get(cardId), res.card));
      this.markSaved();
      this.emit();
    } catch (err) {
      this.handleEnvelopeError(cardId, err);
    }
  }

  async unarchiveCard(cardId: string, targetStageId?: string): Promise<void> {
    const synced = this.syncedCards.get(cardId);
    if (!synced) return;
    try {
      const res = await this.transport.applyOp({
        op: "unarchive_card",
        op_id: newOpId(),
        card_ref: cardId,
        expected_envelope_rev: synced.envelope_rev,
        target_stage_id: targetStageId ?? null,
      });
      this.lastSeq = Math.max(this.lastSeq, res.latest_seq);
      this.syncedCards.set(cardId, mergeServerCard(this.syncedCards.get(cardId), res.card));
      this.markSaved();
      this.emit();
    } catch (err) {
      this.handleEnvelopeError(cardId, err);
    }
  }

  private handleEnvelopeError(cardId: string, err: unknown): void {
    if (err instanceof CanbanApiError) {
      if (err.details.current_card) {
        this.syncedCards.set(cardId, mergeServerCard(this.syncedCards.get(cardId), err.details.current_card));
      }
      this.pushToast("error", err.message);
    } else {
      this.pushToast("error", err instanceof Error ? err.message : String(err));
    }
    this.emit();
  }

  /**
   * Edit card payload/title/type — captures baseContentRev & persists draft immediately.
   */
  editCardContent(
    cardId: string,
    updater: (prev: { title: string; cardType: string; payload: JsonObject }) => {
      title: string;
      cardType: string;
      payload: JsonObject;
    },
  ): void {
    const synced = this.syncedCards.get(cardId);
    if (!synced) return;

    const existingDraft = this.drafts.get(cardId);
    const inFlight = this.inFlightPatches.get(cardId);
    const currentView = existingDraft ?? inFlight?.draft;

    const prevState = currentView
      ? { title: currentView.title, cardType: currentView.cardType, payload: currentView.payload }
      : { title: synced.title, cardType: synced.card_type, payload: synced.payload };

    const nextState = updater(prevState);

    const draft: CardDraft = existingDraft
      ? {
          ...existingDraft,
          title: nextState.title,
          cardType: nextState.cardType,
          payload: nextState.payload,
        }
      : {
          baseContentRev: synced.content_rev,
          baseTitle: synced.title,
          baseCardType: synced.card_type,
          basePayload: synced.payload,
          title: nextState.title,
          cardType: nextState.cardType,
          payload: nextState.payload,
        };

    this.drafts.set(cardId, draft);
    this.persistDraft(cardId, draft);
    this.emit();

    const existingTimer = this.patchTimers.get(cardId);
    if (existingTimer) clearTimeout(existingTimer);
    this.patchTimers.set(
      cardId,
      setTimeout(() => {
        this.patchTimers.delete(cardId);
        void this.flushCardDraft(cardId);
      }, this.debounceMs),
    );
  }

  updatePayload(cardId: string, updater: (prev: JsonObject) => JsonObject): void {
    this.editCardContent(cardId, (prev) => ({
      ...prev,
      payload: updater(prev.payload),
    }));
  }

  updateTitle(cardId: string, title: string): void {
    this.editCardContent(cardId, (prev) => ({
      ...prev,
      title,
    }));
  }

  updateCardType(cardId: string, cardType: string, nextPayload?: JsonObject): void {
    this.editCardContent(cardId, (prev) => ({
      ...prev,
      cardType,
      payload: nextPayload ?? prev.payload,
    }));
  }

  /**
   * Flush-on-Navigate (matches `NavigateToBoard` in `CanbanSaveSync.tla`).
   * Immediately flushes any pending debounced draft without losing edits when views unmount.
   */
  async flushCardDraft(cardId: string, options?: { keepalive?: boolean }): Promise<void> {
    const timer = this.patchTimers.get(cardId);
    if (timer) {
      clearTimeout(timer);
      this.patchTimers.delete(cardId);
    }
    if (this.inFlightPatches.has(cardId)) return;
    const draft = this.drafts.get(cardId);
    if (!draft) return;

    const { set_keys, unset_keys } = diffTopLevelPayload(draft.basePayload, draft.payload);
    const titleChanged = draft.title !== draft.baseTitle;
    const typeChanged = draft.cardType !== draft.baseCardType;

    if (!titleChanged && !typeChanged && Object.keys(set_keys).length === 0 && unset_keys.length === 0) {
      this.drafts.delete(cardId);
      this.persistDraft(cardId, null);
      this.emit();
      return;
    }

    const opId = newOpId();
    this.drafts.delete(cardId);
    this.inFlightPatches.set(cardId, { opId, draft });
    this.emit();

    const op: OpRequest = {
      op: "patch_content",
      op_id: opId,
      card_ref: cardId,
      base_content_rev: draft.baseContentRev,
      ...(titleChanged ? { title: draft.title } : {}),
      ...(typeChanged ? { card_type: draft.cardType } : {}),
      set_keys,
      unset_keys,
    };

    try {
      const res = await this.transport.applyOp(op, options);
      this.lastSeq = Math.max(this.lastSeq, res.latest_seq);
      const updated = mergeServerCard(this.syncedCards.get(cardId), res.card);
      this.syncedCards.set(cardId, updated);
      this.inFlightPatches.delete(cardId);
      this.conflicts.delete(cardId);

      // If user typed more while this patch was in flight, rebase the queued draft onto the confirmed rev
      const newerDraft = this.drafts.get(cardId);
      if (newerDraft) {
        const rebased: CardDraft = {
          ...newerDraft,
          baseContentRev: updated.content_rev,
          baseTitle: updated.title,
          baseCardType: updated.card_type,
          basePayload: updated.payload,
        };
        this.drafts.set(cardId, rebased);
        this.persistDraft(cardId, rebased);
        this.emit();
        await this.flushCardDraft(cardId);
        return;
      }

      this.persistDraft(cardId, null);
      this.markSaved();
      this.emit();
    } catch (err) {
      this.inFlightPatches.delete(cardId);
      if (err instanceof CanbanApiError && err.code === "content_key_conflict" && err.details.current_card) {
        const serverCard = mergeServerCard(this.syncedCards.get(cardId), err.details.current_card);
        this.syncedCards.set(cardId, serverCard);
        if (typeof err.details.latest_seq === "number") {
          this.lastSeq = Math.max(this.lastSeq, err.details.latest_seq);
        }
        const localDraft = this.drafts.get(cardId) ?? draft;
        this.conflicts.set(cardId, {
          cardId,
          conflictingKeys: Array.isArray(err.details.conflicting_keys) ? err.details.conflicting_keys : [],
          serverCard,
          localDraft,
          message: err.message,
        });
        this.persistDraft(cardId, localDraft);
        this.emit();
        return;
      }

      // Restore draft so user edits are NEVER lost on transient network errors
      if (!this.drafts.has(cardId)) {
        this.drafts.set(cardId, draft);
        this.persistDraft(cardId, draft);
      }
      this.pushToast("error", err instanceof Error ? err.message : String(err));
      this.emit();
    }
  }

  flushAllDrafts(options?: { keepalive?: boolean }): void {
    for (const cardId of Array.from(this.drafts.keys())) {
      void this.flushCardDraft(cardId, options);
    }
  }

  async resolveConflict(cardId: string, strategy: "mine" | "server"): Promise<void> {
    const conflict = this.conflicts.get(cardId);
    if (!conflict) return;

    this.conflicts.delete(cardId);
    if (strategy === "server") {
      this.drafts.delete(cardId);
      this.persistDraft(cardId, null);
      this.syncedCards.set(cardId, mergeServerCard(this.syncedCards.get(cardId), conflict.serverCard));
      this.emit();
      return;
    }

    // "mine": rebase local draft's conflicting keys onto latest serverCard.content_rev and flush
    const latest = this.syncedCards.get(cardId) ?? conflict.serverCard;
    const { set_keys, unset_keys } = diffTopLevelPayload(conflict.localDraft.basePayload, conflict.localDraft.payload);
    const mergedPayload: JsonObject = { ...latest.payload, ...set_keys };
    for (const k of unset_keys) delete mergedPayload[k];

    const rebased: CardDraft = {
      baseContentRev: latest.content_rev,
      baseTitle: latest.title,
      baseCardType: latest.card_type,
      basePayload: latest.payload,
      title:
        conflict.localDraft.title !== conflict.localDraft.baseTitle ? conflict.localDraft.title : latest.title,
      cardType:
        conflict.localDraft.cardType !== conflict.localDraft.baseCardType
          ? conflict.localDraft.cardType
          : latest.card_type,
      payload: mergedPayload,
    };
    this.drafts.set(cardId, rebased);
    this.persistDraft(cardId, rebased);
    this.emit();
    await this.flushCardDraft(cardId);
  }
}

export type { JsonValue };
