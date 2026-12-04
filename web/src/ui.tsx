import { useRef, useState, type ReactNode } from "react";
import { Bot, GitMerge, Waypoints, Copy, Check, type LucideIcon } from "lucide-react";
import { errorText, type Agent } from "./api";

export function AgentIcon({ agent, small = false }: { agent: Agent; small?: boolean }) {
  const Icon = { root: Waypoints, worker: Bot, integrator: GitMerge }[agent.role_kind];
  return (
    <span className={"avatar " + agent.role_kind + (small ? " small" : "")}>
      <Icon size={small ? 16 : 20} />
    </span>
  );
}
const statusLabels = {
  IDLE: "待機中",
  RUNNING: "実行中",
  WAITING_CHILD: "子の完了待ち",
  WAITING_HUMAN: "回答待ち",
  FAILED: "失敗",
  PENDING: "待機中",
  IN_PROGRESS: "実行中",
  NEEDS_HUMAN: "回答待ち",
  DONE: "完了",
  CANCELLED: "取消済み",
  QUEUED: "キュー待ち",
  WAITING_CLEAN_BASE: "作業ツリーの整理待ち",
  MERGING: "マージ中",
  CONFLICT_RESOLVING: "競合を解消中",
  RUNNING_INSTRUCTION: "指示を実行中",
  MERGED: "統合済み",
  ABORTED: "中止",
};
export function Status({ value }: { value: keyof typeof statusLabels }) {
  return <span className={"status s-" + value}>{statusLabels[value]}</span>;
}
export function Empty({
  icon: Icon,
  title,
  children,
}: {
  icon: LucideIcon;
  title: string;
  children?: ReactNode;
}) {
  return (
    <div className="empty">
      <span className="empty-icon">
        <Icon size={23} />
      </span>
      <strong>{title}</strong>
      {children && <p>{children}</p>}
    </div>
  );
}
export function useAction() {
  const lock = useRef(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  async function run(action: () => Promise<unknown>) {
    if (lock.current) return false;
    lock.current = true;
    setPending(true);
    setError("");
    try {
      await action();
      return true;
    } catch (err) {
      setError(errorText(err));
      return false;
    } finally {
      lock.current = false;
      setPending(false);
    }
  }
  return { run, pending, error };
}
export function ErrorLine({ text }: { text: string }) {
  return text ? (
    <p role="alert" className="error">
      {text}
    </p>
  ) : null;
}
export function CopyButton({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  const action = useAction();
  return (
    <span className="copy-wrap">
      <button
        className="icon"
        title={copied ? "コピーしました" : label}
        aria-label={label}
        onClick={async () => {
          if (await action.run(() => navigator.clipboard.writeText(text))) {
            setCopied(true);
            window.setTimeout(() => setCopied(false), 1600);
          }
        }}
      >
        {copied ? <Check size={15} /> : <Copy size={15} />}
      </button>
      <ErrorLine text={action.error} />
    </span>
  );
}
