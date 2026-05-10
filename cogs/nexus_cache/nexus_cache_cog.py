"""
NexusCache — Red-DiscordBot v3.5+ cog integrating MultiLayerCache and
SemanticCache with Discord commands and Prometheus metrics.

Command summary
---------------
[p]cache status   — Health snapshot (L1/L2/semantic layers, hit ratios).
[p]cache stats    — Detailed metrics with per-layer counters.
[p]cache clear    — Flush all layers (administrator only).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

import discord
from redbot.core import commands
from redbot.core.bot import Red

from .multi_layer import MultiLayerCache
from .semantic_cache import SemanticCache

log = logging.getLogger("nexus.cache.cog")

# ---------------------------------------------------------------------------
# Prometheus metrics — optional, degrade gracefully if not installed
# ---------------------------------------------------------------------------

try:
    from prometheus_client import Counter, Gauge  # type: ignore[import]

    _CACHE_HITS = Counter(
        "nexus_cache_hits_total",
        "Total cache hits",
        ["layer"],
    )
    _CACHE_MISSES = Counter(
        "nexus_cache_misses_total",
        "Total cache misses",
        ["layer"],
    )
    _SEMANTIC_INDEX_SIZE = Gauge(
        "nexus_semantic_index_size",
        "Number of embeddings in the semantic similarity index",
    )
    _PROMETHEUS_AVAILABLE = True
except ImportError:
    _PROMETHEUS_AVAILABLE = False
    log.info("prometheus_client not installed — metrics disabled")


def _inc_hits(layer: str) -> None:
    if _PROMETHEUS_AVAILABLE:
        _CACHE_HITS.labels(layer=layer).inc()  # type: ignore[name-defined]


def _inc_misses(layer: str) -> None:
    if _PROMETHEUS_AVAILABLE:
        _CACHE_MISSES.labels(layer=layer).inc()  # type: ignore[name-defined]


def _set_index_size(n: int) -> None:
    if _PROMETHEUS_AVAILABLE:
        _SEMANTIC_INDEX_SIZE.set(n)  # type: ignore[name-defined]


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------


class NexusCache(commands.Cog):
    """NEXUS Cache Management Cog.

    Provides a two-layer (in-memory LRU + Redis) cache with semantic
    similarity search for LLM response deduplication.  Exposes Discord
    commands for operational visibility and cache management.

    Public interface for other cogs
    --------------------------------
    ``await cog.semantic_get(query)``   → ``Optional[str]``
    ``await cog.semantic_set(query, response, ttl)``
    ``await cog.raw_get(key)``          → ``Optional[bytes]``
    ``await cog.raw_set(key, value, ttl)``
    """

    def __init__(self, bot: Red) -> None:
        self.bot: Red = bot
        redis_url: str = os.environ.get("NEXUS_REDIS_URL", "redis://localhost:6379/0")
        l1_max: int = int(os.environ.get("NEXUS_L1_MAX_SIZE", "1000"))
        threshold: float = float(os.environ.get("NEXUS_SEM_THRESHOLD", "0.92"))

        self.multi_layer: MultiLayerCache = MultiLayerCache(
            redis_url=redis_url,
            l1_max_size=l1_max,
        )
        self.semantic: SemanticCache = SemanticCache(
            cache=self.multi_layer,
            similarity_threshold=threshold,
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def cog_load(self) -> None:
        """Connect to Redis and pre-load the fastembed ONNX model.

        Both operations are non-fatal — the cog starts in degraded mode
        (L1-only or exact-match-only) if either resource is unavailable.
        """
        await self.multi_layer.connect()
        try:
            await self.semantic.initialize()
        except Exception as exc:
            log.error("NexusCache: embedding model initialisation failed: %s", exc)
        log.info("NexusCache: cog loaded")

    async def cog_unload(self) -> None:
        """Close the Redis connection pool."""
        await self.multi_layer.close()
        log.info("NexusCache: cog unloaded")

    # ------------------------------------------------------------------
    # Public API (for other cogs)
    # ------------------------------------------------------------------

    async def semantic_get(self, query: str) -> Optional[str]:
        """Search for a semantically similar cached response.

        Args:
            query: Natural-language query string.

        Returns:
            Cached response string if a similar query is found, else ``None``.
        """
        result = await self.semantic.get(query)
        if result is not None:
            _inc_hits("semantic")
        else:
            _inc_misses("semantic")
        return result

    async def semantic_set(
        self,
        query: str,
        response: str,
        ttl: int = 3600,
    ) -> None:
        """Store a query-response pair in the semantic cache.

        Args:
            query:    The original query text.
            response: The response to cache.
            ttl:      Time-to-live in seconds (default 3 600 = 1 h).
        """
        await self.semantic.set(query, response, ttl=ttl)
        _set_index_size(self.semantic.index_size)

    async def raw_get(self, key: str) -> Optional[bytes]:
        """Retrieve raw bytes from the two-layer cache.

        Args:
            key: Cache key string.

        Returns:
            Cached bytes or ``None``.
        """
        value = await self.multi_layer.get(key)
        if value is not None:
            _inc_hits("multi")
        else:
            _inc_misses("multi")
        return value

    async def raw_set(self, key: str, value: bytes, ttl: int = 300) -> None:
        """Write raw bytes to the two-layer cache.

        Args:
            key:   Cache key string.
            value: Raw bytes to store.
            ttl:   Time-to-live in seconds (default 300).
        """
        await self.multi_layer.set(key, value, ttl=ttl)

    # ------------------------------------------------------------------
    # Discord commands
    # ------------------------------------------------------------------

    @commands.group(name="cache", invoke_without_command=True)
    @commands.admin_or_permissions(administrator=True)
    async def cache_group(self, ctx: commands.Context) -> None:
        """NEXUS cache management commands."""
        await ctx.send_help(self.cache_group)

    @cache_group.command(name="status")
    async def cache_status(self, ctx: commands.Context) -> None:
        """Show cache health and per-layer status."""
        health: dict[str, Any] = await self.multi_layer.health_check()

        l2_colour = {
            "ok": discord.Colour.green(),
            "degraded": discord.Colour.orange(),
            "unavailable": discord.Colour.red(),
        }.get(str(health.get("l2_status", "unavailable")), discord.Colour.greyple())

        embed = discord.Embed(
            title="NEXUS Cache — Health Status",
            colour=l2_colour,
        )

        # L1 field
        embed.add_field(
            name="L1 In-Memory LRU",
            value=(
                f"Status: `{health['l1_status']}`\n"
                f"Entries: `{health['l1_size']} / {health['l1_max_size']}`"
            ),
            inline=True,
        )

        # L2 field
        embed.add_field(
            name="L2 Redis",
            value=f"Status: `{health['l2_status']}`",
            inline=True,
        )

        # Semantic field
        model_loaded = self.semantic._model is not None
        embed.add_field(
            name="Semantic Layer",
            value=(
                f"Model loaded: `{'yes' if model_loaded else 'no'}`\n"
                f"Index size: `{self.semantic.index_size}` embeddings\n"
                f"Threshold: `{self.semantic._threshold}`"
            ),
            inline=False,
        )

        embed.set_footer(text="Use `cache stats` for detailed counters.")
        await ctx.send(embed=embed)

    @cache_group.command(name="stats")
    async def cache_stats(self, ctx: commands.Context) -> None:
        """Show detailed cache metrics including hit ratios and counters."""
        health: dict[str, Any] = await self.multi_layer.health_check()

        embed = discord.Embed(
            title="NEXUS Cache — Detailed Statistics",
            colour=discord.Colour.blurple(),
        )

        # L1 counters
        l1_total = (health["l1_hits"] or 0) + (health["l1_misses"] or 0)
        l1_hit_pct = (health["l1_hits"] / l1_total * 100) if l1_total else 0.0
        embed.add_field(
            name="L1 In-Memory LRU",
            value=(
                f"Entries: `{health['l1_size']} / {health['l1_max_size']}`\n"
                f"Hits: `{health['l1_hits']}` | Misses: `{health['l1_misses']}`\n"
                f"Hit rate: `{l1_hit_pct:.1f}%`"
            ),
            inline=True,
        )

        # L2 counters
        l2_total = (health["l2_hits"] or 0) + (health["l2_misses"] or 0)
        l2_hit_pct = (health["l2_hits"] / l2_total * 100) if l2_total else 0.0
        embed.add_field(
            name="L2 Redis",
            value=(
                f"Status: `{health['l2_status']}`\n"
                f"Hits: `{health['l2_hits']}` | Misses: `{health['l2_misses']}`\n"
                f"Hit rate: `{l2_hit_pct:.1f}%`"
            ),
            inline=True,
        )

        # Combined L1+L2
        combined_pct = float(health.get("hit_ratio", 0.0)) * 100
        embed.add_field(
            name="Combined (L1 + L2)",
            value=(
                f"Total gets: `{health['total_gets']}`\n"
                f"Hit rate: `{combined_pct:.1f}%`"
            ),
            inline=False,
        )

        # Semantic counters
        sem_total = self.semantic.semantic_hits + self.semantic.semantic_misses
        sem_hit_pct = (self.semantic.semantic_hits / sem_total * 100) if sem_total else 0.0
        embed.add_field(
            name="Semantic Cache",
            value=(
                f"Index size: `{self.semantic.index_size}` embeddings\n"
                f"Hits: `{self.semantic.semantic_hits}` | "
                f"Misses: `{self.semantic.semantic_misses}`\n"
                f"Hit rate: `{sem_hit_pct:.1f}%`\n"
                f"Threshold: `{self.semantic._threshold}`"
            ),
            inline=False,
        )

        prom_note = "Prometheus metrics active" if _PROMETHEUS_AVAILABLE else "prometheus_client not installed"
        embed.set_footer(text=prom_note)
        await ctx.send(embed=embed)

    @cache_group.command(name="clear")
    async def cache_clear(self, ctx: commands.Context) -> None:
        """Clear all cache layers (L1 LRU, Redis, semantic index)."""
        await ctx.typing()
        errors: list[str] = []

        try:
            await self.semantic.clear()
        except Exception as exc:
            errors.append(f"Semantic clear failed: {exc}")
            log.error("cache_clear: semantic error: %s", exc)

        # multi_layer.clear() is also called by semantic.clear() but call
        # explicitly to guarantee flush even if semantic.clear() partially fails.
        try:
            await self.multi_layer.clear()
        except Exception as exc:
            errors.append(f"Multi-layer clear failed: {exc}")
            log.error("cache_clear: multi-layer error: %s", exc)

        _set_index_size(0)

        if errors:
            await ctx.send(
                "Cache partially cleared — errors:\n"
                + "\n".join(f"- {e}" for e in errors)
            )
        else:
            await ctx.send("All cache layers cleared successfully.")

        log.info("cache_clear: executed by %s (%d)", ctx.author, ctx.author.id)
