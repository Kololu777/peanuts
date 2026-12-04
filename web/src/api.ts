export type Provider = "claude" | "codex" | "agy" | "mock";
export type Agent = {
  id: string;
  parent_id: string | null;
  depth: number;
  theme: string;
  role_kind: "root" | "worker" | "integrator";
  provider: Provider;
  status: "IDLE" | "RUNNING" | "WAITING_CHILD" | "WAITING_HUMAN" | "FAILED";
  branch_name: string | null;
  last_error: string | null;
};
export type Message = {
  id: string;
  role: "human" | "answer" | "agent" | "delegation" | "system" | "progress";
  content: string;
  created_at: string;
};
export type Question = {
  id: string;
  agent_id: string;
  question: string;
  created_at: string;
  options: { label: string; description: string; recommended: boolean }[];
};
export type Delegation = {
  id: string;
  caller_id: string;
  callee_id: string;
  theme: string;
  prompt: string;
  status: "PENDING" | "IN_PROGRESS" | "NEEDS_HUMAN" | "DONE" | "FAILED" | "CANCELLED";
  result: string | null;
  error: string | null;
  created_at: string;
};
export type MergeJob = {
  id: string;
  worker_agent_id: string;
  theme: string;
  source_branch: string;
  target_branch: string;
  instruction: string | null;
  conflicted_files: string[];
  status:
    | "QUEUED"
    | "WAITING_CLEAN_BASE"
    | "MERGING"
    | "CONFLICT_RESOLVING"
    | "RUNNING_INSTRUCTION"
    | "MERGED"
    | "ABORTED";
  summary: string | null;
  error: string | null;
  created_at: string;
};
export type Workspace = {
  root_agent_id: string;
  base_branch: string | null;
  worktrees_enabled: boolean;
  latest_seq: number;
  agents: Agent[];
  open_questions: Question[];
  delegations: Delegation[];
  merge_jobs: MergeJob[];
};
export type Health = { providers: { name: Provider; available: boolean }[]; version: string };
export const apiBase = "/api/v1";

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(apiBase + path, init);
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(
      typeof body?.detail === "string" ? body.detail : "API エラー (" + response.status + ")",
    );
  }
  return response.json() as Promise<T>;
}
export function write(path: string, data?: object, method = "POST") {
  return request(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}
export const agentPath = (id: string) => "/agents/" + encodeURIComponent(id);
export const agentLink = (id: string) => "#agent/" + encodeURIComponent(id);
export const questionAnchor = (id: string) => "questions/" + encodeURIComponent(id);
export const agentName = (a: Agent) =>
  a.role_kind === "root"
    ? "親エージェント"
    : a.role_kind === "integrator"
      ? "統合エージェント"
      : a.theme;
export const activeTask = (d: Delegation) =>
  ["PENDING", "IN_PROGRESS", "NEEDS_HUMAN"].includes(d.status);
export const activeMerge = (j: MergeJob) => !["MERGED", "ABORTED"].includes(j.status);
export const providerNames: Record<Provider, string> = {
  claude: "Claude",
  codex: "Codex",
  agy: "AGY",
  mock: "Mock",
};
export const errorText = (reason: unknown) =>
  reason instanceof Error ? reason.message : String(reason);
export function formatTime(value: string) {
  return new Date(value).toLocaleString("ja-JP", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}
