import { useCallback, useEffect, useMemo, useState } from "react";
import {
  CheckCheck,
  Circle,
  Cloud,
  CloudDownload,
  ExternalLink,
  FileCode2,
  Inbox,
  RefreshCw,
  Rss,
  Search,
  Send,
  Star,
  Tag,
} from "lucide-react";
import {
  getCloudPrompt,
  getItems,
  getSources,
  markRead,
  markUnread,
  setStarred,
  triggerCloudCollect,
  triggerCloudDispatch,
  triggerFetch,
} from "./api";
import { PromptModal } from "./components/PromptModal";
import type { CloudPromptResponse, FeedItem, SourceInfo, TagCount } from "./types";

function isSafeHttpUrl(url: string | null | undefined): url is string {
  return typeof url === "string" && (url.startsWith("https://") || url.startsWith("http://"));
}

function formatDate(iso: string | null): string {
  if (!iso) return "";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  const diffMs = Date.now() - dt.getTime();
  const diffMin = Math.floor(diffMs / 60000);
  if (diffMin >= 0 && diffMin < 60) return `${Math.max(1, diffMin)}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr >= 0 && diffHr < 24) return `${diffHr}h ago`;
  return dt.toLocaleString("ja-JP", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function SourceIcon({
  iconUrl,
  isCloud,
  size = 16,
}: {
  iconUrl: string | null | undefined;
  isCloud?: boolean;
  size?: number;
}) {
  const [failed, setFailed] = useState(false);
  if (isSafeHttpUrl(iconUrl) && !failed) {
    return (
      <img
        src={iconUrl}
        alt=""
        width={size}
        height={size}
        className="source-favicon"
        loading="lazy"
        referrerPolicy="no-referrer"
        onError={() => setFailed(true)}
      />
    );
  }
  return isCloud ? (
    <Cloud size={size - 1} className="cloud-icon" />
  ) : (
    <Rss size={size - 1} className="feed-icon" />
  );
}

export function App() {
  const [sources, setSources] = useState<SourceInfo[]>([]);
  const [tagCounts, setTagCounts] = useState<TagCount[]>([]);
  const [totalUnread, setTotalUnread] = useState(0);
  const [totalStarred, setTotalStarred] = useState(0);
  const [items, setItems] = useState<FeedItem[]>([]);
  const [selectedSource, setSelectedSource] = useState<string | null>(null);
  const [selectedTag, setSelectedTag] = useState<string | null>(null);
  const [starredOnly, setStarredOnly] = useState(false);
  const [unreadOnly, setUnreadOnly] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [toast, setToast] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const [promptData, setPromptData] = useState<CloudPromptResponse | null>(null);
  const [brokenImages, setBrokenImages] = useState<Record<string, boolean>>({});

  const showToast = useCallback((kind: "ok" | "err", text: string) => {
    setToast({ kind, text });
    window.setTimeout(() => {
      setToast((prev) => (prev?.text === text ? null : prev));
    }, 4000);
  }, []);

  const refreshData = useCallback(async () => {
    setLoading(true);
    try {
      const [srcRes, itemRes] = await Promise.all([
        getSources(),
        getItems({
          source: selectedSource,
          tag: selectedTag,
          unread: unreadOnly,
          starred: starredOnly,
          q: searchQuery,
          limit: 150,
        }),
      ]);
      setSources(srcRes.sources);
      setTagCounts(srcRes.tags ?? []);
      setTotalUnread(srcRes.total_unread);
      setTotalStarred(srcRes.total_starred ?? 0);
      setItems(itemRes.items);
      setSelectedKey((prev) => {
        if (prev && itemRes.items.some((it) => it.item_key === prev)) {
          return prev;
        }
        return itemRes.items[0]?.item_key ?? null;
      });
    } catch (err) {
      showToast("err", err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [searchQuery, selectedSource, selectedTag, showToast, starredOnly, unreadOnly]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void refreshData();
    }, 120);
    return () => window.clearTimeout(timer);
  }, [refreshData]);

  const feedSources = useMemo(() => sources.filter((s) => s.type === "feed"), [sources]);
  const cloudSources = useMemo(() => sources.filter((s) => s.type === "cloud_watch"), [sources]);
  const sourceIconMap = useMemo(() => {
    const map: Record<string, { iconUrl: string | null; isCloud: boolean }> = {};
    for (const s of sources) {
      map[s.name] = { iconUrl: s.icon_url, isCloud: s.type === "cloud_watch" };
    }
    return map;
  }, [sources]);

  const selectedItem = useMemo(
    () => items.find((it) => it.item_key === selectedKey) ?? null,
    [items, selectedKey],
  );

  const handleSelectItem = useCallback(
    async (item: FeedItem) => {
      setSelectedKey(item.item_key);
      if (item.read_at === null) {
        try {
          const res = await markRead({ item_keys: [item.item_key] });
          const nowIso = new Date().toISOString();
          setTotalUnread(res.total_unread);
          setItems((prev) =>
            prev.map((it) => (it.item_key === item.item_key ? { ...it, read_at: nowIso } : it)),
          );
          setSources((prev) =>
            prev.map((s) =>
              s.name === item.source_name ? { ...s, unread: Math.max(0, s.unread - 1) } : s,
            ),
          );
        } catch (err) {
          showToast("err", err instanceof Error ? err.message : String(err));
        }
      }
    },
    [showToast],
  );

  const handleToggleRead = useCallback(
    async (item: FeedItem) => {
      try {
        if (item.read_at === null) {
          const res = await markRead({ item_keys: [item.item_key] });
          const nowIso = new Date().toISOString();
          setTotalUnread(res.total_unread);
          setItems((prev) =>
            prev.map((it) => (it.item_key === item.item_key ? { ...it, read_at: nowIso } : it)),
          );
        } else {
          const res = await markUnread([item.item_key]);
          setTotalUnread(res.total_unread);
          setItems((prev) =>
            prev.map((it) => (it.item_key === item.item_key ? { ...it, read_at: null } : it)),
          );
        }
        const srcRes = await getSources();
        setSources(srcRes.sources);
      } catch (err) {
        showToast("err", err instanceof Error ? err.message : String(err));
      }
    },
    [showToast],
  );

  const handleToggleStar = useCallback(
    async (item: FeedItem) => {
      const nextStarred = !item.starred;
      try {
        const res = await setStarred([item.item_key], nextStarred);
        setTotalStarred(res.total_starred);
        setItems((prev) =>
          prev.map((it) =>
            it.item_key === item.item_key ? { ...it, starred: nextStarred } : it,
          ),
        );
      } catch (err) {
        showToast("err", err instanceof Error ? err.message : String(err));
      }
    },
    [showToast],
  );

  const handleMarkAllRead = useCallback(async () => {
    try {
      const payload = selectedSource ? { source: selectedSource } : { all: true };
      const res = await markRead(payload);
      showToast("ok", `${res.updated} 件を既読にしました`);
      await refreshData();
    } catch (err) {
      showToast("err", err instanceof Error ? err.message : String(err));
    }
  }, [refreshData, selectedSource, showToast]);

  const handleAction = useCallback(
    async (
      label: string,
      fn: () => Promise<{
        results: { succeeded: boolean; new_count: number; status: string; error: string | null }[];
      }>,
    ) => {
      setBusyAction(label);
      try {
        const res = await fn();
        const totalNew = res.results.reduce((acc, r) => acc + r.new_count, 0);
        const errors = res.results.filter((r) => !r.succeeded);
        if (errors.length > 0) {
          showToast("err", `${label}: ${errors.length} 件エラー (${errors[0].error ?? "unknown"})`);
        } else {
          showToast("ok", `${label} 完了 (新着 ${totalNew} 件 / ${res.results.length} ソース)`);
        }
        await refreshData();
      } catch (err) {
        showToast("err", err instanceof Error ? err.message : String(err));
      } finally {
        setBusyAction(null);
      }
    },
    [refreshData, showToast],
  );

  const handleOpenPrompt = useCallback(
    async (sourceName: string) => {
      try {
        const data = await getCloudPrompt(sourceName);
        setPromptData(data);
      } catch (err) {
        showToast("err", err instanceof Error ? err.message : String(err));
      }
    },
    [showToast],
  );

  // Keyboard shortcuts: j/k navigate, m toggle read, s toggle star, o open original, r refresh
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      const target = e.target as HTMLElement | null;
      if (target && ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName)) return;
      if (promptData) {
        if (e.key === "Escape") setPromptData(null);
        return;
      }
      if (e.key === "j" || e.key === "k") {
        if (items.length === 0) return;
        e.preventDefault();
        const curIdx = items.findIndex((it) => it.item_key === selectedKey);
        const nextIdx =
          e.key === "j"
            ? Math.min(items.length - 1, curIdx + 1)
            : Math.max(0, curIdx <= 0 ? 0 : curIdx - 1);
        const nextItem = items[nextIdx];
        if (nextItem) void handleSelectItem(nextItem);
      } else if (e.key === "m" && selectedItem) {
        e.preventDefault();
        void handleToggleRead(selectedItem);
      } else if (e.key === "s" && selectedItem) {
        e.preventDefault();
        void handleToggleStar(selectedItem);
      } else if (e.key === "o" && selectedItem && isSafeHttpUrl(selectedItem.url)) {
        e.preventDefault();
        window.open(selectedItem.url, "_blank", "noopener,noreferrer");
      } else if (e.key === "r") {
        e.preventDefault();
        void refreshData();
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    handleSelectItem,
    handleToggleRead,
    handleToggleStar,
    items,
    promptData,
    refreshData,
    selectedItem,
    selectedKey,
  ]);

  return (
    <div className="app-shell">
      {/* Left Sidebar */}
      <aside className="sidebar">
        <div className="brand">
          <Rss size={18} />
          <span>Peanuts RSS</span>
          <span className="badge-muted">prss</span>
        </div>

        <nav className="nav-section">
          <button
            className={`nav-item ${
              selectedSource === null && selectedTag === null && !starredOnly ? "active" : ""
            }`}
            onClick={() => {
              setSelectedSource(null);
              setSelectedTag(null);
              setStarredOnly(false);
            }}
          >
            <Inbox size={15} />
            <span className="nav-label">All Items</span>
            {totalUnread > 0 && <span className="count-pill">{totalUnread}</span>}
          </button>

          <button
            className={`nav-item ${starredOnly ? "active" : ""}`}
            onClick={() => {
              setStarredOnly(true);
              setSelectedSource(null);
              setSelectedTag(null);
            }}
          >
            <Star size={15} className={starredOnly ? "star-active" : ""} />
            <span className="nav-label">Starred</span>
            {totalStarred > 0 && <span className="count-pill">{totalStarred}</span>}
          </button>
        </nav>

        <div className="section-title">Local Feeds ({feedSources.length})</div>
        <nav className="nav-section">
          {feedSources.map((src) => (
            <button
              key={src.name}
              className={`nav-item ${selectedSource === src.name ? "active" : ""}`}
              onClick={() => {
                setSelectedSource(src.name);
                setSelectedTag(null);
                setStarredOnly(false);
              }}
              title={src.last_error || src.url || src.name}
            >
              <SourceIcon iconUrl={src.icon_url} isCloud={false} size={16} />
              <span className="nav-label">{src.name}</span>
              <span className={`status-dot status-${src.last_status ?? "never"}`} />
              {src.unread > 0 && <span className="count-pill">{src.unread}</span>}
            </button>
          ))}
        </nav>

        <div className="section-title">Cloud Watches ({cloudSources.length})</div>
        <nav className="nav-section">
          {cloudSources.map((src) => (
            <div key={src.name} className="cloud-row">
              <button
                className={`nav-item ${selectedSource === src.name ? "active" : ""}`}
                onClick={() => {
                  setSelectedSource(src.name);
                  setSelectedTag(null);
                  setStarredOnly(false);
                }}
                title={src.last_error || src.github_repo || src.provider}
              >
                <SourceIcon iconUrl={src.icon_url} isCloud={true} size={16} />
                <span className="nav-label">{src.name}</span>
                {src.pending_cloud_tasks > 0 && (
                  <span className="pending-pill" title="Pending cloud tasks">
                    {src.pending_cloud_tasks}
                  </span>
                )}
                {src.unread > 0 && <span className="count-pill">{src.unread}</span>}
              </button>
              <button
                className="icon-btn-sm"
                title="View Cloud Crawl Prompt"
                onClick={() => void handleOpenPrompt(src.name)}
              >
                <FileCode2 size={14} />
              </button>
            </div>
          ))}
        </nav>

        {tagCounts.length > 0 && (
          <>
            <div className="section-title">Tags ({tagCounts.length})</div>
            <div className="tag-cloud">
              {tagCounts.map(({ tag, count }) => (
                <button
                  key={tag}
                  className={`tag-chip ${selectedTag === tag ? "active" : ""}`}
                  onClick={() => {
                    setSelectedTag((prev) => (prev === tag ? null : tag));
                    setSelectedSource(null);
                    setStarredOnly(false);
                  }}
                >
                  <Tag size={11} />
                  <span>{tag}</span>
                  <span className="tag-count">{count}</span>
                </button>
              ))}
            </div>
          </>
        )}

        <div className="sidebar-actions">
          <button
            className="action-btn"
            disabled={busyAction !== null}
            onClick={() =>
              void handleAction("Fetch", () =>
                triggerFetch(selectedSource ? { source: selectedSource } : { kind: "feed" }),
              )
            }
          >
            <RefreshCw size={14} className={busyAction === "Fetch" ? "spin" : ""} />
            <span>{selectedSource ? `Fetch ${selectedSource}` : "Fetch Feeds"}</span>
          </button>
          <div className="action-row">
            <button
              className="action-btn secondary"
              disabled={busyAction !== null || cloudSources.length === 0}
              onClick={() => void handleAction("Cloud Dispatch", () => triggerCloudDispatch({}))}
              title="Dispatch Claude Cloud / Codex Cloud crawl jobs"
            >
              <Send size={13} />
              <span>Dispatch</span>
            </button>
            <button
              className="action-btn secondary"
              disabled={busyAction !== null || cloudSources.length === 0}
              onClick={() => void handleAction("Cloud Collect", () => triggerCloudCollect({}))}
              title="Collect PRs & diffs from Cloud Watches"
            >
              <CloudDownload size={13} />
              <span>Collect</span>
            </button>
          </div>
        </div>
      </aside>

      {/* Middle Item List Pane */}
      <section className="list-pane">
        <header className="list-toolbar">
          <div className="search-box">
            <Search size={14} />
            <input
              type="search"
              placeholder="Search title or summary..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          </div>
          <label className="toggle-label">
            <input
              type="checkbox"
              checked={unreadOnly}
              onChange={(e) => setUnreadOnly(e.target.checked)}
            />
            <span>Unread</span>
          </label>
          <button className="icon-btn" title="Mark all read" onClick={() => void handleMarkAllRead()}>
            <CheckCheck size={16} />
          </button>
        </header>

        <div className="item-list">
          {loading && items.length === 0 && <div className="empty-list">Loading...</div>}
          {!loading && items.length === 0 && (
            <div className="empty-list">
              No items match the current filter.
              <br />
              Run <code>prss fetch</code> or click <strong>Fetch Feeds</strong>.
            </div>
          )}
          {items.map((item) => {
            const isUnread = item.read_at === null;
            const isSelected = item.item_key === selectedKey;
            const srcMeta = sourceIconMap[item.source_name];
            const showThumb = isSafeHttpUrl(item.image_url) && !brokenImages[item.item_key];
            return (
              <button
                key={item.item_key}
                className={`item-card ${isSelected ? "selected" : ""} ${isUnread ? "unread" : "read"}`}
                onClick={() => void handleSelectItem(item)}
              >
                <div className="item-card-top">
                  <span className="item-source">
                    {isUnread && <span className="unread-dot" />}
                    <SourceIcon
                      iconUrl={srcMeta?.iconUrl}
                      isCloud={srcMeta?.isCloud ?? item.source_kind === "cloud_watch"}
                      size={14}
                    />
                    <span>{item.source_name}</span>
                    {item.starred && <Star size={11} className="star-active" fill="currentColor" />}
                  </span>
                  <span className="item-date">{formatDate(item.published_at || item.fetched_at)}</span>
                </div>
                <div className="item-card-body">
                  <div className="item-card-text">
                    <div className="item-title">{item.title}</div>
                    {item.summary && <div className="item-excerpt">{item.summary}</div>}
                  </div>
                  {showThumb && (
                    <img
                      src={item.image_url ?? undefined}
                      alt=""
                      className="item-thumb"
                      loading="lazy"
                      referrerPolicy="no-referrer"
                      onError={() =>
                        setBrokenImages((prev) => ({ ...prev, [item.item_key]: true }))
                      }
                    />
                  )}
                </div>
                <div className="item-meta-row">
                  <span className={`kind-badge kind-${item.source_kind}`}>{item.source_kind}</span>
                  {item.tags.slice(0, 4).map((t) => (
                    <span key={t} className="mini-tag">
                      #{t}
                    </span>
                  ))}
                </div>
              </button>
            );
          })}
        </div>
      </section>

      {/* Right Reader Pane */}
      <main className="reader-pane">
        {selectedItem ? (
          <article className="reader-article">
            <div className="reader-actions">
              <div className="reader-action-group">
                <button className="ghost-btn" onClick={() => void handleToggleRead(selectedItem)}>
                  <Circle
                    size={13}
                    fill={selectedItem.read_at === null ? "currentColor" : "none"}
                  />
                  <span>{selectedItem.read_at === null ? "Mark Read (m)" : "Mark Unread (m)"}</span>
                </button>
                <button
                  className={`ghost-btn ${selectedItem.starred ? "starred-btn" : ""}`}
                  onClick={() => void handleToggleStar(selectedItem)}
                >
                  <Star
                    size={14}
                    className={selectedItem.starred ? "star-active" : ""}
                    fill={selectedItem.starred ? "currentColor" : "none"}
                  />
                  <span>{selectedItem.starred ? "Starred (s)" : "Star (s)"}</span>
                </button>
              </div>
              {isSafeHttpUrl(selectedItem.url) && (
                <a
                  className="primary-btn"
                  href={selectedItem.url}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  <span>Open Original (o)</span>
                  <ExternalLink size={14} />
                </a>
              )}
            </div>

            <div className="reader-meta">
              <SourceIcon
                iconUrl={sourceIconMap[selectedItem.source_name]?.iconUrl}
                isCloud={selectedItem.source_kind === "cloud_watch"}
                size={16}
              />
              <span className={`kind-badge kind-${selectedItem.source_kind}`}>
                {selectedItem.source_kind}
              </span>
              <span>{selectedItem.source_name}</span>
              {selectedItem.author && <span>by {selectedItem.author}</span>}
              <span>{formatDate(selectedItem.published_at || selectedItem.fetched_at)}</span>
            </div>

            <h1 className="reader-title">{selectedItem.title}</h1>

            {selectedItem.tags.length > 0 && (
              <div className="reader-tags">
                {selectedItem.tags.map((tag) => (
                  <button
                    key={tag}
                    className="pill pill-btn"
                    onClick={() => {
                      setSelectedTag(tag);
                      setSelectedSource(null);
                      setStarredOnly(false);
                    }}
                  >
                    #{tag}
                  </button>
                ))}
              </div>
            )}

            {isSafeHttpUrl(selectedItem.image_url) && !brokenImages[selectedItem.item_key] && (
              <div className="reader-hero-wrap">
                <img
                  src={selectedItem.image_url}
                  alt={selectedItem.title}
                  className="reader-hero"
                  referrerPolicy="no-referrer"
                  onError={() =>
                    setBrokenImages((prev) => ({ ...prev, [selectedItem.item_key]: true }))
                  }
                />
              </div>
            )}

            <div className="reader-body">
              {selectedItem.summary ? (
                selectedItem.summary.split("\n\n").map((para, idx) => <p key={idx}>{para}</p>)
              ) : (
                <p className="muted-text">No summary text available for this item.</p>
              )}
            </div>

            {isSafeHttpUrl(selectedItem.url) && (
              <div className="reader-url-box">
                <span className="muted-text">Source URL:</span>{" "}
                <a href={selectedItem.url} target="_blank" rel="noopener noreferrer">
                  {selectedItem.url}
                </a>
              </div>
            )}
          </article>
        ) : (
          <div className="reader-empty">
            <Rss size={36} strokeWidth={1.5} />
            <h2>Peanuts RSS Reader</h2>
            <p>左のリストから記事を選ぶか、ショートカットで操作できます。</p>
            <div className="shortcuts">
              <span>
                <kbd>j</kbd> / <kbd>k</kbd> 移動
              </span>
              <span>
                <kbd>m</kbd> 既読切替
              </span>
              <span>
                <kbd>s</kbd> スター保存
              </span>
              <span>
                <kbd>o</kbd> 元記事を開く
              </span>
              <span>
                <kbd>r</kbd> 再読込
              </span>
            </div>
          </div>
        )}
      </main>

      {toast && <div className={`toast toast-${toast.kind}`}>{toast.text}</div>}
      {promptData && <PromptModal data={promptData} onClose={() => setPromptData(null)} />}
    </div>
  );
}
