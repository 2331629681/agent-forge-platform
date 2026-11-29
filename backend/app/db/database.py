"""Async relational persistence layer with Event Sourcing & Optimistic Locking.

Uses SQLite (WAL mode + strict foreign keys + explicit transactions) locally so the
full platform and test suite run with zero external infrastructure, while keeping SQL
schema and semantics aligned with `deploy/migrations/001_init_schema.sql` (PostgreSQL).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any


class OptimisticLockError(RuntimeError):
    """Raised when an agent_run update encounters a stale version number."""


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    owner_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS workspace_members (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'member',
    joined_at INTEGER NOT NULL,
    PRIMARY KEY (workspace_id, user_id)
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_ws_updated ON sessions(workspace_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS agent_runs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL, -- PENDING, RUNNING, WAITING_APPROVAL, COMPLETED, FAILED, REJECTED
    version INTEGER NOT NULL DEFAULT 1, -- Optimistic locking version
    trace_id TEXT NOT NULL,
    checkpoint_json TEXT,
    final_answer TEXT,
    error_message TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_session_created ON agent_runs(session_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_ws_status ON agent_runs(workspace_id, status);

CREATE TABLE IF NOT EXISTS session_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run_seq ON session_events(run_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_session_seq ON session_events(session_id, seq);

CREATE TABLE IF NOT EXISTS approval_requests (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    tool_name TEXT NOT NULL,
    arguments_json TEXT NOT NULL,
    risk_reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING', -- PENDING, APPROVED, REJECTED
    decided_by TEXT REFERENCES users(id),
    decision_note TEXT,
    created_at INTEGER NOT NULL,
    decided_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_approvals_ws_status ON approval_requests(workspace_id, status);

CREATE TABLE IF NOT EXISTS token_ledger (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_ws_created ON token_ledger(workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ledger_user_created ON token_ledger(user_id, created_at DESC);
"""


