"""Event-sourced Agent Runtime Engine with Interrupt & Resume approval workflow."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from app.cache.coordinator import Coordinator
from app.config import Settings
from app.db.database import Database
from app.observability import logger, metrics, trace_id_var
from app.runtime.context_manager import ContextManager
from app.runtime.hooks import HookManager
from app.runtime.llm import LLMProvider
from app.runtime.sandbox import SandboxBackend, SandboxSecurityError
from app.runtime.tools import ToolRegistry

SYSTEM_PROMPT = (
    "You are AgentForge, a production software engineering agent. "
    "Inspect files concurrently when read-only, request approval for mutating actions, "
    "and produce concise, verifiable conclusions."
)


class AgentRuntimeEngine:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        coordinator: Coordinator,
        llm: LLMProvider,
        sandbox: SandboxBackend,
        tools: ToolRegistry | None = None,
        hooks: HookManager | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.coordinator = coordinator
        self.llm = llm
        self.sandbox = sandbox
        self.tools = tools or ToolRegistry()
        self.hooks = hooks or HookManager()

    def _workspace_dir(self, workspace_id: str) -> Path:
        p = Path(self.settings.workspace_root) / workspace_id
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _context_manager(self) -> ContextManager:
        return ContextManager(
            artifact_dir=Path(self.settings.artifact_root),
            offload_threshold_bytes=self.settings.artifact_offload_bytes,
            compaction_trigger_tokens=self.settings.compaction_trigger_tokens,
            compaction_cooldown_turns=self.settings.compaction_cooldown_turns,
        )

    async def _emit(self, run_id: str, session_id: str, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        ev = await self.db.append_event(run_id, session_id, event_type, payload)
        await self.coordinator.publish_event(f"run:{run_id}", ev)
        return ev

    async def execute_run(self, run_id: str) -> dict[str, Any]:
        """Start or resume a run from its persisted event-sourced checkpoint."""
        run = await self.db.get_run(run_id)
        if not run:
            raise ValueError(f"Run not found: {run_id}")

        token = trace_id_var.set(run["trace_id"])
        start_ts = time.perf_counter()
        session_lock = await self.coordinator.acquire_lock(f"session:{run['session_id']}")

        try:
            async with session_lock:
                run = await self.db.get_run(run_id)
                assert run
                if run["status"] in {"COMPLETED", "FAILED", "REJECTED"}:
                    return run

                # Transition to RUNNING with optimistic locking
                run = await self.db.update_run_optimistic(run_id, run["version"], "RUNNING")
                await self._emit(run_id, run["session_id"], "run_started", {"status": "RUNNING"})

                checkpoint = json.loads(run["checkpoint_json"]) if run["checkpoint_json"] else None
                if checkpoint:
                    messages: list[dict[str, Any]] = checkpoint["messages"]
                    turn: int = checkpoint.get("turn", 0)
                    approved_call: dict[str, Any] | None = checkpoint.pop("approved_call", None)
                else:
                    messages = [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": run["prompt"]},
                    ]
                    turn = 0
                    approved_call = None

                ctx_mgr = self._context_manager()
                ws_dir = self._workspace_dir(run["workspace_id"])

                # If resuming after human approval, execute the approved call first
                if approved_call is not None:
                    result_str = await self._execute_single_tool(
                        run, ws_dir, ctx_mgr, approved_call, bypass_approval=True
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": approved_call["id"],
                            "name": approved_call["name"],
                            "content": result_str,
                        }
                    )

                max_turns = 8
                while turn < max_turns:
                    turn += 1
                    messages, compacted = ctx_mgr.maybe_compact(messages, turn)
                    if compacted:
                        metrics.inc("context_compactions_total")
                        await self._emit(run_id, run["session_id"], "context_compacted", {"turn": turn})

                    prefix_fp = ctx_mgr.prefix_fingerprint(messages)
                    resp = await self.llm.generate(messages, self.tools.schemas())

                    await self.db.record_token_usage(
                        workspace_id=run["workspace_id"],
                        user_id=run["user_id"],
                        run_id=run_id,
                        model=resp.model,
                        prompt_tokens=resp.prompt_tokens,
                        cached_tokens=resp.cached_tokens,
                        completion_tokens=resp.completion_tokens,
                        cost_usd=resp.cost_usd,
                    )
                    metrics.inc("llm_calls_total")
                    await self._emit(
                        run_id,
                        run["session_id"],
                        "assistant_thought",
                        {
                            "turn": turn,
                            "content": resp.content,
                            "model": resp.model,
                            "prompt_tokens": resp.prompt_tokens,
                            "cached_tokens": resp.cached_tokens,
                            "prefix_fingerprint": prefix_fp,
                            "tool_call_count": len(resp.tool_calls),
                        },
                    )

                    messages.append(
                        {
                            "role": "assistant",
                            "content": resp.content,
                            "tool_calls": resp.tool_calls,
                        }
                    )

                    if not resp.tool_calls:
                        run = await self.db.update_run_optimistic(
                            run_id,
                            run["version"],
                            "COMPLETED",
                            checkpoint={"messages": messages, "turn": turn},
                            final_answer=resp.content,
                        )
                        await self._emit(
                            run_id,
                            run["session_id"],
                            "run_completed",
                            {"final_answer": resp.content, "turns": turn},
                        )
                        metrics.inc("runs_completed_total")
                        return run

                    # Execute tool batches: read-only concurrently, writes serially with approval gate
                    for is_ro_batch, batch in self.tools.partition_batches(resp.tool_calls):
                        if is_ro_batch:
                            await self._emit(
                                run_id,
                                run["session_id"],
                                "tool_batch_started",
                                {"mode": "parallel_read_only", "tools": [c["name"] for c in batch]},
                            )
                            results = await asyncio.gather(
                                *(
                                    self._execute_single_tool(run, ws_dir, ctx_mgr, call, bypass_approval=False)
                                    for call in batch
                                )
                            )
                            for call, res_str in zip(batch, results):
                                messages.append(
                                    {
                                        "role": "tool",
                                        "tool_call_id": call["id"],
                                        "name": call["name"],
                                        "content": res_str,
                                    }
                                )
                        else:
                            # Serial Write Barrier
                            call = batch[0]
                            spec = self.tools.get(call["name"])
                            decision = self.hooks.pre_tool_use(
                                call["name"], call.get("arguments", {}), bool(spec and spec.is_read_only)
                            )
                            if decision.action == "require_approval":
                                approval = await self.db.create_approval(
                                    run_id=run_id,
                                    workspace_id=run["workspace_id"],
                                    tool_name=call["name"],
                                    arguments=call.get("arguments", {}),
                                    risk_reason=decision.reason,
                                )
                                run = await self.db.update_run_optimistic(
                                    run_id,
                                    run["version"],
                                    "WAITING_APPROVAL",
                                    checkpoint={
                                        "messages": messages,
                                        "turn": turn,
                                        "pending_call": call,
                                        "approval_id": approval["id"],
                                    },
                                )
                                await self._emit(
                                    run_id,
                                    run["session_id"],
                                    "approval_required",
                                    {
                                        "approval_id": approval["id"],
                                        "tool_name": call["name"],
                                        "arguments": call.get("arguments", {}),
                                        "risk_reason": decision.reason,
                                    },
                                )
                                metrics.inc("approvals_requested_total")
                                return run

                            res_str = await self._execute_single_tool(
                                run, ws_dir, ctx_mgr, call, bypass_approval=True
                            )
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": call["id"],
                                    "name": call["name"],
                                    "content": res_str,
                                }
                            )

                raise RuntimeError(f"Run exceeded max_turns={max_turns}")

        except Exception as exc:
            logger.exception("Agent run failed", extra={"extra_fields": {"run_id": run_id}})
            latest = await self.db.get_run(run_id)
            if latest and latest["status"] not in {"COMPLETED", "FAILED", "REJECTED"}:
                latest = await self.db.update_run_optimistic(
                    run_id, latest["version"], "FAILED", error_message=str(exc)
                )
                await self._emit(run_id, latest["session_id"], "run_failed", {"error": str(exc)})
            metrics.inc("runs_failed_total")
            assert latest
            return latest
        finally:
            metrics.observe_latency("agent_run_ms", (time.perf_counter() - start_ts) * 1000)
            trace_id_var.reset(token)

    async def resume_after_approval(
        self, approval_id: str, approved: bool, decided_by: str, note: str | None = None
    ) -> dict[str, Any]:
        status = "APPROVED" if approved else "REJECTED"
        approval = await self.db.resolve_approval(approval_id, status, decided_by, note)
        run = await self.db.get_run(approval["run_id"])
        if not run:
            raise ValueError("Associated run not found")
        if run["status"] != "WAITING_APPROVAL":
            raise ValueError(f"Run {run['id']} is not waiting for approval (status={run['status']})")

        checkpoint = json.loads(run["checkpoint_json"] or "{}")
        pending_call = checkpoint.pop("pending_call", None)

        await self._emit(
            run["id"],
            run["session_id"],
            "approval_decided",
            {"approval_id": approval_id, "status": status, "decided_by": decided_by, "note": note},
        )

        if not approved:
            updated = await self.db.update_run_optimistic(
                run["id"],
                run["version"],
                "REJECTED",
                checkpoint=checkpoint,
                final_answer=f"高危操作 '{approval['tool_name']}' 已被人工拒绝。备注：{note or '无'}",
            )
            await self._emit(
                run["id"],
                run["session_id"],
                "run_rejected",
                {"approval_id": approval_id, "note": note},
            )
            return updated

        checkpoint["approved_call"] = pending_call
        await self.db.update_run_optimistic(run["id"], run["version"], "PENDING", checkpoint=checkpoint)
        return await self.execute_run(run["id"])

    async def _execute_single_tool(
        self,
        run: dict[str, Any],
        ws_dir: Path,
        ctx_mgr: ContextManager,
        call: dict[str, Any],
        bypass_approval: bool,
    ) -> str:
        tool_name = call["name"]
        raw_args = call.get("arguments", {})
        await self._emit(
            run["id"],
            run["session_id"],
            "tool_started",
            {"tool_call_id": call["id"], "tool_name": tool_name, "arguments": raw_args},
        )

        validated, err = self.tools.validate_arguments(tool_name, raw_args)
        if err or validated is None:
            out = f"VALIDATION_ERROR: {err}"
        else:
            spec = self.tools.get(tool_name)
            assert spec
            try:
                raw_out = await spec.handler(ws_dir, validated, self.sandbox)
            except SandboxSecurityError as sec_err:
                raw_out = f"SECURITY_BLOCKED: {sec_err}"
            except Exception as exc:
                raw_out = f"TOOL_ERROR: {exc}"
            cleaned = self.hooks.post_tool_use(tool_name, raw_out)
            offload = ctx_mgr.offload_if_large(run["id"], tool_name, cleaned)
            out = offload.preview_text
            if offload.offloaded:
                metrics.inc("artifacts_offloaded_total")

        await self._emit(
            run["id"],
            run["session_id"],
            "tool_finished",
            {"tool_call_id": call["id"], "tool_name": tool_name, "preview": out[:400]},
        )
        return out
