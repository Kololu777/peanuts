/**
 * MarkdownPlugin — disposable card plugin (delete this file + MarkdownPlugin.css to remove).
 *
 * - Live rendered Markdown with an Edit / Preview toggle (Ctrl/⌘ + Enter switches)
 * - Checklist with a progress bar
 * - Colour-coded tags (stable colour per tag name)
 *
 * The Markdown renderer below is a small, dependency-free subset that builds React
 * elements directly. It never touches `dangerouslySetInnerHTML`, and only `http(s)`
 * URLs ever become links.
 */
import { useId, useState } from "react";
import type { KeyboardEvent, ReactNode } from "react";
import { Check, Copy, Eye, ListChecks, Pencil, Plus, Tag, Trash2, X } from "lucide-react";
import type { CardDetailProps, CardPlugin, CardPreviewProps } from "../registry";
import "./MarkdownPlugin.css";

/* ── Payload ──────────────────────────────────────────────────────────────── */

interface ChecklistItem {
  id: string;
  text: string;
  done: boolean;
}

interface MarkdownPayload {
  body?: string;
  checklist?: ChecklistItem[];
  tags?: string[];
}

function readBody(payload: MarkdownPayload): string {
  return typeof payload.body === "string" ? payload.body : "";
}

function readChecklist(payload: MarkdownPayload): ChecklistItem[] {
  if (!Array.isArray(payload.checklist)) return [];
  return payload.checklist.filter(
    (item): item is ChecklistItem =>
      Boolean(item) && typeof item.id === "string" && typeof item.text === "string" && typeof item.done === "boolean",
  );
}

function readTags(payload: MarkdownPayload): string[] {
  if (!Array.isArray(payload.tags)) return [];
  return payload.tags.filter((t): t is string => typeof t === "string" && t.trim().length > 0);
}

function newId(prefix: string): string {
  return `${prefix}_${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
}

const TAG_TONE_COUNT = 8;

/** Stable tone index per tag name so the same tag has the same colour on every card. */
function tagTone(tag: string): number {
  let hash = 0;
  for (const ch of tag.toLowerCase()) {
    hash = (hash * 31 + (ch.codePointAt(0) ?? 0)) >>> 0;
  }
  return hash % TAG_TONE_COUNT;
}

/* ── Markdown: block parser ───────────────────────────────────────────────── */

interface ListItem {
  /** `null` for a normal item, otherwise the state of a `[ ]` / `[x]` task item. */
  task: boolean | null;
  blocks: Block[];
}

type Block =
  | { kind: "heading"; level: number; text: string }
  | { kind: "paragraph"; text: string }
  | { kind: "code"; lang: string; code: string }
  | { kind: "quote"; blocks: Block[] }
  | { kind: "list"; ordered: boolean; start: number; items: ListItem[] }
  | { kind: "rule" };

const MAX_NESTING = 8;
const FENCE_RE = /^ {0,3}(`{3,}|~{3,})(.*)$/;
const HEADING_RE = /^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$/;
const RULE_RE = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/;
const QUOTE_RE = /^ {0,3}>[ \t]?(.*)$/;
const LIST_RE = /^([ \t]*)([-*+]|\d{1,9}[.)])[ \t]+(.*)$/;
const TASK_RE = /^\[([ xX])\][ \t]+(.*)$/;

function isBlank(line: string): boolean {
  return line.trim().length === 0;
}

function leadingSpaces(line: string): number {
  let n = 0;
  while (n < line.length && (line[n] === " " || line[n] === "\t")) n += 1;
  return n;
}

function startsBlock(line: string): boolean {
  return FENCE_RE.test(line) || HEADING_RE.test(line) || RULE_RE.test(line) || QUOTE_RE.test(line) || LIST_RE.test(line);
}

