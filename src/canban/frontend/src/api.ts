import type { BoardSnapshot, CardRecord, ErrorPayload, EventRecord, OpRequest, OpResponse } from "./types";

export class CanbanApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: ErrorPayload["details"];

  constructor(status: number, payload: ErrorPayload) {
    super(payload.message);
    this.name = "CanbanApiError";
    this.status = status;
    this.code = payload.code;
    this.details = payload.details ?? {};
  }
}

export interface CanbanTransport {
  fetchBoard(includeArchived?: boolean): Promise<BoardSnapshot>;
  fetchCard(cardRef: string): Promise<CardRecord>;
  applyOp(op: OpRequest, options?: { keepalive?: boolean }): Promise<OpResponse>;
  fetchEvents(afterSeq: number, limit?: number): Promise<EventRecord[]>;
  connectWebSocket?(afterSeq: number, onEvent: (ev: EventRecord) => void, onStatus: (connected: boolean) => void): () => void;
}

async function parseError(res: Response): Promise<CanbanApiError> {
  try {
    const body = (await res.json()) as Partial<ErrorPayload> & { detail?: string };
    return new CanbanApiError(res.status, {
      code: typeof body.code === "string" ? body.code : `http_${res.status}`,
      message:
        typeof body.message === "string"
          ? body.message
          : typeof body.detail === "string"
            ? body.detail
            : res.statusText || "Request failed",
      details: body.details && typeof body.details === "object" ? body.details : {},
    });
  } catch {
    return new CanbanApiError(res.status, {
      code: `http_${res.status}`,
      message: res.statusText || "Request failed",
      details: {},
    });
  }
}

export function createHttpTransport(baseUrl = ""): CanbanTransport {
  const api = (path: string) => `${baseUrl}${path}`;

  return {
    async fetchBoard(includeArchived = false): Promise<BoardSnapshot> {
      const qs = includeArchived ? "?include_archived=true" : "";
      const res = await fetch(api(`/api/v1/board${qs}`));
      if (!res.ok) throw await parseError(res);
      return (await res.json()) as BoardSnapshot;
    },

    async fetchCard(cardRef: string): Promise<CardRecord> {
      const res = await fetch(api(`/api/v1/cards/${encodeURIComponent(cardRef)}`));
      if (!res.ok) throw await parseError(res);
      return (await res.json()) as CardRecord;
    },

    async applyOp(op: OpRequest, options?: { keepalive?: boolean }): Promise<OpResponse> {
      const res = await fetch(api("/api/v1/ops"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(op),
        keepalive: options?.keepalive ?? false,
      });
      if (!res.ok) throw await parseError(res);
      return (await res.json()) as OpResponse;
    },

    async fetchEvents(afterSeq: number, limit = 500): Promise<EventRecord[]> {
      const res = await fetch(api(`/api/v1/events?after_seq=${afterSeq}&limit=${limit}`));
      if (!res.ok) throw await parseError(res);
      return (await res.json()) as EventRecord[];
    },

    connectWebSocket(afterSeq, onEvent, onStatus) {
      let closed = false;
      let ws: WebSocket | null = null;
      let retryTimer: ReturnType<typeof setTimeout> | null = null;
      let retryDelay = 500;
      let cursor = afterSeq;

      const open = () => {
        if (closed) return;
        const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
        const wsBase = baseUrl
          ? baseUrl.replace(/^http:/, "ws:").replace(/^https:/, "wss:")
          : `${proto}//${window.location.host}`;
        ws = new WebSocket(`${wsBase}/api/v1/ws?after_seq=${cursor}`);

        ws.onopen = () => {
          retryDelay = 500;
          onStatus(true);
        };

        ws.onmessage = (msg) => {
          try {
            const ev = JSON.parse(String(msg.data)) as EventRecord;
            if (typeof ev.seq === "number" && ev.card) {
              if (ev.seq > cursor) cursor = ev.seq;
              onEvent(ev);
            }
          } catch {
            // Ignore non-JSON frames
          }
        };

        ws.onclose = () => {
          onStatus(false);
          if (!closed) {
            retryTimer = setTimeout(open, retryDelay);
            retryDelay = Math.min(retryDelay * 1.8, 5000);
          }
        };

        ws.onerror = () => {
          ws?.close();
        };
      };

      open();

      return () => {
        closed = true;
        if (retryTimer) clearTimeout(retryTimer);
        ws?.close();
      };
    },
  };
}
