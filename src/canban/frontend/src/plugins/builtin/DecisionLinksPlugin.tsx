/**
 * DecisionLinksPlugin — disposable bonus card plugin
 * (delete this file + DecisionLinksPlugin.css to remove).
 *
 * A card for the "why" behind a piece of work:
 * - Links:     design docs / PRs / issues as bookmark cards (domain badge, open, copy)
 * - Decisions: structured records with a status (提案中 / 合意済み / 見送り) and rationale
 * - Snippets:  short copyable text (commands, branch names, API paths…)
 *
 * Register with: `registry.register(DecisionLinksPlugin)`.
 */
import { useEffect, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import {
  Check,
  CircleCheck,
  CircleDashed,
  CircleDot,
  CircleSlash,
  Copy,
  ExternalLink,
  FileText,
  FolderGit2,
  GitPullRequest,
  Link2,
  PenTool,
  Plus,
  Scale,
  SquareTerminal,
  Trash2,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import type { CardDetailProps, CardPlugin, CardPreviewProps } from "../registry";
import "./DecisionLinksPlugin.css";

/* ── Payload ──────────────────────────────────────────────────────────────── */

type DecisionStatus = "proposed" | "agreed" | "rejected";

interface LinkItem {
  id: string;
  url: string;
  title: string;
}

interface DecisionItem {
  id: string;
  title: string;
  status: DecisionStatus;
  rationale: string;
  /** Local date (YYYY-MM-DD) of the last status change. */
  updatedAt: string;
}

interface SnippetItem {
  id: string;
  label: string;
  text: string;
}

interface DecisionLinksPayload {
  links?: LinkItem[];
  decisions?: DecisionItem[];
  snippets?: SnippetItem[];
}

const STATUS_ORDER: DecisionStatus[] = ["proposed", "agreed", "rejected"];

const STATUS_META: Record<DecisionStatus, { label: string; Icon: LucideIcon }> = {
  proposed: { label: "提案中", Icon: CircleDashed },
  agreed: { label: "合意済み", Icon: CircleCheck },
  rejected: { label: "見送り", Icon: CircleSlash },
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isStatus(value: unknown): value is DecisionStatus {
  return value === "proposed" || value === "agreed" || value === "rejected";
}

function readLinks(payload: DecisionLinksPayload): LinkItem[] {
  const raw: unknown = payload.links;
  if (!Array.isArray(raw)) return [];
  const out: LinkItem[] = [];
  for (const item of raw as unknown[]) {
    if (isRecord(item) && typeof item.id === "string" && typeof item.url === "string") {
      out.push({ id: item.id, url: item.url, title: typeof item.title === "string" ? item.title : "" });
    }
  }
  return out;
}

function readDecisions(payload: DecisionLinksPayload): DecisionItem[] {
  const raw: unknown = payload.decisions;
  if (!Array.isArray(raw)) return [];
  const out: DecisionItem[] = [];
  for (const item of raw as unknown[]) {
    if (isRecord(item) && typeof item.id === "string" && typeof item.title === "string") {
      out.push({
        id: item.id,
        title: item.title,
        status: isStatus(item.status) ? item.status : "proposed",
        rationale: typeof item.rationale === "string" ? item.rationale : "",
        updatedAt: typeof item.updatedAt === "string" ? item.updatedAt : "",
      });
    }
  }
  return out;
}

function readSnippets(payload: DecisionLinksPayload): SnippetItem[] {
  const raw: unknown = payload.snippets;
  if (!Array.isArray(raw)) return [];
  const out: SnippetItem[] = [];
  for (const item of raw as unknown[]) {
    if (isRecord(item) && typeof item.id === "string" && typeof item.text === "string") {
      out.push({ id: item.id, text: item.text, label: typeof item.label === "string" ? item.label : "" });
    }
  }
  return out;
}

function newId(prefix: string): string {
  return `${prefix}_${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
}

function todayLocal(): string {
  const d = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

/* ── URL helpers ──────────────────────────────────────────────────────────── */

/** Parse user input into an absolute http(s) URL, or `null` when it is not one. */
function parseHttpUrl(input: string): URL | null {
  const trimmed = input.trim();
  if (!trimmed || /\s/.test(trimmed)) return null;
  const candidate = /^[a-z][a-z0-9+.-]*:/i.test(trimmed) ? trimmed : `https://${trimmed}`;
  try {
    const url = new URL(candidate);
    if (url.protocol !== "https:" && url.protocol !== "http:") return null;
    if (!url.hostname.includes(".") && url.hostname !== "localhost") return null;
    return url;
  } catch {
    return null;
  }
}

type LinkKind = "pr" | "issue" | "repo" | "design" | "doc" | "link";

interface LinkInfo {
  kind: LinkKind;
  kindLabel: string;
  domain: string;
  path: string;
  suggestedTitle: string;
  Icon: LucideIcon;
}

const KIND_ICON: Record<LinkKind, LucideIcon> = {
  pr: GitPullRequest,
  issue: CircleDot,
  repo: FolderGit2,
  design: PenTool,
  doc: FileText,
  link: Link2,
};

function safeDecode(text: string): string {
  try {
    return decodeURIComponent(text);
  } catch {
    return text;
  }
}

function describeLink(url: URL): LinkInfo {
  const domain = url.hostname.replace(/^www\./, "");
  const segments = url.pathname.split("/").filter(Boolean).map(safeDecode);
  const path = segments.length > 0 ? `/${segments.join("/")}` : "";
  const fallbackTitle = segments.length > 0 ? `${domain}/${segments.slice(-2).join("/")}` : domain;
  const make = (kind: LinkKind, kindLabel: string, suggestedTitle = fallbackTitle): LinkInfo => ({
    kind,
    kindLabel,
    domain,
    path,
    suggestedTitle,
    Icon: KIND_ICON[kind],
  });

  const isForge = /(^|\.)(github\.com|gitlab\.com|bitbucket\.org)$/.test(domain) || /^(git|gitlab|ghe)\./.test(domain);
  if (isForge) {
    const repo = segments.slice(0, 2).join("/");
    const pr = /\/(?:pull|pulls|merge_requests|pull-requests)\/(\d+)/.exec(url.pathname);
    if (pr) return make("pr", `PR #${pr[1] ?? ""}`, `${repo} #${pr[1] ?? ""}`);
    const issue = /\/issues\/(\d+)/.exec(url.pathname);
    if (issue) return make("issue", `Issue #${issue[1] ?? ""}`, `${repo} #${issue[1] ?? ""}`);
    if (segments.length >= 2) return make("repo", "Repo", repo);
  }
  if (/(^|\.)(figma\.com|excalidraw\.com|miro\.com|whimsical\.com)$/.test(domain)) return make("design", "Design");
  if (
    /(^|\.)(notion\.so|notion\.site|docs\.google\.com|hackmd\.io|scrapbox\.io|cosense\.dev|zenn\.dev|qiita\.com)$/.test(
      domain,
    ) ||
    /(^|\.)atlassian\.net$/.test(domain) ||
    /\.(md|pdf|txt)$/i.test(url.pathname)
  ) {
    return make("doc", "Doc");
  }
  return make("link", "Link");
}

/* ── Shared bits ──────────────────────────────────────────────────────────── */

/** Clipboard helper: remembers which id was copied last for ~1.4s of feedback. */
function useCopyFeedback(): [string | null, (id: string, text: string) => void] {
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const timer = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (timer.current !== null) window.clearTimeout(timer.current);
    },
    [],
  );

  const copy = (id: string, text: string) => {
    void navigator.clipboard
      ?.writeText(text)
      .then(() => {
        setCopiedId(id);
        if (timer.current !== null) window.clearTimeout(timer.current);
        timer.current = window.setTimeout(() => setCopiedId(null), 1400);
      })
      .catch(() => setCopiedId(null));
  };

  return [copiedId, copy];
}

function onEnter(action: () => void) {
  return (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter" && !e.nativeEvent.isComposing) {
      e.preventDefault();
      action();
    }
  };
}