function parseBlocks(source: string, depth = 0): Block[] {
  if (depth > MAX_NESTING) {
    return source.trim() ? [{ kind: "paragraph", text: source.trim() }] : [];
  }

  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  const blocks: Block[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i] ?? "";

    if (isBlank(line)) {
      i += 1;
      continue;
    }

    // Fenced code block
    const fence = FENCE_RE.exec(line);
    if (fence) {
      const marker = fence[1] ?? "```";
      const lang = (fence[2] ?? "").trim().split(/\s+/)[0] ?? "";
      const closeRe = new RegExp(`^ {0,3}${marker[0] === "~" ? "~" : "`"}{${marker.length},}[ \\t]*$`);
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !closeRe.test(lines[i] ?? "")) {
        codeLines.push(lines[i] ?? "");
        i += 1;
      }
      i += 1; // closing fence (or end of input)
      blocks.push({ kind: "code", lang, code: codeLines.join("\n") });
      continue;
    }

    const heading = HEADING_RE.exec(line);
    if (heading) {
      blocks.push({ kind: "heading", level: (heading[1] ?? "#").length, text: heading[2] ?? "" });
      i += 1;
      continue;
    }

    if (RULE_RE.test(line)) {
      blocks.push({ kind: "rule" });
      i += 1;
      continue;
    }

    if (QUOTE_RE.test(line)) {
      const quoted: string[] = [];
      while (i < lines.length) {
        const m = QUOTE_RE.exec(lines[i] ?? "");
        if (!m) break;
        quoted.push(m[1] ?? "");
        i += 1;
      }
      blocks.push({ kind: "quote", blocks: parseBlocks(quoted.join("\n"), depth + 1) });
      continue;
    }

    const listStart = LIST_RE.exec(line);
    if (listStart) {
      const baseIndent = (listStart[1] ?? "").length;
      const ordered = /\d/.test(listStart[2] ?? "");
      const start = ordered ? Number.parseInt(listStart[2] ?? "1", 10) : 1;
      const items: ListItem[] = [];

      while (i < lines.length) {
        const m = LIST_RE.exec(lines[i] ?? "");
        if (!m || (m[1] ?? "").length > baseIndent + 1 || /\d/.test(m[2] ?? "") !== ordered) break;
        if (RULE_RE.test(lines[i] ?? "")) break;

        const contentOffset = (m[1] ?? "").length + (m[2] ?? "").length + 1;
        const itemLines: string[] = [m[3] ?? ""];
        i += 1;

        while (i < lines.length) {
          const next = lines[i] ?? "";
          if (isBlank(next)) {
            // A blank line stays inside the item only when indented content follows it.
            let j = i + 1;
            while (j < lines.length && isBlank(lines[j] ?? "")) j += 1;
            if (j < lines.length && leadingSpaces(lines[j] ?? "") >= baseIndent + 2) {
              itemLines.push("");
              i += 1;
              continue;
            }
            break;
          }
          const indent = leadingSpaces(next);
          if (indent >= baseIndent + 2) {
            itemLines.push(next.slice(Math.min(indent, contentOffset)));
            i += 1;
            continue;
          }
          if (startsBlock(next)) break;
          itemLines.push(next.trim()); // lazy paragraph continuation
          i += 1;
        }

        let task: boolean | null = null;
        const taskMatch = TASK_RE.exec(itemLines[0] ?? "");
        if (taskMatch) {
          task = (taskMatch[1] ?? " ") !== " ";
          itemLines[0] = taskMatch[2] ?? "";
        }
        items.push({ task, blocks: parseBlocks(itemLines.join("\n"), depth + 1) });

        // Blank lines between sibling items keep the list going.
        let k = i;
        while (k < lines.length && isBlank(lines[k] ?? "")) k += 1;
        const sibling = k < lines.length ? LIST_RE.exec(lines[k] ?? "") : null;
        if (k > i && sibling && (sibling[1] ?? "").length <= baseIndent + 1 && /\d/.test(sibling[2] ?? "") === ordered) {
          i = k;
        }
      }

      if (items.length > 0) {
        blocks.push({ kind: "list", ordered, start: Number.isFinite(start) ? start : 1, items });
        continue;
      }
    }

    // Paragraph: always consumes at least one line, so the loop is guaranteed to advance.
    const para: string[] = [line.trim()];
    i += 1;
    while (i < lines.length && !isBlank(lines[i] ?? "") && !startsBlock(lines[i] ?? "")) {
      para.push((lines[i] ?? "").trim());
      i += 1;
    }
    blocks.push({ kind: "paragraph", text: para.join("\n") });
  }

  return blocks;
}

/* ── Markdown: inline renderer ────────────────────────────────────────────── */