class Database:
    """Thread-safe async wrapper around SQLite with explicit transaction support."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = asyncio.Lock()

    async def init(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._conn.executescript, SCHEMA_SQL)

    async def close(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._conn.close)

    def _exec_sync(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self._conn.execute(sql, params)
        if cur.description is None:
            return []
        return [dict(row) for row in cur.fetchall()]

    async def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        async with self._lock:
            return await asyncio.to_thread(self._exec_sync, sql, params)

    async def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        def _run() -> int:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(sql, params)
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        async with self._lock:
            return await asyncio.to_thread(_run)

    # --- Domain repositories ---

    async def create_user_with_default_workspace(
        self, email: str, name: str, password_hash: str, role: str = "member"
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        now = int(time.time())
        user_id = f"usr_{uuid.uuid4().hex[:12]}"
        ws_id = f"ws_{uuid.uuid4().hex[:12]}"
        ws_name = f"{name}'s Workspace"

        def _tx() -> None:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT INTO users(id, email, name, password_hash, role, created_at) VALUES (?,?,?,?,?,?)",
                    (user_id, email.lower(), name, password_hash, role, now),
                )
                self._conn.execute(
                    "INSERT INTO workspaces(id, name, owner_user_id, created_at) VALUES (?,?,?,?)",
                    (ws_id, ws_name, user_id, now),
                )
                self._conn.execute(
                    "INSERT INTO workspace_members(workspace_id, user_id, role, joined_at) VALUES (?,?,?,?)",
                    (ws_id, user_id, "admin", now),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        async with self._lock:
            await asyncio.to_thread(_tx)

        user = await self.query_one("SELECT id, email, name, role, created_at FROM users WHERE id = ?", (user_id,))
        ws = await self.query_one("SELECT * FROM workspaces WHERE id = ?", (ws_id,))
        assert user and ws
        return user, ws

    async def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        return await self.query_one("SELECT * FROM users WHERE email = ?", (email.lower(),))

    async def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        return await self.query_one(
            "SELECT id, email, name, role, created_at FROM users WHERE id = ?", (user_id,)
        )

    async def list_user_workspaces(self, user_id: str) -> list[dict[str, Any]]:
        return await self.query_all(
            """
            SELECT w.id, w.name, w.owner_user_id, w.created_at, wm.role AS member_role
            FROM workspaces w
            INNER JOIN workspace_members wm ON w.id = wm.workspace_id
            WHERE wm.user_id = ?
            ORDER BY w.created_at ASC
            """,
            (user_id,),
        )

    async def get_workspace_membership(self, workspace_id: str, user_id: str) -> dict[str, Any] | None:
        return await self.query_one(
            "SELECT * FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
            (workspace_id, user_id),
        )

    async def create_session(self, workspace_id: str, user_id: str, title: str) -> dict[str, Any]:
        now = int(time.time())
        sid = f"ses_{uuid.uuid4().hex[:12]}"
        await self.execute(
            "INSERT INTO sessions(id, workspace_id, user_id, title, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (sid, workspace_id, user_id, title, "ACTIVE", now, now),
        )
        row = await self.query_one("SELECT * FROM sessions WHERE id = ?", (sid,))
        assert row
        return row

    async def list_sessions(self, workspace_id: str) -> list[dict[str, Any]]:
        return await self.query_all(
            "SELECT * FROM sessions WHERE workspace_id = ? ORDER BY updated_at DESC",
            (workspace_id,),
        )

    async def get_session(self, session_id: str) -> dict[str, Any] | None:
        return await self.query_one("SELECT * FROM sessions WHERE id = ?", (session_id,))

    async def create_run(
        self, session_id: str, workspace_id: str, user_id: str, prompt: str, trace_id: str
    ) -> dict[str, Any]:
        now = int(time.time())
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        await self.execute(
            """
            INSERT INTO agent_runs(
                id, session_id, workspace_id, user_id, prompt, status, version, trace_id, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (run_id, session_id, workspace_id, user_id, prompt, "PENDING", 1, trace_id, now, now),
        )
        await self.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))
        row = await self.query_one("SELECT * FROM agent_runs WHERE id = ?", (run_id,))
        assert row
        return row

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        return await self.query_one("SELECT * FROM agent_runs WHERE id = ?", (run_id,))

    async def update_run_optimistic(
        self,
        run_id: str,
        expected_version: int,
        status: str,
        checkpoint: dict[str, Any] | None = None,
        final_answer: str | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        """Compare-And-Swap status transition using version column (optimistic locking)."""
        now = int(time.time())
        checkpoint_str = json.dumps(checkpoint, ensure_ascii=False) if checkpoint is not None else None
        rowcount = await self.execute(
            """
            UPDATE agent_runs
            SET status = ?,
                version = version + 1,
                checkpoint_json = COALESCE(?, checkpoint_json),
                final_answer = COALESCE(?, final_answer),
                error_message = COALESCE(?, error_message),
                updated_at = ?
            WHERE id = ? AND version = ?
            """,
            (status, checkpoint_str, final_answer, error_message, now, run_id, expected_version),
        )
        if rowcount == 0:
            raise OptimisticLockError(
                f"Concurrent update detected for run {run_id} (expected version {expected_version})"
            )
        row = await self.get_run(run_id)
        assert row
        return row

    async def append_event(
        self, run_id: str, session_id: str, event_type: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Append-only event sourcing insert returning monotonic seq for SSE Last-Event-ID."""
        now = int(time.time())
        payload_json = json.dumps(payload, ensure_ascii=False)

        def _insert() -> int:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "INSERT INTO session_events(run_id, session_id, event_type, payload_json, created_at) VALUES (?,?,?,?,?)",
                    (run_id, session_id, event_type, payload_json, now),
                )
                seq = int(cur.lastrowid)
                self._conn.execute("COMMIT")
                return seq
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        async with self._lock:
            seq = await asyncio.to_thread(_insert)

        return {
            "seq": seq,
            "run_id": run_id,
            "session_id": session_id,
            "event_type": event_type,
            "payload": payload,
            "created_at": now,
        }

    async def list_events_after(self, run_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        rows = await self.query_all(
            "SELECT seq, run_id, session_id, event_type, payload_json, created_at "
            "FROM session_events WHERE run_id = ? AND seq > ? ORDER BY seq ASC",
            (run_id, after_seq),
        )
        return [
            {
                "seq": r["seq"],
                "run_id": r["run_id"],
                "session_id": r["session_id"],
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    async def create_approval(
        self, run_id: str, workspace_id: str, tool_name: str, arguments: dict[str, Any], risk_reason: str
    ) -> dict[str, Any]:
        now = int(time.time())
        aid = f"apr_{uuid.uuid4().hex[:12]}"
        await self.execute(
            """
            INSERT INTO approval_requests(
                id, run_id, workspace_id, tool_name, arguments_json, risk_reason, status, created_at
            ) VALUES (?,?,?,?,?,?,?,?)
            """,
            (aid, run_id, workspace_id, tool_name, json.dumps(arguments, ensure_ascii=False), risk_reason, "PENDING", now),
        )
        row = await self.query_one("SELECT * FROM approval_requests WHERE id = ?", (aid,))
        assert row
        return row

    async def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        return await self.query_one("SELECT * FROM approval_requests WHERE id = ?", (approval_id,))

    async def list_pending_approvals(self, workspace_id: str) -> list[dict[str, Any]]:
        rows = await self.query_all(
            "SELECT * FROM approval_requests WHERE workspace_id = ? AND status = 'PENDING' ORDER BY created_at DESC",
            (workspace_id,),
        )
        for r in rows:
            r["arguments"] = json.loads(r["arguments_json"])
        return rows

    async def resolve_approval(
        self, approval_id: str, status: str, decided_by: str, note: str | None = None
    ) -> dict[str, Any]:
        now = int(time.time())
        rowcount = await self.execute(
            """
            UPDATE approval_requests
            SET status = ?, decided_by = ?, decision_note = ?, decided_at = ?
            WHERE id = ? AND status = 'PENDING'
            """,
            (status, decided_by, note, now, approval_id),
        )
        if rowcount == 0:
            raise ValueError(f"Approval {approval_id} not found or already resolved")
        row = await self.get_approval(approval_id)
        assert row
        return row

    async def record_token_usage(
        self,
        workspace_id: str,
        user_id: str,
        run_id: str,
        model: str,
        prompt_tokens: int,
        cached_tokens: int,
        completion_tokens: int,
        cost_usd: float,
    ) -> dict[str, Any]:
        now = int(time.time())
        lid = f"ldg_{uuid.uuid4().hex[:12]}"
        await self.execute(
            """
            INSERT INTO token_ledger(
                id, workspace_id, user_id, run_id, model,
                prompt_tokens, cached_tokens, completion_tokens, cost_usd, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (lid, workspace_id, user_id, run_id, model, prompt_tokens, cached_tokens, completion_tokens, cost_usd, now),
        )
        row = await self.query_one("SELECT * FROM token_ledger WHERE id = ?", (lid,))
        assert row
        return row
