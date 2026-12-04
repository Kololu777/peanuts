import {
  Bot,
  CircleHelp,
  GitFork,
  Layers3,
  MessagesSquare,
  UserRound,
  Waypoints,
} from "lucide-react";
import {
  activeTask,
  agentLink,
  agentName,
  providerNames,
  questionAnchor,
  type Workspace,
} from "./api";
import { Composer } from "./Composer";
import { AgentIcon, Status } from "./ui";

function RoutingDiagram() {
  return (
    <div className="diagram" aria-label="依頼はあなたから親エージェントを経由して担当に届きます">
      <div className="diagram-node user">
        <UserRound />
      </div>
      <div className="wire first" />
      <div className="diagram-node mediator">
        <Waypoints />
      </div>
      <div className="wire split" />
      <div className="diagram-node child one">
        <Bot />
      </div>
      <div className="diagram-node child two">
        <Bot />
      </div>
    </div>
  );
}
export function Overview({ state, refresh }: { state: Workspace; refresh: () => void }) {
  const root = state.agents.find((a) => a.id === state.root_agent_id)!;
  const active = state.delegations.filter(activeTask).length;
  const questions = state.open_questions;
  return (
    <div className="page overview">
      <header className="page-title">
        <h1>ワークスペース</h1>
      </header>
      <section className="dispatch">
        <div className="dispatch-intro">
          <div>
            <div className="dispatch-label">
              <Waypoints size={16} />
              {agentName(root)}
            </div>
            <h2>チームに依頼する</h2>
            <p>テーマごとに担当を割り振り、親エージェントが結果をまとめます。</p>
          </div>
          <RoutingDiagram />
        </div>
        <Composer
          agent={root}
          state={state}
          onSent={() => {
            refresh();
            window.location.hash = agentLink(root.id);
          }}
        />
      </section>
      <div className="metrics">
        <a href="#team">
          <span className="metric-icon green">
            <Bot size={19} />
          </span>
          <span>エージェント</span>
          <strong>{state.agents.length}</strong>
        </a>
        <a href="#tasks">
          <span className="metric-icon blue">
            <Layers3 size={19} />
          </span>
          <span>進行中の委譲</span>
          <strong>{active}</strong>
        </a>
        <a href="#questions">
          <span className="metric-icon gold">
            <CircleHelp size={19} />
          </span>
          <span>回答待ち</span>
          <strong>{questions.length}</strong>
        </a>
      </div>
      <div className="overview-grid">
        <section className="panel" id="team">
          <div className="panel-heading">
            <h2>
              <GitFork size={18} />
              エージェント一覧
            </h2>
          </div>
          <div className="agent-list">
            {state.agents.map((a) => (
              <a href={agentLink(a.id)} key={a.id} className="agent-row">
                <AgentIcon agent={a} />
                <div className="agent-info">
                  <strong>{agentName(a)}</strong>
                  <small>
                    {providerNames[a.provider]} ·{" "}
                    {a.role_kind === "root"
                      ? "窓口"
                      : a.role_kind === "integrator"
                        ? "ブランチ統合"
                        : "担当エージェント"}
                  </small>
                </div>
                <Status value={a.status} />
              </a>
            ))}
          </div>
        </section>
        <section className="panel">
          <div className="panel-heading">
            <h2>
              <MessagesSquare size={18} />
              確認が必要な質問
            </h2>
          </div>
          {questions.length ? (
            <div className="preview-questions">
              {questions.slice(0, 3).map((q) => (
                <a key={q.id} href={"#" + questionAnchor(q.id)}>
                  {q.question}
                  <span>回答する</span>
                </a>
              ))}
            </div>
          ) : (
            <div className="quiet">
              <span className="quiet-icon">
                <CircleHelp size={22} />
              </span>
              <strong>回答待ちはありません</strong>
              <p>エージェントからの質問がここに届きます。</p>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
