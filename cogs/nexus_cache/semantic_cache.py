"""
SemanticCache — LLM response deduplication via fastembed ONNX embeddings.

Architecture
------------
Embeddings are produced locally by the BAAI/bge-small-en-v1.5 model (~33 M
parameters, 384-dimensional output) via fastembed's ONNX Runtime backend.
No GPU is required; no PyTorch dependency.

Index layout
~~~~~~~~~~~~
An in-memory list of ``(embedding_vector, cache_key)`` tuples serves as the
similarity index.  The index is scanned linearly on each lookup — acceptable
for up to ~50 k entries at 384 dimensions.  Cache keys are SHA-256 hex digests
of the normalised query string.  Full ``query → response`` payloads are stored
in the backing :class:`~nexus_cache.multi_layer.MultiLayerCache` as UTF-8
encoded bytes, keyed by the same SHA-256 digest.

Thread-safety
~~~~~~~~~~~~~
``asyncio.Lock`` serialises all index mutations (``set`` / ``clear``).  Reads
(``get``) acquire the same lock to prevent torn reads during concurrent stores.

Graceful degradation
~~~~~~~~~~~~~~~~~~~~
If ``fastembed`` is not installed the model attribute stays ``None`` and all
``get`` calls fall back to exact-match-only mode (SHA-256 key lookup in
MultiLayerCache).  A warning is emitted once at import time.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any, Optional

import numpy as np

log = logging.getLogger("nexus.cache.semantic")

# ---------------------------------------------------------------------------
# Optional fastembed import — degrade gracefully if absent
# ---------------------------------------------------------------------------

_FASTEMBED_AVAILABLE: bool = False
try:
    from fastembed import TextEmbedding as _TextEmbedding  # type: ignore[import]

    _FASTEMBED_AVAILABLE = True
except ImportError:
    log.warning(
        "SemanticCache: fastembed not installed — "
        "semantic similarity disabled, exact-match only. "
        "Install with: pip install fastembed"
    )

_MODEL_NAME = "BAAI/bge-small-en-v1.5"
_EMBEDDING_DIM = 384


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sha256_key(text: str) -> str:
    """Return the SHA-256 hex digest of *text* (UTF-8 encoded).

    Args:
        text: Input string to hash.

    Returns:
        64-character lowercase hex digest.
    """
    return hashlib.sha256(text.strip().lower().encode("utf-8")).hexdigest()


def _normalize(vec: np.ndarray) -> np.ndarray:
    """Return *vec* divided by its L2 norm.

    Returns the zero vector unchanged if the norm is zero to avoid
    division-by-zero on degenerate inputs.

    Args:
        vec: 1-D float32 numpy array.

    Returns:
        Unit-length float32 numpy array (or zero vector).
    """
    norm = float(np.linalg.norm(vec))
    if norm == 0.0:
        return vec
    return vec / norm


def _cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Return cosine similarity between two *pre-normalised* vectors.

    Both inputs must already be L2-normalised so that the dot product
    equals the cosine.  The result is clamped to ``[0.0, 1.0]``.

    Args:
        a: Normalised float32 numpy array.
        b: Normalised float32 numpy array.

    Returns:
        Similarity score in ``[0.0, 1.0]``.
    """
    return float(max(0.0, min(1.0, np.dot(a, b))))


# ---------------------------------------------------------------------------
# SemanticCache
# ---------------------------------------------------------------------------


