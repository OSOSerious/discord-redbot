"""
NEXUS Research Cog — Red-DiscordBot v3.5+ compatible.

Provides a multi-agent parallel research pipeline with fan-out/fan-in
orchestration, semantic caching, budget enforcement, and rich Discord
report formatting.

Agents: ScoutAgent, AnalystAgent, ValidatorAgent, SynthesizerAgent
Pipeline depths: quickscan, research, deepdive, verify
"""

from __future__ import annotations

from redbot.core.bot import Red

from .research import NexusResearch


async def setup(bot: Red) -> None:
    """Entry point called by Red when the cog is loaded.

    Args:
        bot: The Red bot instance.
    """
    cog = NexusResearch(bot)
    await bot.add_cog(cog)
