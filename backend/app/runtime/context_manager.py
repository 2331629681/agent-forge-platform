"""Prefix-stable context manager with Artifact Offloading & Hysteresis Compaction.

Directly implements lessons from production Coding Agent benchmarks:
1. Keep static system prompt + tool definitions strictly immutable at prefix (Prompt Cache).
2. Offload oversized tool outputs (> threshold) to disk artifacts with head/tail preview,
   preventing context blowup with ZERO prefix invalidation.
3. Use LLM/structured compaction strictly as a high-watermark fallback with cooldown hysteresis
   to prevent compaction thrashing (which otherwise causes 2.1x-3.7x cost spikes).
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class OffloadResult:
    preview_text: str
    offloaded: bool
    artifact_path: str | None = None
    original_bytes: int = 0


class ContextManager:
    def __init__(
        self,
        artifact_dir: Path,
        offload_threshold_bytes: int = 2048,
        compaction_trigger_tokens: int = 12000,
        compaction_cooldown_turns: int = 4,
    ) -> None:
        self.artifact_dir = artifact_dir
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.offload_threshold_bytes = offload_threshold_bytes
        self.compaction_trigger_tokens = compaction_trigger_tokens
        self.compaction_cooldown_turns = compaction_cooldown_turns
        self._last_compaction_turn: int = -999

    def offload_if_large(self, run_id: str, tool_name: str, content: str) -> OffloadResult:
        raw_bytes = content.encode("utf-8")
        size = len(raw_bytes)
        if size <= self.offload_threshold_bytes:
            return OffloadResult(preview_text=content, offloaded=False, original_bytes=size)

        art_name = f"{run_id}_{tool_name}_{uuid.uuid4().hex[:8]}.log"
        art_path = self.artifact_dir / art_name
        art_path.write_text(content, encoding="utf-8")

        lines = content.splitlines()
        head = "\n".join(lines[:10])
        tail = "\n".join(lines[-6:]) if len(lines) > 16 else ""
        preview = (
            f"[ARTIFACT OFFLOADED: {size} bytes, {len(lines)} lines -> {art_path.name}]\n"
            f"--- HEAD ---\n{head}\n"
            + (f"--- ... ({len(lines) - 16} lines omitted; use read_file on artifact if needed) ---\n--- TAIL ---\n{tail}" if tail else "")
        )
        return OffloadResult(
            preview_text=preview,
            offloaded=True,
            artifact_path=str(art_path),
            original_bytes=size,
        )

    @staticmethod
    def estimate_tokens(messages: list[dict[str, Any]]) -> int:
        total_chars = sum(len(str(m.get("content", ""))) for m in messages)
        return max(1, total_chars // 4)

    @staticmethod
    def prefix_fingerprint(messages: list[dict[str, Any]], count: int = 2) -> str:
        """Hash of immutable prefix messages to measure Prompt Cache stability."""
        prefix_blob = "|".join(
            f"{m.get('role')}:{m.get('content', '')}" for m in messages[:count]
        )
        return hashlib.sha256(prefix_blob.encode("utf-8")).hexdigest()[:16]

    def maybe_compact(
        self, messages: list[dict[str, Any]], current_turn: int
    ) -> tuple[list[dict[str, Any]], bool]:
        """Fallback compaction with hysteresis cooldown to avoid cache-busting thrash."""
        est_tokens = self.estimate_tokens(messages)
        if est_tokens < self.compaction_trigger_tokens:
            return messages, False
        if (current_turn - self._last_compaction_turn) < self.compaction_cooldown_turns:
            return messages, False
        if len(messages) <= 5:
            return messages, False

        # Preserve immutable system prompt (idx 0) and original user prompt (idx 1) + recent 3 turns
        head = messages[:2]
        middle = messages[2:-3]
        tail = messages[-3:]
        summary_lines = [
            f"- {m.get('role')}: {str(m.get('content', ''))[:120].replace(chr(10), ' ')}"
            for m in middle
        ]
        summary_msg = {
            "role": "system",
            "content": (
                f"[COMPACTED HISTORY: {len(middle)} intermediate messages summarized at turn {current_turn}]\n"
                + "\n".join(summary_lines)
            ),
        }
        self._last_compaction_turn = current_turn
        return head + [summary_msg] + tail, True
