"""Bounded, process-local GitHub delivery idempotency tracking."""

from __future__ import annotations

import asyncio
import time


class DeliveryTracker:
    """Claim GitHub delivery IDs once within a bounded TTL window.

    This protects a single process from duplicate webhook retries. Deployments
    with multiple replicas should back this contract with a shared datastore.
    """

    def __init__(self, *, ttl_seconds: float = 86_400, max_entries: int = 10_000) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if max_entries <= 0:
            raise ValueError("max_entries must be positive")
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._claimed: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def claim(self, delivery_id: str | None) -> bool:
        """Return false when this process has already claimed the ID."""

        normalized = delivery_id.strip() if delivery_id else ""
        if not normalized:
            return True

        now = time.monotonic()
        async with self._lock:
            expired = [key for key, expires_at in self._claimed.items() if expires_at <= now]
            for key in expired:
                del self._claimed[key]
            if normalized in self._claimed:
                return False
            if len(self._claimed) >= self._max_entries:
                oldest = min(self._claimed, key=self._claimed.get)
                del self._claimed[oldest]
            self._claimed[normalized] = now + self._ttl_seconds
            return True
