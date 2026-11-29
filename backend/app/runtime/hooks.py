"""Deterministic lifecycle hooks inspired by Claude Code (PreToolUse / PostToolUse)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.runtime.sandbox import scrub_secrets


@dataclass
class HookDecision:
    action: str  # "allow" | "require_approval" | "deny"
    reason: str = ""


class HookManager:
    """Enforces deterministic guardrails outside LLM prompt compliance."""

    HIGH_RISK_TOOLS = {"write_file", "shell_exec"}

    def pre_tool_use(self, tool_name: str, arguments: dict[str, Any], is_read_only: bool) -> HookDecision:
        if not is_read_only or tool_name in self.HIGH_RISK_TOOLS:
            reason = f"Mutating/privileged tool '{tool_name}' requires explicit human approval"
            return HookDecision(action="require_approval", reason=reason)
        return HookDecision(action="allow")

    def post_tool_use(self, tool_name: str, output: str) -> str:
        """Always scrub secrets from tool outputs before appending to message context."""
        return scrub_secrets(output)
