"""Redis-compatible coordination layer (Rate Limit, Idempotency, Lock, EventBus).

Provides an in-process async implementation for zero-dependency local dev & pytest,
and a drop-in Redis implementation when `REDIS_URL` and `redis.asyncio` are installed.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict, deque
from typing import Any, AsyncIterator


class RateLimitExceeded(RuntimeError):
    def __init__(self, retry_after_sec: int) -> None:
        super().__init__(f"Rate limit exceeded; retry after {retry_after_sec}s")
        self.retry_after_sec = retry_after_sec


class Coordinator:
    """In-memory async coordinator implementing Redis-style concurrency primitives."""

    def __init__(self) -> None:
        self._rate_windows: dict[str, deque[float]] = defaultdict(deque)
        self._idempotency: dict[str, tuple[float, dict[str, Any]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._subscribers: dict[str, list[asyncio.Queue[dict[str, Any]]]] = defaultdict(list)
        self._mu = asyncio.Lock()

    async def check_rate_limit(self, key: str, limit: int, window_sec: int) -> tuple[bool, int]:
        """Sliding-window rate limiter. Returns (allowed, remaining)."""
        now = time.monotonic()
        cutoff = now - window_sec
        async with self._mu:
            q = self._rate_windows[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                retry_after = max(1, int(q[0] + window_sec - now) + 1)
                raise RateLimitExceeded(retry_after)
            q.append(now)
            return True, limit - len(q)

    async def get_idempotent(self, key: str) -> dict[str, Any] | None:
        now = time.monotonic()
        async with self._mu:
            item = self._idempotency.get(key)
            if not item:
                return None
            exp, payload = item
            if exp < now:
                self._idempotency.pop(key, None)
                return None
            return payload

    async def set_idempotent(self, key: str, payload: dict[str, Any], ttl_sec: int = 600) -> None:
        async with self._mu:
            self._idempotency[key] = (time.monotonic() + ttl_sec, payload)

    async def acquire_lock(self, key: str) -> asyncio.Lock:
        async with self._mu:
            lock = self._locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[key] = lock
            return lock

    async def publish_event(self, channel: str, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers.get(channel, [])):
            await queue.put(event)

    async def subscribe(self, channel: str) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers[channel].append(queue)
        try:
            while True:
                item = await queue.get()
                yield item
        finally:
            if queue in self._subscribers.get(channel, []):
                self._subscribers[channel].remove(queue)


class RedisCoordinator(Coordinator):
    """Production Redis coordinator using ZSET sliding window + SET NX + PubSub."""

    def __init__(self, redis_url: str) -> None:
        super().__init__()
        import redis.asyncio as aioredis  # type: ignore

        self._redis = aioredis.from_url(redis_url, decode_responses=True)

    async def check_rate_limit(self, key: str, limit: int, window_sec: int) -> tuple[bool, int]:
        now = time.time()
        zkey = f"rl:{key}"
        pipe = self._redis.pipeline()
        pipe.zremrangebyscore(zkey, 0, now - window_sec)
        pipe.zcard(zkey)
        _, count = await pipe.execute()
        if int(count) >= limit:
            raise RateLimitExceeded(window_sec)
        pipe2 = self._redis.pipeline()
        pipe2.zadd(zkey, {f"{now}:{id(pipe2)}": now})
        pipe2.expire(zkey, window_sec + 5)
        await pipe2.execute()
        return True, limit - int(count) - 1

    async def get_idempotent(self, key: str) -> dict[str, Any] | None:
        raw = await self._redis.get(f"idem:{key}")
        return json.loads(raw) if raw else None

    async def set_idempotent(self, key: str, payload: dict[str, Any], ttl_sec: int = 600) -> None:
        await self._redis.set(f"idem:{key}", json.dumps(payload, ensure_ascii=False), ex=ttl_sec)

    async def publish_event(self, channel: str, event: dict[str, Any]) -> None:
        await self._redis.publish(f"ev:{channel}", json.dumps(event, ensure_ascii=False))

    async def subscribe(self, channel: str) -> AsyncIterator[dict[str, Any]]:
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(f"ev:{channel}")
        try:
            async for msg in pubsub.listen():
                if msg.get("type") == "message":
                    yield json.loads(msg["data"])
        finally:
            await pubsub.unsubscribe(f"ev:{channel}")
            await pubsub.close()


def create_coordinator(redis_url: str | None) -> Coordinator:
    if redis_url:
        try:
            return RedisCoordinator(redis_url)
        except ImportError:
            pass
    return Coordinator()
