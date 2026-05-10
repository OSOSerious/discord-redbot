"""
NexusResearch — Red-DiscordBot v3.5+ cog.

Exposes the NEXUS multi-agent research pipeline as Discord slash-style
prefix commands.  All commands show an immediate "researching..." embed,
check the semantic cache, run the pipeline at the appropriate depth, and
deliver a formatted report.

Integration points:
  NexusCore  — provides the shared aiohttp ClientSession
  NexusCache — provides semantic cache get/set

Commands:
  [p]research <query>   Standard parallel research (budget $0.05)
  [p]quickscan <query>  Rapid overview (budget $0.01)
  [p]deepdive <query>   Maximum depth (budget $0.25)
  [p]verify <claim>     Fact-check mode (budget $0.02)
  [p]sources <topic>    Source compilation only
  [p]nexus_status       System health dashboard
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

import aiohttp
import discord
from discord import app_commands
from redbot.core import commands
from redbot.core.bot import Red

from .formatter import ReportFormatter
from .pipeline import ResearchPipeline, ResearchReport

log = logging.getLogger("red.nexus.research")

# ---------------------------------------------------------------------------
# Colour palette for embeds
# ---------------------------------------------------------------------------
_COLOUR_THINKING = 0x5865F2   # Discord blurple — "working"
_COLOUR_SUCCESS = 0x57F287    # Green — report ready
_COLOUR_ERROR = 0xED4245      # Red — failure
_COLOUR_CACHE = 0xFEE75C      # Yellow — cache hit
_COLOUR_VERIFY = 0xEB459E     # Pink — verification mode
_COLOUR_STATUS = 0x1ABC9C     # Teal — status panel

# ---------------------------------------------------------------------------
# Budget and agent count defaults per depth
# ---------------------------------------------------------------------------
_DEPTH_CONFIG: dict[str, dict[str, Any]] = {
    "quickscan": {"budget": 0.01, "label": "Quick Scan"},
    "research":  {"budget": 0.05, "label": "Standard Research"},
    "deepdive":  {"budget": 0.25, "label": "Deep Dive"},
    "verify":    {"budget": 0.02, "label": "Fact-Check / Verify"},
    "sources":   {"budget": 0.02, "label": "Source Compilation"},
}

# Maximum seconds to wait for any pipeline before issuing a timeout error
_PIPELINE_TIMEOUT_SECONDS = 180


# ---------------------------------------------------------------------------
# NexusResearch cog
# ---------------------------------------------------------------------------


class NexusResearch(commands.Cog):
    """NEXUS multi-agent research pipeline for Red-DiscordBot.

    Provides parallel AI research, fact-checking, and source compilation
    via a fan-out/fan-in agent swarm backed by litellm.

    Attributes:
        bot: The Red bot instance.
        _pipeline: ResearchPipeline instance shared across commands.
        _formatter: ReportFormatter instance.
        _active_tasks: Mapping of guild_id → set of asyncio.Task objects.
        _session_start: Monotonic timestamp when the cog was loaded.
        _cumulative_cost: Running total of USD spent on LLM calls.
        _cache_hits: Number of cache hits since startup.
        _cache_misses: Number of cache misses since startup.
        _nexus_core: Reference to NexusCore cog (optional).
        _nexus_cache: Reference to NexusCache cog (optional).
    """

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self._pipeline: Optional[ResearchPipeline] = None
        self._formatter = ReportFormatter()
        self._active_tasks: dict[int, set[asyncio.Task[Any]]] = {}
        self._session_start = time.monotonic()
        self._cumulative_cost: float = 0.0
        self._cache_hits: int = 0
        self._cache_misses: int = 0
        self._nexus_core: Optional[Any] = None
        self._nexus_cache: Optional[Any] = None
        self._own_session: Optional[aiohttp.ClientSession] = None

    # ------------------------------------------------------------------
    # Red lifecycle hooks
    # ------------------------------------------------------------------

    async def cog_load(self) -> None:
        """Acquire references to NexusCore and NexusCache, then init pipeline.

        Called by Red automatically after the cog is added to the bot.
        Uses a fallback session if NexusCore is unavailable.
        """
        # Attempt to get shared session from NexusCore
        core = self.bot.get_cog("NexusCore")
        if core is not None:
            self._nexus_core = core
            try:
                session: aiohttp.ClientSession = core.session
                log.info("NexusResearch: using NexusCore shared session")
            except AttributeError:
                session = None
        else:
            session = None
            log.warning(
                "NexusCore not loaded — NexusResearch will create its own session"
            )

        if session is None or getattr(session, "closed", True):
            self._own_session = aiohttp.ClientSession()
            session = self._own_session

        self._pipeline = ResearchPipeline(session=session)

        # Cache cog reference
        cache_cog = self.bot.get_cog("NexusCache")
        if cache_cog is not None:
            self._nexus_cache = cache_cog
            log.info("NexusResearch: NexusCache found — semantic caching enabled")
        else:
            log.warning("NexusCache not loaded — results will not be cached")

        log.info("NexusResearch cog loaded successfully")

    async def cog_unload(self) -> None:
        """Cancel all active research tasks and close own session if applicable.

        Called by Red automatically before the cog is removed.
        """
        total_cancelled = 0
        for guild_id, task_set in self._active_tasks.items():
            for task in list(task_set):
                if not task.done():
                    task.cancel()
                    total_cancelled += 1

        self._active_tasks.clear()

        if total_cancelled > 0:
            log.info("NexusResearch: cancelled %d active tasks on unload", total_cancelled)

        if self._own_session and not self._own_session.closed:
            await self._own_session.close()
            log.info("NexusResearch: closed own aiohttp session")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_pipeline(self) -> ResearchPipeline:
        """Return the pipeline, creating it lazily if needed.

        Returns:
            Initialised ResearchPipeline instance.
        """
        if self._pipeline is None:
            if self._own_session is None or self._own_session.closed:
                self._own_session = aiohttp.ClientSession()
            self._pipeline = ResearchPipeline(session=self._own_session)
        return self._pipeline

    async def _cache_get(self, query: str, depth: str) -> Optional[ResearchReport]:
        """Attempt a semantic cache lookup.

        Args:
            query: Original research query.
            depth: Pipeline depth (affects cache key namespace).

        Returns:
            Cached ResearchReport or None on miss.
        """
        if self._nexus_cache is None:
            return None
        try:
            cache_key = f"nexus:research:{depth}:{query[:200]}"
            result = await self._nexus_cache.get(cache_key)
            if result is not None:
                self._cache_hits += 1
                return result
        except Exception as exc:
            log.debug("Cache get failed: %s", exc)
        self._cache_misses += 1
        return None

    async def _cache_set(
        self, query: str, depth: str, report: ResearchReport
    ) -> None:
        """Store a research report in the semantic cache.

        Args:
            query: Original research query.
            depth: Pipeline depth used.
            report: The completed report to cache.
        """
        if self._nexus_cache is None:
            return
        try:
            cache_key = f"nexus:research:{depth}:{query[:200]}"
            # Cache TTL varies by depth: deeper research cached longer
            ttl_map = {
                "quickscan": 1800,    # 30 min
                "research":  7200,    # 2 hours
                "deepdive":  86400,   # 24 hours
                "verify":    3600,    # 1 hour
                "sources":   43200,   # 12 hours
            }
            ttl = ttl_map.get(depth, 3600)
            await self._nexus_cache.set(cache_key, report, ttl=ttl)
        except Exception as exc:
            log.debug("Cache set failed: %s", exc)

    def _track_task(self, ctx: commands.Context, task: asyncio.Task[Any]) -> None:
        """Register a task so it can be cancelled on cog_unload.

        Args:
            ctx: Command context (used for guild ID).
            task: The asyncio task to track.
        """
        guild_id = ctx.guild.id if ctx.guild else 0
        if guild_id not in self._active_tasks:
            self._active_tasks[guild_id] = set()
        self._active_tasks[guild_id].add(task)

        def _cleanup(t: asyncio.Task[Any]) -> None:
            self._active_tasks.get(guild_id, set()).discard(t)

        task.add_done_callback(_cleanup)

    def _active_count(self) -> int:
        """Return the total number of active research tasks across all guilds.

        Returns:
            Integer count of non-done tasks.
        """
        return sum(
            sum(1 for t in task_set if not t.done())
            for task_set in self._active_tasks.values()
        )

    async def _send_thinking_embed(
        self,
        ctx: commands.Context,
        query: str,
        depth: str,
    ) -> discord.Message:
        """Send the initial "researching..." embed and return the message.

        Args:
            ctx: Command context.
            query: Research query for display.
            depth: Pipeline depth label.

        Returns:
            The sent discord.Message (for later editing).
        """
        label = _DEPTH_CONFIG.get(depth, {}).get("label", depth.capitalize())
        embed = discord.Embed(
            title="🔬 NEXUS Research Pipeline",
            description=(
                f"**Query:** {query[:200]}\n"
                f"**Mode:** {label}\n\n"
                "Initialising agent swarm... Please wait."
            ),
            colour=_COLOUR_THINKING,
        )
        embed.set_footer(text="NEXUS | Parallel multi-agent research")
        return await ctx.send(embed=embed)

    async def _run_pipeline(
        self,
        ctx: commands.Context,
        query: str,
        depth: str,
        thinking_msg: discord.Message,
    ) -> None:
        """Execute the full pipeline and deliver results to Discord.

        Handles cache lookup, pipeline execution with timeout, result
        formatting, message delivery, and error recovery.

        Args:
            ctx: Command context.
            query: Research query.
            depth: Pipeline depth identifier.
            thinking_msg: The "thinking" embed message to update.
        """
        budget = _DEPTH_CONFIG.get(depth, {}).get("budget", 0.05)
        label = _DEPTH_CONFIG.get(depth, {}).get("label", depth.capitalize())

        # 1. Semantic cache check
        cached_report = await self._cache_get(query, depth)

        # Progressive stage updates on the thinking embed
        async def _update_stage(stage: str, progress: int) -> None:
            try:
                stage_embed = discord.Embed(
                    title="🔬 NEXUS Research Pipeline",
                    description=(
                        f"**Query:** {query[:200]}\n"
                        f"**Mode:** {label}\n\n"
                        f"**Stage:** {stage}\n"
                        f"{'█' * (progress // 10)}{'░' * (10 - progress // 10)} {progress}%"
                    ),
                    colour=_COLOUR_THINKING,
                )
                stage_embed.set_footer(text="NEXUS | Parallel multi-agent research")
                await thinking_msg.edit(embed=stage_embed)
            except discord.HTTPException:
                pass

        await _update_stage("Gathering intelligence...", 15)

        try:
            # 2. Execute pipeline (with timeout guard)
            pipeline = self._get_pipeline()
            report: ResearchReport = await asyncio.wait_for(
                pipeline.execute(
                    query=query,
                    depth=depth,
                    budget=budget,
                    cache_lookup=cached_report,
                ),
                timeout=_PIPELINE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            log.error("Pipeline timeout after %ds for query: %r", _PIPELINE_TIMEOUT_SECONDS, query[:60])
            error_embed = discord.Embed(
                title="⏱️ Research Timeout",
                description=(
                    f"The research pipeline exceeded {_PIPELINE_TIMEOUT_SECONDS}s.\n"
                    "Try a simpler query or use `/quickscan` for faster results."
                ),
                colour=_COLOUR_ERROR,
            )
            await thinking_msg.edit(embed=error_embed)
            return
        except Exception as exc:
            log.exception("Pipeline error for query %r: %s", query[:60], exc)
            error_embed = discord.Embed(
                title="❌ Research Pipeline Error",
                description=(
                    f"An error occurred during research:\n```{str(exc)[:300]}```\n"
                    "Partial results may be unavailable. Please try again."
                ),
                colour=_COLOUR_ERROR,
            )
            await thinking_msg.edit(embed=error_embed)
            return

        # 3. Accumulate cost
        self._cumulative_cost += report.metadata.cost_usd

        # 4. Cache result (only on fresh pipeline execution, not cache hits)
        if not report.metadata.cache_hit:
            await self._cache_set(query, depth, report)

        # 5. Format report
        if depth == "verify":
            formatted = self._formatter.format_verify(report)
        elif depth == "quickscan":
            formatted = self._formatter.format_compact(report)
        elif depth == "sources":
            formatted = self._formatter.format_sources_only(report)
        else:
            formatted = self._formatter.format_full(report)

        # 6. Build result embed
        colour = _COLOUR_CACHE if report.metadata.cache_hit else _COLOUR_SUCCESS
        if depth == "verify":
            colour = _COLOUR_VERIFY

        # Discord embed description is capped at 4096 chars
        # Use the formatted text directly — formatter already truncates
        result_embed = discord.Embed(
            title=f"{'✅' if not report.metadata.cache_hit else '📦'} {label} Complete",
            description=formatted[:4096],
            colour=colour,
        )
        if report.metadata.cache_hit:
            result_embed.set_footer(text="NEXUS | Result served from semantic cache")
        else:
            conf_pct = int(report.metadata.confidence_score * 100)
            result_embed.set_footer(
                text=f"NEXUS | Confidence: {conf_pct}% | Agents: {report.metadata.agents_used}"
            )

        await thinking_msg.edit(embed=result_embed)

        # 7. Log metrics
        log.info(
            "Research complete: depth=%s duration=%.2fs cost=$%.5f agents=%d sources=%d cache=%s query=%r",
            depth,
            report.metadata.duration_seconds,
            report.metadata.cost_usd,
            report.metadata.agents_used,
            report.metadata.sources_scanned,
            "HIT" if report.metadata.cache_hit else "MISS",
            query[:60],
        )

    # ------------------------------------------------------------------
    # Discord commands
    # ------------------------------------------------------------------

    @commands.hybrid_command(name="research", description="Research a topic using multi-agent pipeline")
    @app_commands.describe(query="The topic or question to research")
    @commands.cooldown(rate=3, per=60, type=commands.BucketType.user)
    async def cmd_research(self, ctx: commands.Context, *, query: str) -> None:
        """Run standard parallel research on a topic or question.

        Uses 4 agents (Scout x2, Analyst, Validator, Synthesizer) with a
        $0.05 budget.  Results include key findings, deep analysis, and
        validated facts.

        Example::

            [p]research quantum computing applications in cryptography
        """
        if ctx.interaction:
            await ctx.defer()
        if not query.strip():
            await ctx.send("Please provide a research query.", delete_after=10)
            return

        thinking_msg = await self._send_thinking_embed(ctx, query, "research")
        task = asyncio.create_task(
            self._run_pipeline(ctx, query.strip(), "research", thinking_msg)
        )
        self._track_task(ctx, task)

    @commands.hybrid_command(name="quickscan", description="Quick scan a topic with a single agent")
    @app_commands.describe(query="Topic or question for quick overview")
    @commands.cooldown(rate=5, per=60, type=commands.BucketType.user)
    async def cmd_quickscan(self, ctx: commands.Context, *, query: str) -> None:
        """Rapid overview with a single scout agent and $0.01 budget.

        Delivers a concise 3-5 bullet summary.  Significantly faster than
        a full research run but with lower coverage and confidence.

        Example::

            [p]quickscan latest Python 3.13 features
        """
        if ctx.interaction:
            await ctx.defer()
        if not query.strip():
            await ctx.send("Please provide a query for quick scan.", delete_after=10)
            return

        thinking_msg = await self._send_thinking_embed(ctx, query, "quickscan")
        task = asyncio.create_task(
            self._run_pipeline(ctx, query.strip(), "quickscan", thinking_msg)
        )
        self._track_task(ctx, task)

    @commands.hybrid_command(name="deepdive", description="Maximum-depth research with 6+ parallel agents")
    @app_commands.describe(query="Research topic requiring exhaustive investigation")
    @commands.cooldown(rate=1, per=120, type=commands.BucketType.user)
    async def cmd_deepdive(self, ctx: commands.Context, *, query: str) -> None:
        """Maximum-depth research with 6+ agents and a $0.25 budget.

        Creates a dedicated thread for the research results to keep the
        main channel clean.  May take up to 3 minutes.

        Example::

            [p]deepdive CRISPR gene editing ethical implications 2024
        """
        if ctx.interaction:
            await ctx.defer()
        if not query.strip():
            await ctx.send("Please provide a query for deep dive.", delete_after=10)
            return

        # Create a thread for deep research to avoid flooding the channel
        thread = None
        try:
            thread = await ctx.channel.create_thread(
                name=f"Deep Dive: {query[:50]}",
                auto_archive_duration=1440,
                type=discord.ChannelType.public_thread,
            )
            await ctx.send(
                f"Deep dive started in {thread.mention}",
                delete_after=30,
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            log.debug("Could not create thread, using channel: %s", exc)

        target = thread or ctx.channel
        thinking_embed = discord.Embed(
            title="🔬 NEXUS Deep Dive Pipeline",
            description=(
                f"**Query:** {query[:200]}\n"
                f"**Mode:** Deep Dive\n\n"
                "Initialising agent swarm... Please wait."
            ),
            colour=_COLOUR_THINKING,
        )
        thinking_embed.set_footer(text="NEXUS | Parallel multi-agent research")
        thinking_msg = await target.send(embed=thinking_embed)

        task = asyncio.create_task(
            self._run_pipeline(ctx, query.strip(), "deepdive", thinking_msg)
        )
        self._track_task(ctx, task)

    @commands.hybrid_command(name="verify", description="Fact-check a specific claim using dual validators")
    @app_commands.describe(claim="The specific claim or statement to verify")
    @commands.cooldown(rate=5, per=60, type=commands.BucketType.user)
    async def cmd_verify(self, ctx: commands.Context, *, claim: str) -> None:
        """Fact-check a specific claim using dual validators.

        Uses a scout + two independent ValidatorAgents to cross-reference
        the claim from multiple angles.  Returns a verdict with confidence bars.

        Example::

            [p]verify Python is faster than C++ for numerical computing
        """
        if ctx.interaction:
            await ctx.defer()
        if not claim.strip():
            await ctx.send("Please provide a claim to verify.", delete_after=10)
            return

        thinking_msg = await self._send_thinking_embed(ctx, claim, "verify")
        task = asyncio.create_task(
            self._run_pipeline(ctx, claim.strip(), "verify", thinking_msg)
        )
        self._track_task(ctx, task)

    @commands.hybrid_command(name="sources", description="Find and rank sources on a topic")
    @app_commands.describe(topic="Topic to find sources for")
    @commands.cooldown(rate=5, per=60, type=commands.BucketType.user)
    async def cmd_sources(self, ctx: commands.Context, *, topic: str) -> None:
        """Compile a ranked list of sources on a topic with reliability ratings.

        Returns up to 15 sources with star reliability ratings.

        Example::

            [p]sources machine learning interpretability methods
        """
        if ctx.interaction:
            await ctx.defer()
        if not topic.strip():
            await ctx.send("Please provide a topic to find sources for.", delete_after=10)
            return

        thinking_msg = await self._send_thinking_embed(ctx, topic, "sources")
        task = asyncio.create_task(
            self._run_pipeline(ctx, topic.strip(), "sources", thinking_msg)
        )
        self._track_task(ctx, task)

    @commands.command(name="nexus_status")
    @commands.cooldown(rate=2, per=30, type=commands.BucketType.user)
    async def cmd_nexus_status(self, ctx: commands.Context) -> None:
        """Display the NEXUS system health dashboard.

        Shows active task count, queue depth, cache hit/miss statistics,
        cumulative LLM spend, and uptime since last cog load.

        Example::

            [p]nexus_status
        """
        uptime = time.monotonic() - self._session_start
        active = self._active_count()

        # Gather queue depth — approximated as tasks scheduled but not running
        queue_depth = sum(
            sum(1 for t in task_set if not t.done() and not t.cancelled())
            for task_set in self._active_tasks.values()
        ) - active
        queue_depth = max(0, queue_depth)

        status_text = self._formatter.format_status(
            active_tasks=active,
            queue_depth=queue_depth,
            cache_hits=self._cache_hits,
            cache_misses=self._cache_misses,
            total_cost_usd=self._cumulative_cost,
            uptime_seconds=uptime,
        )

        # Pipeline availability indicator
        pipeline_ok = self._pipeline is not None
        core_ok = self._nexus_core is not None
        cache_ok = self._nexus_cache is not None

        embed = discord.Embed(
            title="⚙️ NEXUS System Status",
            description=status_text[:4096],
            colour=_COLOUR_STATUS,
        )
        embed.add_field(
            name="Components",
            value=(
                f"Pipeline: {'✅' if pipeline_ok else '❌'}\n"
                f"NexusCore: {'✅' if core_ok else '⚠️ standalone'}\n"
                f"NexusCache: {'✅' if cache_ok else '⚠️ disabled'}"
            ),
            inline=True,
        )
        embed.add_field(
            name="Session Stats",
            value=(
                f"Active: {active}\n"
                f"Total Cost: ${self._cumulative_cost:.5f}\n"
                f"Cache Rate: "
                + (
                    f"{self._cache_hits / (self._cache_hits + self._cache_misses) * 100:.1f}%"
                    if (self._cache_hits + self._cache_misses) > 0
                    else "N/A"
                )
            ),
            inline=True,
        )
        embed.set_footer(text="NEXUS | Multi-agent research pipeline")

        await ctx.send(embed=embed)

    # ------------------------------------------------------------------
    # Error handler
    # ------------------------------------------------------------------

    @cmd_research.error
    @cmd_quickscan.error
    @cmd_deepdive.error
    @cmd_verify.error
    @cmd_sources.error
    async def _on_command_error(
        self,
        ctx: commands.Context,
        error: commands.CommandError,
    ) -> None:
        """Handle command-level errors including cooldowns.

        Args:
            ctx: Discord command context.
            error: The raised CommandError.
        """
        if isinstance(error, commands.CommandOnCooldown):
            retry_secs = int(error.retry_after) + 1
            await ctx.send(
                f"⏳ Research cooldown active. Try again in **{retry_secs}s**.",
                delete_after=retry_secs,
            )
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(
                f"⚠️ Missing argument: `{error.param.name}`. "
                f"Usage: `{ctx.prefix}{ctx.command} <query>`",
                delete_after=15,
            )
        else:
            log.error("Unhandled command error in %s: %s", ctx.command, error)
            await ctx.send(
                "An unexpected error occurred. Please try again or contact an admin.",
                delete_after=20,
            )
