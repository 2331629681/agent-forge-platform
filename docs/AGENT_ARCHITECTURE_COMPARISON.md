# 五大一线 Coding & General Agent 源码六大模块横向拆解报告

> 覆盖对象：**OpenClaw**（`openclaw/openclaw`）、**Pi Agent**（`earendil-works/pi`）、**DeepSeek Harness**（`deepseek-ai/deepseek-harness`，简称 `dsh`）、**OpenAI Codex CLI**（`openai/codex`）、**Claude Code**（Anthropic 公开工程架构与实测拆解）。
> 目标：跳出目录细枝末节，按 **6 大核心工程模块** 横向对比架构取舍，并沉淀为 **AgentForge** 的架构决策（ADR）。

---

## 一、全景架构定位速览

| 项目 | 主力语言 | 核心架构范式 | 最值得偷师的王牌设计 |
| :--- | :--- | :--- | :--- |
| **OpenClaw** | TypeScript (`pnpm` Monorepo) | **Hub-and-Spoke 控制面**（`Gateway` + `Pi Agent Runtime`） | Gateway 信任边界、多渠道接入、JSONL 持久化、文件驱动记忆（`SOUL.md`/`MEMORY.md`）、工具输出密钥脱敏 |
| **Pi Agent** | TypeScript Monorepo | **极简分层内核**（`pi-ai` / `pi-agent-core` / `pi-coding-agent` / `pi-tui`） | 极其克制的四层解耦：模型统一抽象与状态循环彻底独立于 UI 和扩展包 |
| **DeepSeek Harness (`dsh`)** | TypeScript (Node.js) | **Cordis 微内核，“万物皆插件”** | 模型/工具/记忆/甚至 Agent Loop 均可热插拔；**Append-only Event Sourcing** 将运行时与持久化完全解耦 |
| **OpenAI Codex CLI** | Rust 核心 + TS TUI | **OS 内核级安全沙箱 + 本地补丁引擎** | macOS Seatbelt (SBPL) / Linux Bubblewrap+Landlock+seccomp / Windows Restricted Token 多平台内核级隔离 + `apply_patch` 规范路径校验 |
| **Claude Code** | TypeScript (Node.js) | **Prefix Reuse Machine（前缀缓存复用机）** | 92%–97% Prompt Cache 前缀复用、按需上下文加载、确定性生命周期 Hooks、Subagent 隔离、读写分层审批 |

---

## 二、六大核心模块深度横向对比

### 模块 1：Agent Loop & 状态机（工具并行、写屏障与错误自愈）
- **Pi Agent & OpenClaw**：
  - `pi-agent-core` 维护极简的 `Turn → Model Stream → Tool Calls → Append Result → Next Turn` 循环，不包含任何业务耦合；OpenClaw 在 `packages/agent` 直接嵌入 Pi 运行时，把渠道接入、鉴权和会话路由全部上移到 `packages/gateway`。
- **DeepSeek Harness**：
  - 连核心 Loop 本身都封装成 Cordis Plugin，通过向总线发射 `turn/start`、`tool/call`、`tool/result` 等类型化事件驱动状态推进，支持无头模式（Headless）、Web UI 与 SDK 复用同一套内核。
- **Claude Code & Codex**：
  - 明确区分**只读安全操作**（文件读、grep、glob、状态查询 → 可自动放行并**并行执行**）与**状态变更操作**（文件写、Patch、Shell 执行 → **串行屏障** + 审批门控），避免并发写导致的文件竞态或损坏。
- **AgentForge 落地决策（ADR-01）**：
  - 采用 **“只读工具并发（`asyncio.gather`）+ 写操作串行屏障（Write Barrier）+ 显式状态机（`PENDING → RUNNING → WAITING_APPROVAL → COMPLETED / FAILED`）”**，并引入数据库 `version` **乐观锁**防止多 Worker 并发覆盖状态。

---

### 模块 2：Context & Prompt Cache 管理

#### 1) 五家共同铁律：前缀绝对不可变（Immutable Prefix）
- **Claude Code**：实测 92%–97% 的前缀命中 Prompt Cache。秘诀是把**静态内容**（System Prompt、工具 Schema 定义、项目规范 `CLAUDE.md`）严格固定在消息最前部，动态内容（工具输出、多轮交互）严格只追加（Append-only）到尾部；**任何对历史前缀的改写（哪怕插一个时间戳或提前做摘要替换）都会直接击穿 KV Cache**。
- **DeepSeek Harness & Codex**：同样遵循尾部追加原则，尽量延后破坏前缀的操作。

