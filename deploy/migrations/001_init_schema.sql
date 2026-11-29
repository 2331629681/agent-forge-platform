-- Production PostgreSQL 16 schema for AgentForge Platform
-- Features: Multi-tenant RBAC, Optimistic Locking (version), Append-Only Event Sourcing (BIGSERIAL seq),
-- and composite indexes aligned with range-based SQL analytics queries.

CREATE TABLE IF NOT EXISTS users (
    id              VARCHAR(32) PRIMARY KEY,
    email           VARCHAR(128) NOT NULL UNIQUE,
    name            VARCHAR(80)  NOT NULL,
    password_hash   TEXT         NOT NULL,
    role            VARCHAR(16)  NOT NULL DEFAULT 'member',
    created_at      BIGINT       NOT NULL
);

CREATE TABLE IF NOT EXISTS workspaces (
    id              VARCHAR(32) PRIMARY KEY,
    name            VARCHAR(120) NOT NULL,
    owner_user_id   VARCHAR(32)  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at      BIGINT       NOT NULL
);

CREATE TABLE IF NOT EXISTS workspace_members (
    workspace_id    VARCHAR(32) NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id         VARCHAR(32) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role            VARCHAR(16) NOT NULL DEFAULT 'member',
    joined_at       BIGINT      NOT NULL,
    PRIMARY KEY (workspace_id, user_id)
);

CREATE TABLE IF NOT EXISTS sessions (
    id              VARCHAR(32) PRIMARY KEY,
    workspace_id    VARCHAR(32)  NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id         VARCHAR(32)  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title           VARCHAR(160) NOT NULL,
    status          VARCHAR(24)  NOT NULL DEFAULT 'ACTIVE',
    created_at      BIGINT       NOT NULL,
    updated_at      BIGINT       NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_ws_updated ON sessions (workspace_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS agent_runs (
    id              VARCHAR(32) PRIMARY KEY,
    session_id      VARCHAR(32) NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    workspace_id    VARCHAR(32) NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id         VARCHAR(32) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    prompt          TEXT        NOT NULL,
    status          VARCHAR(24) NOT NULL,
    version         INTEGER     NOT NULL DEFAULT 1, -- Optimistic lock column
    trace_id        VARCHAR(32) NOT NULL,
    checkpoint_json JSONB,
    final_answer    TEXT,
    error_message   TEXT,
    created_at      BIGINT      NOT NULL,
    updated_at      BIGINT      NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_session_created ON agent_runs (session_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_ws_status ON agent_runs (workspace_id, status);

CREATE TABLE IF NOT EXISTS session_events (
    seq             BIGSERIAL   PRIMARY KEY,
    run_id          VARCHAR(32) NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    session_id      VARCHAR(32) NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    event_type      VARCHAR(48) NOT NULL,
    payload_json    JSONB       NOT NULL,
    created_at      BIGINT      NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run_seq ON session_events (run_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_session_seq ON session_events (session_id, seq);

CREATE TABLE IF NOT EXISTS approval_requests (
    id              VARCHAR(32) PRIMARY KEY,
    run_id          VARCHAR(32) NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    workspace_id    VARCHAR(32) NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    tool_name       VARCHAR(64) NOT NULL,
    arguments_json  JSONB       NOT NULL,
    risk_reason     TEXT        NOT NULL,
    status          VARCHAR(16) NOT NULL DEFAULT 'PENDING',
    decided_by      VARCHAR(32) REFERENCES users(id),
    decision_note   TEXT,
    created_at      BIGINT      NOT NULL,
    decided_at      BIGINT
);
CREATE INDEX IF NOT EXISTS idx_approvals_ws_status ON approval_requests (workspace_id, status);

CREATE TABLE IF NOT EXISTS token_ledger (
    id                  VARCHAR(32) PRIMARY KEY,
    workspace_id        VARCHAR(32) NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id             VARCHAR(32) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    run_id              VARCHAR(32) NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    model               VARCHAR(64) NOT NULL,
    prompt_tokens       INTEGER     NOT NULL,
    cached_tokens       INTEGER     NOT NULL DEFAULT 0,
    completion_tokens   INTEGER     NOT NULL,
    cost_usd            NUMERIC(12, 6) NOT NULL,
    created_at          BIGINT      NOT NULL
);
-- Covering-friendly composite indexes for date-range & per-user spend aggregation
CREATE INDEX IF NOT EXISTS idx_ledger_ws_created ON token_ledger (workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ledger_user_created ON token_ledger (user_id, created_at DESC);
