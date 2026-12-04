import { useEffect, useRef, useState } from "react";
import {
  ChevronRight,
  GitBranch,
  LayoutDashboard,
  Menu,
  PanelsTopLeft,
  Radio,
  X,
} from "lucide-react";
import { agentLink, agentName, type Agent, type Workspace } from "./api";
import { useWorkspace } from "./useWorkspace";
import { AgentIcon, ErrorLine } from "./ui";
import { Overview } from "./Overview";
import { Conversation } from "./Conversation";
import { Queue, queueInfo, type QueueName } from "./Queues";

function Brand({ onNavigate }: { onNavigate?: () => void }) {
  return (
    <a className="brand" href="#overview" aria-label="Peanuts ホーム" onClick={onNavigate}>
      <span className="brand-mark" aria-hidden="true">
        <i />
        <i />
      </span>
      Peanuts
    </a>
  );
}
function orderedByParent(agents: Agent[]) {
  const children = new Map<string | null, Agent[]>();
  for (const agent of agents) {
    const siblings = children.get(agent.parent_id);
    if (siblings) siblings.push(agent);
    else children.set(agent.parent_id, [agent]);
  }
  function descendants(id: string | null): Agent[] {
    return (children.get(id) ?? []).flatMap((agent) => [agent, ...descendants(agent.id)]);
  }
  return descendants(null);
}

function Nav({
  page,
  state,
  onNavigate,
}: {
  page: string;
  state: Workspace | null;
  onNavigate?: () => void;
}) {
  const navItem = (key: string, label: string, icon: React.ReactNode, count?: number) => (
    <a
      href={"#" + key}
      onClick={onNavigate}
      className={page === key ? "selected" : ""}
      aria-current={page === key ? "page" : undefined}
      key={key}
    >
      {icon}
      <span>{label}</span>
      {count ? <b>{count}</b> : null}
    </a>
  );
  return (
    <>
      <Brand onNavigate={onNavigate} />
      <nav aria-label="ワークスペース">
        <h2>ワークスペース</h2>
        {navItem("overview", "概要", <LayoutDashboard size={17} />)}
        {(Object.entries(queueInfo) as [QueueName, (typeof queueInfo)[QueueName]][]).map(
          ([key, info]) =>
            navItem(
              key,
              info.label,
              <info.icon size={17} />,
              key === "questions" ? state?.open_questions.length : undefined,
            ),
        )}
        <h2>エージェントとの会話</h2>
        {orderedByParent(state?.agents ?? []).map((a) => (
          <a
            href={agentLink(a.id)}
            onClick={onNavigate}
            aria-current={page === agentLink(a.id).slice(1) ? "page" : undefined}
            key={a.id}
            className={page === agentLink(a.id).slice(1) ? "selected" : ""}
            style={{ paddingInlineStart: 12 + Math.min(a.depth, 4) * 8 }}
          >
            <AgentIcon small agent={a} />
            <span>{agentName(a)}</span>
          </a>
        ))}
      </nav>
    </>
  );
}
function currentPage() {
  return window.location.hash.slice(1) || "overview";
}
export default function App() {
  const { state, health, connection, error, refresh } = useWorkspace();
  const [page, setPage] = useState(currentPage);
  const drawer = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const changed = () => {
      setPage(currentPage());
      drawer.current?.close();
    };
    window.addEventListener("hashchange", changed);
    return () => window.removeEventListener("hashchange", changed);
  }, []);
  const agent = state?.agents.find((a) => agentLink(a.id) === "#" + page);
  const section = page.startsWith("questions/") ? "questions" : page;
  const queue = Object.hasOwn(queueInfo, section) ? (section as QueueName) : null;
  const title = agent ? agentName(agent) : queue ? queueInfo[queue].label : "概要";
  useEffect(() => {
    document.title = title + " · Peanuts";
  }, [title]);
  const ready = state !== null;
  useEffect(() => {
    if (ready && (page === "team" || page.startsWith("questions/")))
      document.getElementById(page)?.scrollIntoView({ block: "nearest" });
  }, [page, ready]);
  const navPage = page === "team" ? "overview" : section;
  return (
    <div className="shell">
      <aside className="sidebar">
        <Nav page={navPage} state={state} />
        <div className="sidebar-foot">
          <PanelsTopLeft size={16} /> Peanuts Workspace{" "}
          <span>{health && "v" + health.version}</span>
        </div>
      </aside>
      <dialog className="drawer" ref={drawer} aria-label="ナビゲーション">
        <div>
          <button
            className="icon close"
            aria-label="メニューを閉じる"
            onClick={() => drawer.current?.close()}
          >
            <X size={20} />
          </button>
          <Nav page={navPage} state={state} onNavigate={() => drawer.current?.close()} />
        </div>
      </dialog>
      <main>
        <header className="topbar">
          <button
            className="icon mobile-menu"
            aria-label="メニューを開く"
            onClick={() => drawer.current?.showModal()}
          >
            <Menu size={20} />
          </button>
          <span className="crumb">
            <PanelsTopLeft size={16} />
            Peanuts <ChevronRight size={13} />
            <b>{title}</b>
          </span>
          <div className="top-end">
            {state?.base_branch && (
              <span className="branch">
                <GitBranch size={14} />
                {state.base_branch}
              </span>
            )}
            <output className={"connection " + connection}>
              <i />
              {connection === "live"
                ? "接続中"
                : connection === "offline"
                  ? "再接続中"
                  : "接続しています"}
            </output>
          </div>
        </header>
        {error && (
          <div className="connection-error">
            <ErrorLine text={"API に接続できません。 " + error} />
            <button onClick={refresh}>再接続</button>
          </div>
        )}
        {!state ? (
          <div className="loading">
            <Radio size={26} />
            <p>ワークスペースに接続しています…</p>
          </div>
        ) : agent ? (
          <Conversation
            key={agent.id}
            agent={agent}
            state={state}
            health={health}
            refresh={refresh}
          />
        ) : queue ? (
          <Queue key={queue} name={queue} state={state} refresh={refresh} />
        ) : (
          <Overview state={state} refresh={refresh} />
        )}
      </main>
    </div>
  );
}
