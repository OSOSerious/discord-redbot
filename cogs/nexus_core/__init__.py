"""
nexus_core — NEXUS-PRIME core cog package.

Red-DiscordBot discovers cogs via the top-level ``setup()`` coroutine that
this module exposes.  The cog is instantiated here and added to the bot so
that Red's dependency-injection system can wire it into the command tree.
"""

from __future__ import annotations

from redbot.core.bot import Red  # type: ignore[import]

from .core import NexusCore


async def setup(bot: Red) -> None:
    """Red-DiscordBot entry point for loading the NexusCore cog.

    Args:
        bot: The running Red-DiscordBot instance passed in by the loader.
    """
    cog = NexusCore(bot)
    await bot.add_cog(cog)


__all__ = ["NexusCore", "setup"]
