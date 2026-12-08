import { useState } from "react";
import { Check, X } from "lucide-react";
import { buildInitialPayloadForTypes } from "../plugins/blocks";
import type { CardPluginRegistry } from "../plugins/registry";
import type { JsonObject, StageStatus } from "../types";

interface CreateCardModalProps {
  stages: StageStatus[];
  initialStageId: string;
  registry: CardPluginRegistry;
  onClose: () => void;
  onSubmit: (input: { title: string; stageId: string; cardType: string; payload: JsonObject }) => Promise<void>;
}

export function CreateCardModal({ stages, initialStageId, registry, onClose, onSubmit }: CreateCardModalProps) {
  const plugins = registry.list();
  const [title, setTitle] = useState("");
  const [stageId, setStageId] = useState(initialStageId || stages[0]?.id || "");
  const [selectedTypes, setSelectedTypes] = useState<string[]>([plugins[0]?.type ?? "markdown"]);
  const [submitting, setSubmitting] = useState(false);

  const toggleType = (type: string) => {
    setSelectedTypes((prev) => {
      if (prev.includes(type)) {
        if (prev.length === 1) return prev; // Keep at least one UI block selected
        return prev.filter((t) => t !== type);
      }
      return [...prev, type];
    });
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!title.trim() || submitting) return;
    setSubmitting(true);
    const { cardType, payload } = buildInitialPayloadForTypes(selectedTypes, registry);
    await onSubmit({ title: title.trim(), stageId, cardType, payload });
    setSubmitting(false);
    onClose();
  };

  return (
    <div className="modal-backdrop" onClick={onClose} role="dialog" aria-modal="true" aria-label="カードを作成">
      <div className="modal-card" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h3>新しいカードを作成</h3>
          <button type="button" className="icon-btn" onClick={onClose} aria-label="閉じる">
            <X size={16} />
          </button>
        </div>
        <form onSubmit={(e) => void handleSubmit(e)} className="modal-form">
          <label className="section-label" htmlFor="new-card-title">
            タイトル
          </label>
          <input
            id="new-card-title"
            type="text"
            className="text-input"
            placeholder="例: 認証ミドルウェアの設計レビュー"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            autoFocus
            required
          />

          <div className="modal-field">
            <label className="section-label" htmlFor="new-card-stage">
              ステージ
            </label>
            <select
              id="new-card-stage"
              className="select-input"
              value={stageId}
              onChange={(e) => setStageId(e.target.value)}
            >
              {stages.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.label}
                  {s.wip_limit > 0 ? ` (${s.active_count}/${s.wip_limit})` : ""}
                </option>
              ))}
            </select>
          </div>

          <div className="modal-field">
            <span className="section-label">
              カード内の UI ブロック（複数選択可・あとから追加/削除も可）
            </span>
            <div className="plugin-picker-grid" role="group" aria-label="UI ブロックを選択">
              {plugins.map((p) => {
                const active = selectedTypes.includes(p.type);
                return (
                  <button
                    key={p.type}
                    type="button"
                    className={`plugin-picker-chip ${active ? "is-selected" : ""}`}
                    aria-pressed={active}
                    onClick={() => toggleType(p.type)}
                  >
                    <span className="plugin-picker-check">{active && <Check size={12} />}</span>
                    <span className="plugin-picker-text">
                      <span className="plugin-picker-name">{p.label}</span>
                      {p.description && <span className="plugin-picker-desc">{p.description}</span>}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>

          <div className="modal-actions">
            <button type="button" className="btn-secondary" onClick={onClose}>
              キャンセル
            </button>
            <button type="submit" className="btn-primary" disabled={!title.trim() || submitting}>
              {submitting
                ? "作成中..."
                : selectedTypes.length > 1
                  ? `${selectedTypes.length}種の UI で作成`
                  : "作成する"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
