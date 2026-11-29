<div align="center">

# AgentForge

**Production-grade multi-tenant AI Agent runtime and full-stack workbench — combining an Agent Harness with Event Sourcing, SSE resume, Redis concurrency governance, HITL checkpoints, and dual-mode sandboxing.**

<p>
  <a href="README_ZH.md">简体中文</a> ·
  <a href="docs/AGENT_ARCHITECTURE_COMPARISON.md">Architecture ADR Report</a> ·
  <a href="#system-architecture">Architecture</a> ·
  <a href="#quick-start">Quick Start</a>
</p>

<p>
  <a href="https://github.com/Daemon0228/agent-forge-platform/actions/workflows/ci.yml"><img src="https://github.com/Daemon0228/agent-forge-platform/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776ab?style=flat-square" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/Backend-FastAPI_%7C_PostgreSQL_%7C_Redis-0f766e?style=flat-square" alt="Backend" />
  <img src="https://img.shields.io/badge/Frontend-React_19_%7C_TypeScript-2563eb?style=flat-square" alt="Frontend" />
  <img src="https://img.shields.io/badge/Sandbox-Docker_%2F_Process-dc2626?style=flat-square" alt="Sandbox" />
  <img src="https://img.shields.io/badge/License-MIT-475569?style=flat-square" alt="MIT License" />
</p>

</div>

---

## Why AgentForge?

Most demo Agent repositories stop at a single-user CLI loop. Moving an Agent Harness to production introduces a completely different class of problems: **multi-tenant isolation, concurrent state overwrites, broken SSE streams on refresh, Prompt Cache thrashing, untrusted shell execution, and human approval pause/resume**.

**AgentForge** bridges that gap by uniting battle-tested architectural patterns from **Claude Code**, **OpenAI Codex CLI**, **OpenClaw**, **Pi Agent**, and **DeepSeek Harness** into one runnable, testable, zero-external-dependency-friendly full-stack platform (see [docs/AGENT_ARCHITECTURE_COMPARISON.md](docs/AGENT_ARCHITECTURE_COMPARISON.md) for the full 6-module ADR comparison).

---

## System Architecture

```mermaid
flowchart TB
    UI["React 19 + TypeScript Workbench<br/>(Last-Event-ID SSE Client & HITL Approval Modal)"] --> NX["Nginx Reverse Proxy<br/>(proxy_buffering off / X-Accel-Buffering: no)"]
    NX --> API["FastAPI Multi-Tenant API<br/>(PBKDF2 + HS256 JWT + Workspace RBAC)"]

    API --> REDIS["Coordination Layer<br/>(Redis 7 / In-Memory Fallback)<br/>Sliding-Window Rate Limit · Idempotency-Key · Session Lock · EventBus"]
    API --> DB["Persistence Layer<br/>(PostgreSQL 16 / SQLite Fallback)<br/>Append-Only session_events · agent_runs.version Optimistic Lock · token_ledger"]

    API --> RT["Agent Runtime Engine"]
    subgraph Runtime["Agent Harness Runtime"]
        RT --> BAR["Tool Scheduler<br/>Read-Only Parallel (asyncio.gather)<br/>Write Serial Barrier + Pydantic v2 Validation"]
        RT --> CTX["Prompt Cache & Context Manager<br/>Large Output Artifact Offload + Hysteresis Compaction"]
        RT --> HITL["Deterministic Hooks & HITL<br/>WAITING_APPROVAL Checkpoint -> Resume"]
    end

    BAR --> SB["Dual-Mode Sandbox<br/>DockerSandbox (--network=none --read-only --cap-drop=ALL)<br/>ProcessSandbox (realpath lock, command policy, tree kill, secret scrub)"]
```

### Human-in-the-Loop Checkpoint & SSE Resume Flow

```mermaid
sequenceDiagram
    participant Client as React Workbench
    participant API as FastAPI + EventBus
    participant Runtime as Agent Runtime
    participant DB as session_events / agent_runs

    Client->>API: POST /sessions/{id}/runs (Idempotency-Key)
    API->>Runtime: Execute Read-Only Tool Batch (Parallel)
    Runtime->>DB: Append monotonic seq events
    Runtime->>DB: Hit write/shell tool -> Persist WAITING_APPROVAL checkpoint
    API-->>Client: SSE event: approval_required (id: seq)
    Note over Client,API: Page refresh / disconnect -> reconnect with Last-Event-ID
    Client->>API: GET /runs/{id}/stream (Last-Event-ID: seq)
    API-->>Client: Incremental replay (WHERE seq > Last-Event-ID)
    Client->>API: POST /approvals/{id}/decision (approved: true)
    API->>Runtime: Resume from checkpoint (Optimistic Lock check)
    Runtime->>DB: Execute guarded write -> COMPLETED
    API-->>Client: SSE event: run_completed
```

