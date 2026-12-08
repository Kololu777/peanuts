import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Archive,
  ArchiveRestore,
  ArrowDown,
  ArrowLeft,
  ArrowUp,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Plus,
  Trash2,
} from "lucide-react";
import {
  addBlockToPayload,
  isMultiBlockPayload,
  moveBlockInPayload,
  removeBlockFromPayload,
  resolveCardBlocks,
  updateBlockInPayload,
} from "../plugins/blocks";
import type { CardPluginRegistry } from "../plugins/registry";
import type { ContentConflict, MoveIntent, SyncState } from "../sync/store";
import type { CanbanConfig, CardRecord, JsonObject, StageStatus } from "../types";

interface CardDetailViewProps {
  config: CanbanConfig;
  card: CardRecord;
  stages: StageStatus[];
  allCards: CardRecord[];
  registry: CardPluginRegistry;
  syncState: SyncState;
  conflict?: ContentConflict;
  onBack: () => void;
  onOpenCard: (cardKey: string) => void;
  onMoveCard: (cardId: string, intent: MoveIntent) => void;
  onUpdateTitle: (cardId: string, title: string) => void;
  onUpdateCardType: (cardId: string, cardType: string, nextPayload?: JsonObject) => void;
  onUpdatePayload: (cardId: string, updater: (prev: JsonObject) => JsonObject) => void;
  onArchive: (cardId: string) => void;
  onUnarchive: (cardId: string) => void;
  onResolveConflict: (cardId: string, strategy: "mine" | "server") => void;
}

function RawJsonFallback({
  payload,
  updatePayload,
}: {
  payload: JsonObject;
  updatePayload: (updater: (prev: JsonObject) => JsonObject) => void;
}) {
  const [text, setText] = useState(() => JSON.stringify(payload, null, 2));
  const [parseErr, setParseErr] = useState<string | null>(null);

  useEffect(() => {
    setText(JSON.stringify(payload, null, 2));
  }, [payload]);

  return (
    <div className="detail-section">
      <div className="section-label">カスタム Payload (JSON)</div>
      <textarea
        className="editor-textarea mono"
        rows={12}
        value={text}
        onChange={(e) => {
          const val = e.target.value;
          setText(val);
          try {
            const parsed = JSON.parse(val) as unknown;
            if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
              setParseErr(null);
              updatePayload(() => parsed as JsonObject);
            } else {
              setParseErr("トップレベルは JSON オブジェクト ({...}) である必要があります");
            }
          } catch (err) {
            setParseErr(err instanceof Error ? err.message : "Invalid JSON");
          }
        }}
      />
      {parseErr && <p className="inline-error">{parseErr}</p>}
    </div>
  );
}

