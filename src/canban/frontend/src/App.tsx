import { useCallback, useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { Archive, Moon, Plus, Sun, Wifi, WifiOff } from "lucide-react";
import { createHttpTransport, type CanbanTransport } from "./api";
import { BoardView } from "./components/BoardView";
import { CardDetailView } from "./components/CardDetailView";
import { CreateCardModal } from "./components/CreateCardModal";
import {
  createDefaultPluginRegistry,
  loadCustomPluginsFromConfig,
  type CardPlugin,
} from "./plugins/registry";
import { CanbanSyncStore } from "./sync/store";
import type { JsonObject } from "./types";

type Route = { kind: "board" } | { kind: "card"; cardKey: string };

function parseRoute(pathname: string): Route {
  const m = pathname.match(/^\/cards\/([^/]+)\/?$/);
  if (m) {
    return { kind: "card", cardKey: decodeURIComponent(m[1]) };
  }
  return { kind: "board" };
}

export interface CanbanAppProps {
  /** Optional custom CardPlugins registered programmatically when embedding <CanbanApp />. */
  plugins?: CardPlugin<JsonObject>[];
  /** Optional API base URL (defaults to same-origin ""). */
  baseUrl?: string;
  /** Optional custom transport (useful for testing or embedding). */
  transport?: CanbanTransport;
}

export function CanbanApp({ plugins = [], baseUrl = "", transport }: CanbanAppProps) {
  const store = useMemo(
    () => new CanbanSyncStore(transport ?? createHttpTransport(baseUrl)),
    [transport, baseUrl],
  );
  const registry = useMemo(() => createDefaultPluginRegistry(plugins), [plugins]);
  const [, setPluginVersion] = useState(0);

  const snap = useSyncExternalStore(store.subscribe, store.getSnapshot);
  const [route, setRoute] = useState<Route>(() => parseRoute(window.location.pathname));
  const [createStageId, setCreateStageId] = useState<string | null>(null);
  const [themeOverride, setThemeOverride] = useState<"dark" | "light" | null>(null);

  // Initialize board snapshot & WebSocket once at app root (above Router!)
  useEffect(() => {
    void store.init(false);
    return () => store.dispose();
  }, [store]);

  // Flush any dirty drafts before tab hide / reload
  useEffect(() => {
    const onHide = () => store.flushAllDrafts({ keepalive: true });
    const onVis = () => {
      if (document.visibilityState === "hidden") store.flushAllDrafts({ keepalive: true });
    };
    window.addEventListener("pagehide", onHide);
    document.addEventListener("visibilitychange", onVis);
    return () => {
      window.removeEventListener("pagehide", onHide);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [store]);

  // Sync browser back/forward navigation with Flush-on-Navigate
  useEffect(() => {
    const onPopState = () => {
      store.flushAllDrafts();
      setRoute(parseRoute(window.location.pathname));
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [store]);

  // Load optional custom_plugin ESM specified in canban.toml [ui].custom_plugin
  const customPluginPath = snap.config?.ui.custom_plugin ?? "";
  useEffect(() => {
    if (!snap.config || !customPluginPath) return;
    let active = true;
    void loadCustomPluginsFromConfig(snap.config.ui, registry, baseUrl).then((err) => {
      if (!active) return;
      if (!err) setPluginVersion((v) => v + 1);
    });
    return () => {
      active = false;
    };
  }, [snap.config, customPluginPath, registry, baseUrl]);

  // Resolve theme from canban.toml [ui].theme
  const resolvedTheme: "dark" | "light" = useMemo(() => {
    if (themeOverride) return themeOverride;
    const cfgTheme = snap.config?.ui.theme ?? "dark";
    if (cfgTheme === "system") {
      return window.matchMedia?.("(prefers-color-scheme: light)").matches ? "light" : "dark";
    }
    return cfgTheme;
  }, [themeOverride, snap.config?.ui.theme]);

  useEffect(() => {
    document.documentElement.dataset.theme = resolvedTheme;
  }, [resolvedTheme]);

  useEffect(() => {
    if (snap.config) {
      document.title =
        route.kind === "card"
          ? `${route.cardKey} · ${snap.config.board.title}`
          : snap.config.board.title;
    }
  }, [snap.config, route]);

  const navigateToBoard = useCallback(() => {
    store.flushAllDrafts();
    if (window.location.pathname !== "/") {
      window.history.pushState({}, "", "/");
    }
    setRoute({ kind: "board" });
  }, [store]);

  const navigateToCard = useCallback(
    (cardKey: string) => {
      store.flushAllDrafts();
      const target = `/cards/${encodeURIComponent(cardKey)}`;
      if (window.location.pathname !== target) {
        window.history.pushState({}, "", target);
      }
      setRoute({ kind: "card", cardKey });
    },
    [store],
  );

  const activeCard = route.kind === "card" ? store.findCardByRef(route.cardKey) : undefined;

  return (
    <div className="app-shell">
      <header className="app-header">
        <div className="header-left">
          <button type="button" className="brand-btn" onClick={navigateToBoard}>
            <span className="brand-mark">◈</span>
            <span className="brand-title">{snap.config?.board.title ?? "Peanuts Canban"}</span>
          </button>
          <span className={`conn-badge ${snap.connected ? "is-online" : "is-offline"}`}>
            {snap.connected ? <Wifi size={12} /> : <WifiOff size={12} />}
            {snap.connected ? "Live" : "Offline"}
          </span>
          {snap.syncState === "syncing" && <span className="header-sync-note">保存中...</span>}
          {snap.syncState === "saved" && <span className="header-sync-note ok">保存済み</span>}
        </div>

        <div className="header-right">
          <button
            type="button"
            className={`btn-ghost ${snap.includeArchived ? "is-pressed" : ""}`}
            onClick={() => void store.setIncludeArchived(!snap.includeArchived)}
            title="アーカイブ済みカードを表示/非表示"
          >
            <Archive size={14} /> アーカイブ
          </button>
          <button
            type="button"
            className="icon-btn"
            onClick={() => setThemeOverride(resolvedTheme === "dark" ? "light" : "dark")}
            title="テーマ切替"
            aria-label="テーマ切替"
          >
            {resolvedTheme === "dark" ? <Sun size={15} /> : <Moon size={15} />}
          </button>
          {snap.config && (
            <button
              type="button"
              className="btn-primary"
              onClick={() => setCreateStageId(snap.stages[0]?.id ?? "")}
            >
              <Plus size={14} /> 新規カード
            </button>
          )}
        </div>
      </header>

      {snap.loading ? (
        <div className="state-placeholder">ボードを読み込み中...</div>
      ) : snap.loadError || !snap.config ? (
        <div className="state-placeholder error">
          <p>ボードの読み込みに失敗しました: {snap.loadError ?? "Unknown error"}</p>
          <button type="button" className="btn-secondary" onClick={() => void store.init(snap.includeArchived)}>
            再読み込み
          </button>
        </div>
      ) : route.kind === "card" ? (
        activeCard ? (
          <CardDetailView
            config={snap.config}
            card={activeCard}
            stages={snap.stages}
            allCards={snap.cards}
            registry={registry}
            syncState={snap.syncState}
            conflict={snap.conflicts[activeCard.id]}
            onBack={navigateToBoard}
            onOpenCard={navigateToCard}
            onMoveCard={(id, intent) => store.moveCard(id, intent)}
            onUpdateTitle={(id, title) => store.updateTitle(id, title)}
            onUpdateCardType={(id, cardType, nextPayload) => store.updateCardType(id, cardType, nextPayload)}
            onUpdatePayload={(id, updater) => store.updatePayload(id, updater)}
            onArchive={(id) => void store.archiveCard(id)}
            onUnarchive={(id) => void store.unarchiveCard(id)}
            onResolveConflict={(id, strategy) => void store.resolveConflict(id, strategy)}
          />
        ) : (
          <div className="state-placeholder">
            <p>カード <code>{route.cardKey}</code> が見つかりません（アーカイブ済みの場合は右上の「アーカイブ」を有効にしてください）。</p>
            <button type="button" className="btn-secondary" onClick={navigateToBoard}>
              ボードへ戻る
            </button>
          </div>
        )
      ) : (
        <BoardView
          config={snap.config}
          stages={snap.stages}
          cards={snap.cards}
          registry={registry}
          onOpenCard={navigateToCard}
          onMoveCard={(id, intent) => store.moveCard(id, intent)}
          onOpenCreate={(stageId) => setCreateStageId(stageId)}
        />
      )}

      {createStageId !== null && snap.config && (
        <CreateCardModal
          stages={snap.stages}
          initialStageId={createStageId}
          registry={registry}
          onClose={() => setCreateStageId(null)}
          onSubmit={async (input) => {
            await store.createCard(input);
          }}
        />
      )}

      {snap.toasts.length > 0 && (
        <div className="toast-stack" aria-live="polite">
          {snap.toasts.map((t) => (
            <div key={t.id} className={`toast toast-${t.kind}`} onClick={() => store.dismissToast(t.id)}>
              {t.text}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