function countByStatus(decisions: DecisionItem[]): Record<DecisionStatus, number> {
  const counts: Record<DecisionStatus, number> = { proposed: 0, agreed: 0, rejected: 0 };
  for (const d of decisions) counts[d.status] += 1;
  return counts;
}

/* ── Board preview ────────────────────────────────────────────────────────── */

function DecisionLinksPreview({ payload }: CardPreviewProps<DecisionLinksPayload>) {
  const links = readLinks(payload);
  const decisions = readDecisions(payload);
  const snippets = readSnippets(payload);
  if (links.length === 0 && decisions.length === 0 && snippets.length === 0) return null;

  const counts = countByStatus(decisions);
  const open = decisions.find((d) => d.status === "proposed");

  return (
    <div className="dlp-preview">
      {open && (
        <p className="dlp-preview-open">
          <CircleDashed size={11} /> <span>{open.title}</span>
        </p>
      )}
      <div className="dlp-preview-meta">
        {STATUS_ORDER.filter((s) => counts[s] > 0).map((s) => {
          const { Icon, label } = STATUS_META[s];
          return (
            <span key={s} className={`dlp-chip dlp-status-${s}`} title={`${label}: ${counts[s]}`}>
              <Icon size={11} /> {counts[s]}
            </span>
          );
        })}
        {links.length > 0 && (
          <span className="dlp-chip" title={`リンク: ${links.length}`}>
            <Link2 size={11} /> {links.length}
          </span>
        )}
        {snippets.length > 0 && (
          <span className="dlp-chip" title={`スニペット: ${snippets.length}`}>
            <SquareTerminal size={11} /> {snippets.length}
          </span>
        )}
      </div>
    </div>
  );
}

