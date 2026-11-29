"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    app_name: str = "AgentForge Platform"
    env: str = os.getenv("AGENTFORGE_ENV", "dev")
    jwt_secret: str = os.getenv("JWT_SECRET", "dev-only-change-in-production-secret-32b")
    jwt_exp_seconds: int = int(os.getenv("JWT_EXP_SECONDS", "86400"))

    # Storage & cache
    database_path: str = os.getenv(
        "SQLITE_DB_PATH",
        str(Path(__file__).resolve().parents[1] / "data" / "agentforge.db"),
    )
    postgres_dsn: str | None = os.getenv("DATABASE_URL")
    redis_url: str | None = os.getenv("REDIS_URL")

    # Workspace & artifact offloading
    workspace_root: str = os.getenv(
        "WORKSPACE_ROOT",
        str(Path(__file__).resolve().parents[1] / "data" / "workspaces"),
    )
    artifact_root: str = os.getenv(
        "ARTIFACT_ROOT",
        str(Path(__file__).resolve().parents[1] / "data" / "artifacts"),
    )

    # Sandbox & runtime tuning
    sandbox_mode: str = os.getenv("SANDBOX_MODE", "process")  # "docker" | "process"
    docker_image: str = os.getenv("SANDBOX_DOCKER_IMAGE", "python:3.11-slim")
    sandbox_timeout_sec: int = int(os.getenv("SANDBOX_TIMEOUT_SEC", "15"))

    # Context & Prompt Cache protection
    artifact_offload_bytes: int = int(os.getenv("ARTIFACT_OFFLOAD_BYTES", "2048"))
    compaction_trigger_tokens: int = int(os.getenv("COMPACTION_TRIGGER_TOKENS", "12000"))
    compaction_cooldown_turns: int = int(os.getenv("COMPACTION_COOLDOWN_TURNS", "4"))

    # Rate limits
    rate_limit_rpm: int = int(os.getenv("RATE_LIMIT_RPM", "60"))
    rate_limit_window_sec: int = int(os.getenv("RATE_LIMIT_WINDOW_SEC", "60"))

    # LLM provider (defaults to local deterministic simulator when unset)
    openai_api_key: str | None = os.getenv("OPENAI_API_KEY")
    openai_base_url: str = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    openai_model: str = os.getenv("OPENAI_MODEL", "gpt-4o-mini")


def get_settings() -> Settings:
    return Settings()
