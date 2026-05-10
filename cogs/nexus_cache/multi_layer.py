"""
MultiLayerCache — two-layer cache: L1 in-memory LRU + L2 Redis.

L1 guarantees sub-microsecond access for hot keys.
L2 provides cross-process persistence with configurable TTL.
If Redis is unavailable the cache degrades to L1-only transparently.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from typing import Optional

log = logging.getLogger("nexus.cache.multi_layer")


class _L1Cache:
    """
    Thread-safe async LRU cache backed by an OrderedDict.

    Eviction policy: least-recently-used entry is dropped when max_size
    is exceeded.  Each entry carries an absolute expiry timestamp computed
    from the monotonic clock so TTL is wall-clock independent.
    """

    def __init__(self, max_size: int = 1000) -> None:
        self._max_size: int = max_size
        # OrderedDict preserves insertion order; we move hits to the end
        # so the oldest (LRU) entry is always at the front.
        self._store: OrderedDict[str, tuple[bytes, float]] = OrderedDict()
        self._lock: asyncio.Lock = asyncio.Lock()
        self._hits: int = 0
        self._misses: int = 0

    # ------------------------------------------------------------------
    # Public async interface
    # ------------------------------------------------------------------

    async def get(self, key: str) -> Optional[bytes]:
        """Return the cached bytes for *key*, or None on miss/expiry.

        Args:
            key: Cache key string.

        Returns:
            Cached bytes if present and not expired, else None.
        """
        async with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self._misses += 1
                return None

            value, expiry = entry
            if time.monotonic() > expiry:
                # Lazy expiry — remove stale entry on access
                del self._store[key]
                self._misses += 1
                return None

            # Move to end to mark as recently used
            self._store.move_to_end(key)
            self._hits += 1
            return value

    async def set(self, key: str, value: bytes, ttl: int = 300) -> None:
        """Write *value* under *key* with a *ttl*-second lifetime.

        Args:
            key:   Cache key string.
            value: Raw bytes to store.
            ttl:   Time-to-live in seconds (default 300).
        """
        expiry = time.monotonic() + ttl
        async with self._lock:
            if key in self._store:
                # Refresh position on update
                self._store.move_to_end(key)
            self._store[key] = (value, expiry)
            # Evict LRU entry if over capacity
            if len(self._store) > self._max_size:
                self._store.popitem(last=False)

    async def delete(self, key: str) -> None:
        """Remove *key* from L1 if it exists.

        Args:
            key: Cache key string.
        """
        async with self._lock:
            self._store.pop(key, None)

    async def clear(self) -> None:
        """Flush all entries from L1."""
        async with self._lock:
            self._store.clear()
            self._hits = 0
            self._misses = 0

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    @property
    def hits(self) -> int:
        """Total L1 cache hits since last clear."""
        return self._hits

    @property
    def misses(self) -> int:
        """Total L1 cache misses since last clear."""
        return self._misses

    @property
    def size(self) -> int:
        """Current number of entries in L1 (includes potentially stale)."""
        return len(self._store)

    @property
    def max_size(self) -> int:
        """Configured maximum L1 capacity."""
        return self._max_size


class MultiLayerCache:
    """
    Two-layer cache: L1 (in-memory LRU) and L2 (Redis).

    Read path:
        1. Check L1 → return on hit.
        2. Check L2 → on hit, backfill L1 and return.
        3. Return None (caller must fetch from source).

    Write path:
        Write to L1 and L2 concurrently.  L2 failure is logged but
        does not propagate — L1 remains the authoritative store.

    Args:
        redis_url:  Redis connection URL (e.g. ``redis://localhost:6379/0``).
        l1_max_size: Maximum number of entries in the L1 LRU cache.
    """

    def __init__(
        self,
        redis_url: str = "redis://localhost:6379/0",
        l1_max_size: int = 1000,
    ) -> None:
        self._redis_url: str = redis_url
        self._l1: _L1Cache = _L1Cache(max_size=l1_max_size)
        self._redis: Optional[object] = None  # redis.asyncio.Redis
        self._redis_available: bool = False
        self._l2_hits: int = 0
        self._l2_misses: int = 0
        self._total_gets: int = 0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """Create the Redis connection pool.  Call once during cog_load.

        Failure is non-fatal — the cache degrades to L1-only mode and
        logs a warning.
        """
        try:
            import redis.asyncio as aioredis  # type: ignore[import]

            pool = aioredis.ConnectionPool.from_url(
                self._redis_url,
                max_connections=20,
                decode_responses=False,  # we store raw bytes
                socket_connect_timeout=2,
                socket_timeout=2,
            )
            client = aioredis.Redis(connection_pool=pool)
            # Verify connectivity
            await client.ping()
            self._redis = client
            self._redis_available = True
            log.info("MultiLayerCache: Redis connected at %s", self._redis_url)
        except Exception as exc:
            log.warning(
                "MultiLayerCache: Redis unavailable (%s) — operating in L1-only mode",
                exc,
            )
            self._redis_available = False

    async def close(self) -> None:
        """Close the Redis connection pool.  Call during cog_unload."""
        if self._redis is not None:
            try:
                await self._redis.aclose()  # type: ignore[attr-defined]
            except Exception as exc:
                log.debug("MultiLayerCache: error closing Redis client: %s", exc)
            finally:
                self._redis = None
                self._redis_available = False

    # ------------------------------------------------------------------
    # Core operations
    # ------------------------------------------------------------------

    async def get(self, key: str) -> Optional[bytes]:
        """Retrieve *key* from L1 then L2.

        L1 hit promotes nothing (already in L1).
        L2 hit backfills L1 with the remaining Redis TTL (capped at 300 s).

        Args:
            key: Cache key string.

        Returns:
            Cached bytes or None if absent in both layers.
        """
        self._total_gets += 1

        # --- L1 probe ---
        value = await self._l1.get(key)
        if value is not None:
            return value

        # --- L2 probe ---
        if not self._redis_available or self._redis is None:
            self._l2_misses += 1
            return None

        try:
            value = await self._redis.get(key)  # type: ignore[union-attr]
            if value is not None:
                self._l2_hits += 1
                # Backfill L1 — fetch remaining TTL from Redis to avoid
                # serving a stale entry beyond the original expiry.
                remaining_ttl = await self._redis.ttl(key)  # type: ignore[union-attr]
                backfill_ttl = max(1, min(remaining_ttl, 300)) if remaining_ttl > 0 else 60
                await self._l1.set(key, value, ttl=backfill_ttl)
                return value
            else:
                self._l2_misses += 1
                return None
        except Exception as exc:
            log.warning("MultiLayerCache: L2 get error for key %r: %s", key, exc)
            self._redis_available = False
            self._l2_misses += 1
            return None

    async def set(self, key: str, value: bytes, ttl: int = 300) -> None:
        """Write *value* under *key* to both L1 and L2 with *ttl* seconds.

        L2 failure is logged but does not raise — L1 write always succeeds.

        Args:
            key:   Cache key string.
            value: Raw bytes to store.
            ttl:   Time-to-live in seconds (default 300).
        """
        await self._l1.set(key, value, ttl=ttl)

        if self._redis_available and self._redis is not None:
            try:
                await self._redis.set(key, value, ex=ttl)  # type: ignore[union-attr]
            except Exception as exc:
                log.warning("MultiLayerCache: L2 set error for key %r: %s", key, exc)
                self._redis_available = False

    async def delete(self, key: str) -> None:
        """Remove *key* from both layers.

        Args:
            key: Cache key string.
        """
        await self._l1.delete(key)

        if self._redis_available and self._redis is not None:
            try:
                await self._redis.delete(key)  # type: ignore[union-attr]
            except Exception as exc:
                log.warning("MultiLayerCache: L2 delete error for key %r: %s", key, exc)
                self._redis_available = False

    async def clear(self) -> None:
        """Flush all entries from both L1 and L2 (FLUSHDB on Redis).

        Warning: This flushes the entire Redis database selected in the
        connection URL.  In shared-Redis deployments, use a namespaced
        SCAN+DEL instead.
        """
        await self._l1.clear()
        self._l2_hits = 0
        self._l2_misses = 0
        self._total_gets = 0

        if self._redis_available and self._redis is not None:
            try:
                await self._redis.flushdb()  # type: ignore[union-attr]
                log.info("MultiLayerCache: Redis DB flushed")
            except Exception as exc:
                log.warning("MultiLayerCache: L2 clear error: %s", exc)
                self._redis_available = False

    # ------------------------------------------------------------------
    # Stats & health
    # ------------------------------------------------------------------

    @property
    def hit_ratio(self) -> float:
        """Combined L1+L2 hit ratio over all get() calls.

        Returns:
            Float in [0.0, 1.0]. Returns 0.0 when no gets have occurred.
        """
        if self._total_gets == 0:
            return 0.0
        total_hits = self._l1.hits + self._l2_hits
        return total_hits / self._total_gets

    async def health_check(self) -> dict[str, object]:
        """Return a health snapshot of both cache layers.

        Returns:
            Dictionary with keys:
                l1_status       "ok"
                l1_size         current entry count
                l1_max_size     configured capacity
                l1_hits         total L1 hits
                l1_misses       total L1 misses
                l2_status       "ok" | "degraded" | "unavailable"
                l2_hits         total L2 hits
                l2_misses       total L2 misses
                hit_ratio       combined float [0, 1]
                total_gets      cumulative get() calls
        """
        l2_status = "unavailable"
        if self._redis is not None:
            try:
                await self._redis.ping()  # type: ignore[union-attr]
                self._redis_available = True
                l2_status = "ok"
            except Exception as exc:
                log.debug("MultiLayerCache: health_check Redis ping failed: %s", exc)
                self._redis_available = False
                l2_status = "degraded"

        return {
            "l1_status": "ok",
            "l1_size": self._l1.size,
            "l1_max_size": self._l1.max_size,
            "l1_hits": self._l1.hits,
            "l1_misses": self._l1.misses,
            "l2_status": l2_status,
            "l2_hits": self._l2_hits,
            "l2_misses": self._l2_misses,
            "hit_ratio": self.hit_ratio,
            "total_gets": self._total_gets,
        }
