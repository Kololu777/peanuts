import { useEffect, useRef, useState } from "react";
import { ArrowLeft, ArrowRight, ChevronDown, GripVertical, Plus } from "lucide-react";
import { resolveCardBlocks } from "../plugins/blocks";
import type { CardPluginRegistry } from "../plugins/registry";
import type { MoveIntent } from "../sync/store";
import type { CanbanConfig, CardRecord, StageStatus } from "../types";

interface BoardViewProps {
  config: CanbanConfig;
  stages: StageStatus[];
  cards: CardRecord[];
  registry: CardPluginRegistry;
  onOpenCard: (cardKey: string) => void;
  onMoveCard: (cardId: string, intent: MoveIntent) => void;
  onOpenCreate: (stageId: string) => void;
}

interface DropTarget {
  stageId: string;
  beforeCardId: string | null;
  afterCardId: string | null;
}

interface DragSession {
  pointerId: number;
  card: CardRecord;
  startX: number;
  startY: number;
  offsetX: number;
  offsetY: number;
  width: number;
  x: number;
  y: number;
  active: boolean;
  dropTarget: DropTarget | null;
}

const DRAG_THRESHOLD_PX = 5;

export function BoardView({
  config,
  stages,
  cards,
  registry,
  onOpenCard,
  onMoveCard,
  onOpenCreate,
}: BoardViewProps) {
  const [openPickerCardId, setOpenPickerCardId] = useState<string | null>(null);
  const [drag, setDrag] = useState<DragSession | null>(null);
  const [scrollState, setScrollState] = useState({ left: 0, max: 0, ratio: 0 });
  const [isPanning, setIsPanning] = useState(false);
  const boardCanvasRef = useRef<HTMLElement | null>(null);
  const dragRef = useRef<DragSession | null>(null);
  const lastPointerXRef = useRef<number>(0);
  const panRef = useRef<{ pointerId: number; startX: number; startScrollLeft: number } | null>(null);
  const suppressClickCardIdRef = useRef<string | null>(null);

  const syncScrollState = () => {
    const el = boardCanvasRef.current;
    if (!el) return;
    const max = Math.max(0, el.scrollWidth - el.clientWidth);
    const left = Math.min(max, Math.max(0, el.scrollLeft));
    setScrollState({ left, max, ratio: max > 0 ? left / max : 0 });
  };

  useEffect(() => {
    syncScrollState();
    const el = boardCanvasRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => syncScrollState());
    ro.observe(el);
    window.addEventListener("resize", syncScrollState);
    return () => {
      ro.disconnect();
      window.removeEventListener("resize", syncScrollState);
    };
  }, [stages.length, cards.length]);

  const scrollBoardBy = (deltaX: number) => {
    const el = boardCanvasRef.current;
    if (!el) return;
    el.scrollBy({ left: deltaX, behavior: "smooth" });
  };

  const scrollToStage = (stageId: string) => {
    const el = boardCanvasRef.current;
    const col = el?.querySelector<HTMLElement>(`[data-stage-id="${stageId}"]`);
    if (!el || !col) return;
    const targetLeft = col.offsetLeft - Math.max(16, (el.clientWidth - col.clientWidth) / 2);
    el.scrollTo({ left: Math.max(0, targetLeft), behavior: "smooth" });
  };

  const stageById = new Map(stages.map((s) => [s.id, s]));

  const canTransition = (fromId: string, toId: string): boolean => {
    if (fromId === toId) return true;
    if (config.board.allow_any_transition) return true;
    const fromStage = stageById.get(fromId);
    return Boolean(fromStage?.transitions.includes(toId));
  };

  const computeDropTarget = (clientX: number, clientY: number, draggingCard: CardRecord): DropTarget | null => {
    const columns = Array.from(document.querySelectorAll<HTMLElement>("[data-stage-id]"));
    let hoveredStageId: string | null = null;
    let hoveredCol: HTMLElement | null = null;

    // 1) Prefer exact column bounding-box hit (essential when grid wraps into multiple rows on portrait monitors)
    for (const col of columns) {
      const rect = col.getBoundingClientRect();
      if (clientX >= rect.left && clientX <= rect.right && clientY >= rect.top && clientY <= rect.bottom + 24) {
        hoveredStageId = col.dataset.stageId ?? null;
        hoveredCol = col;
        break;
      }
    }
    // 2) Fallback: allow dropping comfortably below the last card of a column (pick closest column above pointer)
    if (!hoveredCol) {
      let bestTop = -Infinity;
      for (const col of columns) {
        const rect = col.getBoundingClientRect();
        if (clientX >= rect.left && clientX <= rect.right && clientY >= rect.top && rect.top > bestTop) {
          bestTop = rect.top;
          hoveredStageId = col.dataset.stageId ?? null;
          hoveredCol = col;
        }
      }
    }
    if (!hoveredStageId || !hoveredCol) return null;
    if (!canTransition(draggingCard.stage_id, hoveredStageId)) return null;

    const cardEls = Array.from(hoveredCol.querySelectorAll<HTMLElement>("[data-card-id]")).filter(
      (el) => el.dataset.cardId !== draggingCard.id && el.dataset.archived !== "true",
    );

    let beforeCardId: string | null = null;
    for (const el of cardEls) {
      const rect = el.getBoundingClientRect();
      const midY = rect.top + rect.height / 2;
      if (clientY < midY) {
        beforeCardId = el.dataset.cardId ?? null;
        break;
      }
    }
    const afterCardId =
      beforeCardId === null && cardEls.length > 0 ? (cardEls[cardEls.length - 1].dataset.cardId ?? null) : null;
    return { stageId: hoveredStageId, beforeCardId, afterCardId };
  };

  useEffect(() => {
    if (!drag) return;

    const onPointerMove = (e: PointerEvent) => {
      const cur = dragRef.current;
      if (!cur || e.pointerId !== cur.pointerId) return;

      const dx = e.clientX - cur.startX;
      const dy = e.clientY - cur.startY;
      const active = cur.active || Math.hypot(dx, dy) >= DRAG_THRESHOLD_PX;
      if (!active) return;

      e.preventDefault();
      lastPointerXRef.current = e.clientX;
      const dropTarget = computeDropTarget(e.clientX, e.clientY, cur.card);
      const next: DragSession = {
        ...cur,
        active: true,
        x: e.clientX - cur.offsetX,
        y: e.clientY - cur.offsetY,
        dropTarget,
      };
      dragRef.current = next;
      setDrag(next);
    };

    const onPointerUp = (e: PointerEvent) => {
      const cur = dragRef.current;
      if (!cur || e.pointerId !== cur.pointerId) return;

      dragRef.current = null;
      setDrag(null);

      if (cur.active) {
        // Suppress the trailing synthetic click event right after a real drag
        suppressClickCardIdRef.current = cur.card.id;
        setTimeout(() => {
          if (suppressClickCardIdRef.current === cur.card.id) {
            suppressClickCardIdRef.current = null;
          }
        }, 0);

        const target = cur.dropTarget;
        if (target) {
          onMoveCard(cur.card.id, {
            targetStageId: target.stageId,
            beforeCardRef: target.beforeCardId,
            afterCardRef: target.afterCardId,
          });
        }
      }
    };

    const onPointerCancel = (e: PointerEvent) => {
      // Strictly check pointerId so a foreign pointer never cancels an active drag (KanbanDrag.tla)
      const cur = dragRef.current;
      if (!cur || e.pointerId !== cur.pointerId) return;
      dragRef.current = null;
      setDrag(null);
    };

    window.addEventListener("pointermove", onPointerMove, { passive: false });
    window.addEventListener("pointerup", onPointerUp);
    window.addEventListener("pointercancel", onPointerCancel);

    // Auto-scroll horizontally when dragging a card near left/right edges
    let rafId = 0;
    const tickAutoScroll = () => {
      const cur = dragRef.current;
      const el = boardCanvasRef.current;
      if (cur?.active && el && el.scrollWidth > el.clientWidth) {
        const rect = el.getBoundingClientRect();
        const edge = 96;
        const x = lastPointerXRef.current;
        if (x < rect.left + edge) {
          const strength = Math.max(0.2, (rect.left + edge - x) / edge);
          el.scrollLeft -= Math.round(18 * strength);
        } else if (x > rect.right - edge) {
          const strength = Math.max(0.2, (x - (rect.right - edge)) / edge);
          el.scrollLeft += Math.round(18 * strength);
        }
      }
      rafId = window.requestAnimationFrame(tickAutoScroll);
    };
    rafId = window.requestAnimationFrame(tickAutoScroll);

    return () => {
      window.cancelAnimationFrame(rafId);
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", onPointerUp);
      window.removeEventListener("pointercancel", onPointerCancel);
    };
  });

  // Grab-to-pan on empty board space for effortless horizontal scrolling
  const handleBoardPointerDown = (e: React.PointerEvent<HTMLElement>) => {
    if (e.button !== 0) return;
    const target = e.target as HTMLElement | null;
    if (target?.closest(".board-card, button, select, input, a, .stage-popover, .board-scroll-dock")) return;
    const el = boardCanvasRef.current;
    if (!el || el.scrollWidth <= el.clientWidth) return;
    panRef.current = { pointerId: e.pointerId, startX: e.clientX, startScrollLeft: el.scrollLeft };
    setIsPanning(true);
    e.currentTarget.setPointerCapture(e.pointerId);
  };

  const handleBoardPointerMove = (e: React.PointerEvent<HTMLElement>) => {
    const pan = panRef.current;
    const el = boardCanvasRef.current;
    if (!pan || pan.pointerId !== e.pointerId || !el) return;
    el.scrollLeft = pan.startScrollLeft - (e.clientX - pan.startX);
  };

  const handleBoardPointerUp = (e: React.PointerEvent<HTMLElement>) => {
    const pan = panRef.current;
    if (!pan || pan.pointerId !== e.pointerId) return;
    panRef.current = null;
    setIsPanning(false);
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
  };

  const handleCardPointerDown = (e: React.PointerEvent<HTMLElement>, card: CardRecord) => {
    if (card.archived || e.button !== 0) return;
    const target = e.target as HTMLElement | null;
    if (target?.closest("button, select, input, a, .stage-popover")) return;

    const rect = e.currentTarget.getBoundingClientRect();
    const session: DragSession = {
      pointerId: e.pointerId,
      card,
      startX: e.clientX,
      startY: e.clientY,
      offsetX: e.clientX - rect.left,
      offsetY: e.clientY - rect.top,
      width: rect.width,
      x: rect.left,
      y: rect.top,
      active: false,
      dropTarget: null,
    };
    dragRef.current = session;
    setDrag(session);
  };

  const activeDrag = drag?.active ? drag : null;

  return (
    <div className="board-viewport">
      <main
        ref={boardCanvasRef}
        className={`board-canvas ${activeDrag ? "is-dragging-board" : ""} ${isPanning ? "is-panning" : ""}`}
        onClick={() => setOpenPickerCardId(null)}
        onScroll={syncScrollState}
        onPointerDown={handleBoardPointerDown}
        onPointerMove={handleBoardPointerMove}
        onPointerUp={handleBoardPointerUp}
        onPointerCancel={handleBoardPointerUp}
      >
        <div className="board-columns">
        {stages.map((stage, stageIdx) => {
          const laneCards = cards.filter((c) => c.stage_id === stage.id);
          const overWip = stage.wip_limit > 0 && stage.active_count > stage.wip_limit;
          const atWip = stage.wip_limit > 0 && stage.active_count === stage.wip_limit;
          const prevStage = stageIdx > 0 ? stages[stageIdx - 1] : null;
          const nextStage = stageIdx < stages.length - 1 ? stages[stageIdx + 1] : null;
          const isDropStage = activeDrag?.dropTarget?.stageId === stage.id;
          const isDisallowedDrop =
            Boolean(activeDrag) && !canTransition(activeDrag!.card.stage_id, stage.id);

          return (
            <section
              key={stage.id}
              data-stage-id={stage.id}
              className={`stage-column ${overWip ? "is-over-wip" : ""} ${isDropStage ? "is-drop-target" : ""} ${isDisallowedDrop ? "is-drop-disabled" : ""}`}
            >
              <header className="stage-header">
                <div className="stage-title-group">
                  <span className="stage-dot" style={{ background: stage.color }} />
                  <h2 className="stage-name">{stage.label}</h2>
                  <span className={`wip-badge ${overWip ? "wip-over" : atWip ? "wip-full" : ""}`}>
                    {stage.wip_limit > 0 ? `${stage.active_count}/${stage.wip_limit}` : stage.active_count}
                  </span>
                </div>
                <button
                  type="button"
                  className="icon-btn"
                  title={`${stage.label} にカードを追加`}
                  onClick={() => onOpenCreate(stage.id)}
                >
                  <Plus size={14} />
                </button>
              </header>

              <div className="stage-cards">
                {laneCards.length === 0 ? (
                  <div className={`empty-lane ${isDropStage ? "is-drop-ready" : ""}`}>
                    {isDropStage ? "ここにドロップ" : "カードなし"}
                  </div>
                ) : (
                  laneCards.map((card) => {
                    const blocks = resolveCardBlocks(card);
                    const firstBlock = blocks[0];
                    const firstLabel =
                      (firstBlock ? registry.get(firstBlock.type)?.label ?? firstBlock.type : null) ??
                      registry.get(card.card_type)?.label ??
                      card.card_type;
                    const typeBadgeText = blocks.length > 1 ? `${firstLabel} +${blocks.length - 1}` : firstLabel;
                    const isDraggingThis = activeDrag?.card.id === card.id;
                    const showDropBefore =
                      isDropStage && activeDrag?.dropTarget?.beforeCardId === card.id;

                    const canLeft = Boolean(
                      prevStage && !card.archived && canTransition(stage.id, prevStage.id),
                    );
                    const canRight = Boolean(
                      nextStage && !card.archived && canTransition(stage.id, nextStage.id),
                    );

                    return (
                      <div key={card.id} className="card-slot-wrap">
                        {showDropBefore && <div className="drop-indicator" />}
                        <article
                          data-card-id={card.id}
                          data-archived={card.archived ? "true" : "false"}
                          className={`board-card ${card.archived ? "is-archived" : ""} ${isDraggingThis ? "is-drag-source" : ""}`}
                          onPointerDown={(e) => handleCardPointerDown(e, card)}
                          onClick={() => {
                            if (suppressClickCardIdRef.current === card.id) return;
                            onOpenCard(card.key);
                          }}
                          role="button"
                          tabIndex={0}
                          onKeyDown={(e) => {
                            if (e.key === "Enter" || e.key === " ") {
                              e.preventDefault();
                              onOpenCard(card.key);
                            }
                          }}
                        >
                          <div className="card-top-row">
                            <span className="card-key-wrap">
                              {!card.archived && <GripVertical size={12} className="drag-grip" />}
                              <span className="card-key mono">{card.key}</span>
                            </span>
                            <span className="card-type-badge">{typeBadgeText}</span>
                          </div>

                          <h3 className="card-title">{card.title}</h3>

                          {blocks.length > 0 && (
                            <div className={blocks.length > 1 ? "multi-preview-stack" : undefined}>
                              {blocks.slice(0, 3).map((block) => {
                                const BlockPreview = registry.get(block.type)?.BoardPreview;
                                if (!BlockPreview) return null;
                                return (
                                  <BlockPreview
                                    key={block.id}
                                    card={card}
                                    payload={block.payload}
                                    stage={stage}
                                    uiConfig={config.ui}
                                  />
                                );
                              })}
                            </div>
                          )}

                          {!card.archived && (
                            <div className="card-controls" onClick={(e) => e.stopPropagation()}>
                              <button
                                type="button"
                                className="move-btn"
                                disabled={!canLeft}
                                title={prevStage ? `← ${prevStage.label} へ移動` : "前のステージなし"}
                                onClick={() => prevStage && onMoveCard(card.id, { targetStageId: prevStage.id })}
                              >
                                <ArrowLeft size={12} />
                              </button>

                              <div className="stage-picker-wrap">
                                <button
                                  type="button"
                                  className="stage-pill-btn"
                                  onClick={() =>
                                    setOpenPickerCardId((cur) => (cur === card.id ? null : card.id))
                                  }
                                >
                                  <span className="stage-dot-sm" style={{ background: stage.color }} />
                                  <span className="stage-pill-label">{stage.label}</span>
                                  <ChevronDown size={11} />
                                </button>

                                {openPickerCardId === card.id && (
                                  <div className="stage-popover" role="menu">
                                    {stages.map((s) => {
                                      const isCurrent = s.id === stage.id;
                                      const allowed = isCurrent || canTransition(stage.id, s.id);
                                      return (
                                        <button
                                          key={s.id}
                                          type="button"
                                          role="menuitem"
                                          disabled={!allowed || isCurrent}
                                          className={`stage-popover-item ${isCurrent ? "is-current" : ""}`}
                                          onClick={() => {
                                            setOpenPickerCardId(null);
                                            onMoveCard(card.id, { targetStageId: s.id });
                                          }}
                                        >
                                          <span className="stage-dot-sm" style={{ background: s.color }} />
                                          <span>{s.label}</span>
                                          {s.wip_limit > 0 && (
                                            <span className="popover-wip">
                                              {s.active_count}/{s.wip_limit}
                                            </span>
                                          )}
                                        </button>
                                      );
                                    })}
                                  </div>
                                )}
                              </div>

                              <button
                                type="button"
                                className="move-btn"
                                disabled={!canRight}
                                title={nextStage ? `${nextStage.label} へ移動 →` : "次のステージなし"}
                                onClick={() => nextStage && onMoveCard(card.id, { targetStageId: nextStage.id })}
                              >
                                <ArrowRight size={12} />
                              </button>
                            </div>
                          )}
                        </article>
                      </div>
                    );
                  })
                )}
                {isDropStage && laneCards.length > 0 && activeDrag?.dropTarget?.beforeCardId === null && (
                  <div className="drop-indicator" />
                )}
              </div>
            </section>
          );
        })}
      </div>

      {/* Smooth floating drag ghost following pointer at 60fps */}
      {activeDrag && (
        <div
          className="drag-ghost"
          style={{
            width: activeDrag.width,
            transform: `translate3d(${activeDrag.x}px, ${activeDrag.y}px, 0) rotate(1.5deg)`,
          }}
        >
          <div className="card-top-row">
            <span className="card-key mono">{activeDrag.card.key}</span>
            <span className="card-type-badge">
              {registry.get(activeDrag.card.card_type)?.label ?? activeDrag.card.card_type}
            </span>
          </div>
          <h3 className="card-title">{activeDrag.card.title}</h3>
        </div>
      )}
      </main>

      {/* Bottom smooth horizontal navigator dock (visible whenever board overflows horizontally) */}
      {scrollState.max > 4 && (
        <div className="board-scroll-dock" role="region" aria-label="ボード横移動バー">
          <button
            type="button"
            className="dock-arrow-btn"
            disabled={scrollState.left <= 2}
            title="左へスクロール"
            onClick={() => scrollBoardBy(-340)}
          >
            <ArrowLeft size={16} />
          </button>

          <input
            type="range"
            className="dock-slider"
            min={0}
            max={Math.round(scrollState.max)}
            value={Math.round(scrollState.left)}
            aria-label="ボードの横位置"
            onChange={(e) => {
              const el = boardCanvasRef.current;
              if (el) el.scrollLeft = Number(e.target.value);
            }}
          />

          <button
            type="button"
            className="dock-arrow-btn"
            disabled={scrollState.left >= scrollState.max - 2}
            title="右へスクロール"
            onClick={() => scrollBoardBy(340)}
          >
            <ArrowRight size={16} />
          </button>

          <div className="dock-stage-jumps" role="group" aria-label="ステージへ移動">
            {stages.map((s) => (
              <button
                key={s.id}
                type="button"
                className="dock-stage-chip"
                onClick={() => scrollToStage(s.id)}
              >
                <span className="stage-dot-sm" style={{ background: s.color }} />
                <span>{s.label}</span>
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
