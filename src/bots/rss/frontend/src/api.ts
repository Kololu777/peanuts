import type {
  CloudPromptResponse,
  FetchResultItem,
  ItemsResponse,
  SourcesResponse,
  SourceType,
} from "./types";

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  const data = (await resp.json()) as T & { error?: string };
  if (!resp.ok) {
    throw new Error(data.error || `HTTP ${resp.status}`);
  }
  return data;
}

export function getSources(): Promise<SourcesResponse> {
  return requestJson<SourcesResponse>("/api/v1/sources");
}

export function getItems(params: {
  source?: string | null;
  tag?: string | null;
  unread?: boolean;
  starred?: boolean;
  q?: string;
  limit?: number;
}): Promise<ItemsResponse> {
  const sp = new URLSearchParams();
  if (params.source) sp.set("source", params.source);
  if (params.tag) sp.set("tag", params.tag);
  if (params.unread) sp.set("unread", "true");
  if (params.starred) sp.set("starred", "true");
  if (params.q && params.q.trim()) sp.set("q", params.q.trim());
  if (params.limit) sp.set("limit", String(params.limit));
  const query = sp.toString();
  return requestJson<ItemsResponse>(`/api/v1/items${query ? `?${query}` : ""}`);
}

export function markRead(body: {
  item_keys?: string[];
  source?: string;
  all?: boolean;
}): Promise<{ updated: number; total_unread: number }> {
  return requestJson("/api/v1/items/mark-read", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function markUnread(
  itemKeys: string[],
): Promise<{ updated: number; total_unread: number }> {
  return requestJson("/api/v1/items/mark-unread", {
    method: "POST",
    body: JSON.stringify({ item_keys: itemKeys }),
  });
}

export function setStarred(
  itemKeys: string[],
  starred: boolean,
): Promise<{ updated: number; total_starred: number }> {
  return requestJson("/api/v1/items/star", {
    method: "POST",
    body: JSON.stringify({ item_keys: itemKeys, starred }),
  });
}

export function triggerRetag(): Promise<{ updated: number }> {
  return requestJson("/api/v1/retag", {
    method: "POST",
    body: JSON.stringify({}),
  });
}

export function triggerFetch(body: {
  source?: string;
  kind?: SourceType;
}): Promise<{ results: FetchResultItem[] }> {
  return requestJson("/api/v1/fetch", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function triggerCloudDispatch(body: {
  source?: string;
}): Promise<{ results: FetchResultItem[] }> {
  return requestJson("/api/v1/cloud/dispatch", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function triggerCloudCollect(body: {
  source?: string;
}): Promise<{ results: FetchResultItem[] }> {
  return requestJson("/api/v1/cloud/collect", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function getCloudPrompt(sourceName: string): Promise<CloudPromptResponse> {
  const sp = new URLSearchParams({ source: sourceName });
  return requestJson<CloudPromptResponse>(`/api/v1/cloud/prompt?${sp.toString()}`);
}
