"""SQL analytics queries over token_ledger & agent_runs.

Demonstrates index-friendly range predicates, GROUP BY + HAVING aggregation,
and Prompt Cache hit-rate reporting.
"""

from __future__ import annotations

from typing import Any

from app.db.database import Database


async def get_workspace_cost_summary(
    db: Database,
    workspace_id: str,
    since_ts: int | None = None,
    until_ts: int | None = None,
) -> dict[str, Any]:
    params: list[Any] = [workspace_id]
    time_clause = ""
    if since_ts is not None:
        time_clause += " AND l.created_at >= ?"
        params.append(since_ts)
    if until_ts is not None:
        time_clause += " AND l.created_at < ?"
        params.append(until_ts)

    totals = await db.query_one(
        f"""
        SELECT
            COUNT(DISTINCT l.run_id) AS total_runs,
            COALESCE(SUM(l.prompt_tokens), 0) AS total_prompt_tokens,
            COALESCE(SUM(l.cached_tokens), 0) AS total_cached_tokens,
            COALESCE(SUM(l.completion_tokens), 0) AS total_completion_tokens,
            ROUND(COALESCE(SUM(l.cost_usd), 0.0), 6) AS total_cost_usd
        FROM token_ledger l
        WHERE l.workspace_id = ? {time_clause}
        """,
        tuple(params),
    )

    by_user = await db.query_all(
        f"""
        SELECT
            u.id AS user_id,
            u.name,
            u.email,
            COUNT(DISTINCT l.run_id) AS run_count,
            SUM(l.prompt_tokens) AS prompt_tokens,
            SUM(l.cached_tokens) AS cached_tokens,
            ROUND(SUM(l.cost_usd), 6) AS total_cost_usd
        FROM users u
        INNER JOIN token_ledger l ON u.id = l.user_id
        WHERE l.workspace_id = ? {time_clause}
        GROUP BY u.id, u.name, u.email
        HAVING SUM(l.cost_usd) >= 0
        ORDER BY total_cost_usd DESC
        """,
        tuple(params),
    )

    prompt_t = (totals or {}).get("total_prompt_tokens", 0) or 0
    cached_t = (totals or {}).get("total_cached_tokens", 0) or 0
    cache_hit_rate = round(cached_t / prompt_t, 4) if prompt_t > 0 else 0.0

    return {
        "workspace_id": workspace_id,
        "total_runs": (totals or {}).get("total_runs", 0),
        "total_prompt_tokens": prompt_t,
        "total_cached_tokens": cached_t,
        "total_completion_tokens": (totals or {}).get("total_completion_tokens", 0),
        "cache_hit_rate": cache_hit_rate,
        "total_cost_usd": (totals or {}).get("total_cost_usd", 0.0),
        "by_user": by_user,
    }
