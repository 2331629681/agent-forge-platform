"""AgentForge FastAPI application entrypoint."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from app.cache.coordinator import Coordinator, RateLimitExceeded, create_coordinator
from app.config import Settings, get_settings
from app.db.database import Database
from app.db.sql_analytics import get_workspace_cost_summary
from app.observability import get_trace_id, logger, metrics, new_trace_id, trace_id_var
from app.runtime.engine import AgentRuntimeEngine
from app.runtime.llm import create_llm_provider
from app.runtime.sandbox import create_sandbox
from app.schemas import (
    ApprovalDecisionRequest,
    CreateRunRequest,
    CreateSessionRequest,
    LoginRequest,
    RegisterRequest,
)
from app.security import (
    TokenError,
    create_access_token,
    decode_access_token,
    has_permission,
    hash_password,
    verify_password,
)


FINAL_EVENT_TYPES = {"run_completed", "run_failed", "run_rejected"}
LIVE_STOP_EVENT_TYPES = FINAL_EVENT_TYPES | {"approval_required"}


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    db = Database(cfg.database_path)
    coordinator: Coordinator = create_coordinator(cfg.redis_url)
    llm = create_llm_provider(cfg.openai_api_key, cfg.openai_base_url, cfg.openai_model)
    sandbox = create_sandbox(cfg.sandbox_mode, cfg.docker_image)
    engine = AgentRuntimeEngine(cfg, db, coordinator, llm, sandbox)
    background_tasks: set[asyncio.Task[Any]] = set()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await db.init()
        logger.info("AgentForge started", extra={"extra_fields": {"env": cfg.env, "sandbox": cfg.sandbox_mode}})
        yield
        for task in list(background_tasks):
            task.cancel()
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)
        await db.close()

    app = FastAPI(title=cfg.app_name, version="1.0.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = db
    app.state.coordinator = coordinator
    app.state.engine = engine

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def trace_and_metrics_middleware(request: Request, call_next):
        tid = request.headers.get("X-Trace-ID") or new_trace_id()
        token = trace_id_var.set(tid)
        t0 = time.perf_counter()
        try:
            response: Response = await call_next(request)
        finally:
            elapsed_ms = (time.perf_counter() - t0) * 1000
            metrics.inc("http_requests_total")
            metrics.observe_latency("http_request_ms", elapsed_ms)
            trace_id_var.reset(token)
        response.headers["X-Trace-ID"] = tid
        return response

    @app.exception_handler(RateLimitExceeded)
    async def rate_limit_handler(_request: Request, exc: RateLimitExceeded):
        metrics.inc("rate_limit_rejections_total")
        return JSONResponse(
            status_code=429,
            content={"detail": str(exc), "trace_id": get_trace_id()},
            headers={"Retry-After": str(exc.retry_after_sec)},
        )

    async def get_current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing Bearer token")
        raw_token = authorization.split(" ", 1)[1].strip()
        try:
            claims = decode_access_token(raw_token, cfg.jwt_secret)
        except TokenError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        user = await db.get_user_by_id(claims["sub"])
        if not user:
            raise HTTPException(status_code=401, detail="User not found")
        return user

    async def require_workspace_permission(
        workspace_id: str, user: dict[str, Any], permission: str
    ) -> dict[str, Any]:
        membership = await db.get_workspace_membership(workspace_id, user["id"])
        if not membership:
            raise HTTPException(status_code=403, detail="Access denied to workspace")
        if not has_permission(membership["role"], permission):
            raise HTTPException(status_code=403, detail=f"Role '{membership['role']}' lacks '{permission}'")
        return membership

    def _spawn_run(run_id: str) -> None:
        task = asyncio.create_task(engine.execute_run(run_id))
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)

    # --- Health & Observability ---

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok", "sandbox_mode": cfg.sandbox_mode, "trace_id": get_trace_id()}

    @app.get("/api/v1/metrics")
    async def get_metrics(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        return {"user_id": user["id"], "metrics": metrics.snapshot()}

    # --- Auth ---

    @app.post("/api/v1/auth/register", status_code=201)
    async def register(body: RegisterRequest) -> dict[str, Any]:
        try:
            user, ws = await db.create_user_with_default_workspace(
                email=body.email, name=body.name, password_hash=hash_password(body.password)
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="Email already registered") from exc
        token = create_access_token({"sub": user["id"], "role": user["role"]}, cfg.jwt_secret, cfg.jwt_exp_seconds)
        return {"access_token": token, "token_type": "bearer", "user": user, "default_workspace": ws}

    @app.post("/api/v1/auth/login")
    async def login(body: LoginRequest) -> dict[str, Any]:
        user = await db.get_user_by_email(body.email)
        if not user or not verify_password(body.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid email or password")
        token = create_access_token({"sub": user["id"], "role": user["role"]}, cfg.jwt_secret, cfg.jwt_exp_seconds)
        workspaces = await db.list_user_workspaces(user["id"])
        safe_user = {k: user[k] for k in ("id", "email", "name", "role", "created_at")}
        return {"access_token": token, "token_type": "bearer", "user": safe_user, "workspaces": workspaces}

    @app.get("/api/v1/auth/me")
    async def me(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        workspaces = await db.list_user_workspaces(user["id"])
        return {"user": user, "workspaces": workspaces}

    # --- Workspaces & Sessions ---

    @app.get("/api/v1/workspaces")
    async def list_workspaces(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        return {"workspaces": await db.list_user_workspaces(user["id"])}

    @app.post("/api/v1/workspaces/{workspace_id}/sessions", status_code=201)
    async def create_session(
        workspace_id: str,
        body: CreateSessionRequest,
        user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        await require_workspace_permission(workspace_id, user, "write")
        session = await db.create_session(workspace_id, user["id"], body.title)
        return {"session": session}

    @app.get("/api/v1/workspaces/{workspace_id}/sessions")
    async def list_sessions(
        workspace_id: str,
        user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        await require_workspace_permission(workspace_id, user, "read")
        return {"sessions": await db.list_sessions(workspace_id)}

    # --- Agent Runs (Rate Limited + Idempotent) ---

    @app.post("/api/v1/sessions/{session_id}/runs", status_code=202)
    async def create_run(
        session_id: str,
        body: CreateRunRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        session = await db.get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        await require_workspace_permission(session["workspace_id"], user, "write")

        # Sliding-window rate limit per user
        await coordinator.check_rate_limit(
            key=f"user:{user['id']}:runs",
            limit=cfg.rate_limit_rpm,
            window_sec=cfg.rate_limit_window_sec,
        )

        # Idempotency guard preventing duplicate agent executions on network retries
        if idempotency_key:
            idem_cache_key = f"{user['id']}:{session_id}:{idempotency_key}"
            cached = await coordinator.get_idempotent(idem_cache_key)
            if cached:
                metrics.inc("idempotency_hits_total")
                return {**cached, "idempotent_replay": True}
        else:
            idem_cache_key = None

        run = await db.create_run(
            session_id=session_id,
            workspace_id=session["workspace_id"],
            user_id=user["id"],
            prompt=body.prompt,
            trace_id=get_trace_id(),
        )
        if body.sync:
            run = await engine.execute_run(run["id"])
        else:
            _spawn_run(run["id"])

        result_payload = {"run": run, "idempotent_replay": False}
        if idem_cache_key:
            await coordinator.set_idempotent(idem_cache_key, {"run": run})
        return result_payload

    @app.get("/api/v1/runs/{run_id}")
    async def get_run(
        run_id: str, user: dict[str, Any] = Depends(get_current_user)
    ) -> dict[str, Any]:
        run = await db.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        await require_workspace_permission(run["workspace_id"], user, "read")
        return {"run": run}

    @app.get("/api/v1/runs/{run_id}/events")
    async def list_run_events(
        run_id: str,
        after_seq: int = Query(default=0, ge=0),
        user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        run = await db.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        await require_workspace_permission(run["workspace_id"], user, "read")
        events = await db.list_events_after(run_id, after_seq=after_seq)
        return {"run_id": run_id, "events": events}

    @app.get("/api/v1/runs/{run_id}/stream")
    async def stream_run_events(
        run_id: str,
        last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
        last_event_id_query: int = Query(default=0, ge=0, alias="last_event_id"),
        user: dict[str, Any] = Depends(get_current_user),
    ) -> StreamingResponse:
        """SSE stream with Last-Event-ID replay (zero lost events on page refresh/reconnect)."""
        run = await db.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        await require_workspace_permission(run["workspace_id"], user, "read")

        cursor = last_event_id_query
        if last_event_id_header and last_event_id_header.isdigit():
            cursor = max(cursor, int(last_event_id_header))

        async def event_generator() -> AsyncIterator[str]:
            nonlocal cursor
            # 1. Replay persisted events strictly after cursor
            backlog = await db.list_events_after(run_id, after_seq=cursor)
            for ev in backlog:
                cursor = ev["seq"]
                yield f"id: {ev['seq']}\nevent: {ev['event_type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                if ev["event_type"] in FINAL_EVENT_TYPES:
                    return

            latest_run = await db.get_run(run_id)
            if latest_run and latest_run["status"] in {"COMPLETED", "FAILED", "REJECTED", "WAITING_APPROVAL"}:
                return

            # 2. Tail live event bus with deduplication against seq cursor
            sub = coordinator.subscribe(f"run:{run_id}")
            try:
                while True:
                    try:
                        ev = await asyncio.wait_for(sub.__anext__(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        check = await db.get_run(run_id)
                        if check and check["status"] in {"COMPLETED", "FAILED", "REJECTED", "WAITING_APPROVAL"}:
                            return
                        continue
                    if ev["seq"] <= cursor:
                        continue
                    cursor = ev["seq"]
                    yield f"id: {ev['seq']}\nevent: {ev['event_type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    if ev["event_type"] in LIVE_STOP_EVENT_TYPES:
                        return
            finally:
                await sub.aclose()

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # --- Human-in-the-Loop Approvals ---

    @app.get("/api/v1/workspaces/{workspace_id}/approvals")
    async def list_approvals(
        workspace_id: str, user: dict[str, Any] = Depends(get_current_user)
    ) -> dict[str, Any]:
        await require_workspace_permission(workspace_id, user, "read")
        return {"approvals": await db.list_pending_approvals(workspace_id)}

    @app.post("/api/v1/approvals/{approval_id}/decision")
    async def decide_approval(
        approval_id: str,
        body: ApprovalDecisionRequest,
        user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        approval = await db.get_approval(approval_id)
        if not approval:
            raise HTTPException(status_code=404, detail="Approval request not found")
        await require_workspace_permission(approval["workspace_id"], user, "approve")
        try:
            run = await engine.resume_after_approval(
                approval_id=approval_id,
                approved=body.approved,
                decided_by=user["id"],
                note=body.note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"run": run}

    # --- SQL Cost & Cache Analytics ---

    @app.get("/api/v1/workspaces/{workspace_id}/analytics/cost")
    async def workspace_cost_analytics(
        workspace_id: str,
        since_ts: int | None = Query(default=None),
        until_ts: int | None = Query(default=None),
        user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        await require_workspace_permission(workspace_id, user, "read")
        return await get_workspace_cost_summary(db, workspace_id, since_ts=since_ts, until_ts=until_ts)

    return app


app = create_app()
