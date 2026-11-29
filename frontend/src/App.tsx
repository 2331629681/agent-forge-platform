import React, { useEffect, useRef, useState } from "react";
import { api, getStoredToken, setStoredToken, subscribeRunStream } from "./api/client";
import type {
  AgentRun,
  AgentSession,
  ApprovalRequest,
  CostSummary,
  SessionEvent,
  User,
  Workspace,
} from "./types/agent";

export function App() {
  const [user, setUser] = useState<User | null>(null);
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [activeWs, setActiveWs] = useState<string>("");
  const [sessions, setSessions] = useState<AgentSession[]>([]);
  const [activeSession, setActiveSession] = useState<string>("");
  const [activeRun, setActiveRun] = useState<AgentRun | null>(null);
  const [events, setEvents] = useState<SessionEvent[]>([]);
  const [approvals, setApprovals] = useState<ApprovalRequest[]>([]);
  const [cost, setCost] = useState<CostSummary | null>(null);

  const [email, setEmail] = useState("engineer@agentforge.dev");
  const [name, setName] = useState("Agent Engineer");
  const [password, setPassword] = useState("password123");
  const [isRegister, setIsRegister] = useState(true);
  const [prompt, setPrompt] = useState("Inspect workspace and write a summary report");
  const [error, setError] = useState<string | null>(null);

  const unsubscribeRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    if (!getStoredToken()) return;
    api
      .me()
      .then((res) => {
        setUser(res.user);
        setWorkspaces(res.workspaces);
        if (res.workspaces[0]) setActiveWs(res.workspaces[0].id);
      })
      .catch(() => setStoredToken(null));
  }, []);

  useEffect(() => {
    if (!activeWs) return;
    void refreshWorkspaceData(activeWs);
  }, [activeWs]);

  useEffect(() => {
    return () => unsubscribeRef.current?.();
  }, []);

  async function refreshWorkspaceData(wsId: string) {
    const [sesRes, aprRes, costRes] = await Promise.all([
      api.listSessions(wsId),
      api.listApprovals(wsId),
      api.costAnalytics(wsId),
    ]);
    setSessions(sesRes.sessions);
    setApprovals(aprRes.approvals);
    setCost(costRes);
    if (!activeSession && sesRes.sessions[0]) {
      setActiveSession(sesRes.sessions[0].id);
    }
  }

  async function handleAuth(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    try {
      if (isRegister) {
        const res = await api.register(email, name, password);
        setStoredToken(res.access_token);
        setUser(res.user);
        setWorkspaces([res.default_workspace]);
        setActiveWs(res.default_workspace.id);
      } else {
        const res = await api.login(email, password);
        setStoredToken(res.access_token);
        setUser(res.user);
        setWorkspaces(res.workspaces);
        if (res.workspaces[0]) setActiveWs(res.workspaces[0].id);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  async function handleNewSession() {
    if (!activeWs) return;
    const res = await api.createSession(activeWs, `Session ${sessions.length + 1}`);
    setSessions((prev) => [res.session, ...prev]);
    setActiveSession(res.session.id);
    setEvents([]);
    setActiveRun(null);
  }

  function attachStream(runId: string, startSeq: number) {
    unsubscribeRef.current?.();
    unsubscribeRef.current = subscribeRunStream(
      runId,
      startSeq,
      (ev) => {
        setEvents((prev) => (prev.some((x) => x.seq === ev.seq) ? prev : [...prev, ev]));
        if (
          ev.event_type === "approval_required" ||
          ev.event_type === "run_completed" ||
          ev.event_type === "run_failed"
        ) {
          void refreshWorkspaceData(activeWs);
        }
      },
      (err) => setError(err.message)
    );
  }

  async function handleSubmitPrompt(e: React.FormEvent) {
    e.preventDefault();
    if (!activeSession || !prompt.trim()) return;
    setError(null);
    setEvents([]);
    const idemKey = `ui-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    try {
      const res = await api.createRun(activeSession, prompt, idemKey);
      setActiveRun(res.run);
      attachStream(res.run.id, 0);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  async function handleApprovalDecision(approval: ApprovalRequest, approved: boolean) {
    setError(null);
    try {
      const res = await api.decideApproval(approval.id, approved, approved ? "Approved in UI" : "Rejected in UI");
      setActiveRun(res.run);
      const lastSeq = events.length > 0 ? events[events.length - 1].seq : 0;
      attachStream(res.run.id, lastSeq);
      await refreshWorkspaceData(activeWs);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  if (!user) {
    return (
      <div style={{ display: "grid", placeItems: "center", minHeight: "100vh" }}>
        <form onSubmit={handleAuth} className="card" style={{ width: 380, display: "grid", gap: 12 }}>
          <h2 style={{ margin: 0 }}>AgentForge Workbench</h2>
          <p style={{ margin: 0, color: "var(--muted)", fontSize: 13 }}>
            生产级 AI Agent 运行时（Event Sourcing · SSE 断点续传 · 容器沙箱 · 审批流）
          </p>
          {isRegister && (
            <input value={name} onChange={(e) => setName(e.target.value)} placeholder="Name" required />
          )}
          <input value={email} onChange={(e) => setEmail(e.target.value)} placeholder="Email" type="email" required />
          <input
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="Password"
            type="password"
            required
          />
          {error && <div style={{ color: "var(--danger)", fontSize: 13 }}>{error}</div>}
          <button className="btn" type="submit">
            {isRegister ? "注册并进入工作台" : "登录"}
          </button>
          <button
            className="btn secondary"
            type="button"
            onClick={() => setIsRegister((v) => !v)}
          >
            {isRegister ? "已有账号？去登录" : "没有账号？去注册"}
          </button>
        </form>
      </div>
    );
  }

  const pendingApproval = approvals[0] ?? null;

  return (
    <div className="layout">
      <aside className="sidebar">
        <h3 style={{ marginTop: 0 }}>AgentForge</h3>
        <div style={{ fontSize: 12, color: "var(--muted)", marginBottom: 12 }}>
          {user.name} ({user.role})
        </div>
        <button className="btn" style={{ width: "100%", marginBottom: 12 }} onClick={handleNewSession}>
          + 新建会话
        </button>
        <div style={{ display: "grid", gap: 6 }}>
          {sessions.map((s) => (
            <button
              key={s.id}
              className="btn secondary"
              style={{
                textAlign: "left",
                border: s.id === activeSession ? "1px solid var(--accent)" : "1px solid transparent",
              }}
              onClick={() => setActiveSession(s.id)}
            >
              {s.title}
            </button>
          ))}
        </div>
      </aside>

      <main className="main">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <div>
            <strong>实时事件流（SSE Last-Event-ID 断点续传）</strong>
            {activeRun && (
              <span className="badge" style={{ marginLeft: 10 }}>
                {activeRun.id} · Trace {activeRun.trace_id}
              </span>
            )}
          </div>
          <button
            className="btn secondary"
            onClick={() => {
              setStoredToken(null);
              setUser(null);
            }}
          >
            退出
          </button>
        </div>

        {error && <div className="card" style={{ borderColor: "var(--danger)", color: "var(--danger)" }}>{error}</div>}

        <div className="event-list">
          {events.map((ev) => (
            <div key={ev.seq} className="card">
              <div style={{ display: "flex", justifyContent: "space-between" }}>
                <span className="badge">#{ev.seq} {ev.event_type}</span>
                <span style={{ fontSize: 11, color: "var(--muted)" }}>
                  {new Date(ev.created_at * 1000).toLocaleTimeString()}
                </span>
              </div>
              <pre>{JSON.stringify(ev.payload, null, 2)}</pre>
            </div>
          ))}
        </div>

        <form onSubmit={handleSubmitPrompt} style={{ display: "flex", gap: 10 }}>
          <input
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            placeholder="输入工程任务（含 write/shell 将触发高危审批挂起）..."
          />
          <button className="btn" type="submit" disabled={!activeSession}>
            发送
          </button>
        </form>
      </main>

      <aside className="inspector">
        <h4 style={{ marginTop: 0 }}>可观测 & 成本账本</h4>
        {cost && (
          <div className="card" style={{ display: "grid", gap: 6, fontSize: 13 }}>
            <div>总运行次数：<strong>{cost.total_runs}</strong></div>
            <div>Prompt Tokens：<strong>{cost.total_prompt_tokens}</strong></div>
            <div>Cached Tokens：<strong>{cost.total_cached_tokens}</strong></div>
            <div>Prompt Cache 命中率：<strong>{(cost.cache_hit_rate * 100).toFixed(1)}%</strong></div>
            <div>累计成本：<strong>${cost.total_cost_usd.toFixed(6)}</strong></div>
          </div>
        )}
        <h4>待审批高危操作 ({approvals.length})</h4>
        {approvals.map((a) => (
          <div key={a.id} className="card" style={{ borderColor: "var(--warn)", marginBottom: 8 }}>
            <div style={{ fontWeight: 600 }}>{a.tool_name}</div>
            <div style={{ fontSize: 12, color: "var(--muted)" }}>{a.risk_reason}</div>
          </div>
        ))}
      </aside>

      {pendingApproval && (
        <div className="modal-backdrop">
          <div className="modal">
            <h3 style={{ marginTop: 0, color: "var(--warn)" }}>高危工具执行审批（Human-in-the-Loop）</h3>
            <p style={{ fontSize: 13 }}>{pendingApproval.risk_reason}</p>
            <div>工具名：<code>{pendingApproval.tool_name}</code></div>
            <pre>{JSON.stringify(pendingApproval.arguments, null, 2)}</pre>
            <div style={{ display: "flex", gap: 10, justifyContent: "flex-end", marginTop: 14 }}>
              <button
                className="btn danger"
                onClick={() => handleApprovalDecision(pendingApproval, false)}
              >
                拒绝执行
              </button>
              <button
                className="btn ok"
                onClick={() => handleApprovalDecision(pendingApproval, true)}
              >
                批准并断点续跑
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