export function CardDetailView({
  config,
  card,
  stages,
  allCards,
  registry,
  syncState,
  conflict,
  onBack,
  onOpenCard,
  onMoveCard,
  onUpdateTitle,
  onUpdateCardType,
  onUpdatePayload,
  onArchive,
  onUnarchive,
  onResolveConflict,
}: CardDetailViewProps) {
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const currentStage = stages.find((s) => s.id === card.stage_id) ?? stages[0];
  const cardIdx = allCards.findIndex((c) => c.id === card.id);
  const prevCard = cardIdx > 0 ? allCards[cardIdx - 1] : null;
  const nextCard = cardIdx >= 0 && cardIdx < allCards.length - 1 ? allCards[cardIdx + 1] : null;

  const canTransition = (toId: string): boolean => {
    if (card.archived || toId === card.stage_id) return false;
    if (config.board.allow_any_transition) return true;
    return Boolean(currentStage?.transitions.includes(toId));
  };

  // Linear-style keyboard shortcuts: Esc -> Board, J/K -> Next/Prev card (when not typing in inputs)
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const isInput =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable);
      if (e.key === "Escape") {
        if (isInput && target) {
          target.blur();
        } else {
          onBack();
        }
        return;
      }
      if (isInput || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "j" && nextCard) onOpenCard(nextCard.key);
      if (e.key === "k" && prevCard) onOpenCard(prevCard.key);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onBack, onOpenCard, prevCard, nextCard]);

  // Optional scope-style iframe bridge if [ui].detail_iframe_url is configured
  const iframeTemplate = config.ui.detail_iframe_url.trim();
  const iframeUrl = iframeTemplate
    ? iframeTemplate
        .replace(/\{card_key\}/g, encodeURIComponent(card.key))
        .replace(/\{card_id\}/g, encodeURIComponent(card.id))
    : "";

  useEffect(() => {
    if (!iframeUrl) return;
    const targetOrigin = new URL(iframeUrl, window.location.origin).origin;
    const onMessage = (ev: MessageEvent) => {
      if (ev.origin !== targetOrigin) return;
      const data = ev.data as { type?: string; payload?: JsonObject } | null;
      if (data?.type === "canban:patch_payload" && data.payload && typeof data.payload === "object") {
        onUpdatePayload(card.id, (prev) => ({ ...prev, ...data.payload }));
      }
    };
    window.addEventListener("message", onMessage);
    iframeRef.current?.contentWindow?.postMessage({ type: "canban:card", card, config }, targetOrigin);
    return () => window.removeEventListener("message", onMessage);
  }, [iframeUrl, card, config, onUpdatePayload]);

  const [collapsedBlocks, setCollapsedBlocks] = useState<Record<string, boolean>>({});
  const plugins = registry.list();
  const blocks = resolveCardBlocks(card);
  const multiBlock = isMultiBlockPayload(card.payload);
  const singlePlugin = !multiBlock ? registry.get(card.card_type) : undefined;

  const toggleCollapse = (blockId: string) => {
    setCollapsedBlocks((prev) => ({ ...prev, [blockId]: !prev[blockId] }));
  };

  const handleAddBlock = (blockType: string) => {
    const targetPlugin = registry.get(blockType);
    onUpdatePayload(card.id, (prev) => addBlockToPayload(prev, card.card_type, targetPlugin, blockType));
  };

  return (
    <main className="detail-page">
      <div className="detail-container">
        <div className="detail-topbar">
          <div className="detail-breadcrumb">
            <button type="button" className="btn-ghost" onClick={onBack}>
              <ArrowLeft size={15} /> {config.board.title}
            </button>
            <span className="breadcrumb-sep">/</span>
            <span className="card-key mono">{card.key}</span>
            {card.archived && <span className="archived-pill">アーカイブ済み</span>}
          </div>

          <div className="detail-top-actions">
            <span className={`sync-pill sync-${syncState}`}>
              {syncState === "syncing"
                ? "保存中..."
                : syncState === "conflict"
                  ? "競合あり"
                  : syncState === "saved"
                    ? "保存済み"
                    : "同期済み"}
            </span>
            <div className="nav-step-group">
              <button
                type="button"
                className="icon-btn"
                disabled={!prevCard}
                title="前のカード (K)"
                onClick={() => prevCard && onOpenCard(prevCard.key)}
              >
                <ChevronLeft size={15} />
              </button>
              <button
                type="button"
                className="icon-btn"
                disabled={!nextCard}
                title="次のカード (J)"
                onClick={() => nextCard && onOpenCard(nextCard.key)}
              >
                <ChevronRight size={15} />
              </button>
            </div>
            {card.archived ? (
              <button type="button" className="btn-secondary" onClick={() => onUnarchive(card.id)}>
                <ArchiveRestore size={14} /> 復元
              </button>
            ) : (
              <button type="button" className="btn-secondary" onClick={() => onArchive(card.id)}>
                <Archive size={14} /> アーカイブ
              </button>
            )}
          </div>
        </div>

        {/* Interactive Click-to-Move Stage Stepper */}
        <div className="stage-stepper" role="group" aria-label="ステージ切替">
          {stages.map((s) => {
            const isActive = s.id === card.stage_id;
            const allowed = canTransition(s.id);
            return (
              <button
                key={s.id}
                type="button"
                className={`stepper-btn ${isActive ? "is-active" : ""}`}
                disabled={!isActive && !allowed}
                onClick={() => !isActive && onMoveCard(card.id, { targetStageId: s.id })}
              >
                <span className="stage-dot-sm" style={{ background: s.color }} />
                <span>{s.label}</span>
                {s.wip_limit > 0 && (
                  <span className="stepper-wip">
                    {s.active_count}/{s.wip_limit}
                  </span>
                )}
              </button>
            );
          })}
        </div>

        {/* 409 Top-Level Key Conflict Resolution Banner */}
        {conflict && (
          <div className="conflict-banner" role="alert">
            <div className="conflict-head">
              <AlertTriangle size={16} />
              <strong>
                他の画面・ツールと同時に同じ項目 ({conflict.conflictingKeys.join(", ")}) が変更されました
              </strong>
            </div>
            <p className="conflict-desc">
              別々のキーは自動マージされますが、衝突した項目は勝手に上書きしないよう保護しています。どちらを採用するか選んでください。
            </p>
            <div className="conflict-actions">
              <button type="button" className="btn-primary" onClick={() => onResolveConflict(card.id, "mine")}>
                自分の編集で上書きする
              </button>
              <button type="button" className="btn-secondary" onClick={() => onResolveConflict(card.id, "server")}>
                最新のサーバー内容を採用する
              </button>
            </div>
          </div>
        )}

        {/* Title & Card Type Bar */}
        <div className="detail-title-block">
          <input
            type="text"
            className="detail-title-input"
            value={card.title}
            placeholder="カードタイトル"
            onChange={(e) => onUpdateTitle(card.id, e.target.value)}
          />
          <div className="detail-meta-strip">
            {!multiBlock ? (
              <label className="meta-inline-label">
                UI 種別:
                <select
                  className="select-input compact"
                  value={card.card_type}
                  onChange={(e) => {
                    const nextType = e.target.value;
                    onUpdateCardType(card.id, nextType);
                  }}
                >
                  {plugins.map((p) => (
                    <option key={p.type} value={p.type}>
                      {p.label}
                    </option>
                  ))}
                  {!singlePlugin && <option value={card.card_type}>{card.card_type} (custom)</option>}
                </select>
              </label>
            ) : (
              <div className="block-summary-chips" aria-label="構成 UI ブロック">
                {blocks.map((b) => (
                  <span key={b.id} className="meta-chip">
                    {registry.get(b.type)?.label ?? b.type}
                  </span>
                ))}
              </div>
            )}
            <span className="rev-badge mono">
              env r{card.envelope_rev} · content r{card.content_rev}
            </span>
          </div>
        </div>

        {/* Pluggable Card Content Slot (Single or Composed Multi-Block!) */}
        <div className="detail-slot">
          {iframeUrl ? (
            <iframe
              ref={iframeRef}
              src={iframeUrl}
              title={`Custom card view ${card.key}`}
              className="detail-iframe"
            />
          ) : (
            <>
              <div className="detail-blocks-stack">
                {blocks.length === 0 ? (
                  <div className="empty-blocks-hint">
                    UI ブロックがありません。下のボタンからカレンダー・コード・リンク決定ログなどを追加してください。
                  </div>
                ) : (
                  blocks.map((block, idx) => {
                    const blockPlugin = registry.get(block.type);
                    const BlockDetail = blockPlugin?.DetailView;
                    const isCollapsed = Boolean(collapsedBlocks[block.id]);
                    const showBlockChrome = multiBlock || blocks.length > 1;

                    const content =
                      BlockDetail && currentStage ? (
                        <BlockDetail
                          card={card}
                          payload={block.payload}
                          stage={currentStage}
                          uiConfig={config.ui}
                          updatePayload={(updater) =>
                            onUpdatePayload(card.id, (prev) => updateBlockInPayload(prev, block, updater))
                          }
                        />
                      ) : (
                        <RawJsonFallback
                          payload={block.payload}
                          updatePayload={(updater) =>
                            onUpdatePayload(card.id, (prev) => updateBlockInPayload(prev, block, updater))
                          }
                        />
                      );

                    if (!showBlockChrome) {
                      return (
                        <div key={block.id} className="detail-single-block">
                          {content}
                        </div>
                      );
                    }

                    return (
                      <section key={block.id} className={`detail-block-card ${isCollapsed ? "is-collapsed" : ""}`}>
                        <header className="detail-block-header">
                          <button
                            type="button"
                            className="detail-block-toggle"
                            onClick={() => toggleCollapse(block.id)}
                            aria-expanded={!isCollapsed}
                          >
                            {isCollapsed ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
                            <span className="detail-block-label">{blockPlugin?.label ?? block.type}</span>
                            {blockPlugin?.description && (
                              <span className="detail-block-desc">{blockPlugin.description}</span>
                            )}
                          </button>
                          <div className="detail-block-actions">
                            <button
                              type="button"
                              className="icon-btn"
                              disabled={idx === 0}
                              title="上へ移動"
                              onClick={() =>
                                onUpdatePayload(card.id, (prev) => moveBlockInPayload(prev, block.id, -1))
                              }
                            >
                              <ArrowUp size={13} />
                            </button>
                            <button
                              type="button"
                              className="icon-btn"
                              disabled={idx === blocks.length - 1}
                              title="下へ移動"
                              onClick={() =>
                                onUpdatePayload(card.id, (prev) => moveBlockInPayload(prev, block.id, 1))
                              }
                            >
                              <ArrowDown size={13} />
                            </button>
                            <button
                              type="button"
                              className="icon-btn subtle"
                              title="この UI ブロックを削除"
                              onClick={() =>
                                onUpdatePayload(card.id, (prev) => removeBlockFromPayload(prev, block.id))
                              }
                            >
                              <Trash2 size={13} />
                            </button>
                          </div>
                        </header>
                        {!isCollapsed && <div className="detail-block-body">{content}</div>}
                      </section>
                    );
                  })
                )}
              </div>

              {/* Add UI Block Bar: compose multiple plugins freely in a single card */}
              <div className="add-block-bar" role="group" aria-label="UI ブロックを追加">
                <span className="add-block-label">
                  <Plus size={13} /> UI ブロックを追加:
                </span>
                <div className="add-block-chips">
                  {plugins.map((p) => (
                    <button
                      key={p.type}
                      type="button"
                      className="add-block-chip"
                      onClick={() => handleAddBlock(p.type)}
                      title={p.description ?? `${p.label} を追加`}
                    >
                      <Plus size={12} /> {p.label}
                    </button>
                  ))}
                </div>
              </div>
            </>
          )}
        </div>
      </div>
    </main>
  );
}
