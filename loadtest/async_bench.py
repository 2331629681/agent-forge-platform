"""Zero-dependency local asyncio benchmark using httpx ASGITransport.

Measures real end-to-end FastAPI + SQLite WAL + AgentRuntimeEngine throughput and
P50/P95/P99 latency under concurrent multi-user traffic.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from pathlib import Path

import httpx

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings
from app.main import create_app


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, int(p * (len(s) - 1)))]


async def run_benchmark(concurrency: int = 10, requests_per_user: int = 12) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        settings = Settings(
            env="bench",
            database_path=str(tmp_path / "bench.db"),
            workspace_root=str(tmp_path / "ws"),
            artifact_root=str(tmp_path / "arts"),
            rate_limit_rpm=10_000,
        )
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://bench") as client:
                users: list[tuple[dict[str, str], str]] = []
                for i in range(concurrency):
                    reg = await client.post(
                        "/api/v1/auth/register",
                        json={
                            "email": f"u{i}@bench.dev",
                            "name": f"User{i}",
                            "password": "password123",
                        },
                    )
                    reg.raise_for_status()
                    d = reg.json()
                    headers = {"Authorization": f"Bearer {d['access_token']}"}
                    ws_id = d["default_workspace"]["id"]
                    ses = await client.post(
                        f"/api/v1/workspaces/{ws_id}/sessions",
                        json={"title": f"Bench-{i}"},
                        headers=headers,
                    )
                    ses.raise_for_status()
                    users.append((headers, ses.json()["session"]["id"]))

                latencies_ms: list[float] = []
                errors = 0

                async def worker(uid: int, headers: dict[str, str], session_id: str) -> None:
                    nonlocal errors
                    for j in range(requests_per_user):
                        t0 = time.perf_counter()
                        resp = await client.post(
                            f"/api/v1/sessions/{session_id}/runs",
                            json={"prompt": f"Inspect project status #{j}", "sync": True},
                            headers={**headers, "Idempotency-Key": f"b-{uid}-{j}"},
                        )
                        latencies_ms.append((time.perf_counter() - t0) * 1000)
                        if resp.status_code != 202:
                            errors += 1

                t_start = time.perf_counter()
                await asyncio.gather(
                    *(worker(i, h, sid) for i, (h, sid) in enumerate(users))
                )
                elapsed = time.perf_counter() - t_start
                total = concurrency * requests_per_user
                qps = total / elapsed

                print(f"=== AgentForge Local Async Benchmark ===")
                print(f"Concurrency       : {concurrency} tenants")
                print(f"Total E2E Runs    : {total} (each = 2 LLM turns + 2 parallel tools + SQLite event sourcing)")
                print(f"Errors            : {errors} ({errors / total * 100:.2f}%)")
                print(f"Total Time        : {elapsed:.2f}s")
                print(f"Throughput (RPS)  : {qps:.2f} runs/sec")
                print(f"Latency P50       : {percentile(latencies_ms, 0.50):.2f} ms")
                print(f"Latency P95       : {percentile(latencies_ms, 0.95):.2f} ms")
                print(f"Latency P99       : {percentile(latencies_ms, 0.99):.2f} ms")


if __name__ == "__main__":
    asyncio.run(run_benchmark())