class SemanticCache:
    """Semantic similarity cache backed by fastembed embeddings + MultiLayerCache.

    Queries are embedded with a local ONNX model and compared via cosine
    similarity.  Responses are stored in the provided :class:`MultiLayerCache`
    instance as UTF-8 bytes; embedding vectors are kept in an in-memory index
    for fast nearest-neighbour lookup.

    Args:
        cache:               Initialised :class:`MultiLayerCache` instance.
        similarity_threshold: Minimum cosine similarity to consider a cache hit
                              (default ``0.92``).
    """

    def __init__(
        self,
        cache: Any,  # MultiLayerCache — typed as Any to avoid circular import
        similarity_threshold: float = 0.92,
    ) -> None:
        self._cache = cache
        self._threshold: float = similarity_threshold

        # In-memory similarity index: list of (unit_vector, cache_key) tuples.
        # Protected by _index_lock for all reads and writes.
        self._index: list[tuple[np.ndarray, str]] = []
        self._index_lock: asyncio.Lock = asyncio.Lock()

        # fastembed model — loaded lazily by initialize()
        self._model: Optional[Any] = None
        self._model_lock: asyncio.Lock = asyncio.Lock()

        # Metrics
        self._semantic_hits: int = 0
        self._semantic_misses: int = 0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        """Load the fastembed ONNX model asynchronously (lazy, idempotent).

        The model download (~50 MB) and ONNX compilation happen only on the
        first call.  Subsequent calls return immediately.  The method is safe
        to call from multiple coroutines concurrently — the lock ensures only
        one initialisation takes place.

        Raises:
            RuntimeError: If fastembed is not installed and semantic search
                          was explicitly requested.
        """
        if self._model is not None:
            return

        async with self._model_lock:
            # Double-checked locking: another coroutine may have loaded while
            # we were waiting for the lock.
            if self._model is not None:
                return

            if not _FASTEMBED_AVAILABLE:
                log.warning(
                    "SemanticCache.initialize: fastembed unavailable — "
                    "operating in exact-match-only mode"
                )
                return

            log.info("SemanticCache: loading fastembed model %r …", _MODEL_NAME)
            model = await asyncio.to_thread(
                _TextEmbedding,  # type: ignore[name-defined]
                model_name=_MODEL_NAME,
                max_length=512,
            )
            self._model = model
            log.info("SemanticCache: fastembed model loaded (%s, %d dims)", _MODEL_NAME, _EMBEDDING_DIM)

    # ------------------------------------------------------------------
    # Embedding
    # ------------------------------------------------------------------

    async def _embed(self, text: str) -> Optional[np.ndarray]:
        """Compute a normalised embedding for *text* using fastembed.

        Wraps the synchronous ``model.embed()`` call in ``asyncio.to_thread``
        so the event loop is never blocked.  Returns ``None`` when fastembed
        is unavailable.

        Args:
            text: Query or document text.

        Returns:
            Normalised 1-D float32 numpy array, or ``None``.
        """
        if self._model is None:
            await self.initialize()
        if self._model is None:
            return None

        raw: np.ndarray = await asyncio.to_thread(
            lambda: list(self._model.embed([text]))[0]  # type: ignore[union-attr]
        )
        return _normalize(np.array(raw, dtype=np.float32))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def get(self, query: str) -> Optional[str]:
        """Find a cached response for a semantically similar query.

        Algorithm:

        1. Embed the query with fastembed (offloaded to thread pool).
        2. Scan the in-memory index for the nearest stored embedding.
        3. If the best cosine similarity >= threshold, retrieve and return
           the cached response from :class:`MultiLayerCache`.
        4. Fall back to exact-match lookup via SHA-256 key when fastembed
           is unavailable.

        Args:
            query: The natural-language query string.

        Returns:
            Cached response string if a similar query was found, else ``None``.
        """
        # --- Semantic path ---
        query_vec = await self._embed(query)
        if query_vec is not None:
            best_sim = 0.0
            best_key: Optional[str] = None

            async with self._index_lock:
                snapshot = list(self._index)  # copy for safe iteration

            for stored_vec, cache_key in snapshot:
                sim = _cosine_similarity(query_vec, stored_vec)
                if sim > best_sim:
                    best_sim = sim
                    best_key = cache_key

            if best_key is not None and best_sim >= self._threshold:
                cached_bytes = await self._cache.get(best_key)
                if cached_bytes is not None:
                    self._semantic_hits += 1
                    log.debug(
                        "SemanticCache: hit (sim=%.4f threshold=%.4f key=%r)",
                        best_sim,
                        self._threshold,
                        best_key,
                    )
                    return cached_bytes.decode("utf-8")
                # Stale index entry — remove it
                async with self._index_lock:
                    self._index = [(v, k) for v, k in self._index if k != best_key]

        # --- Exact-match fallback ---
        exact_key = _sha256_key(query)
        exact_bytes = await self._cache.get(exact_key)
        if exact_bytes is not None:
            self._semantic_hits += 1
            log.debug("SemanticCache: exact-match hit (key=%r)", exact_key)
            return exact_bytes.decode("utf-8")

        self._semantic_misses += 1
        return None

    async def set(self, query: str, response: str, ttl: int = 3600) -> None:
        """Cache a query-response pair with its embedding vector.

        Steps:

        1. Embed the query (thread-pool offload).
        2. Store the UTF-8-encoded response in MultiLayerCache under the
           SHA-256 key with the given TTL.
        3. Add (embedding, key) to the in-memory index so future similarity
           searches can locate this entry.

        When fastembed is unavailable only the exact-match store is performed
        (step 2); the semantic index is not updated.

        Args:
            query:    The query string to cache.
            response: The response string to associate with the query.
            ttl:      Cache TTL in seconds (default 3 600 = 1 h).
        """
        cache_key = _sha256_key(query)
        response_bytes = response.encode("utf-8")
        await self._cache.set(cache_key, response_bytes, ttl=ttl)

        # Embed and index
        query_vec = await self._embed(query)
        if query_vec is not None:
            async with self._index_lock:
                # Remove any existing entry for this key to prevent duplicates
                self._index = [(v, k) for v, k in self._index if k != cache_key]
                self._index.append((query_vec, cache_key))

        log.debug(
            "SemanticCache: stored (key=%r, ttl=%d, indexed=%s)",
            cache_key,
            ttl,
            query_vec is not None,
        )

    async def clear(self) -> None:
        """Clear the semantic index and flush the underlying MultiLayerCache.

        Resets both the in-memory index and the hit/miss counters.
        """
        async with self._index_lock:
            self._index.clear()

        await self._cache.clear()
        self._semantic_hits = 0
        self._semantic_misses = 0
        log.info("SemanticCache: cleared")

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def index_size(self) -> int:
        """Number of embeddings currently held in the similarity index.

        Returns:
            Non-negative integer count of indexed query embeddings.
        """
        return len(self._index)

    @property
    def semantic_hits(self) -> int:
        """Total semantic (or exact-match fallback) cache hits since last clear."""
        return self._semantic_hits

    @property
    def semantic_misses(self) -> int:
        """Total cache misses since last clear."""
        return self._semantic_misses

    @property
    def hit_ratio(self) -> float:
        """Hit ratio over all ``get()`` calls since last clear.

        Returns:
            Float in ``[0.0, 1.0]``. Returns ``0.0`` when no lookups have
            been performed.
        """
        total = self._semantic_hits + self._semantic_misses
        if total == 0:
            return 0.0
        return self._semantic_hits / total
