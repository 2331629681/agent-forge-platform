"""LLM provider abstraction: OpenAI-compatible HTTP client + deterministic local simulator."""

from __future__ import annotations

import json
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import httpx


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    model: str = "simulated-agent-v1"
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0


class LLMProvider(ABC):
    @abstractmethod
    async def generate(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        raise NotImplementedError


class OpenAICompatibleProvider(LLMProvider):
    """Connects to any OpenAI-compatible chat completions endpoint."""

    def __init__(self, api_key: str, base_url: str, model: str) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model

    async def generate(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "temperature": 0.2,
        }
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(f"{self.base_url}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        msg = data["choices"][0]["message"]
        parsed_calls: list[dict[str, Any]] = []
        for tc in msg.get("tool_calls") or []:
            raw_args = tc["function"].get("arguments", "{}")
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            parsed_calls.append({"id": tc["id"], "name": tc["function"]["name"], "arguments": args})

        usage = data.get("usage", {})
        prompt_t = int(usage.get("prompt_tokens", 0))
        cached_t = int(usage.get("prompt_tokens_details", {}).get("cached_tokens", 0))
        comp_t = int(usage.get("completion_tokens", 0))
        cost = round((prompt_t - cached_t) * 3e-6 + cached_t * 1.5e-7 + comp_t * 15e-6, 6)
        return LLMResponse(
            content=msg.get("content") or "",
            tool_calls=parsed_calls,
            model=self.model,
            prompt_tokens=prompt_t,
            cached_tokens=cached_t,
            completion_tokens=comp_t,
            cost_usd=cost,
        )


class SimulatedCodingLLM(LLMProvider):
    """Deterministic multi-turn LLM used when OPENAI_API_KEY is unset.

    Demonstrates the full production runtime loop end-to-end:
    - Turn 0: Dispatches 2 parallel read-only tools (`list_files` + `read_file`)
    - Turn 1: If user prompt asks to write/fix/create/patch, dispatches a mutating tool
              (`write_file` or `shell_exec`) to trigger the Human-in-the-Loop approval barrier
    - Turn 2: Synthesizes a concise final engineering summary with simulated Prompt Cache reuse
    """

    async def generate(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        tool_results = [m for m in messages if m.get("role") == "tool"]
        user_prompt = next((m.get("content", "") for m in messages if m.get("role") == "user"), "")
        est_prompt = sum(len(str(m.get("content", ""))) for m in messages) // 4 + 400

        if len(tool_results) == 0:
            # First turn: parallel read-only inspection
            calls = [
                {"id": f"call_{uuid.uuid4().hex[:8]}", "name": "list_files", "arguments": {"directory": "."}},
                {"id": f"call_{uuid.uuid4().hex[:8]}", "name": "read_file", "arguments": {"path": "README.md"}},
            ]
            return LLMResponse(
                content="Inspecting workspace structure and README concurrently (read-only parallel batch).",
                tool_calls=calls,
                model="simulated-agent-v1",
                prompt_tokens=est_prompt,
                cached_tokens=0,
                completion_tokens=64,
                cost_usd=round(est_prompt * 3e-6 + 64 * 15e-6, 6),
            )

        wants_mutation = any(
            kw in user_prompt.lower()
            for kw in ("write", "create", "fix", "patch", "shell", "run", "写", "修改", "创建", "执行")
        )
        already_mutated = any(
            m.get("name") in {"write_file", "shell_exec"} for m in tool_results
        )

        if wants_mutation and not already_mutated:
            cached = int(est_prompt * 0.82)
            if "shell" in user_prompt.lower() or "执行" in user_prompt.lower():
                call = {
                    "id": f"call_{uuid.uuid4().hex[:8]}",
                    "name": "shell_exec",
                    "arguments": {"command": "python -c \"print('sandbox_ok')\""},
                }
            else:
                call = {
                    "id": f"call_{uuid.uuid4().hex[:8]}",
                    "name": "write_file",
                    "arguments": {
                        "path": "agent_output.md",
                        "content": f"# Generated by AgentForge\n\nTask: {user_prompt}\nStatus: Verified\n",
                    },
                }
            return LLMResponse(
                content="Read-only analysis complete. Requesting privileged write/exec action behind serial barrier.",
                tool_calls=[call],
                model="simulated-agent-v1",
                prompt_tokens=est_prompt,
                cached_tokens=cached,
                completion_tokens=72,
                cost_usd=round((est_prompt - cached) * 3e-6 + cached * 1.5e-7 + 72 * 15e-6, 6),
            )

        # Final synthesis turn (high Prompt Cache reuse because prefix stayed immutable)
        cached = int(est_prompt * 0.90)
        summary = (
            f"任务已完成（共执行 {len(tool_results)} 次工具调用）。\n"
            f"- 原始指令：{user_prompt}\n"
            f"- 最新工具结果：{str(tool_results[-1].get('content', ''))[:240]}"
        )
        return LLMResponse(
            content=summary,
            tool_calls=[],
            model="simulated-agent-v1",
            prompt_tokens=est_prompt,
            cached_tokens=cached,
            completion_tokens=96,
            cost_usd=round((est_prompt - cached) * 3e-6 + cached * 1.5e-7 + 96 * 15e-6, 6),
        )


def create_llm_provider(api_key: str | None, base_url: str, model: str) -> LLMProvider:
    if api_key:
        return OpenAICompatibleProvider(api_key=api_key, base_url=base_url, model=model)
    return SimulatedCodingLLM()