const INLINE_RE = new RegExp(
  [
    String.raw`\\(?<esc>[\\\`*_{}\[\]()#+\-.!~>|])`,
    String.raw`\`(?<code>[^\`\n]+)\``,
    String.raw`\*\*(?=\S)(?<bold>[\s\S]+?)\*\*`,
    String.raw`(?<![A-Za-z0-9_])__(?=\S)(?<bold2>[\s\S]+?)__(?![A-Za-z0-9_])`,
    String.raw`~~(?=\S)(?<strike>[\s\S]+?)~~`,
    String.raw`\*(?=\S)(?<em>[^*\n]+?)\*`,
    String.raw`(?<![A-Za-z0-9_])_(?=\S)(?<em2>[^_\n]+?)_(?![A-Za-z0-9_])`,
    String.raw`\[(?<label>[^\]\n]+)\]\((?<href>[^)\s]+)\)`,
    String.raw`(?<auto>https?:\/\/[A-Za-z0-9\-._~:/?#@!$&'*+,;=%]+)`,
  ].join("|"),
  "g",
);

/** Only absolute http(s) URLs are ever rendered as links. */
function safeHref(raw: string): string | null {
  try {
    const url = new URL(raw);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : null;
  } catch {
    return null;
  }
}

function ExternalAnchor({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a className="mdp-link" href={href} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  );
}

