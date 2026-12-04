import { useState } from "react";
import { CheckCheck, CircleHelp, GitMerge, Layers3, MessagesSquare } from "lucide-react";
import {
  activeMerge,
  activeTask,
  agentLink,
  agentName,
  formatTime,
  questionAnchor,
  write,
  type Question,
  type Workspace,
} from "./api";
import { Empty, ErrorLine, Status, useAction } from "./ui";

export function QuestionCard({
  q,
  state,
  refresh,
}: {
  q: Question;
  state: Workspace;
  refresh: () => void;
}) {
  const agent = state.agents.find((a) => a.id === q.agent_id);
  const [answer, setAnswer] = useState("");
  const [choice, setChoice] = useState<number | null>(null);
  const action = useAction();
  const value = choice === null ? answer.trim() : q.options[choice].label;
  return (
    <form
      className="record question"
      id={questionAnchor(q.id)}
      onSubmit={async (e) => {
        e.preventDefault();
        if (
          value &&
          (await action.run(() =>
            write("/questions/" + encodeURIComponent(q.id) + "/answer", { answer: value }),
          ))
        )
          refresh();
      }}
    >
      <div className="record-meta">
        <a href={agentLink(q.agent_id)}>
          <MessagesSquare size={15} />
          {agent ? agentName(agent) : q.agent_id}
        </a>
        <time>{formatTime(q.created_at)}</time>
      </div>
      <h3>{q.question}</h3>
      {q.options.length > 0 && (
        <fieldset disabled={action.pending}>
          <legend>回答を選択</legend>
          {q.options.map((option, index) => (
            <label className="choice" key={index}>
              <input
                type="radio"
                name={q.id}
                checked={choice === index}
                onChange={() => setChoice(index)}
              />
              <span>
                <strong>{option.label}</strong>
                {option.recommended && <em>おすすめ</em>}
                {option.description && <small>{option.description}</small>}
              </span>
            </label>
          ))}
        </fieldset>
      )}
      <label className="answer-label">
        自由記述
        <textarea
          rows={2}
          disabled={action.pending}
          value={answer}
          onChange={(e) => {
            setChoice(null);
            setAnswer(e.target.value);
          }}
        />
      </label>
      <button type="submit" className="primary" disabled={!value || action.pending}>
        <CheckCheck size={16} />
        回答を送信
      </button>
      <ErrorLine text={action.error} />
    </form>
  );
}

export type QueueName = "tasks" | "questions" | "merges";
export const queueInfo = {
  tasks: {
    label: "委譲タスク",
    icon: Layers3,
    description: "エージェント間の依頼と、その実行結果を確認できます。",
  },
  questions: {
    label: "回答待ち",
    icon: CircleHelp,
    description: "回答すると、質問を送ったエージェントが作業を再開します。",
  },
  merges: {
    label: "マージキュー",
    icon: GitMerge,
    description: "統合エージェントが処理するブランチと指示を確認できます。",
  },
};
export function Queue({
  name,
  state,
  refresh,
}: {
  name: QueueName;
  state: Workspace;
  refresh: () => void;
}) {
  const [filter, setFilter] = useState<"active" | "all">("active");
  const action = useAction();
  const info = queueInfo[name];
  const rawTasks = [...state.delegations].reverse();
  const rawJobs = [...state.merge_jobs].reverse();
  const tasks = filter === "all" ? rawTasks : rawTasks.filter(activeTask);
  const jobs = filter === "all" ? rawJobs : rawJobs.filter(activeMerge);
  const agentLabel = (id: string) => {
    const a = state.agents.find((x) => x.id === id);
    return a ? agentName(a) : id;
  };
  async function command(path: string) {
    if (await action.run(() => write(path))) refresh();
  }
  return (
    <div className="page narrow">
      <header className="page-title">
        <h1>{info.label}</h1>
        <p>{info.description}</p>
      </header>
      {name === "questions" ? (
        <div className="records">
          {state.open_questions.length ? (
            state.open_questions.map((q) => (
              <QuestionCard key={q.id} q={q} state={state} refresh={refresh} />
            ))
          ) : (
            <Empty icon={CircleHelp} title="回答待ちの質問はありません" />
          )}
        </div>
      ) : (
        <>
          <div className="toolbar">
            <div className="segmented">
              {(["active", "all"] as const).map((key) => (
                <button key={key} aria-pressed={filter === key} onClick={() => setFilter(key)}>
                  {key === "all" ? "すべて" : "進行中"}
                </button>
              ))}
            </div>
            {name === "merges" &&
              state.merge_jobs.some((j) => j.status === "WAITING_CLEAN_BASE") && (
                <button
                  className="secondary"
                  disabled={action.pending}
                  onClick={() => void command("/merges/resume")}
                >
                  キューを再開
                </button>
              )}
          </div>
          <ErrorLine text={action.error} />
          {name === "tasks" ? (
            <div className="records">
              {tasks.length ? (
                tasks.map((d) => (
                  <article className="record" key={d.id}>
                    <div className="record-meta">
                      <Status value={d.status} />
                      <time>{formatTime(d.created_at)}</time>
                    </div>
                    <h3>{d.theme}</h3>
                    <p className="pre">{d.prompt}</p>
                    <div className="record-meta">
                      <span>
                        依頼元 <a href={agentLink(d.caller_id)}>{agentLabel(d.caller_id)}</a>
                      </span>
                      <span>
                        担当 <a href={agentLink(d.callee_id)}>{agentLabel(d.callee_id)}</a>
                      </span>
                    </div>
                    {d.result && (
                      <details>
                        <summary>実行結果</summary>
                        <p className="pre">{d.result}</p>
                      </details>
                    )}
                    <ErrorLine text={d.error ?? ""} />
                    {activeTask(d) && (
                      <button
                        className="secondary"
                        disabled={action.pending}
                        onClick={() =>
                          void command("/delegations/" + encodeURIComponent(d.id) + "/cancel")
                        }
                      >
                        委譲をキャンセル
                      </button>
                    )}
                  </article>
                ))
              ) : (
                <Empty
                  icon={Layers3}
                  title={filter === "all" ? "委譲の履歴はありません" : "進行中の委譲はありません"}
                />
              )}
            </div>
          ) : (
            <div className="records">
              {jobs.length ? (
                jobs.map((j) => (
                  <article className="record" key={j.id}>
                    <div className="record-meta">
                      <Status value={j.status} />
                      <time>{formatTime(j.created_at)}</time>
                    </div>
                    <h3>{j.theme}</h3>
                    <p className="mono">
                      {j.source_branch || "統合指示"} → {j.target_branch}
                    </p>
                    {j.instruction && <p>{j.instruction}</p>}
                    {j.conflicted_files.length > 0 && (
                      <p>競合ファイル　{j.conflicted_files.join(", ")}</p>
                    )}
                    {j.summary && <p className="pre">{j.summary}</p>}
                    <ErrorLine text={j.error ?? ""} />
                  </article>
                ))
              ) : (
                <Empty
                  icon={GitMerge}
                  title={
                    filter === "all" ? "マージの履歴はありません" : "進行中のマージはありません"
                  }
                >
                  {state.worktrees_enabled
                    ? "子エージェントのブランチを会話画面からキューに追加できます。"
                    : "このワークスペースでは worktree が無効です。"}
                </Empty>
              )}
            </div>
          )}
        </>
      )}
    </div>
  );
}