/* ── Detail view ──────────────────────────────────────────────────────────── */

function DecisionLinksDetail({ payload, updatePayload }: CardDetailProps<DecisionLinksPayload>) {
  const links = readLinks(payload);
  const decisions = readDecisions(payload);
  const snippets = readSnippets(payload);
  const counts = countByStatus(decisions);

  const [newUrl, setNewUrl] = useState("");
  const [urlError, setUrlError] = useState<string | null>(null);
  const [newDecision, setNewDecision] = useState("");
  const [copiedId, copy] = useCopyFeedback();

  /* Links */
  const addLink = () => {
    if (!newUrl.trim()) return;
    const url = parseHttpUrl(newUrl);
    if (!url) {
      setUrlError("http(s):// で始まる有効な URL を入力してください");
      return;
    }
    const href = url.href;
    if (links.some((l) => l.url === href)) {
      setUrlError("このリンクは追加済みです");
      return;
    }
    const item: LinkItem = { id: newId("lnk"), url: href, title: describeLink(url).suggestedTitle };
    updatePayload((prev) => ({ ...prev, links: [...readLinks(prev), item] }));
    setNewUrl("");
    setUrlError(null);
  };

  const patchLink = (id: string, patch: Partial<LinkItem>) => {
    updatePayload((prev) => ({
      ...prev,
      links: readLinks(prev).map((l) => (l.id === id ? { ...l, ...patch } : l)),
    }));
  };

  const removeLink = (id: string) => {
    updatePayload((prev) => ({ ...prev, links: readLinks(prev).filter((l) => l.id !== id) }));
  };

  /* Decisions */
  const addDecision = () => {
    const title = newDecision.trim();
    if (!title) return;
    const item: DecisionItem = { id: newId("dec"), title, status: "proposed", rationale: "", updatedAt: todayLocal() };
    updatePayload((prev) => ({ ...prev, decisions: [...readDecisions(prev), item] }));
    setNewDecision("");
  };

  const patchDecision = (id: string, patch: Partial<DecisionItem>) => {
    updatePayload((prev) => ({
      ...prev,
      decisions: readDecisions(prev).map((d) => (d.id === id ? { ...d, ...patch } : d)),
    }));
  };

  const removeDecision = (id: string) => {
    updatePayload((prev) => ({ ...prev, decisions: readDecisions(prev).filter((d) => d.id !== id) }));
  };

  /* Snippets */
  const addSnippet = () => {
    const item: SnippetItem = { id: newId("snp"), label: "", text: "" };
    updatePayload((prev) => ({ ...prev, snippets: [...readSnippets(prev), item] }));
  };

  const patchSnippet = (id: string, patch: Partial<SnippetItem>) => {
    updatePayload((prev) => ({
      ...prev,
      snippets: readSnippets(prev).map((s) => (s.id === id ? { ...s, ...patch } : s)),
    }));
  };

  const removeSnippet = (id: string) => {
    updatePayload((prev) => ({ ...prev, snippets: readSnippets(prev).filter((s) => s.id !== id) }));
  };

  return (
    <div className="detail-plugin-stack dlp-root">
      {/* ── Decisions ── */}
      <section className="detail-section">
        <div className="dlp-section-head">
          <div className="section-label">
            <Scale size={13} /> 決定ログ
          </div>
          {decisions.length > 0 && (
            <div className="dlp-summary">
              {STATUS_ORDER.map((s) => {
                const { Icon, label } = STATUS_META[s];
                return (
                  <span key={s} className={`dlp-chip dlp-status-${s} ${counts[s] === 0 ? "is-zero" : ""}`}>
                    <Icon size={11} /> {label} {counts[s]}
                  </span>
                );
              })}
            </div>
          )}
        </div>

        {decisions.length === 0 && (
          <p className="dlp-empty">
            「なぜそうしたか」を残す場所です。論点を追加し、合意したら根拠と一緒にステータスを更新します。
          </p>
        )}

        <div className="dlp-list">
          {decisions.map((d) => (
            <article key={d.id} className={`dlp-decision dlp-status-${d.status}`}>
              <div className="dlp-decision-head">
                <input
                  type="text"
                  className="dlp-inline-input dlp-decision-title"
                  value={d.title}
                  placeholder="論点・決定事項"
                  aria-label="決定事項のタイトル"
                  onChange={(e) => patchDecision(d.id, { title: e.target.value })}
                />
                <button
                  type="button"
                  className="dlp-icon-btn dlp-danger dlp-reveal"
                  onClick={() => removeDecision(d.id)}
                  aria-label={`決定「${d.title}」を削除`}
                  title="削除"
                >
                  <Trash2 size={13} />
                </button>
              </div>

              <div className="dlp-decision-meta">
                <div className="dlp-status-switch" role="radiogroup" aria-label="ステータス">
                  {STATUS_ORDER.map((s) => {
                    const { Icon, label } = STATUS_META[s];
                    const active = d.status === s;
                    return (
                      <button
                        key={s}
                        type="button"
                        role="radio"
                        aria-checked={active}
                        className={`dlp-status-btn dlp-status-${s} ${active ? "is-active" : ""}`}
                        onClick={() => {
                          if (!active) patchDecision(d.id, { status: s, updatedAt: todayLocal() });
                        }}
                      >
                        <Icon size={12} /> {label}
                      </button>
                    );
                  })}
                </div>
                {d.updatedAt && <time className="dlp-date">{d.updatedAt}</time>}
              </div>

              <textarea
                className="dlp-rationale"
                rows={Math.min(Math.max(d.rationale.split("\n").length, 2), 10)}
                placeholder={
                  d.status === "rejected"
                    ? "見送った理由・再検討の条件..."
                    : "根拠・検討した代替案・トレードオフ..."
                }
                aria-label="根拠"
                value={d.rationale}
                onChange={(e) => patchDecision(d.id, { rationale: e.target.value })}
              />
            </article>
          ))}
        </div>

        <div className="dlp-add-row">
          <input
            type="text"
            className="text-input"
            placeholder="論点を追加（例: 保存方式は楽観ロックにする）"
            aria-label="論点を追加"
            value={newDecision}
            onChange={(e) => setNewDecision(e.target.value)}
            onKeyDown={onEnter(addDecision)}
          />
          <button type="button" className="btn-secondary" onClick={addDecision} disabled={!newDecision.trim()}>
            <Plus size={14} /> 追加
          </button>
        </div>
      </section>

      {/* ── Links ── */}
      <section className="detail-section">
        <div className="dlp-section-head">
          <div className="section-label">
            <Link2 size={13} /> リンク
          </div>
          {links.length > 0 && <span className="dlp-count">{links.length}</span>}
        </div>

        {links.length > 0 && (
          <div className="dlp-link-grid">
            {links.map((link) => {
              const url = parseHttpUrl(link.url);
              const info = url ? describeLink(url) : null;
              const Icon = info?.Icon ?? Link2;
              const copied = copiedId === link.id;
              return (
                <article key={link.id} className={`dlp-link dlp-kind-${info?.kind ?? "link"}`}>
                  <span className="dlp-link-icon" aria-hidden="true">
                    <Icon size={15} />
                  </span>
                  <div className="dlp-link-main">
                    <input
                      type="text"
                      className="dlp-inline-input dlp-link-title"
                      value={link.title}
                      placeholder={info?.suggestedTitle ?? "タイトル"}
                      aria-label="リンクのタイトル"
                      onChange={(e) => patchLink(link.id, { title: e.target.value })}
                    />
                    <div className="dlp-link-meta">
                      {info ? (
                        <>
                          <span className="dlp-domain">{info.domain}</span>
                          {info.kind !== "link" && <span className="dlp-kind-badge">{info.kindLabel}</span>}
                          <span className="dlp-path" title={link.url}>
                            {info.path}
                          </span>
                        </>
                      ) : (
                        <span className="dlp-path dlp-invalid" title={link.url}>
                          無効な URL: {link.url}
                        </span>
                      )}
                    </div>
                  </div>
                  <div className="dlp-link-actions">
                    <button
                      type="button"
                      className={`dlp-icon-btn ${copied ? "is-ok" : ""}`}
                      onClick={() => copy(link.id, link.url)}
                      aria-label="URL をコピー"
                      title={copied ? "コピーしました" : "URL をコピー"}
                    >
                      {copied ? <Check size={13} /> : <Copy size={13} />}
                    </button>
                    <button
                      type="button"
                      className="dlp-icon-btn dlp-danger"
                      onClick={() => removeLink(link.id)}
                      aria-label={`リンク「${link.title || link.url}」を削除`}
                      title="削除"
                    >
                      <Trash2 size={13} />
                    </button>
                    {url && (
                      <a
                        className="dlp-open-btn"
                        href={url.href}
                        target="_blank"
                        rel="noopener noreferrer"
                        title={url.href}
                      >
                        開く <ExternalLink size={12} />
                      </a>
                    )}
                  </div>
                </article>
              );
            })}
          </div>
        )}

        <div className="dlp-add-row">
          <input
            type="url"
            inputMode="url"
            className="text-input"
            placeholder="URL を貼り付けて Enter（PR / Issue / Figma / Docs ...）"
            aria-label="リンクを追加"
            aria-invalid={urlError !== null}
            value={newUrl}
            onChange={(e) => {
              setNewUrl(e.target.value);
              if (urlError) setUrlError(null);
            }}
            onKeyDown={onEnter(addLink)}
          />
          <button type="button" className="btn-secondary" onClick={addLink} disabled={!newUrl.trim()}>
            <Plus size={14} /> 追加
          </button>
        </div>
        {urlError && (
          <p className="dlp-error" role="alert">
            {urlError}
          </p>
        )}
      </section>

      {/* ── Snippets ── */}
      <section className="detail-section">
        <div className="dlp-section-head">
          <div className="section-label">
            <SquareTerminal size={13} /> スニペット
          </div>
          <button type="button" className="dlp-text-btn" onClick={addSnippet}>
            <Plus size={12} /> 追加
          </button>
        </div>

        {snippets.length === 0 ? (
          <p className="dlp-empty">ブランチ名・コマンド・API パスなど、よくコピーする文字列を置いておけます。</p>
        ) : (
          <div className="dlp-list">
            {snippets.map((s) => {
              const copied = copiedId === s.id;
              return (
                <article key={s.id} className="dlp-snippet">
                  <div className="dlp-snippet-bar">
                    <input
                      type="text"
                      className="dlp-inline-input dlp-snippet-label"
                      value={s.label}
                      placeholder="ラベル（例: 再現コマンド）"
                      aria-label="スニペットのラベル"
                      onChange={(e) => patchSnippet(s.id, { label: e.target.value })}
                    />
                    <button
                      type="button"
                      className="dlp-icon-btn dlp-danger dlp-reveal"
                      onClick={() => removeSnippet(s.id)}
                      aria-label={`スニペット「${s.label || s.text.slice(0, 20)}」を削除`}
                      title="削除"
                    >
                      <Trash2 size={13} />
                    </button>
                    <button
                      type="button"
                      className={`dlp-copy-btn ${copied ? "is-ok" : ""}`}
                      onClick={() => copy(s.id, s.text)}
                      disabled={!s.text}
                    >
                      {copied ? <Check size={12} /> : <Copy size={12} />}
                      {copied ? "コピー済み" : "コピー"}
                    </button>
                  </div>
                  <textarea
                    className="dlp-snippet-text"
                    rows={Math.min(Math.max(s.text.split("\n").length, 1), 12)}
                    spellCheck={false}
                    placeholder="git switch -c feat/..."
                    aria-label="スニペット本文"
                    value={s.text}
                    onChange={(e) => patchSnippet(s.id, { text: e.target.value })}
                  />
                </article>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
}

export const DecisionLinksPlugin: CardPlugin<DecisionLinksPayload> = {
  type: "decision-links",
  label: "リンク & 決定ログ",
  description: "設計 / PR リンクのブックマークと、根拠付きの決定記録・コピー用スニペット",
  defaultPayload: () => ({ links: [], decisions: [], snippets: [] }),
  BoardPreview: DecisionLinksPreview,
  DetailView: DecisionLinksDetail,
};