#### 2) 常见上下文压缩（Compaction）策略分类与选型矩阵
| 压缩策略 | 原理 | 对 Prompt Cache 影响 | 优点 | 缺点与适用边界 |
| :--- | :--- | :--- | :--- | :--- |
| **1. 工具输出截断 / 大输出落盘（Observation Offloading）** | 超过阈值（如 4KB）的日志/文件内容直接写磁盘 Artifact，上下文只留首尾预览 + 文件路径 | **零破坏**（仅作用于新追加的尾部消息） | 性价比最高、不失真（需要时可按行重读）、无额外 LLM 成本 | 无法解决超长多轮对话本身增长 |
| **2. 历史工具输出折叠（Tool Result Clearing / Masking）** | 将 N 轮以前的冗长工具返回替换为极短占位符（如 `[omitted 12KB output]`），保留近期完整窗口 | 中等（改写旧位置会击穿该点之后缓存，适合批量触发而非每轮触发） | 不需要调摘要 LLM、无幻觉风险 | 丢失早期细节，需配合关键文件重读 |
| **3. LLM 结构化摘要压缩（Structured Compaction）** | 接近上下文窗口上限（如 80%–85%）时，用专门 Prompt 提取“目标/已改文件/未决错误/关键约束”替换旧历史 | **高破坏**（改写前缀导致下一次全量重算 Prefill，若触发频繁会产生“压缩抖动”使费用反增 2–3 倍） | 压缩率极高，能把接近溢出的长任务拉回安全区 | 成本高、可能丢失关键报错细节；**必须配合高阈值防抖（Hysteresis）仅作兜底** |
| **4. Subagent 上下文隔离** | 把高噪音探索任务（搜代码、查日志）派发给独立 Subagent，主线程只接收精炼结论 | **保护主线程前缀** | 主线程上下文保持干净，显著降低主 Agent 输入长度 | 总 Token 不一定下降，仅适合噪音极大的探索子任务 |

#### 3) 如何应对长上下文中的“注意力丢失（Lost-in-the-Middle）”？
1. **结构化任务锚点（Recency Recitation / Todo Re-injection）**：在长任务推进过程中，通过系统提醒或只读状态工具把当前子目标、约束与未完成清单**重述到上下文尾部（Recency 区域）**，利用 Transformer 对首尾注意力权重更高的特性（U 型曲线）。
2. **控制噪音源头（大输出落盘）**：把 1MB 级别的构建日志/测试输出拦截在上下文之外，只保留报错行与堆栈摘要，避免注意力被无关日志稀释。
3. **Just-in-Time 检索替代全量灌入**：像 Claude Code / Codex 一样，不把整个仓库塞进 Prompt，而是通过 `grep`/`read_file(start_line, end_line)` 按需精准读取。
4. **状态外置化（Externalized Memory）**：参考 OpenClaw 的 `MEMORY.md` / `AGENTS.md` 或计划文件（Plan Artifact），把关键决策持久化到外部文件/数据库而非依赖模型“记住”50 轮前的对话。

---

### 模块 3：Session 持久化 & 回放（JSONL vs Event Sourcing vs DB+Streams）
- **OpenClaw**：本地 `~/.openclaw/agents/<id>/sessions/` 下用 **结构化 JSON 状态 + `.jsonl` 追加日志** 保存会话轨迹，重启后通过重放 JSONL 恢复上下文。
- **DeepSeek Harness**：最优雅的架构演进——`dsh-session` 在内存中维护 **Append-only Event Stream（`SessionEventMap`）**，消息历史不是静态存死的，而是由事件流派生（Derived）；持久化层作为独立 Cordis 插件订阅 `session/event` 异步落盘（JSON 或 DB），**核心循环与存储实现零耦合**。
- **Codex CLI**：本地结构化状态存储（SQLite/本地事件流），支持会话恢复与压缩快照。
- **AgentForge 落地决策（ADR-02）**：
  - 面向生产级多用户 Web 服务，采用 **PostgreSQL `session_events`（带严格单调递增 `seq` 的 Append-only 事件表）+ Redis Event Bus**。
  - **直接收益**：天然支撑 **SSE `Last-Event-ID` 断点续传**（页面刷新/断网重连只需查 `WHERE seq > last_event_id` 增量补帧）、支持任意时间点回放与离线评测（Trajectory Replay），且支持多实例无状态水平扩展。

