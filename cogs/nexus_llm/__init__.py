"""
NEXUS LLM Cog — Red-DiscordBot v3.5+ compatible.

Provides intelligent LLM routing, resilient fallback chains, and
prompt cache optimization across multiple AI providers via litellm.
"""

from __future__ import annotations

from redbot.core.bot import Red

from .llm_cog import NexusLLM


async def setup(bot: Red) -> None:
    """Entry point called by Red when the cog is loaded.

    Args:
        bot: The Red bot instance.
    """
    cog = NexusLLM(bot)
    await bot.add_cog(cog)
