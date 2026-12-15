"""Redis-backed short-TTL cache for scanner snapshots (PR #2 finding 6).

Used ONLY for read-only scanner snapshots (`/api/opportunities`) with a
5-second TTL. Execution paths always fetch fresh books — a cache hit can
never authorise or shape an order. All operations fail open (return None /
no-op) when Redis is unreachable, so market-data endpoints keep working;
health reporting surfaces the real connection state separately.
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)


class SpotCache:
    def __init__(self, redis_url: str = "", *, client: Any | None = None):
        self._client = client
        self._url = redis_url
        if self._client is None and redis_url:
            try:
                import redis  # lazy: tests/import stay dependency-light
                self._client = redis.from_url(
                    redis_url, socket_connect_timeout=0.5, socket_timeout=0.5,
                    decode_responses=True)
            except Exception as exc:
                log.warning("AAT Redis client unavailable (%s): %s", type(exc).__name__, exc)
                self._client = None

    @property
    def configured(self) -> bool:
        return bool(self._url or self._client is not None)

    def get(self, key: str) -> str | None:
        if self._client is None:
            return None
        try:
            value = self._client.get(key)
            return value if isinstance(value, str) else None
        except Exception as exc:
            log.warning("AAT cache get failed (%s)", type(exc).__name__)
            return None

    def set(self, key: str, value: str, ttl_s: int = 5) -> bool:
        if self._client is None:
            return False
        try:
            self._client.set(key, value, ex=ttl_s)
            return True
        except Exception as exc:
            log.warning("AAT cache set failed (%s)", type(exc).__name__)
            return False

    def ping(self) -> bool:
        if self._client is None:
            return False
        try:
            return bool(self._client.ping())
        except Exception:
            return False
