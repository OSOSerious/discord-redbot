"""
pytest test suite for the NEXUS semantic cache cog.

Coverage targets
----------------
- _L1Cache: get/set, TTL expiry, LRU eviction, clear, hit/miss counters
- MultiLayerCache: L1 hits, L2 backfill, degradation when Redis unavailable
- SemanticCache: embedding generation, similarity matching, threshold filtering
- End-to-end store-then-get round-trips
- Graceful degradation under Redis and fastembed absence

Mocking strategy
----------------
Redis is mocked with a plain in-memory dict-based stub that implements the
subset of the redis.asyncio.Redis API used by MultiLayerCache:
  get, set, delete, flushdb, ping, ttl, aclose

fastembed is mocked with a MagicMock returning deterministic 384-dim vectors.
No third-party test dependencies (no fakeredis) are required.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

# ---------------------------------------------------------------------------
# In-memory Redis stub
# ---------------------------------------------------------------------------


class _InMemoryRedis:
    """Minimal redis.asyncio.Redis stand-in backed by a plain dict.

    Implements: get, set, delete, flushdb, ping, ttl, aclose.
    TTL tracking uses ``time.monotonic()`` for deterministic expiry control.
    """

    def __init__(self) -> None:
        self._store: dict[str, tuple[bytes, Optional[float]]] = {}
        # Allows tests to override expiry timestamps directly.

    def _is_expired(self, key: str) -> bool:
        if key not in self._store:
            return True
        _, expiry = self._store[key]
        if expiry is None:
            return False
        return time.monotonic() > expiry

    async def get(self, key: str) -> Optional[bytes]:
        if self._is_expired(key):
            self._store.pop(key, None)
            return None
        value, _ = self._store[key]
        return value

    async def set(
        self,
        key: str,
        value: bytes,
        ex: Optional[int] = None,
        **_kwargs: Any,
    ) -> None:
        expiry = (time.monotonic() + ex) if ex is not None else None
        self._store[key] = (value, expiry)

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if self._store.pop(key, None) is not None:
                removed += 1
        return removed

    async def flushdb(self) -> None:
        self._store.clear()

    async def ping(self) -> bool:
        return True

    async def ttl(self, key: str) -> int:
        if key not in self._store or self._is_expired(key):
            return -2  # Redis convention: key does not exist
        _, expiry = self._store[key]
        if expiry is None:
            return -1  # no expiry
        remaining = int(expiry - time.monotonic())
        return max(0, remaining)

    async def aclose(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Deterministic embedding helpers
# ---------------------------------------------------------------------------


def _unit_vec(seed: int = 0, dim: int = 384) -> np.ndarray:
    """Return a deterministic unit vector seeded by *seed*."""
    rng = np.random.default_rng(seed)
    v = rng.random(dim).astype(np.float32)
    v /= float(np.linalg.norm(v))
    return v


def _make_embed_model(seed: int = 0) -> MagicMock:
    """Return a mock fastembed model that produces a fixed unit vector."""
    model = MagicMock()
    fixed_vec = _unit_vec(seed)

    def _embed_fn(texts: list[str]) -> list[np.ndarray]:
        return [fixed_vec] * len(list(texts))

    model.embed.side_effect = _embed_fn
    return model


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def in_memory_redis() -> _InMemoryRedis:
    """Return a fresh in-memory Redis stub."""
    return _InMemoryRedis()


@pytest.fixture
async def l1_cache():
    """Return a fresh _L1Cache with max_size=3 for eviction tests."""
    from cogs.nexus_cache.multi_layer import _L1Cache

    return _L1Cache(max_size=3)


@pytest.fixture
async def multi_cache(in_memory_redis: _InMemoryRedis):
    """Return a MultiLayerCache wired to the in-memory Redis stub."""
    from cogs.nexus_cache.multi_layer import MultiLayerCache

    cache = MultiLayerCache(redis_url="redis://localhost:6379/0", l1_max_size=5)
    cache._redis = in_memory_redis
    cache._redis_available = True
    yield cache
    await cache.close()


@pytest.fixture
async def semantic_cache(multi_cache):
    """Return a SemanticCache with a mock fastembed model (seed=0)."""
    from cogs.nexus_cache.semantic_cache import SemanticCache

    sc = SemanticCache(cache=multi_cache, similarity_threshold=0.92)
    sc._model = _make_embed_model(seed=0)
    yield sc


# ---------------------------------------------------------------------------
# _L1Cache Tests
# ---------------------------------------------------------------------------


class TestL1Cache:
    """Unit tests for the in-process LRU cache."""

    async def test_get_miss_on_empty_cache(self, l1_cache) -> None:
        result = await l1_cache.get("absent")
        assert result is None

    async def test_set_then_get_returns_value(self, l1_cache) -> None:
        await l1_cache.set("k", b"hello", ttl=60)
        assert await l1_cache.get("k") == b"hello"

    async def test_overwrite_updates_value(self, l1_cache) -> None:
        await l1_cache.set("k", b"first", ttl=60)
        await l1_cache.set("k", b"second", ttl=60)
        assert await l1_cache.get("k") == b"second"

    async def test_delete_removes_entry(self, l1_cache) -> None:
        await l1_cache.set("k", b"data", ttl=60)
        await l1_cache.delete("k")
        assert await l1_cache.get("k") is None

    async def test_delete_nonexistent_key_is_safe(self, l1_cache) -> None:
        # Must not raise
        await l1_cache.delete("ghost")

    async def test_lru_eviction_drops_least_recently_used(self, l1_cache) -> None:
        """max_size=3; inserting 4th entry evicts the LRU key."""
        await l1_cache.set("a", b"A", ttl=60)
        await l1_cache.set("b", b"B", ttl=60)
        await l1_cache.set("c", b"C", ttl=60)
        # Access "a" to refresh it — "b" becomes LRU
        await l1_cache.get("a")
        await l1_cache.set("d", b"D", ttl=60)

        assert await l1_cache.get("b") is None  # evicted
        assert await l1_cache.get("a") == b"A"
        assert await l1_cache.get("c") == b"C"
        assert await l1_cache.get("d") == b"D"

    async def test_expired_entry_returns_none(self, l1_cache) -> None:
        """Lazily-expired entries must be treated as misses."""
        await l1_cache.set("exp", b"data", ttl=300)
        # Manually backdate the expiry to simulate TTL elapsed
        async with l1_cache._lock:
            value, _ = l1_cache._store["exp"]
            l1_cache._store["exp"] = (value, time.monotonic() - 1.0)

        assert await l1_cache.get("exp") is None

    async def test_clear_removes_all_entries(self, l1_cache) -> None:
        await l1_cache.set("a", b"A", ttl=60)
        await l1_cache.set("b", b"B", ttl=60)
        await l1_cache.clear()
        assert l1_cache.size == 0
        assert await l1_cache.get("a") is None

    async def test_clear_resets_hit_miss_counters(self, l1_cache) -> None:
        await l1_cache.set("x", b"v", ttl=60)
        await l1_cache.get("x")   # hit
        await l1_cache.get("y")   # miss
        await l1_cache.clear()
        assert l1_cache.hits == 0
        assert l1_cache.misses == 0

    async def test_hit_miss_counters_track_correctly(self, l1_cache) -> None:
        await l1_cache.set("x", b"v", ttl=60)
        await l1_cache.get("x")   # hit
        await l1_cache.get("x")   # hit
        await l1_cache.get("y")   # miss

        assert l1_cache.hits == 2
        assert l1_cache.misses == 1

    @pytest.mark.parametrize("payload", [b"", b"\x00\xff", b"x" * 10_000])
    async def test_arbitrary_byte_values(self, l1_cache, payload: bytes) -> None:
        await l1_cache.set("k", payload, ttl=60)
        assert await l1_cache.get("k") == payload


# ---------------------------------------------------------------------------
# MultiLayerCache Tests
# ---------------------------------------------------------------------------


class TestMultiLayerCache:
    """Tests for the two-layer cache (L1 LRU + stubbed L2 Redis)."""

    async def test_get_returns_none_on_empty(self, multi_cache) -> None:
        assert await multi_cache.get("nope") is None

    async def test_set_then_get_round_trip(self, multi_cache) -> None:
        await multi_cache.set("key", b"value", ttl=60)
        assert await multi_cache.get("key") == b"value"

    async def test_l1_hit_does_not_require_redis(self, multi_cache) -> None:
        """L1 hit path must not touch Redis even when Redis flag is False."""
        await multi_cache._l1.set("l1only", b"cached", ttl=60)
        multi_cache._redis_available = False
        assert await multi_cache.get("l1only") == b"cached"

    async def test_l2_backfills_l1_on_hit(self, multi_cache, in_memory_redis) -> None:
        """A Redis-only entry must be promoted to L1 after the first get()."""
        await in_memory_redis.set("l2only", b"from_l2", ex=300)

        assert await multi_cache._l1.get("l2only") is None  # not in L1 yet
        result = await multi_cache.get("l2only")
        assert result == b"from_l2"
        # L1 must now hold the value
        assert await multi_cache._l1.get("l2only") == b"from_l2"

    async def test_delete_removes_from_both_layers(
        self, multi_cache, in_memory_redis
    ) -> None:
        await multi_cache.set("del", b"bye", ttl=60)
        await multi_cache.delete("del")

        assert await multi_cache._l1.get("del") is None
        assert await in_memory_redis.get("del") is None

    async def test_clear_flushes_both_layers(self, multi_cache) -> None:
        await multi_cache.set("a", b"A", ttl=60)
        await multi_cache.set("b", b"B", ttl=60)
        await multi_cache.clear()
        assert await multi_cache.get("a") is None
        assert await multi_cache.get("b") is None

    async def test_hit_ratio_computed_correctly(self, multi_cache) -> None:
        await multi_cache.set("r", b"v", ttl=60)
        await multi_cache.get("r")      # hit
        await multi_cache.get("r")      # hit
        await multi_cache.get("miss")   # miss
        # 2 hits / 3 total
        assert abs(multi_cache.hit_ratio - 2 / 3) < 1e-6

    async def test_hit_ratio_zero_when_no_gets(self, multi_cache) -> None:
        assert multi_cache.hit_ratio == 0.0

    async def test_health_check_returns_expected_keys(self, multi_cache) -> None:
        health = await multi_cache.health_check()
        expected_keys = {
            "l1_status", "l1_size", "l1_max_size",
            "l1_hits", "l1_misses",
            "l2_status", "l2_hits", "l2_misses",
            "hit_ratio", "total_gets",
        }
        assert expected_keys.issubset(health.keys())

    async def test_health_check_ok_when_redis_available(self, multi_cache) -> None:
        health = await multi_cache.health_check()
        assert health["l1_status"] == "ok"
        assert health["l2_status"] == "ok"

    async def test_health_check_degraded_when_redis_none(self, multi_cache) -> None:
        multi_cache._redis = None
        health = await multi_cache.health_check()
        assert health["l2_status"] in ("degraded", "unavailable")

    async def test_degradation_to_l1_only_when_redis_down(self, multi_cache) -> None:
        """L1 must continue serving data when Redis becomes unavailable."""
        await multi_cache.set("safe", b"data", ttl=60)
        multi_cache._redis_available = False
        assert await multi_cache.get("safe") == b"data"

    async def test_redis_write_failure_does_not_raise(self, multi_cache) -> None:
        """Redis set error must be swallowed — L1 still written."""
        multi_cache._redis = None
        multi_cache._redis_available = True  # flag says up, client is None

        # Should not raise; L1 write still succeeds
        await multi_cache.set("ghost", b"val", ttl=60)
        assert await multi_cache._l1.get("ghost") == b"val"

    async def test_l1_only_mode_via_connect_failure(self) -> None:
        """connect() with unreachable Redis must degrade silently."""
        from cogs.nexus_cache.multi_layer import MultiLayerCache

        cache = MultiLayerCache(
            redis_url="redis://127.0.0.1:19999/0", l1_max_size=10
        )
        await cache.connect()
        assert cache._redis_available is False

        await cache.set("x", b"y", ttl=60)
        assert await cache.get("x") == b"y"

        health = await cache.health_check()
        assert health["l2_status"] in ("degraded", "unavailable")
        await cache.close()


# ---------------------------------------------------------------------------
# SemanticCache Tests
# ---------------------------------------------------------------------------


class TestSemanticCache:
    """Tests for the embedding-based semantic similarity cache."""

    async def test_get_returns_none_on_empty_index(self, semantic_cache) -> None:
        result = await semantic_cache.get("what is asyncio?")
        assert result is None

    async def test_set_then_identical_query_hits(self, semantic_cache) -> None:
        """After storing, the same query must yield a cache hit."""
        await semantic_cache.set("what is asyncio?", "asyncio is Python's async runtime")
        result = await semantic_cache.get("what is asyncio?")
        assert result == "asyncio is Python's async runtime"

    async def test_hit_increments_semantic_hits(self, semantic_cache) -> None:
        await semantic_cache.set("q", "r")
        await semantic_cache.get("q")
        assert semantic_cache.semantic_hits == 1
        assert semantic_cache.semantic_misses == 0

    async def test_miss_increments_semantic_misses(self, semantic_cache) -> None:
        await semantic_cache.get("never stored")
        assert semantic_cache.semantic_hits == 0
        assert semantic_cache.semantic_misses == 1

    async def test_index_size_grows_on_set(self, semantic_cache) -> None:
        assert semantic_cache.index_size == 0
        await semantic_cache.set("q1", "r1")
        assert semantic_cache.index_size == 1
        await semantic_cache.set("q2", "r2")
        assert semantic_cache.index_size == 2

    async def test_set_overwrites_same_query(self, semantic_cache) -> None:
        """Re-storing the same query must update the response without
        duplicating the index entry."""
        await semantic_cache.set("define cache", "first response")
        await semantic_cache.set("define cache", "updated response")
        assert semantic_cache.index_size == 1  # no duplicate
        result = await semantic_cache.get("define cache")
        assert result == "updated response"

    async def test_below_threshold_returns_none(self, semantic_cache) -> None:
        """A threshold higher than the stored entry's similarity must miss.

        The mock model returns the same unit vector for every text, so
        an identical query would score 1.0 on the semantic path AND hit
        on the exact-match fallback.  We test the threshold gate by using
        a *fresh* SemanticCache with two *different* mock vectors: one for
        the stored query and a slightly rotated one for the lookup, so the
        cosine similarity is below the threshold and exact-match also misses
        (different SHA-256 key).
        """
        from cogs.nexus_cache.semantic_cache import SemanticCache

        # vec_a and vec_b are orthogonal — similarity == 0.0
        vec_a = np.zeros(384, dtype=np.float32)
        vec_a[0] = 1.0
        vec_b = np.zeros(384, dtype=np.float32)
        vec_b[1] = 1.0

        call_n = 0

        def _embed_side(texts: list[str]) -> list[np.ndarray]:
            nonlocal call_n
            result = [vec_a if call_n == 0 else vec_b]
            call_n += 1
            return result

        # Use the same multi_cache from the fixture but a fresh SemanticCache
        sc = SemanticCache(cache=semantic_cache._cache, similarity_threshold=0.92)
        sc._model = MagicMock()
        sc._model.embed.side_effect = _embed_side

        # Store "stored query" with vec_a
        await sc.set("stored query", "cached response")
        # Look up "different query" with vec_b — different SHA-256, similarity=0
        result = await sc.get("different query")
        assert result is None

    async def test_clear_empties_index(self, semantic_cache) -> None:
        await semantic_cache.set("q", "r")
        await semantic_cache.clear()
        assert semantic_cache.index_size == 0

    async def test_clear_resets_counters(self, semantic_cache) -> None:
        await semantic_cache.set("q", "r")
        await semantic_cache.get("q")
        await semantic_cache.get("missing")
        await semantic_cache.clear()
        assert semantic_cache.semantic_hits == 0
        assert semantic_cache.semantic_misses == 0

    async def test_clear_makes_previous_entries_unreachable(self, semantic_cache) -> None:
        await semantic_cache.set("hello", "world")
        await semantic_cache.clear()
        assert await semantic_cache.get("hello") is None

    async def test_hit_ratio_property_reflects_stats(self, multi_cache) -> None:
        """hit_ratio == hits / (hits + misses).

        Uses a fresh SemanticCache with a model that returns distinct vectors
        per call: vec_a for the stored entry, vec_b (orthogonal) for the two
        misses.  This ensures the two "miss" lookups can never accidentally
        hit on the semantic path.
        """
        from cogs.nexus_cache.semantic_cache import SemanticCache

        vec_a = np.zeros(384, dtype=np.float32)
        vec_a[0] = 1.0
        vec_b = np.zeros(384, dtype=np.float32)
        vec_b[1] = 1.0  # orthogonal to vec_a → cosine = 0.0

        # Sequence: set("q") → embed once with vec_a
        #           get("q") → embed with vec_a → similarity 1.0 → HIT
        #           get("m1") → embed with vec_b → similarity 0.0 → MISS
        #           get("m2") → embed with vec_b → similarity 0.0 → MISS
        emit = iter([vec_a, vec_a, vec_b, vec_b])

        model = MagicMock()
        model.embed.side_effect = lambda texts: [next(emit)]

        sc = SemanticCache(cache=multi_cache, similarity_threshold=0.92)
        sc._model = model

        await sc.set("q", "r")        # consumes vec_a
        await sc.get("q")             # consumes vec_a → HIT  (sim=1.0)
        await sc.get("miss1")         # consumes vec_b → MISS (sim=0.0, different key)
        await sc.get("miss2")         # consumes vec_b → MISS (sim=0.0, different key)

        # 1 hit / 3 total = 0.333…
        assert abs(sc.hit_ratio - 1 / 3) < 1e-6

    async def test_hit_ratio_zero_with_no_lookups(self, semantic_cache) -> None:
        assert semantic_cache.hit_ratio == 0.0

    async def test_multiple_queries_independently_cached(self, semantic_cache) -> None:
        """Different queries (each with a different mock vector) are stored and
        retrieved independently."""
        # Give each query a distinct embedding by varying the mock
        vec_a = _unit_vec(seed=10)
        vec_b = _unit_vec(seed=20)

        call_count = 0

        def _embed_side_effect(texts: list[str]) -> list[np.ndarray]:
            nonlocal call_count
            vecs = [vec_a, vec_b]
            result = [vecs[call_count % 2]]
            call_count += 1
            return result

        semantic_cache._model.embed.side_effect = _embed_side_effect

        await semantic_cache.set("query_a", "response_a")
        await semantic_cache.set("query_b", "response_b")
        assert semantic_cache.index_size == 2

    async def test_fastembed_unavailable_falls_back_to_exact_match(
        self, multi_cache
    ) -> None:
        """When fastembed is unavailable (model=None), get/set must work via
        exact-match (SHA-256 key) without raising."""
        from cogs.nexus_cache.semantic_cache import SemanticCache

        sc = SemanticCache(cache=multi_cache, similarity_threshold=0.92)
        # Deliberately leave _model as None (fastembed not loaded)
        assert sc._model is None

        with patch(
            "cogs.nexus_cache.semantic_cache._FASTEMBED_AVAILABLE", False
        ):
            await sc.set("exact query", "exact response")
            result = await sc.get("exact query")

        assert result == "exact response"

    async def test_ttl_propagated_to_multi_layer(self, semantic_cache, multi_cache) -> None:
        """TTL passed to set() must be forwarded to MultiLayerCache."""
        original_set = multi_cache.set
        recorded_ttls: list[int] = []

        async def spy_set(key: str, value: bytes, ttl: int = 300) -> None:
            recorded_ttls.append(ttl)
            await original_set(key, value, ttl=ttl)

        multi_cache.set = spy_set
        await semantic_cache.set("q", "r", ttl=7200)
        assert 7200 in recorded_ttls


# ---------------------------------------------------------------------------
# Cosine similarity unit tests
# ---------------------------------------------------------------------------


class TestCosineSimilarity:
    """Direct tests for the _cosine_similarity helper function."""

    def _sim(self, a: np.ndarray, b: np.ndarray) -> float:
        from cogs.nexus_cache.semantic_cache import _cosine_similarity

        return _cosine_similarity(a, b)

    def test_identical_unit_vectors_return_one(self) -> None:
        v = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        assert abs(self._sim(v, v) - 1.0) < 1e-6

    def test_orthogonal_vectors_return_zero(self) -> None:
        a = np.array([1.0, 0.0], dtype=np.float32)
        b = np.array([0.0, 1.0], dtype=np.float32)
        assert self._sim(a, b) == 0.0

    def test_opposite_vectors_clamped_to_zero(self) -> None:
        a = np.array([1.0, 0.0], dtype=np.float32)
        b = np.array([-1.0, 0.0], dtype=np.float32)
        # Raw cosine = -1.0, must clamp to 0.0
        assert self._sim(a, b) == 0.0

    @pytest.mark.parametrize("angle_deg", [0, 30, 45, 60, 89])
    def test_known_angles(self, angle_deg: int) -> None:
        import math

        rad = math.radians(angle_deg)
        a = np.array([1.0, 0.0], dtype=np.float32)
        b = np.array([math.cos(rad), math.sin(rad)], dtype=np.float32)
        expected = math.cos(rad)
        assert abs(self._sim(a, b) - expected) < 1e-5


# ---------------------------------------------------------------------------
# _normalize helper tests
# ---------------------------------------------------------------------------


class TestNormalize:
    """Unit tests for the _normalize helper."""

    def test_unit_vector_unchanged(self) -> None:
        from cogs.nexus_cache.semantic_cache import _normalize

        v = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        result = _normalize(v)
        assert abs(np.linalg.norm(result) - 1.0) < 1e-6

    def test_arbitrary_vector_becomes_unit(self) -> None:
        from cogs.nexus_cache.semantic_cache import _normalize

        v = np.array([3.0, 4.0], dtype=np.float32)
        result = _normalize(v)
        assert abs(np.linalg.norm(result) - 1.0) < 1e-6

    def test_zero_vector_returns_zero(self) -> None:
        from cogs.nexus_cache.semantic_cache import _normalize

        v = np.zeros(4, dtype=np.float32)
        result = _normalize(v)
        assert float(np.linalg.norm(result)) == 0.0


# ---------------------------------------------------------------------------
# SHA-256 key generation
# ---------------------------------------------------------------------------


class TestSha256Key:
    """Unit tests for _sha256_key (normalisation + hashing)."""

    def test_identical_strings_produce_same_key(self) -> None:
        from cogs.nexus_cache.semantic_cache import _sha256_key

        assert _sha256_key("hello") == _sha256_key("hello")

    def test_case_and_whitespace_normalised(self) -> None:
        from cogs.nexus_cache.semantic_cache import _sha256_key

        # strip() + lower() applied before hashing
        assert _sha256_key("  Hello  ") == _sha256_key("hello")

    def test_different_strings_produce_different_keys(self) -> None:
        from cogs.nexus_cache.semantic_cache import _sha256_key

        assert _sha256_key("foo") != _sha256_key("bar")

    def test_key_is_64_character_hex(self) -> None:
        from cogs.nexus_cache.semantic_cache import _sha256_key

        key = _sha256_key("some text")
        assert len(key) == 64
        assert all(c in "0123456789abcdef" for c in key)
