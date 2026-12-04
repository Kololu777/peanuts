import { useEffect, useLayoutEffect, useRef, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Activity, ChevronDown, GitBranch, GitMerge, MessageSquare, RotateCcw } from "lucide-react";
import {
  agentLink,
  agentName,
  agentPath,
  errorText,
  formatTime,
  providerNames,
  questionAnchor,
  request,
  write,
  type Agent,
  type Health,
  type Message,
  type Workspace,
} from "./api";
import { AgentIcon, CopyButton, Empty, ErrorLine, Status, useAction } from "./ui";
import { Composer } from "./Composer";

function Transcript({ messages, agent }: { messages: Message[]; agent: Agent }) {
  return messages.map((m) => {
    if (m.role === "progress")
      return (
        <div key={m.id} className="progress">
          <Activity size={14} />
          <span>{m.content}</span>
        </div>
      );
    const person = m.role === "human" || m.role === "answer";
    const label = {
      human: "あなた",
      answer: "あなたの回答",
      agent: agentName(agent),
      system: "システム",
      delegation: "委譲",
    }[m.role];
    return (
      <article key={m.id} className={"message " + m.role}>
        <div className="message-head">
          <strong>{label}</strong>
          <time>{formatTime(m.created_at)}</time>
          <CopyButton label="メッセージをコピー" text={m.content} />
        </div>
        {person || m.role === "system" ? (
          <div className="pre">{m.content}</div>
        ) : (
          <div className="markdown">
            <Markdown
              remarkPlugins={[remarkGfm]}
              components={{
                pre: ({ children }) => (
                  <div className="code-block">
                    <pre>{children}</pre>
                  </div>
                ),
                code: ({ children, className }) =>
                  className || String(children).includes("\n") ? (
                    <>
                      <CopyButton
                        label="コードをコピー"
                        text={String(children).replace(/\n$/, "")}
                      />
                      <code className={className}>{children}</code>
                    </>
                  ) : (
                    <code>{children}</code>
                  ),
              }}
            >
              {m.content}
            </Markdown>
          </div>
        )}
      </article>
    );
  });
}

export function Conversation({
  agent,
  state,
  health,
  refresh,
}: {
  agent: Agent;
  state: Workspace;
  health: Health | null;
  refresh: () => void;
}) {
  const [messages, setMessages] = useState<Message[] | null>(null);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const pane = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  useEffect(() => {
    const controller = new AbortController();
    request<Message[]>(agentPath(agent.id) + "/messages?limit=500", { signal: controller.signal })
      .then((data) => {
        if (!controller.signal.aborted) {
          setMessages(data);
          setError("");
        }
      })
      .catch((err) => {
        if (!controller.signal.aborted) setError(errorText(err));
      });
    return () => controller.abort();
  }, [agent.id, state.latest_seq, reload]);
  useLayoutEffect(() => {
    if (pinned.current && pane.current) pane.current.scrollTop = pane.current.scrollHeight;
  }, [messages]);
  const action = useAction();
  const parent = state.agents.find((a) => a.id === agent.parent_id);
  const questions = state.open_questions.filter((q) => q.agent_id === agent.id);
  async function command(path: string, data?: object, method?: string) {
    const current = window.location.hash;
    if (await action.run(() => write(agentPath(agent.id) + path, data, method))) {
      refresh();
      if (path === "/merge" && window.location.hash === current) window.location.hash = "merges";
    }
  }
  return (
    <section className="conversation">
      <header className="chat-header">
        <div className="chat-title">
          <AgentIcon agent={agent} />
          <div>
            <h1>{agentName(agent)}</h1>
            <div className="chat-meta">
              <Status value={agent.status} />
              {parent && <a href={agentLink(parent.id)}>親 · {agentName(parent)}</a>}
              {agent.branch_name && (
                <span>
                  <GitBranch size={14} />
                  {agent.branch_name}
                </span>
              )}
            </div>
          </div>
        </div>
        <div className="chat-actions">
          <label className="select-wrap">
            <select
              aria-label="プロバイダ"
              value={agent.provider}
              disabled={!health || action.pending || agent.status === "RUNNING"}
              onChange={(e) => void command("/provider", { provider: e.target.value }, "PATCH")}
            >
              {(health?.providers ?? [{ name: agent.provider, available: true }]).map((p) => (
                <option key={p.name} value={p.name} disabled={!p.available}>
                  {providerNames[p.name]}
                  {p.available ? "" : "（未検出）"}
                </option>
              ))}
            </select>
            <ChevronDown size={14} />
          </label>
          {messages?.length ? (
            <CopyButton
              label="表示中の会話をコピー"
              text={messages.map((m) => m.role + "\n" + m.content).join("\n\n")}
            />
          ) : null}
          {agent.status === "FAILED" && (
            <button
              className="secondary"
              disabled={action.pending}
              onClick={() => void command("/retry")}
            >
              <RotateCcw size={15} />
              再試行
            </button>
          )}
          {agent.role_kind === "worker" && state.worktrees_enabled && agent.branch_name && (
            <button
              className="secondary"
              disabled={action.pending}
              onClick={() => void command("/merge")}
            >
              <GitMerge size={15} />
              マージを依頼
            </button>
          )}
        </div>
      </header>
      <ErrorLine text={action.error || agent.last_error || ""} />
      {questions.length > 0 && (
        <a className="question-banner" href={"#" + questionAnchor(questions[0].id)}>
          このエージェントからの質問に回答する（{questions.length}件）
        </a>
      )}
      <div
        className="timeline"
        ref={pane}
        onScroll={(e) => {
          const box = e.currentTarget;
          pinned.current = box.scrollHeight - box.scrollTop - box.clientHeight < 70;
        }}
      >
        <div className="timeline-inner">
          {error && (
            <div>
              <ErrorLine text={error} />
              <button className="secondary" onClick={() => setReload((n) => n + 1)}>
                履歴を再読み込み
              </button>
            </div>
          )}
          {messages === null ? (
            !error && <p className="muted">会話を読み込み中…</p>
          ) : messages.length ? (
            <Transcript messages={messages} agent={agent} />
          ) : (
            <Empty icon={MessageSquare} title="まだ会話はありません">
              {agent.role_kind === "integrator"
                ? "統合作業の進捗がここに表示されます。"
                : "最初のメッセージを送って会話を始められます。"}
            </Empty>
          )}
        </div>
      </div>
      <div className="chat-footer">
        {agent.role_kind === "integrator" ? (
          <a className="secondary" href="#merges">
            <GitMerge size={16} />
            マージキューを開く
          </a>
        ) : (
          <Composer
            agent={agent}
            state={state}
            onSent={() => {
              pinned.current = true;
              refresh();
            }}
          />
        )}
      </div>
    </section>
  );
}