---

## Key Capabilities

| Layer | Implementation Details |
| :--- | :--- |
| **Multi-Tenant Auth & Security** | PBKDF2-HMAC-SHA256 password hashing, HS256 JWT, RBAC (`admin` / `member` / `viewer`), workspace-scoped access isolation |
| **Event Sourcing & Optimistic Locking** | Append-only `session_events` with monotonic `seq` enabling exact `Last-Event-ID` SSE replay; `agent_runs.version` optimistic locking prevents stale worker overwrites |
| **Concurrency Governance** | Sliding-window rate limiting (HTTP 429 + `Retry-After`), `Idempotency-Key` deduplication, per-session locking, real-time EventBus (Redis in prod, zero-dependency in-memory locally) |
| **Agent Harness Runtime** | Read-only tool parallelism (`asyncio.gather`), write serial barrier, Pydantic v2 schema validation, deterministic Pre/PostToolUse hooks, HITL `WAITING_APPROVAL` checkpoint/resume |
| **Prompt Cache Protection** | Immutable prefix preservation: oversized outputs automatically offload to disk artifacts with head/tail previews; cooldown hysteresis prevents compaction thrashing |
| **Hardened Dual Sandbox** | `DockerSandbox` (`--network=none --read-only --cap-drop=ALL --pids-limit=64`) with automatic fallback to `ProcessSandbox` (path traversal lock, dangerous command policy, process-tree kill, regex secret scrubbing) |
| **Observability & Load Testing** | `X-Trace-ID` propagation, SQL cost & cache-hit analytics ledger (`token_ledger`), plus `k6`, `Locust`, and local `asyncio` concurrency benchmarks |

---

## Repository Layout

```text
agent-forge-platform/
├── backend/
│   ├── app/
│   │   ├── main.py              # FastAPI endpoints, SSE Last-Event-ID stream, metrics
│   │   ├── security.py          # PBKDF2, JWT, Workspace RBAC
│   │   ├── db/                  # Event Sourcing store, optimistic lock, SQL cost analytics
│   │   ├── cache/               # Redis / in-memory rate limit, idempotency, session lock, EventBus
│   │   └── runtime/             # Agent loop, tool barriers, context offload, hooks, Docker/Process sandbox
│   └── tests/test_platform_e2e.py
├── frontend/                    # React 19 + TypeScript + Vite workbench
├── deploy/
│   ├── migrations/001_init_schema.sql
│   └── nginx/nginx.conf         # Unbuffered SSE reverse proxy config
├── loadtest/                    # k6, Locust, and local asyncio concurrency benchmarks
├── docs/AGENT_ARCHITECTURE_COMPARISON.md
└── docker-compose.yml
```

---

## Quick Start

### 1. Run Full End-to-End Test Suite (Zero External Dependencies)

```bash
cd backend
python -m pip install -r requirements.txt
python -m pytest -v
```

Verified E2E test coverage (6/6 passing):
- Auth, RBAC, and cross-workspace tenant isolation
- `Idempotency-Key` deduplication and sliding-window HTTP 429 rate limiting
- `agent_runs.version` optimistic lock conflict detection
- HITL `WAITING_APPROVAL` interrupt/resume, SSE `Last-Event-ID` incremental replay, and SQL cache-hit cost analytics
- Sandbox path traversal defense, command policy, regex secret scrubbing, and hardened Docker args
- Tool read/write barrier batching, artifact offloading, and compaction cooldown hysteresis

### 2. Run Local Concurrency Benchmark

```bash
python loadtest/async_bench.py
```

### 3. Start Backend & Full Stack

```bash
# Local backend (auto-uses SQLite + in-memory coordination + SimulatedCodingLLM if no API key)
cd backend
uvicorn app.main:app --reload --port 8000

# Full production stack (PostgreSQL + Redis + Backend + Frontend + Nginx)
docker compose up --build
# Open http://localhost:8080
```

## License

Released under the [MIT License](LICENSE).
