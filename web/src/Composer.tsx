import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { AtSign, ChevronDown, FileText, Send, Waypoints } from "lucide-react";
import {
  activeTask,
  agentName,
  errorText,
  request,
  write,
  type Agent,
  type Workspace,
} from "./api";
import { ErrorLine, useAction } from "./ui";

type Draft = { text: string; worker: string };
const drafts = new Map<string, Draft>();
type FileItem = { value: string; label: string };

export function Composer({
  agent,
  state,
  onSent,
}: {
  agent: Agent;
  state: Workspace;
  onSent: () => void;
}) {
  const [draft, setDraft] = useState<Draft>(() => drafts.get(agent.id) ?? { text: "", worker: "" });
  function edit(changes: Partial<Draft>) {
    const next = { ...draft, ...changes };
    drafts.set(agent.id, next);
    setDraft(next);
  }
  const input = useRef<HTMLTextAreaElement>(null);
  const [cursor, setCursor] = useState(0);
  const [dismissed, setDismissed] = useState(false);
  const [selected, setSelected] = useState(0);
  const [result, setResult] = useState<{ query: string; items: FileItem[]; error?: string } | null>(
    null,
  );
  const match = /(?:^|\s)@([^\s@]*)$/.exec(draft.text.slice(0, cursor));
  const query = match && !dismissed ? match[1] : null;
  const items = result?.query === query ? result.items : [];
  useEffect(() => {
    if (query === null) return;
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const data = await request<{ items: FileItem[] }>(
          "/complete?kind=file&limit=6&q=" + encodeURIComponent(query),
          { signal: controller.signal },
        );
        if (!controller.signal.aborted) {
          setResult({ query, items: data.items });
          setSelected(0);
        }
      } catch (e) {
        if (!controller.signal.aborted) setResult({ query, items: [], error: errorText(e) });
      }
    }, 100);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [query]);
  function replace(start: number, end: number, value: string) {
    edit({ text: draft.text.slice(0, start) + value + draft.text.slice(end) });
    const pos = start + value.length;
    setCursor(pos);
    requestAnimationFrame(() => {
      input.current?.focus();
      input.current?.setSelectionRange(pos, pos);
    });
  }
  function choose(item: FileItem) {
    if (query === null) return;
    replace(cursor - query.length - 1, cursor, item.value + " ");
    setDismissed(true);
  }
  const action = useAction();
  const workers =
    agent.role_kind === "root" ? state.agents.filter((a) => a.role_kind === "worker") : [agent];
  const eligible = (id: string) =>
    workers.some((a) => a.id === id && a.status === "IDLE") &&
    !state.delegations.some((d) => d.callee_id === id && activeTask(d));
  const canSend =
    !!draft.text.trim() && !action.pending && (!draft.worker || eligible(draft.worker));
  async function send() {
    if (!canSend) return;
    const locationAtSend = window.location.hash;
    const content = draft.text.trim();
    if (
      await action.run(() =>
        draft.worker
          ? write("/delegations/direct", { callee_id: draft.worker, prompt: content })
          : write("/messages", { target_agent_id: agent.id, content }),
      )
    ) {
      edit({ text: "" });
      setCursor(0);
      setDismissed(true);
      if (window.location.hash === locationAtSend) onSent();
    }
  }
  function handleKey(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
    if (query !== null) {
      if (event.key === "Escape") {
        event.preventDefault();
        setDismissed(true);
        return;
      }
      if (items.length > 0 && ["ArrowDown", "ArrowUp", "Tab", "Enter"].includes(event.key)) {
        event.preventDefault();
        if (event.key === "Tab" || event.key === "Enter") choose(items[selected] ?? items[0]);
        else
          setSelected(
            (selected + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length,
          );
        return;
      }
    }
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      void send();
    }
  }
  return (
    <form
      className="composer"
      onSubmit={(e) => {
        e.preventDefault();
        void send();
      }}
    >
      <textarea
        ref={input}
        value={draft.text}
        rows={2}
        aria-label="依頼内容"
        disabled={action.pending}
        placeholder={agentName(agent) + "に依頼したいことを入力…"}
        onSelect={(e) => setCursor(e.currentTarget.selectionStart)}
        onChange={(e) => {
          edit({ text: e.target.value });
          setCursor(e.target.selectionStart);
          setDismissed(false);
        }}
        onKeyDown={handleKey}
      />
      {query !== null && (
        <div className="files">
          <div className="files-heading">
            <FileText size={14} /> ワークスペースのファイル{" "}
            <button type="button" onClick={() => setDismissed(true)}>
              閉じる
            </button>
          </div>
          {items.map((item, i) => (
            <button
              type="button"
              className={i === selected ? "highlight" : ""}
              key={item.value}
              onClick={() => choose(item)}
            >
              {item.label}
            </button>
          ))}
          {!items.length && (
            <small>
              {result?.query !== query ? "検索中…" : result.error || "該当するファイルはありません"}
            </small>
          )}
        </div>
      )}
      <div className="composer-tools">
        <button
          type="button"
          className="icon"
          title="ファイルを参照"
          aria-label="ファイルを参照"
          disabled={action.pending}
          onClick={() => {
            const start = input.current?.selectionStart ?? draft.text.length;
            replace(
              start,
              input.current?.selectionEnd ?? start,
              start && !/\s/.test(draft.text[start - 1]) ? " @" : "@",
            );
            setDismissed(false);
          }}
        >
          <AtSign size={17} />
        </button>
        <label className="route">
          <Waypoints size={15} />
          <select
            aria-label="送信経路"
            value={draft.worker}
            disabled={action.pending}
            onChange={(e) => edit({ worker: e.target.value })}
          >
            <option value="">{agentName(agent)}へ送信</option>
            {workers.map((a) => (
              <option key={a.id} value={a.id} disabled={!eligible(a.id)}>
                親から {a.theme} に委譲
              </option>
            ))}
          </select>
          <ChevronDown size={13} />
        </label>
        <button className="send" type="submit" disabled={!canSend} title="Ctrl / ⌘ + Enter">
          <Send size={15} />
          {action.pending ? "送信中" : "送信"}
        </button>
      </div>
      {draft.worker && !eligible(draft.worker) && (
        <p className="hint">委譲先が待機中になると送信できます。</p>
      )}
      <ErrorLine text={action.error} />
    </form>
  );
}
