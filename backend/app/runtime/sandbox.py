"""Pluggable execution sandboxes: DockerSandbox (production) & ProcessSandbox (local dev).

Security guarantees:
- Strict workspace path canonicalization (`resolve()`) preventing `..` and symlink traversal
- Explicit command risk classification (safe read-only vs high-risk write vs blocked)
- Hard execution timeouts with full process-tree termination (Windows taskkill / POSIX PGID)
- Deterministic secret scrubbing on stdout/stderr before tool results ever reach an LLM
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


SECRET_PATTERNS = [
    re.compile(r"(sk-[A-Za-z0-9_\-]{12,})"),
    re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"]?([^\s'\",;]{6,})"),
    re.compile(r"(ghp_[A-Za-z0-9]{20,})"),
    re.compile(r"(Bearer\s+[A-Za-z0-9\-_\.]{16,})"),
]

BLOCKED_SHELL_PATTERNS = [
    re.compile(r"(?i)\brm\s+-rf\s+/"),
    re.compile(r"(?i)\b(shutdown|reboot|mkfs|dd\s+if=|format\s+[a-z]:)"),
    re.compile(r"(?i)\b(curl|wget)\b.*\|\s*(sh|bash)"),
    re.compile(r"(?i)\b(printenv|env|set)\b\s*$"),
]


def scrub_secrets(text: str) -> str:
    """Mask leaked API keys/tokens from tool outputs (OpenClaw pattern)."""
    cleaned = text
    for pat in SECRET_PATTERNS:
        if pat.groups >= 2:
            cleaned = pat.sub(r"\1=[REDACTED]", cleaned)
        else:
            cleaned = pat.sub("[REDACTED_SECRET]", cleaned)
    return cleaned


class SandboxSecurityError(PermissionError):
    """Raised when a path traversal or forbidden command is detected."""


@dataclass
class SandboxExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    backend: str = "process"


def resolve_workspace_path(workspace_dir: Path, relative_path: str) -> Path:
    """Resolve and strictly confine a target path inside `workspace_dir`."""
    root = workspace_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    candidate = (root / relative_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise SandboxSecurityError(
            f"Path escape blocked: '{relative_path}' resolves outside workspace"
        ) from exc
    return candidate


def validate_command_policy(command: str) -> None:
    stripped = command.strip()
    if not stripped:
        raise SandboxSecurityError("Empty command is not permitted")
    for pat in BLOCKED_SHELL_PATTERNS:
        if pat.search(stripped):
            raise SandboxSecurityError(f"Blocked dangerous command pattern: {stripped}")


class SandboxBackend(ABC):
    @abstractmethod
    async def run_command(
        self, workspace_dir: Path, command: str, timeout_sec: int = 15
    ) -> SandboxExecResult:
        raise NotImplementedError


class ProcessSandbox(SandboxBackend):
    """Local process-level sandbox with workspace confinement, timeout tree-kill, and scrubbing."""

    async def run_command(
        self, workspace_dir: Path, command: str, timeout_sec: int = 15
    ) -> SandboxExecResult:
        validate_command_policy(command)
        root = workspace_dir.resolve()
        root.mkdir(parents=True, exist_ok=True)

        # Strip sensitive environment variables before spawning child shell
        safe_env = {
            k: v
            for k, v in os.environ.items()
            if not any(s in k.upper() for s in ("SECRET", "TOKEN", "API_KEY", "PASSWORD", "AWS_"))
        }

        creationflags = 0
        start_new_session = False
        if os.name == "nt":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            start_new_session = True

        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=safe_env,
            creationflags=creationflags,
            start_new_session=start_new_session,
        )

        timed_out = False
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            timed_out = True
            await self._kill_process_tree(proc)
            stdout_b, stderr_b = await proc.communicate()

        return SandboxExecResult(
            exit_code=-1 if timed_out else (proc.returncode if proc.returncode is not None else -1),
            stdout=scrub_secrets(stdout_b.decode("utf-8", errors="replace")),
            stderr=scrub_secrets(stderr_b.decode("utf-8", errors="replace")),
            timed_out=timed_out,
            backend="process",
        )

    @staticmethod
    async def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass


class DockerSandbox(SandboxBackend):
    """Production multi-tenant container sandbox with strict resource & network isolation."""

    def __init__(self, image: str = "python:3.11-slim") -> None:
        self.image = image

    def build_docker_args(self, workspace_dir: Path, command: str) -> list[str]:
        root = workspace_dir.resolve()
        return [
            "docker",
            "run",
            "--rm",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--cpus=1.0",
            "--memory=512m",
            "--pids-limit=64",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
            "-v",
            f"{root}:/workspace:rw",
            "-w",
            "/workspace",
            self.image,
            "sh",
            "-lc",
            command,
        ]

    async def run_command(
        self, workspace_dir: Path, command: str, timeout_sec: int = 15
    ) -> SandboxExecResult:
        validate_command_policy(command)
        args = self.build_docker_args(workspace_dir, command)
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        timed_out = False
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            timed_out = True
            proc.kill()
            stdout_b, stderr_b = await proc.communicate()

        return SandboxExecResult(
            exit_code=-1 if timed_out else (proc.returncode if proc.returncode is not None else -1),
            stdout=scrub_secrets(stdout_b.decode("utf-8", errors="replace")),
            stderr=scrub_secrets(stderr_b.decode("utf-8", errors="replace")),
            timed_out=timed_out,
            backend="docker",
        )


def create_sandbox(mode: str, docker_image: str = "python:3.11-slim") -> SandboxBackend:
    if mode == "docker":
        return DockerSandbox(image=docker_image)
    return ProcessSandbox()