---

### 模块 4：沙箱与权限边界（安全隔离的三个演进代际）
1. **第 1 代：进程级约束（白名单 + 路径规范化 + 超时杀进程树）**
   - 代表：早期 CLI Agent、本地轻量化 Harness / OpenClaw 基础 exec 策略。
   - **关键细节（OpenClaw 亮点）**：除了限制命令，还必须对工具输出流做 **Secret Scrubbing（密钥脱敏）**，防止命令不小心打印 `API_KEY` / Token 并泄露给模型厂商；同时要注意 **符号链接/相对路径逃逸**（参考 Codex `apply_patch` 的 *Overpatch* 漏洞教训，必须先 `realpath` 规范化再校验前缀）。
2. **第 2 代：OS 内核级沙箱（无虚拟化开销的强隔离）**
   - 代表：**OpenAI Codex CLI**。
   - macOS 使用 `sandbox-exec` + 动态生成 SBPL（默认拒绝，仅放行工作区与临时目录，读写与网络权限解耦）；
   - Linux 使用 **Bubblewrap (`bwrap`) + Landlock + seccomp-BPF + `no_new_privs`**（只读根文件系统 + Bind-mount 工作区 + 禁用提权与非法系统调用）；
   - Windows 使用 Restricted Token + AppContainer + Job Objects。
3. **第 3 代：多租户容器 / MicroVM 沙箱（云端 Agent Infra 标配）**
   - 代表：E2B、Modal、大厂沙箱云平台。
   - 借助 Docker（`--network=none --read-only --cap-drop=ALL --pids-limit --cpus --memory`）/ Kata / Firecracker 实现租户间内核与文件系统隔离，配合镜像预热池实现秒级启动与自动回收。
- **AgentForge 落地决策（ADR-03）**：
  - 抽象统一 `SandboxBackend` 接口：生产环境默认 `DockerSandbox`（无网络、只读根文件系统、CPU/内存/PID 限额、退出即清理），本地无 Docker 环境自动降级为增强版 `ProcessSandbox`（路径规范化锁死 + 命令策略分级 + 超时强杀进程树 + 输出正则密钥脱敏）。

---

### 模块 5：扩展性架构（MCP、Skills、Plugin 微内核与 Hooks）
- **OpenClaw**：`Gateway` 渠道插件 + `SDK` 扩展 + `SOUL.md`/`AGENTS.md` 文件注入。
- **Pi Agent**：`pi install` 包注册体系，工具/主题/MCP 适配器均按扩展安装。
- **DeepSeek Harness**：**Cordis 依赖注入微内核**（插件通过 `inject: ["sessions"]` 声明依赖、通过 `ctx.on(...)` 订阅事件），连存储引擎都可通过 `cordis.patch.yml` 热替换。
- **Claude Code**：**确定性生命周期 Hooks**（`PreToolUse` / `PostToolUse` / `PostToolUseFailure` / `Stop`）——把“不能靠 Prompt 祈祷模型遵守的硬规则”（如禁止某命令、写完代码自动跑 linter、停机前强制验收）变成确定性代码拦截。
- **AgentForge 落地决策（ADR-04）**：
  - 内置 `ToolRegistry` + 确定性 `HookManager`（`pre_tool_use` 风险判定与权限门控、`post_tool_use` 大输出落盘与密钥脱敏），同时保留开放式插件注册接口。

---

### 模块 6：Multi-Agent / Subagent 协作与成本控制
- **Claude Code**：主线程将高噪音探索（Explore/Plan）派给独立上下文的 Subagent，只回传摘要。
- **Antigravity Orchestrator**：Planner（高推理模型如 Neon/Carbon，只读分析与规划）+ Executor（极速低价模型如 Hydrogen，写代码跑测试），失败自动退回 Planner 修正——在保证成功率的同时压缩单次 Token 成本与延迟。
- **实测工程权衡（ADR-05）**：基准测试表明，无条件开启 Subagent 虽可降低主 Agent 输入约 36%，但总 Token 消耗基本持平。因此在生产平台上，Subagent 应配合**异构模型路由**（主线程用强推理模型、Subagent 用低成本模型）并在**高噪音探索场景**按需触发，才能真正实现降本增效。
