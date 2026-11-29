"""Tool registry with Pydantic v2 schema validation, parallel read-only execution,
and strict serial write barrier."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, Field, ValidationError

from app.runtime.sandbox import SandboxBackend, resolve_workspace_path


class ReadFileArgs(BaseModel):
    path: str = Field(..., min_length=1, description="Relative path inside workspace")


class ListFilesArgs(BaseModel):
    directory: str = Field(default=".", description="Relative directory inside workspace")


class WriteFileArgs(BaseModel):
    path: str = Field(..., min_length=1, description="Relative file path to write")
    content: str = Field(..., description="UTF-8 file content")


class ShellExecArgs(BaseModel):
    command: str = Field(..., min_length=1, description="Shell command to execute in sandbox")


@dataclass
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    is_read_only: bool
    handler: Callable[[Path, BaseModel, SandboxBackend], Awaitable[str]]

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_model.model_json_schema(),
            },
        }


async def _handle_read_file(ws: Path, args: BaseModel, _sb: SandboxBackend) -> str:
    a = args
    assert isinstance(a, ReadFileArgs)
    target = resolve_workspace_path(ws, a.path)
    if not target.exists():
        return f"ERROR: file not found: {a.path}"
    if target.is_dir():
        return f"ERROR: path is a directory: {a.path}"
    return await asyncio.to_thread(target.read_text, "utf-8", "replace")


async def _handle_list_files(ws: Path, args: BaseModel, _sb: SandboxBackend) -> str:
    a = args
    assert isinstance(a, ListFilesArgs)
    target = resolve_workspace_path(ws, a.directory)
    if not target.exists():
        return f"ERROR: directory not found: {a.directory}"
    entries = sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir())
    return "\n".join(entries) if entries else "(empty workspace)"


async def _handle_write_file(ws: Path, args: BaseModel, _sb: SandboxBackend) -> str:
    a = args
    assert isinstance(a, WriteFileArgs)
    target = resolve_workspace_path(ws, a.path)
    target.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(target.write_text, a.content, "utf-8")
    return f"Wrote {len(a.content.encode('utf-8'))} bytes to {a.path}"


async def _handle_shell_exec(ws: Path, args: BaseModel, sb: SandboxBackend) -> str:
    a = args
    assert isinstance(a, ShellExecArgs)
    res = await sb.run_command(ws, a.command)
    return (
        f"backend={res.backend} exit_code={res.exit_code} timed_out={res.timed_out}\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._register_defaults()

    def _register_defaults(self) -> None:
        for spec in (
            ToolSpec("read_file", "Read a UTF-8 file inside the workspace", ReadFileArgs, True, _handle_read_file),
            ToolSpec("list_files", "List files in a workspace directory", ListFilesArgs, True, _handle_list_files),
            ToolSpec("write_file", "Create or overwrite a file in the workspace", WriteFileArgs, False, _handle_write_file),
            ToolSpec("shell_exec", "Run a command inside the isolated sandbox", ShellExecArgs, False, _handle_shell_exec),
        ):
            self.register(spec)

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def schemas(self) -> list[dict[str, Any]]:
        return [t.openai_schema() for t in self._tools.values()]

    def validate_arguments(self, tool_name: str, raw_args: dict[str, Any]) -> tuple[BaseModel | None, str | None]:
        spec = self.get(tool_name)
        if not spec:
            return None, f"Unknown tool: {tool_name}"
        try:
            return spec.args_model.model_validate(raw_args), None
        except ValidationError as exc:
            return None, f"Schema validation error for '{tool_name}': {exc}"

    def partition_batches(self, tool_calls: list[dict[str, Any]]) -> list[tuple[bool, list[dict[str, Any]]]]:
        """Group consecutive read-only calls into parallel batches and isolate every write call
        behind a serial Write Barrier."""
        batches: list[tuple[bool, list[dict[str, Any]]]] = []
        current_ro: list[dict[str, Any]] = []
        for call in tool_calls:
            spec = self.get(call["name"])
            if spec and spec.is_read_only:
                current_ro.append(call)
            else:
                if current_ro:
                    batches.append((True, current_ro))
                    current_ro = []
                batches.append((False, [call]))
        if current_ro:
            batches.append((True, current_ro))
        return batches