function renderInline(text: string, keyBase: string, depth = 0): ReactNode[] {
  if (depth > MAX_NESTING) return [text];

  const out: ReactNode[] = [];
  let cursor = 0;
  let n = 0;

  for (const match of text.matchAll(INLINE_RE)) {
    const index = match.index ?? 0;
    const whole = match[0];
    const g = match.groups ?? {};
    const key = `${keyBase}.${n}`;
    n += 1;

    if (index > cursor) out.push(text.slice(cursor, index));
    cursor = index + whole.length;

    if (g.esc !== undefined) {
      out.push(g.esc);
    } else if (g.code !== undefined) {
      out.push(
        <code key={key} className="mdp-code-inline">
          {g.code}
        </code>,
      );
    } else if (g.bold !== undefined || g.bold2 !== undefined) {
      out.push(<strong key={key}>{renderInline(g.bold ?? g.bold2 ?? "", key, depth + 1)}</strong>);
    } else if (g.strike !== undefined) {
      out.push(<del key={key}>{renderInline(g.strike, key, depth + 1)}</del>);
    } else if (g.em !== undefined || g.em2 !== undefined) {
      out.push(<em key={key}>{renderInline(g.em ?? g.em2 ?? "", key, depth + 1)}</em>);
    } else if (g.label !== undefined && g.href !== undefined) {
      const href = safeHref(g.href);
      if (href) {
        out.push(
          <ExternalAnchor key={key} href={href}>
            {renderInline(g.label, key, depth + 1)}
          </ExternalAnchor>,
        );
      } else {
        out.push(whole); // non-http(s) targets stay as inert text
      }
    } else if (g.auto !== undefined) {
      const trailing = /[.,;:!?'*]+$/.exec(g.auto)?.[0] ?? "";
      const rawUrl = trailing ? g.auto.slice(0, -trailing.length) : g.auto;
      const href = safeHref(rawUrl);
      if (href) {
        out.push(
          <ExternalAnchor key={key} href={href}>
            {rawUrl}
          </ExternalAnchor>,
        );
        if (trailing) out.push(trailing);
      } else {
        out.push(whole);
      }
    } else {
      out.push(whole);
    }
  }

  if (cursor < text.length) out.push(text.slice(cursor));
  return out;
}

/** Strip Markdown syntax down to readable plain text (used for the board snippet). */
function toPlainText(line: string): string {
  return line
    .replace(/^\s{0,3}(?:#{1,6}\s+|>\s?|[-*+]\s+(?:\[[ xX]\]\s+)?|\d{1,9}[.)]\s+)/, "")
    .replace(/\[([^\]\n]+)\]\([^)\s]+\)/g, "$1")
    .replace(/(\*\*|__|~~|`)/g, "")
    .replace(/(^|\s)[*_](\S[^*_\n]*?)[*_](?=\s|$)/g, "$1$2")
    .trim();
}

/* ── Markdown: block renderer ─────────────────────────────────────────────── */

type HeadingTag = "h2" | "h3" | "h4" | "h5" | "h6";

function CodeBlock({ lang, code }: { lang: string; code: string }) {
  const [copied, setCopied] = useState(false);

  const copy = () => {
    void navigator.clipboard
      ?.writeText(code)
      .then(() => {
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1400);
      })
      .catch(() => setCopied(false));
  };

  return (
    <div className="mdp-codeblock">
      <div className="mdp-codeblock-bar">
        <span className="mdp-codeblock-lang">{lang || "text"}</span>
        <button type="button" className="mdp-codeblock-copy" onClick={copy} aria-label="コードをコピー">
          {copied ? <Check size={12} /> : <Copy size={12} />}
          {copied ? "コピー済み" : "コピー"}
        </button>
      </div>
      <pre className="mdp-pre">
        <code>{code}</code>
      </pre>
    </div>
  );
}

function renderBlocks(blocks: Block[], keyBase: string): ReactNode[] {
  return blocks.map((block, idx) => {
    const key = `${keyBase}.${idx}`;
    switch (block.kind) {
      case "heading": {
        const level = Math.min(Math.max(block.level, 1), 6);
        const HeadingEl = `h${Math.min(level + 1, 6)}` as HeadingTag;
        return (
          <HeadingEl key={key} className={`mdp-h mdp-h${level}`}>
            {renderInline(block.text, key)}
          </HeadingEl>
        );
      }
      case "paragraph":
        return (
          <p key={key} className="mdp-p">
            {renderInline(block.text, key)}
          </p>
        );
      case "code":
        return <CodeBlock key={key} lang={block.lang} code={block.code} />;
      case "quote":
        return (
          <blockquote key={key} className="mdp-quote">
            {renderBlocks(block.blocks, key)}
          </blockquote>
        );
      case "rule":
        return <hr key={key} className="mdp-hr" />;
      case "list": {
        const hasTasks = block.items.some((item) => item.task !== null);
        const items = block.items.map((item, itemIdx) => {
          const itemKey = `${key}.${itemIdx}`;
          if (item.task === null) {
            return (
              <li key={itemKey} className="mdp-li">
                {renderBlocks(item.blocks, itemKey)}
              </li>
            );
          }
          return (
            <li key={itemKey} className={`mdp-li mdp-li-task ${item.task ? "is-done" : ""}`}>
              <span className="mdp-task-box" role="img" aria-label={item.task ? "完了" : "未完了"}>
                {item.task && <Check size={10} strokeWidth={3} />}
              </span>
              <div className="mdp-task-body">{renderBlocks(item.blocks, itemKey)}</div>
            </li>
          );
        });
        const className = `mdp-list ${hasTasks ? "mdp-list-tasks" : ""}`;
        return block.ordered ? (
          <ol key={key} className={className} start={block.start}>
            {items}
          </ol>
        ) : (
          <ul key={key} className={className}>
            {items}
          </ul>
        );
      }
    }
  });
}

function MarkdownView({ source }: { source: string }) {
  return <div className="mdp-md">{renderBlocks(parseBlocks(source), "b")}</div>;
}

/* ── Board preview ────────────────────────────────────────────────────────── */

function MarkdownPreview({ payload }: CardPreviewProps<MarkdownPayload>) {
  const checklist = readChecklist(payload);
  const tags = readTags(payload);
  const doneCount = checklist.filter((c) => c.done).length;
  const allDone = checklist.length > 0 && doneCount === checklist.length;
  const firstLine =
    readBody(payload)
      .split("\n")
      .map(toPlainText)
      .find((l) => l.length > 0 && !/^(`{3,}|~{3,})/.test(l)) ?? "";
  const snippet = firstLine.slice(0, 80);
  const shownTags = tags.slice(0, 3);

  if (!snippet && checklist.length === 0 && tags.length === 0) return null;

  return (
    <div className="mdp-preview">
      {snippet && <p className="mdp-preview-snippet">{snippet}</p>}
      {(checklist.length > 0 || tags.length > 0) && (
        <div className="mdp-preview-meta">
          {checklist.length > 0 && (
            <span className={`mdp-preview-progress ${allDone ? "is-complete" : ""}`}>
              <span className="mdp-preview-track" aria-hidden="true">
                <span
                  className="mdp-preview-fill"
                  style={{ width: `${Math.round((doneCount / checklist.length) * 100)}%` }}
                />
              </span>
              <span className="mdp-preview-count">
                {doneCount}/{checklist.length}
              </span>
            </span>
          )}
          {shownTags.map((tag) => (
            <span key={tag} className={`mdp-tag mdp-tag-sm mdp-tone-${tagTone(tag)}`}>
              <span className="mdp-tag-dot" aria-hidden="true" />
              {tag}
            </span>
          ))}
          {tags.length > shownTags.length && (
            <span className="mdp-preview-more">+{tags.length - shownTags.length}</span>
          )}
        </div>
      )}
    </div>
  );
}

/* ── Detail view ──────────────────────────────────────────────────────────── */

type BodyMode = "edit" | "preview";

function MarkdownDetail({ card, payload, updatePayload }: CardDetailProps<MarkdownPayload>) {
  const body = readBody(payload);
  const checklist = readChecklist(payload);
  const tags = readTags(payload);
  const bodyId = useId();

  // The mode is remembered per card: J/K navigation reuses this component instance.
  const [modeState, setModeState] = useState<{ cardId: string; mode: BodyMode } | null>(null);
  const mode: BodyMode =
    modeState && modeState.cardId === card.id ? modeState.mode : body.trim() ? "preview" : "edit";
  const setMode = (next: BodyMode) => setModeState({ cardId: card.id, mode: next });

  const [newTask, setNewTask] = useState("");
  const [newTag, setNewTag] = useState("");

  const doneCount = checklist.filter((c) => c.done).length;
  const percent = checklist.length > 0 ? Math.round((doneCount / checklist.length) * 100) : 0;
  const allDone = checklist.length > 0 && doneCount === checklist.length;
  const lineCount = body ? body.split("\n").length : 0;

  const addChecklist = () => {
    const text = newTask.trim();
    if (!text) return;
    const item: ChecklistItem = { id: newId("chk"), text, done: false };
    updatePayload((prev) => ({ ...prev, checklist: [...readChecklist(prev), item] }));
    setNewTask("");
  };

  const toggleItem = (id: string) => {
    updatePayload((prev) => ({
      ...prev,
      checklist: readChecklist(prev).map((c) => (c.id === id ? { ...c, done: !c.done } : c)),
    }));
  };

  const removeItem = (id: string) => {
    updatePayload((prev) => ({ ...prev, checklist: readChecklist(prev).filter((c) => c.id !== id) }));
  };

  const addTag = () => {
    const tag = newTag.trim().replace(/^#+/, "");
    setNewTag("");
    if (!tag) return;
    updatePayload((prev) => {
      const current = readTags(prev);
      return current.includes(tag) ? prev : { ...prev, tags: [...current, tag] };
    });
  };

  const removeTag = (tag: string) => {
    updatePayload((prev) => ({ ...prev, tags: readTags(prev).filter((t) => t !== tag) }));
  };

  const onEnter = (action: () => void) => (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter" && !e.nativeEvent.isComposing) {
      e.preventDefault();
      action();
    }
  };

  return (
    <div className="detail-plugin-stack mdp-root">
      {/* Body: Edit / Preview */}
      <section className="detail-section">
        <div className="mdp-section-head">
          <label className="section-label" htmlFor={bodyId}>
            説明・メモ
          </label>
          <div className="mdp-toggle" role="group" aria-label="表示モード">
            <button
              type="button"
              aria-pressed={mode === "edit"}
              className={`mdp-toggle-btn ${mode === "edit" ? "is-active" : ""}`}
              onClick={() => setMode("edit")}
            >
              <Pencil size={12} /> 編集
            </button>
            <button
              type="button"
              aria-pressed={mode === "preview"}
              className={`mdp-toggle-btn ${mode === "preview" ? "is-active" : ""}`}
              onClick={() => setMode("preview")}
            >
              <Eye size={12} /> プレビュー
            </button>
          </div>
        </div>

        <div className={`mdp-body mdp-body-${mode}`}>
          {mode === "edit" ? (
            <textarea
              id={bodyId}
              className="mdp-editor"
              rows={Math.min(Math.max(lineCount + 2, 9), 30)}
              spellCheck={false}
              placeholder={"# 見出し\n\n設計メモ、仕様、手順などを **Markdown** で記入...\n\n- 箇条書き\n- `inline code`"}
              value={body}
              onChange={(e) => {
                const val = e.target.value;
                updatePayload((prev) => ({ ...prev, body: val }));
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
                  e.preventDefault();
                  setMode("preview");
                }
              }}
            />
          ) : body.trim() ? (
            <div className="mdp-rendered" onDoubleClick={() => setMode("edit")} title="ダブルクリックで編集">
              <MarkdownView source={body} />
            </div>
          ) : (
            <button type="button" className="mdp-empty" onClick={() => setMode("edit")}>
              <Pencil size={14} />
              <span>まだメモがありません。クリックして書き始める</span>
            </button>
          )}
          <div className="mdp-body-foot">
            <span>
              {mode === "edit" ? "Markdown 対応 · Ctrl/⌘ + Enter でプレビュー" : "ダブルクリックで編集"}
            </span>
            <span className="mdp-body-stats">
              {lineCount} 行 · {body.length} 文字
            </span>
          </div>
        </div>
      </section>

      {/* Checklist */}
      <section className="detail-section">
        <div className="mdp-section-head">
          <div className="section-label">
            <ListChecks size={13} /> チェックリスト
          </div>
          {checklist.length > 0 && (
            <span className={`mdp-progress-label ${allDone ? "is-complete" : ""}`}>
              {doneCount}/{checklist.length}
              <span className="mdp-progress-percent">{percent}%</span>
            </span>
          )}
        </div>

        {checklist.length > 0 && (
          <div
            className={`mdp-progress ${allDone ? "is-complete" : ""}`}
            role="progressbar"
            aria-label="チェックリストの進捗"
            aria-valuemin={0}
            aria-valuemax={checklist.length}
            aria-valuenow={doneCount}
          >
            <div className="mdp-progress-fill" style={{ width: `${percent}%` }} />
          </div>
        )}

        {checklist.length > 0 && (
          <ul className="mdp-checklist">
            {checklist.map((item) => (
              <li key={item.id} className={`mdp-check-row ${item.done ? "is-done" : ""}`}>
                <button
                  type="button"
                  role="checkbox"
                  aria-checked={item.done}
                  aria-label={item.text}
                  className="mdp-check-box"
                  onClick={() => toggleItem(item.id)}
                >
                  {item.done && <Check size={11} strokeWidth={3} />}
                </button>
                <span className="mdp-check-text" onClick={() => toggleItem(item.id)}>
                  {renderInline(item.text, item.id)}
                </span>
                <button
                  type="button"
                  className="mdp-check-remove"
                  onClick={() => removeItem(item.id)}
                  aria-label={`「${item.text}」を削除`}
                >
                  <Trash2 size={13} />
                </button>
              </li>
            ))}
          </ul>
        )}

        <div className="mdp-add-row">
          <Plus size={14} className="mdp-add-icon" aria-hidden="true" />
          <input
            type="text"
            className="mdp-add-input"
            placeholder="チェック項目を追加して Enter"
            aria-label="チェック項目を追加"
            value={newTask}
            onChange={(e) => setNewTask(e.target.value)}
            onKeyDown={onEnter(addChecklist)}
          />
          {newTask.trim() && (
            <button type="button" className="mdp-add-btn" onClick={addChecklist}>
              追加
            </button>
          )}
        </div>
      </section>

      {/* Tags */}
      <section className="detail-section">
        <div className="section-label">
          <Tag size={13} /> タグ
        </div>
        <div className="mdp-tag-row">
          {tags.map((tag) => (
            <span key={tag} className={`mdp-tag mdp-tone-${tagTone(tag)}`}>
              <span className="mdp-tag-dot" aria-hidden="true" />
              {tag}
              <button
                type="button"
                className="mdp-tag-remove"
                onClick={() => removeTag(tag)}
                aria-label={`タグ ${tag} を削除`}
              >
                <X size={11} />
              </button>
            </span>
          ))}
          <input
            type="text"
            className="mdp-tag-input"
            placeholder="+ タグを追加"
            aria-label="タグを追加"
            value={newTag}
            onChange={(e) => setNewTag(e.target.value)}
            onKeyDown={onEnter(addTag)}
            onBlur={addTag}
          />
        </div>
      </section>
    </div>
  );
}

export const MarkdownPlugin: CardPlugin<MarkdownPayload> = {
  type: "markdown",
  label: "Markdown タスク",
  description: "メモ・チェックリスト・タグ付きの標準カード",
  defaultPayload: () => ({ body: "", checklist: [], tags: [] }),
  BoardPreview: MarkdownPreview,
  DetailView: MarkdownDetail,
};
