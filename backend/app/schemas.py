"""Pydantic v2 API request and response schemas."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=120)
    name: str = Field(..., min_length=1, max_length=80)
    password: str = Field(..., min_length=6, max_length=128)


class LoginRequest(BaseModel):
    email: str
    password: str


class CreateSessionRequest(BaseModel):
    title: str = Field(default="New Agent Session", min_length=1, max_length=160)


class CreateRunRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8000)
    sync: bool = Field(
        default=False,
        description="If true, await until run reaches WAITING_APPROVAL or terminal status.",
    )


class ApprovalDecisionRequest(BaseModel):
    approved: bool
    note: str | None = Field(default=None, max_length=500)


class ErrorResponse(BaseModel):
    detail: str
    trace_id: str | None = None
    extra: dict[str, Any] | None = None
