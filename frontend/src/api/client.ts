import type {
  AgentRun,
  AgentSession,
  ApprovalRequest,
  CostSummary,
  SessionEvent,
  User,
  Workspace,
} from "../types/agent";

const TOKEN_STORAGE_KEY = "agentforge_jwt";

export function getStoredToken(): string | null {
  return localStorage.getItem(TOKEN_STORAGE_KEY);
}

export function setStoredToken(token: string | null): void {
  if (token) {
    localStorage.setItem(TOKEN_STORAGE_KEY, token);
  } else {
    localStorage.removeItem(TOKEN_STORAGE_KEY);
  }
}

async function apiRequest<T>(path: string, init: RequestInit = {}): Promise<T> {
  const token = getStoredToken();
  const headers = new Headers(init.headers);
  if (!headers.has("Content-Type") && init.body) {
    headers.set("Content-Type", "application/json");
  }
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const resp = await fetch(path, { ...init, headers });
  if (resp.status === 401) {
    setStoredToken(null);
  }
  if (!resp.ok) {
    const errBody = await resp.json().catch(() => ({ detail: resp.statusText }));
    throw new Error(errBody.detail || `HTTP ${resp.status}`);
  }
  return (await resp.json()) as T;
}

export const api = {
  register(email: string, name: string, password: string) {
    return apiRequest<{
      access_token: string;
      user: User;
      default_workspace: Workspace;
    }>("/api/v1/auth/register", {
      method: "POST",
      body: JSON.stringify({ email, name, password }),
    });
  },

  login(email: string, password: string) {
    return apiRequest<{
      access_token: string;
      user: User;
      workspaces: Workspace[];
    }>("/api/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    });
  },

  me() {
    return apiRequest<{ user: User; workspaces: Workspace[] }>("/api/v1/auth/me");
  },

  listSessions(workspaceId: string) {
    return apiRequest<{ sessions: AgentSession[] }>(
      `/api/v1/workspaces/${workspaceId}/sessions`
    );
  },

  createSession(workspaceId: string, title: string) {
    return apiRequest<{ session: AgentSession }>(
      `/api/v1/workspaces/${workspaceId}/sessions`,
      { method: "POST", body: JSON.stringify({ title }) }
    );
  },

  createRun(sessionId: string, prompt: string, idempotencyKey: string) {
    return apiRequest<{ run: AgentRun; idempotent_replay: boolean }>(
      `/api/v1/sessions/${sessionId}/runs`,
      {
        method: "POST",
        headers: { "Idempotency-Key": idempotencyKey },
        body: JSON.stringify({ prompt, sync: false }),
      }
    );
  },

  listApprovals(workspaceId: string) {
    return apiRequest<{ approvals: ApprovalRequest[] }>(
      `/api/v1/workspaces/${workspaceId}/approvals`
    );
  },

  decideApproval(approvalId: string, approved: boolean, note?: string) {
    return apiRequest<{ run: AgentRun }>(`/api/v1/approvals/${approvalId}/decision`, {
      method: "POST",
      body: JSON.stringify({ approved, note }),
    });
  },

  costAnalytics(workspaceId: string) {
    return apiRequest<CostSummary>(`/api/v1/workspaces/${workspaceId}/analytics/cost`);
  },
};

/**
 * Resumable SSE stream client supporting `Last-Event-ID` cursor replay
 * with automatic exponential backoff reconnection on transient disconnects.
 */
export function subscribeRunStream(
  runId: string,
  initialCursor: number,
  onEvent: (ev: SessionEvent) => void,
  onError?: (err: Error) => void
): () => void {
  const controller = new AbortController();
  let lastSeq = initialCursor;
  let retries = 0;
  let stopped = false;

  const terminalTypes = new Set([
    "run_completed",
    "run_failed",
    "run_rejected",
  ]);

  async function pump(): Promise<void> {
    while (!stopped && !controller.signal.aborted) {
      try {
        const token = getStoredToken();
        const headers: Record<string, string> = {};
        if (token) headers["Authorization"] = `Bearer ${token}`;
        if (lastSeq > 0) headers["Last-Event-ID"] = String(lastSeq);

        const resp = await fetch(`/api/v1/runs/${runId}/stream?last_event_id=${lastSeq}`, {
          headers,
          signal: controller.signal,
        });
        if (!resp.ok || !resp.body) {
          throw new Error(`SSE stream HTTP ${resp.status}`);
        }

        retries = 0;
        const reader = resp.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";

        while (!stopped) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const frames = buffer.split("\n\n");
          buffer = frames.pop() ?? "";

          for (const frame of frames) {
            const dataLine = frame
              .split("\n")
              .find((l) => l.startsWith("data: "));
            if (!dataLine) continue;
            const parsed = JSON.parse(dataLine.slice(6)) as SessionEvent;
            if (parsed.seq <= lastSeq) continue;
            lastSeq = parsed.seq;
            onEvent(parsed);
            if (terminalTypes.has(parsed.event_type)) {
              stopped = true;
              return;
            }
          }
        }
        return;
      } catch (err) {
        if (stopped || controller.signal.aborted) return;
        retries += 1;
        if (retries > 4) {
          onError?.(err instanceof Error ? err : new Error(String(err)));
          return;
        }
        await new Promise((r) => setTimeout(r, 500 * Math.pow(2, retries - 1)));
      }
    }
  }

  void pump();
  return () => {
    stopped = true;
    controller.abort();
  };
}
