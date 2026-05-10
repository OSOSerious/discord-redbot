"""
NEXUS Semantic Cache Cog — Red-DiscordBot v3.5+ compatible.

Provides a two-layer (in-memory LRU + Redis) cache with semantic similarity
search for LLM response deduplication. Sub-5 ms cache hits prevent redundant
API calls for semantically equivalent queries.

Architecture:
    L1  OrderedDict-based LRU with per-key TTL (in-process, ~sub-microsecond)
    L2  Redis with connection pooling and async client (network-local, ~1 ms)
    Semantic layer  fastembed ONNX embeddings + cosine similarity in Redis

Dependencies:
    redis[hiredis]>=5.0
    fastembed>=0.2
    numpy>=1.26
    prometheus_client>=0.19 (optional — metrics degrade gracefully if absent)
"""

from __future__ import annotations

from redbot.core.bot import Red

from .nexus_cache_cog import NexusCache


async def setup(bot: Red) -> None:
    """Entry point called by Red when the cog is loaded.

    Args:
        bot: The Red bot instance.
    """
    cog = NexusCache(bot)
    await bot.add_cog(cog)
