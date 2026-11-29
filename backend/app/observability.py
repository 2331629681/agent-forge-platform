"""Structured JSON logging, TraceID propagation, and lightweight runtime metrics."""

from __future__ import annotations

import contextvars
import json
import logging
import time
import uuid
from collections import defaultdict
from threading import Lock
from typing import Any

trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="-")


def new_trace_id() -> str:
    return uuid.uuid4().hex[:16]


def get_trace_id() -> str:
    return trace_id_var.get()


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created)),
            "level": record.levelname,
            "logger": record.name,
            "trace_id": get_trace_id(),
            "msg": record.getMessage(),
        }
        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging() -> logging.Logger:
    logger = logging.getLogger("agentforge")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


class MetricsRegistry:
    """Thread-safe in-process metrics (Prometheus-compatible summary endpoint)."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._counters: dict[str, int] = defaultdict(int)
        self._latencies_ms: dict[str, list[float]] = defaultdict(list)

    def inc(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._counters[name] += amount

    def observe_latency(self, name: str, ms: float) -> None:
        with self._lock:
            bucket = self._latencies_ms[name]
            bucket.append(ms)
            if len(bucket) > 2000:
                del bucket[:1000]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            lat_summary: dict[str, dict[str, float]] = {}
            for k, vals in self._latencies_ms.items():
                if not vals:
                    continue
                s = sorted(vals)
                n = len(s)
                lat_summary[k] = {
                    "count": n,
                    "p50_ms": round(s[int(0.50 * (n - 1))], 2),
                    "p95_ms": round(s[int(0.95 * (n - 1))], 2),
                    "p99_ms": round(s[int(0.99 * (n - 1))], 2),
                }
            return {
                "counters": dict(self._counters),
                "latencies": lat_summary,
            }


metrics = MetricsRegistry()
logger = configure_logging()
