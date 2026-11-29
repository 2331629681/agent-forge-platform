<div align="center">

# AgentForge

**生产级多租户 AI Agent 运行时与全栈工作台：将 Agent Harness 与事件溯源、SSE 断线补帧、Redis 并发治理、人工审批断点续跑及双模沙箱融为一体。**

<p>
  <a href="README.md">English</a> ·
  <a href="docs/AGENT_ARCHITECTURE_COMPARISON.md">五大一线 Agent 架构横向拆解报告</a> ·
  <a href="#系统架构">系统架构</a> ·
  <a href="#本地快速验证">快速开始</a>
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

## 项目定位

**AgentForge** 是一个将 **Agent Harness 运行时内核** 与 **生产级多租户全栈工程底座** 结合的完整开源参考实现，系统吸收了 **Claude Code**、**OpenAI Codex CLI**、**OpenClaw**、**Pi Agent** 与 **DeepSeek Harness** 的核心架构设计（完整六大模块对比与 ADR 决策见 [docs/AGENT_ARCHITECTURE_COMPARISON.md](docs/AGENT_ARCHITECTURE_COMPARISON.md)）。

项目默认提供**本地零外部依赖降级运行模式**（SQLite + 内存协调层 + 内置模拟 LLM + 进程沙箱），克隆后 10 秒内即可跑通全套端到端测试与并发压测；同时提供完整的 `docker-compose.yml`、PostgreSQL DDL、Redis 协调层与无缓冲 Nginx SSE 反代配置。

---

## 系统架构

```mermaid
flowchart TB
    UI["React 19 + TypeScript 工作台<br/>(支持 Last-Event-ID 重连与高危审批弹窗)"] --> NX["Nginx 反向代理<br/>(关闭 SSE 缓冲: proxy_buffering off)"]
    NX --> API["FastAPI 多租户服务<br/>(PBKDF2 + HS256 JWT + Workspace RBAC)"]

    API --> REDIS["高并发协调层<br/>(Redis 7 / 本地内存降级)<br/>滑动窗口限流 · Idempotency-Key 幂等 · Session 锁 · EventBus"]
    API --> DB["持久化层<br/>(PostgreSQL 16 / SQLite 降级)<br/>Append-only session_events · agent_runs.version 乐观锁 · token_ledger"]

    API --> RT["Agent Runtime 引擎"]
    subgraph Runtime["Agent Harness 核心运行时"]
        RT --> BAR["读写分离调度器<br/>只读工具并发 (asyncio.gather)<br/>写操作串行屏障 + Pydantic v2 强校验"]
        RT --> CTX["Prompt Cache 前缀保护<br/>大输出落盘 Artifact 预览 + 防抖阈值兜底压缩"]
        RT --> HITL["确定性 Hooks 与 HITL 审批<br/>WAITING_APPROVAL 持久化挂起 -> 断点续跑"]
    end

    BAR --> SB["双模式安全沙箱<br/>DockerSandbox (--network=none --read-only --cap-drop=ALL)<br/>ProcessSandbox (路径锁定 / 命令策略 / 杀进程树 / 密钥脱敏)"]
```

---

## 核心工程特性

1. **多租户鉴权与越权防护**：PBKDF2-HMAC-SHA256 密码哈希 + HS256 JWT + RBAC（`admin`/`member`/`viewer`）+ Workspace 级资源隔离。
2. **Event Sourcing + 乐观锁持久化**：
   - `session_events` 追加写事件表（单调递增 `seq`），天然支撑 **SSE `Last-Event-ID` 精准断线补帧** 与轨迹回放；
   - `agent_runs.version` 乐观锁防止多 Worker 并发覆盖状态；
   - `token_ledger` 账本表支持索引友好的 SQL 聚合与 Prompt Cache 命中率监控。
3. **高并发协调治理**：滑动窗口限流（HTTP 429 + `Retry-After`）、`Idempotency-Key` 幂等去重、Session 级分布式锁与实时 EventBus。
4. **生产级 Agent Runtime**：
   - 只读工具并发 + 写操作串行屏障 + Pydantic v2 Schema 强校验；
   - **Human-in-the-Loop 高危审批挂起与断点续跑**（`WAITING_APPROVAL` 持久化 Checkpoint → 前端审批 → 续跑完成）；
   - **Prompt Cache 前缀保护**：大输出自动落盘仅返回首尾预览，配合防抖冷却机制杜绝压缩抖动；
   - **双模沙箱**：生产 `DockerSandbox`（禁网、只读根文件系统、禁用 Capabilities、PID 限额），本地无 Docker 自动降级 `ProcessSandbox`。
5. **全栈交付与压测验证**：React 19 + TS 前端工作台、关闭 SSE 缓冲的 Nginx 反代、`docker-compose.yml` 与 `k6` / `Locust` / `asyncio` 压测脚本。

---

## 本地快速验证

```bash
# 1. 运行全套端到端自动化测试（零外部依赖，6/6 用例直接跑通）
cd backend
python -m pip install -r requirements.txt
python -m pytest -v

# 2. 运行本地 10 租户异步并发压测（输出 RPS 与 P50/P95/P99）
cd ..
python loadtest/async_bench.py

# 3. 启动本地后端服务
cd backend
uvicorn app.main:app --reload --port 8000
```

### 生产容器一键启动

```bash
docker compose up --build
# 访问 http://localhost:8080
```

## License

[MIT License](LICENSE)
