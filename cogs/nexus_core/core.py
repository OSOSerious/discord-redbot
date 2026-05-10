"""
NexusCore — NEXUS-PRIME core cog.

Provides:
- Managed aiohttp.ClientSession with connection pooling
- Semaphore-bounded concurrency helpers (bounded_gather, bounded_gather_iter)
- AsyncIterator wrapper for non-blocking iteration over large collections
- Prometheus metrics registry
- Discord commands: [p]nexus_status, [p]nexus_cost
- Task lifecycle management
- asyncio.Lock and asyncio.Event coordination primitives exposed as attributes
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine
from typing import Any, Optional, TypeVar

import aiohttp
import discord
from prometheus_client import (  # type: ignore[import]
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    start_http_server,
    CONTENT_TYPE_LATEST,
)
from redbot.core import commands  # type: ignore[import]
from redbot.core.bot import Red  # type: ignore[import]

from .config import NexusConfig

log = logging.getLogger("nexus.core")

T = TypeVar("T")

# ---------------------------------------------------------------------------
# Prometheus metric definitions (module-level singletons)
# ---------------------------------------------------------------------------
_REGISTRY = CollectorRegistry(auto_describe=True)

research_duration = Histogram(
    "nexus_research_duration_seconds",
    "End-to-end latency for research operations, bucketed by command type",
    labelnames=["command_type"],
    buckets=(0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0),
    registry=_REGISTRY,
)

cache_hit_ratio = Gauge(
    "nexus_cache_hit_ratio",
    "Rolling cache hit ratio (0.0–1.0) over the last 1000 requests",
    registry=_REGISTRY,
)

token_cost = Counter(
    "nexus_token_cost_usd_total",
    "Cumulative LLM token spend in USD",
    labelnames=["model", "command_type"],
    registry=_REGISTRY,
)

active_agents = Gauge(
    "nexus_active_agents",
    "Number of agent coroutines currently executing",
    registry=_REGISTRY,
)

error_count = Counter(
    "nexus_errors_total",
    "Count of errors by category",
    labelnames=["category"],
    registry=_REGISTRY,
)

event_loop_lag = Histogram(
    "nexus_event_loop_lag_seconds",
    "Event loop tick latency — spikes indicate blocking calls",
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0),
    registry=_REGISTRY,
)


# ---------------------------------------------------------------------------
# Concurrency helpers
# ---------------------------------------------------------------------------

async def bounded_gather(
    *coros: Coroutine[Any, Any, T],
    limit: int = 10,
    return_exceptions: bool = False,
) -> list[T | BaseException]:
    """Run coroutines concurrently, capping parallelism at *limit*.

    Unlike ``asyncio.gather``, this never launches more than *limit*
    coroutines simultaneously — essential for protecting downstream APIs
    from burst traffic.  Results are returned in the same order as the
    input coroutines, matching ``asyncio.gather`` semantics.

    Args:
        *coros: Awaitables to execute.
        limit: Maximum number of in-flight coroutines at any moment.
        return_exceptions: When True, exceptions are returned as result
            values rather than re-raised (mirrors ``asyncio.gather``).

    Returns:
        List of results in input order.
    """
    return await _bounded_gather_ordered(*coros, limit=limit, return_exceptions=return_exceptions)


async def _bounded_gather_ordered(
    *coros: Coroutine[Any, Any, T],
    limit: int = 10,
    return_exceptions: bool = False,
) -> list[T | BaseException]:
    """Internal ordered implementation using a shared semaphore."""
    semaphore = asyncio.Semaphore(limit)

    async def _guarded(coro: Coroutine[Any, Any, T]) -> T:
        async with semaphore:
            return await coro

    return await asyncio.gather(  # type: ignore[return-value]
        *(_guarded(c) for c in coros),
        return_exceptions=return_exceptions,
    )


async def bounded_gather_iter(
    *coros: Coroutine[Any, Any, T],
    limit: int = 10,
) -> AsyncGenerator[T, None]:
    """Yield results as coroutines complete, bounded by *limit* concurrency.

    Unlike ``bounded_gather``, this is an async generator that streams
    results to the caller as soon as each coroutine finishes — useful for
    progressive Discord message updates during long research tasks.

    Args:
        *coros: Awaitables to execute.
        limit: Maximum in-flight coroutines.

    Yields:
        Results in completion order (not input order).

    Raises:
        Exception: The first exception encountered; remaining tasks are
            cancelled before re-raising.
    """
    semaphore = asyncio.Semaphore(limit)

    async def _guarded(coro: Coroutine[Any, Any, T]) -> T:
        async with semaphore:
            return await coro

    tasks = {asyncio.create_task(_guarded(c)) for c in coros}
    pending = set(tasks)

    while pending:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            exc = task.exception()
            if exc is not None:
                for remaining in pending:
                    remaining.cancel()
                raise exc
            yield task.result()


class AsyncBatchIterator:
    """Non-blocking iterator over large in-memory collections.

    Yields items in fixed-size batches, inserting a brief ``asyncio.sleep(0)``
    between batches to yield control back to the event loop.  This prevents
    long synchronous iteration from starving other coroutines.

    Example::

        async for batch in AsyncBatchIterator(big_list, batch_size=50):
            await process_batch(batch)
    """

    def __init__(self, items: list[Any], batch_size: int = 100) -> None:
        self._items = items
        self._batch_size = batch_size
        self._index = 0

    def __aiter__(self) -> "AsyncBatchIterator":
        return self

    async def __anext__(self) -> list[Any]:
        if self._index >= len(self._items):
            raise StopAsyncIteration
        batch = self._items[self._index : self._index + self._batch_size]
        self._index += self._batch_size
        # Yield to the event loop between batches.
        await asyncio.sleep(0)
        return batch


# ---------------------------------------------------------------------------
# NexusCore Cog
# ---------------------------------------------------------------------------

class NexusCore(commands.Cog):
    """NEXUS-PRIME core cog providing shared infrastructure for research agents.

    Attributes:
        bot: The Red-DiscordBot instance.
        config: Validated configuration loaded from environment variables.
        session: Shared ``aiohttp.ClientSession`` with connection pooling.
        lock: Module-level asyncio.Lock for serialising critical sections.
        ready_event: asyncio.Event set once the cog is fully initialised.
    """

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self.config = NexusConfig.from_env()
        self.start_time: float = time.monotonic()

        # These are created in cog_load() after the event loop is running.
        self.session: aiohttp.ClientSession | None = None
        self.lock: asyncio.Lock | None = None
        self.ready_event: asyncio.Event | None = None
        self._metrics_server: Optional[object] = None

        # Internal state
        self._cache_hits: int = 0
        self._cache_total: int = 0
        self._session_cost_usd: float = 0.0
        self._agent_task: asyncio.Task[None] | None = None
        self._metrics_task: asyncio.Task[None] | None = None
        self._loop_monitor_task: asyncio.Task[None] | None = None

        # Background task registry — prevents orphaned tasks
        self._background_tasks: set[asyncio.Task[Any]] = set()

        # Cost ledger: {(model, command_type): cumulative_usd}
        self._cost_ledger: dict[tuple[str, str], float] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def cog_load(self) -> None:
        """Initialise async resources after the cog is attached to the bot.

        Red calls this after __init__, inside the running event loop, so it
        is safe to create asyncio primitives and network connections here.
        """
        log.info("NexusCore loading — creating aiohttp session")

        self.lock = asyncio.Lock()
        self.ready_event = asyncio.Event()

        connector = aiohttp.TCPConnector(
            limit=200,           # Total connection pool size
            limit_per_host=30,   # Per-host ceiling to avoid hammering any single upstream
            ttl_dns_cache=300,   # Cache DNS resolutions for 5 minutes
            enable_cleanup_closed=True,
        )
        timeout = aiohttp.ClientTimeout(
            total=30,    # Hard wall for entire request lifecycle
            connect=5,   # Fail fast on network-level connection issues
        )
        self.session = aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            headers={
                "User-Agent": "NEXUS-PRIME/0.1.0 (Red-DiscordBot research system)",
            },
        )

        # Start the Prometheus HTTP scrape endpoint.
        try:
            self._metrics_server = start_http_server(
                self.config.prometheus_port, registry=_REGISTRY
            )
            log.info(
                "Prometheus metrics server started on port %d",
                self.config.prometheus_port,
            )
        except OSError as exc:
            # Port already in use (e.g. hot-reload) — non-fatal; log and continue.
            log.warning(
                "Could not start Prometheus metrics server on port %d: %s",
                self.config.prometheus_port,
                exc,
            )

        # Start background loops.
        self._metrics_task = asyncio.create_task(
            self._metrics_updater_loop(), name="nexus-metrics-updater"
        )
        self._loop_monitor_task = asyncio.create_task(
            self._event_loop_monitor(), name="nexus-loop-monitor"
        )

        self.ready_event.set()
        log.info("NexusCore loaded successfully")

    async def cog_unload(self) -> None:
        """Tear down async resources cleanly when the cog is unloaded.

        Cancels background tasks before closing the HTTP session to avoid
        'Session is closed' errors from in-flight requests.
        """
        log.info("NexusCore unloading — tearing down resources")

        # Signal readiness is gone immediately.
        if self.ready_event is not None:
            self.ready_event.clear()

        # Cancel background tasks first.
        for task_attr in ("_agent_task", "_metrics_task", "_loop_monitor_task"):
            task: asyncio.Task[None] | None = getattr(self, task_attr, None)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        # Cancel all tracked background tasks.
        for bg_task in list(self._background_tasks):
            if not bg_task.done():
                bg_task.cancel()
        self._background_tasks.clear()

        # Close the HTTP session last.
        if self.session is not None and not self.session.closed:
            await self.session.close()
            self.session = None

        log.info("NexusCore unloaded")

    # ------------------------------------------------------------------
    # Background loops
    # ------------------------------------------------------------------

    async def _event_loop_monitor(self) -> None:
        """Measure event loop tick latency every 5 seconds.

        Records the delay between scheduling a callback and its execution.
        Spikes above 100ms indicate blocking calls on the event loop.
        """
        _BLOCKING_THRESHOLD = 0.1  # 100ms
        while True:
            try:
                t0 = time.monotonic()
                await asyncio.sleep(0.1)
                lag = time.monotonic() - t0 - 0.1
                lag = max(0.0, lag)
                event_loop_lag.observe(lag)
                if lag > _BLOCKING_THRESHOLD:
                    log.warning(
                        "Event loop lag detected: %.3fs (threshold: %.3fs)",
                        lag,
                        _BLOCKING_THRESHOLD,
                    )
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                log.debug("Event loop monitor cancelled")
                return
            except Exception:
                log.exception("Unhandled error in event loop monitor")
                await asyncio.sleep(5)

    async def _metrics_updater_loop(self) -> None:
        """Periodically refresh Prometheus gauges that cannot be push-updated.

        Runs every 15 seconds.  Uses a try/except loop pattern so that a
        transient error does not permanently kill the metrics background task.
        """
        while True:
            try:
                await asyncio.sleep(15)
                self._update_cache_hit_ratio()
            except asyncio.CancelledError:
                log.debug("Metrics updater loop cancelled")
                return
            except Exception:
                log.exception("Unhandled error in metrics updater loop")
                error_count.labels(category="metrics_loop").inc()

    def _update_cache_hit_ratio(self) -> None:
        """Recompute and publish the cache hit ratio gauge."""
        if self._cache_total > 0:
            ratio = self._cache_hits / self._cache_total
            cache_hit_ratio.set(ratio)

    # ------------------------------------------------------------------
    # Public helpers (used by sub-agents)
    # ------------------------------------------------------------------

    def record_cache_access(self, *, hit: bool) -> None:
        """Register a cache lookup so the hit-ratio gauge stays current.

        Args:
            hit: True if the lookup resulted in a cache hit, False for miss.
        """
        self._cache_total += 1
        if hit:
            self._cache_hits += 1
        # Keep a sliding window of the last 1000 requests to prevent the
        # ratio from permanently skewing after a cold-start flood of misses.
        if self._cache_total > 1000:
            # Rough reset: preserve the ratio but reset the counters.
            ratio = self._cache_hits / self._cache_total
            self._cache_total = 500
            self._cache_hits = int(ratio * 500)

    def record_cost(self, model: str, command_type: str, cost_usd: float) -> None:
        """Accumulate LLM spend into the cost ledger and Prometheus counter.

        Args:
            model: Model identifier string, e.g. ``"claude-3-5-sonnet-20241022"``.
            command_type: One of ``quickscan``, ``research``, ``deepdive``, ``verify``.
            cost_usd: Dollar amount to add for this inference call.
        """
        key = (model, command_type)
        self._cost_ledger[key] = self._cost_ledger.get(key, 0.0) + cost_usd
        self._session_cost_usd += cost_usd
        token_cost.labels(model=model, command_type=command_type).inc(cost_usd)

    def agent_context(self) -> "_AgentContextManager":
        """Context manager that increments/decrements the active_agents gauge.

        Usage::

            async with self.nexus_core.agent_context():
                await do_research()
        """
        return _AgentContextManager()

    def get_session(self) -> aiohttp.ClientSession:
        """Return the shared HTTP session, raising if the cog is not loaded.

        Returns:
            The active ``aiohttp.ClientSession``.

        Raises:
            RuntimeError: If ``cog_load`` has not been called yet or the cog
                has already been unloaded.
        """
        if self.session is None or self.session.closed:
            raise RuntimeError(
                "NexusCore HTTP session is not available. "
                "Ensure the cog is loaded before making HTTP requests."
            )
        return self.session

    # Expose concurrency helpers as cog methods so sub-agents import them
    # through the cog reference rather than importing the module directly.
    @staticmethod
    async def bounded_gather(
        *coros: Coroutine[Any, Any, T],
        limit: int = 10,
        return_exceptions: bool = False,
    ) -> list[T | BaseException]:
        """Semaphore-bounded asyncio.gather with ordered results.

        See module-level ``bounded_gather`` for full documentation.
        """
        return await _bounded_gather_ordered(
            *coros, limit=limit, return_exceptions=return_exceptions
        )

    @staticmethod
    def bounded_gather_iter(
        *coros: Coroutine[Any, Any, T],
        limit: int = 10,
    ) -> AsyncGenerator[T, None]:
        """Yield results as coroutines complete with bounded concurrency.

        See module-level ``bounded_gather_iter`` for full documentation.
        """
        return bounded_gather_iter(*coros, limit=limit)

    @staticmethod
    def async_batch_iterator(items: list[Any], batch_size: int = 100) -> AsyncBatchIterator:
        """Create a non-blocking batch iterator over a list.

        Args:
            items: The list to iterate over.
            batch_size: Items per batch before yielding to the event loop.

        Returns:
            An ``AsyncBatchIterator`` instance ready for ``async for``.
        """
        return AsyncBatchIterator(items, batch_size=batch_size)

    def spawn_tracked(
        self,
        coro: Coroutine[Any, Any, T],
        *,
        name: str | None = None,
    ) -> asyncio.Task[T]:
        """Create a tracked background task that auto-removes on completion.

        Prevents orphaned tasks by storing a strong reference and
        removing it via ``add_done_callback(discard)``.

        Args:
            coro: The coroutine to run as a background task.
            name: Optional task name for debugging.

        Returns:
            The created asyncio.Task.
        """
        task = asyncio.create_task(coro, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def track_cost(
        self, model: str, input_tokens: int, output_tokens: int
    ) -> None:
        """Accumulate LLM spend from token counts using approximate pricing.

        Uses conservative per-token rates. Sub-agents that know the exact cost
        should call ``record_cost`` directly with the pre-computed USD amount.

        Args:
            model: Model identifier, e.g. ``"claude-sonnet-4-6"``.
            input_tokens: Number of prompt tokens consumed.
            output_tokens: Number of completion tokens generated.
        """
        # 2026 pricing (USD per 1M tokens, input/output).
        _RATES: dict[str, tuple[float, float]] = {
            "claude-haiku-4-5":             (0.80, 4.00),
            "claude-sonnet-4-6":            (3.00, 15.00),
            "claude-opus-4-6":              (15.00, 75.00),
            "gpt-4.1":                      (2.00, 8.00),
            "gpt-4.1-mini":                 (0.40, 1.60),
            "gpt-4.1-nano":                 (0.10, 0.40),
            "gemini/gemini-2.0-flash":      (0.10, 0.40),
            "gemini/gemini-2.0-flash-lite": (0.075, 0.30),
        }
        input_rate, output_rate = _RATES.get(model, (3.00, 15.00))
        cost_usd = (
            input_tokens * input_rate / 1_000_000
            + output_tokens * output_rate / 1_000_000
        )
        self.record_cost(model=model, command_type="unknown", cost_usd=cost_usd)

    def get_prometheus_metrics(self) -> bytes:
        """Serialise all registered Prometheus metrics to the text exposition format.

        Returns:
            UTF-8 encoded metrics text compatible with a Prometheus scrape endpoint.
        """
        return generate_latest(_REGISTRY)

    # ------------------------------------------------------------------
    # Discord Commands
    # ------------------------------------------------------------------

    @commands.group(name="nexus", invoke_without_command=True)
    @commands.guild_only()
    async def nexus_group(self, ctx: commands.Context) -> None:
        """NEXUS-PRIME management commands."""
        await ctx.send_help(ctx.command)

    @nexus_group.command(name="status")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def nexus_status(self, ctx: commands.Context) -> None:
        """Display NEXUS-PRIME system status.

        Shows active agent count, cache statistics, session HTTP pool state,
        and cumulative session cost.
        """
        # Gather metrics snapshot
        current_agents = int(active_agents._value.get())  # type: ignore[attr-defined]
        hit_ratio = (
            self._cache_hits / self._cache_total if self._cache_total > 0 else 0.0
        )
        session_ok = self.session is not None and not self.session.closed
        connector_info = ""
        if session_ok and self.session is not None:
            connector = self.session.connector
            if isinstance(connector, aiohttp.TCPConnector):
                connector_info = (
                    f"Connections: {connector._acquired_per_host}"  # type: ignore[attr-defined]
                    if hasattr(connector, "_acquired_per_host")
                    else "Pool: active"
                )

        embed = discord.Embed(
            title="NEXUS-PRIME System Status",
            colour=discord.Colour.blurple(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(
            name="Session",
            value="Online" if session_ok else "Offline",
            inline=True,
        )
        embed.add_field(
            name="Active Agents",
            value=str(current_agents),
            inline=True,
        )
        embed.add_field(
            name="Cache Hit Ratio",
            value=f"{hit_ratio:.1%} ({self._cache_hits}/{self._cache_total})",
            inline=True,
        )
        embed.add_field(
            name="Session Cost",
            value=f"${self._session_cost_usd:.4f} USD",
            inline=True,
        )
        embed.add_field(
            name="HTTP Pool",
            value=connector_info or "N/A",
            inline=True,
        )
        embed.add_field(
            name="Redis URL",
            value=self.config.redis_url.split("@")[-1],  # Strip credentials if present
            inline=True,
        )
        embed.set_footer(text="NEXUS-PRIME v0.1.0")
        await ctx.send(embed=embed)

    @nexus_group.command(name="cost")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def nexus_cost(self, ctx: commands.Context) -> None:
        """Display token cost breakdown by model and command type.

        Reports cumulative spend since the cog was last loaded, broken down
        by (model, command_type) pairs so operators can identify expensive
        workflows.
        """
        if not self._cost_ledger:
            await ctx.send("No token costs recorded this session.")
            return

        embed = discord.Embed(
            title="NEXUS-PRIME Token Cost Breakdown",
            colour=discord.Colour.gold(),
            timestamp=discord.utils.utcnow(),
        )

        # Sort by descending cost so the most expensive row is first.
        sorted_entries = sorted(
            self._cost_ledger.items(), key=lambda kv: kv[1], reverse=True
        )
        rows: list[str] = []
        for (model, command_type), usd in sorted_entries:
            rows.append(f"`{model}` / `{command_type}` → **${usd:.4f}**")

        embed.description = "\n".join(rows) or "No data"
        embed.add_field(
            name="Session Total",
            value=f"**${self._session_cost_usd:.4f} USD**",
            inline=False,
        )

        # Budget utilisation per command type.
        budget_lines: list[str] = []
        for cmd_type, cap in self.config.budget_caps.items():
            spent = sum(
                usd
                for (_, ct), usd in self._cost_ledger.items()
                if ct == cmd_type
            )
            pct = (spent / cap * 100) if cap > 0 else 0.0
            bar = self._build_progress_bar(pct)
            budget_lines.append(f"`{cmd_type}`: {bar} ${spent:.4f}/${cap:.2f}")

        if budget_lines:
            embed.add_field(
                name="Budget Utilisation",
                value="\n".join(budget_lines),
                inline=False,
            )

        embed.set_footer(text="Resets on cog reload | NEXUS-PRIME v0.1.0")
        await ctx.send(embed=embed)

    @nexus_group.command(name="config")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def nexus_config(self, ctx: commands.Context) -> None:
        """Display current NEXUS-PRIME configuration (non-secret fields only).

        Shows model routing tiers, budget caps, cache settings, concurrency
        limits, and infrastructure parameters sourced from environment variables.
        """
        cfg = self.config
        embed = discord.Embed(
            title="NEXUS-PRIME Configuration",
            colour=discord.Colour.og_blurple(),
            timestamp=discord.utils.utcnow(),
        )

        # Model routing
        route_lines = "\n".join(
            f"`{tier}`: {model}" for tier, model in cfg.model_routes.items()
        )
        embed.add_field(name="Model Routes", value=route_lines or "—", inline=False)

        # Budget caps
        budget_lines = "\n".join(
            f"`{cmd}`: ${cap:.2f}" for cmd, cap in cfg.budget_caps.items()
        )
        embed.add_field(name="Budget Caps (USD)", value=budget_lines or "—", inline=True)

        # Cache settings
        cache_lines = (
            f"L1 TTL: {cfg.l1_ttl}s | L1 max size: {cfg.l1_max_size}\n"
            f"L2 TTL: {cfg.l2_ttl}s\n"
            f"Semantic threshold: {cfg.semantic_similarity_threshold:.2f}"
        )
        embed.add_field(name="Cache", value=cache_lines, inline=True)

        # Concurrency / connector
        concurrency_lines = (
            f"Max concurrent agents: {cfg.max_concurrent_agents}\n"
            f"HTTP pool total: {cfg.connector_limit}\n"
            f"HTTP pool per-host: {cfg.connector_limit_per_host}\n"
            f"DNS cache TTL: {cfg.connector_dns_cache_ttl}s"
        )
        embed.add_field(name="Concurrency", value=concurrency_lines, inline=False)

        # Circuit breaker
        cb_lines = (
            f"Failure threshold: {cfg.circuit_breaker_failure_threshold}\n"
            f"Recovery timeout: {cfg.circuit_breaker_recovery_timeout}s"
        )
        embed.add_field(name="Circuit Breaker", value=cb_lines, inline=True)

        # Misc
        misc_lines = (
            f"LLM timeout: {cfg.llm_timeout}s\n"
            f"Prometheus port: {cfg.prometheus_port}\n"
            f"Redis: {cfg.redis_url.split('@')[-1]}"
        )
        embed.add_field(name="Infrastructure", value=misc_lines, inline=True)

        embed.set_footer(text="Secrets (API keys) are redacted | NEXUS-PRIME v0.1.0")
        await ctx.send(embed=embed)

    @nexus_group.command(name="reset")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def nexus_reset(self, ctx: commands.Context) -> None:
        """Reset session cost counters and cache hit statistics.

        Does NOT restart network connections or reload configuration.  Use
        ``[p]reload nexus_core`` for a full restart.
        """
        self._cost_ledger.clear()
        self._session_cost_usd = 0.0
        self._cache_hits = 0
        self._cache_total = 0
        self._update_cache_hit_ratio()
        log.info(
            "Cost counters and cache stats reset by %s (%d)",
            ctx.author,
            ctx.author.id,
        )
        embed = discord.Embed(
            title="NEXUS-PRIME Counters Reset",
            description=(
                "Session cost ledger, cumulative spend total, and cache hit "
                "statistics have been zeroed. Prometheus counters are cumulative "
                "and cannot be decremented — they will continue from their previous values."
            ),
            colour=discord.Colour.green(),
            timestamp=discord.utils.utcnow(),
        )
        embed.set_footer(text=f"Reset by {ctx.author} | NEXUS-PRIME v0.1.0")
        await ctx.send(embed=embed)

    @nexus_group.command(name="metrics")
    @commands.is_owner()
    async def nexus_metrics(self, ctx: commands.Context) -> None:
        """Dump raw Prometheus metrics as a text file (bot owner only)."""
        raw = self.get_prometheus_metrics()
        # Discord has a 2000-char limit per message; send as a file.
        file = discord.File(
            fp=asyncio.get_event_loop().run_in_executor(
                None, lambda: __import__("io").BytesIO(raw)
            ),
            filename="nexus_metrics.txt",
        )
        # Use a simpler approach without run_in_executor for synchronous BytesIO.
        import io

        buf = io.BytesIO(raw)
        buf.seek(0)
        await ctx.send(
            content="Prometheus metrics export:",
            file=discord.File(buf, filename="nexus_metrics.txt"),
        )

    # ------------------------------------------------------------------
    # Internal utilities
    # ------------------------------------------------------------------

    @staticmethod
    def _build_progress_bar(pct: float, width: int = 10) -> str:
        """Build a simple Unicode progress bar string.

        Args:
            pct: Percentage value (0–100+).
            width: Number of characters in the bar.

        Returns:
            A string like ``[████░░░░░░] 40%``.
        """
        pct = max(0.0, min(pct, 100.0))
        filled = int(round(pct / 100 * width))
        bar = "█" * filled + "░" * (width - filled)
        return f"[{bar}] {pct:.0f}%"


# ---------------------------------------------------------------------------
# Internal context manager for agent tracking
# ---------------------------------------------------------------------------

class _AgentContextManager:
    """Async context manager that increments/decrements the active_agents gauge."""

    async def __aenter__(self) -> "_AgentContextManager":
        active_agents.inc()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        active_agents.dec()
        if exc_type is not None:
            error_count.labels(category="agent_error").inc()
