export interface User {
  id: string;
  email: string;
  name: string;
  role: "admin" | "member" | "viewer";
  created_at: number;
}

export interface Workspace {
  id: string;
  name: string;
  owner_user_id: string;
  member_role?: string;
}

export interface AgentSession {
  id: string;
  workspace_id: string;
  user_id: string;
  title: string;
  status: string;
  created_at: number;
  updated_at: number;
}

export type RunStatus =
  | "PENDING"
  | "RUNNING"
  | "WAITING_APPROVAL"
  | "COMPLETED"
  | "FAILED"
  | "REJECTED";

export interface AgentRun {
  id: string;
  session_id: string;
  workspace_id: string;
  user_id: string;
  prompt: string;
  status: RunStatus;
  version: number;
  trace_id: string;
  final_answer: string | null;
  error_message: string | null;
  created_at: number;
  updated_at: number;
}

export interface SessionEvent {
  seq: number;
  run_id: string;
  session_id: string;
  event_type: string;
  payload: Record<string, unknown>;
  created_at: number;
}

export interface ApprovalRequest {
  id: string;
  run_id: string;
  workspace_id: string;
  tool_name: string;
  arguments: Record<string, unknown>;
  risk_reason: string;
  status: "PENDING" | "APPROVED" | "REJECTED";
  created_at: number;
}

export interface CostSummary {
  workspace_id: string;
  total_runs: number;
  total_prompt_tokens: number;
  total_cached_tokens: number;
  total_completion_tokens: number;
  cache_hit_rate: number;
  total_cost_usd: number;
  by_user: Array<{
    user_id: string;
    name: string;
    email: string;
    run_count: number;
    prompt_tokens: number;
    cached_tokens: number;
    total_cost_usd: number;
  }>;
}
