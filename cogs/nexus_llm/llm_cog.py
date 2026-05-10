"""
NexusLLM — Red-DiscordBot v3.5+ cog.

Integrates SmartRouter, FallbackChain, and PromptCacheOptimizer into a
single Discord cog. Exposes a programmatic ``complete()`` API for other
cogs and admin commands for operational visibility.

Metrics are tracked via prometheus_client counters if the library is
available. If it is not installed the cog degrades gracefully — all
functionality works, metrics are simply no-ops.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from typing import Any

import discord
from redbot.core import commands
from redbot.core.bot import Red

from .fallback import FallbackChain
from .prompt_cache import PromptCacheOptimizer
from .router import SmartRouter

log = logging.getLogger("red.nexus_llm")

# ---------------------------------------------------------------------------
# Optional prometheus metrics (soft dependency)
# ---------------------------------------------------------------------------

try:
    from prometheus_client import Counter

    _COST_COUNTER: Counter = Counter(
        "nexus_llm_cost_usd_total",
        "Cumulative USD cost of LLM completions",
        ["model", "complexity"],
    )
    _FALLBACK_COUNTER: Counter = Counter(
        "nexus_llm_fallback_total",
        "Number of times the fallback chain advanced to a secondary provider",
        ["complexity"],
    )
    _PROMETHEUS_AVAILABLE: bool = True
except ImportError:  # pragma: no cover
    _PROMETHEUS_AVAILABLE = False
    _COST_COUNTER = None  # type: ignore[assignment]
    _FALLBACK_COUNTER = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# NexusLLM cog
# ---------------------------------------------------------------------------


class NexusLLM(commands.Cog):
    """NEXUS LLM Management — Smart routing, fallback, and prompt caching.

    Provides a ``complete()`` coroutine for other cogs to call, and admin
    commands for operational status, cost reporting, and live testing.
    """

    def __init__(self, bot: Red) -> None:
        self.bot: Red = bot
        self.router: SmartRouter = SmartRouter()
        self.fallback: FallbackChain = FallbackChain()
        self.prompt_cache: PromptCacheOptimizer = PromptCacheOptimizer()

        # Session-level aggregate counters.
        self._total_tokens: int = 0
        self._total_cost: float = 0.0
        self._call_count: int = 0

        # Per-model cost ledger for the cost command breakdown.
        # {model: {"cost": float, "calls": int, "input_tokens": int, "output_tokens": int}}
        self._ledger: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"cost": 0.0, "calls": 0, "input_tokens": 0, "output_tokens": 0}
        )

        log.info("NexusLLM cog initialised.")

    # ------------------------------------------------------------------
    # Cog lifecycle
    # ------------------------------------------------------------------

    async def cog_load(self) -> None:
        """Register default static prompt components on cog startup.

        Called by Red after the cog is added to the bot. Registers the
        NEXUS system identity and response format as cached static blocks
        so every downstream call benefits from Anthropic prompt caching.
        """
        self.prompt_cache.register_component(
            "system",
            "You are NEXUS-PRIME, an elite multi-agent AI research system. "
            "Provide thorough, well-sourced, and accurate research analysis. "
            "Always cite sources and indicate confidence levels.",
        )
        self.prompt_cache.register_component(
            "format",
            "Format responses with clear sections: Executive Summary, "
            "Key Findings, Detailed Analysis, Sources, and Confidence Assessment.",
        )
        log.info(
            "NexusLLM cog loaded. Static token estimate: %d tokens. "
            "Prometheus available: %s.",
            self.prompt_cache.get_static_token_estimate(),
            _PROMETHEUS_AVAILABLE,
        )

    async def cog_unload(self) -> None:
        """Log a final session summary when the cog is removed."""
        log.info(
            "NexusLLM unloading. Session: %d calls, $%.6f total, %d tokens.",
            self._call_count,
            self._total_cost,
            self._total_tokens,
        )

    # ------------------------------------------------------------------
    # Public programmatic API
    # ------------------------------------------------------------------

    async def complete(
        self,
        query: str,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        system_override: str | None = None,
    ) -> dict[str, Any]:
        """Main LLM interface used by other cogs.

        Pipeline:
        1. If no model is specified, use SmartRouter to classify the query
           and select the appropriate model and parameters.
        2. Build an optimised message array via PromptCacheOptimizer.
        3. Execute the call via FallbackChain with circuit-breaker protection.
        4. Track session metrics and Prometheus counters.
        5. Return the standardised result dict.

        Args:
            query: The user's raw question or instruction.
            model: Optional litellm model identifier to use. If None,
                SmartRouter selects based on query complexity.
            max_tokens: Optional token budget. Overrides the router's
                tier-based default when supplied.
            temperature: Optional sampling temperature. Overrides the
                router's tier-based default when supplied.
            system_override: Optional system prompt text. When supplied it
                replaces the registered static components entirely.

        Returns:
            Dict with the following keys:
                content (str): The LLM response text.
                model (str): The model that actually served the response.
                tokens (dict): {"input": int, "output": int}
                cost (float): Estimated USD cost.
                complexity (str): The classified complexity tier.
                fallback_used (bool): True if a fallback model was used.

        Raises:
            RuntimeError: If all providers in the fallback chain fail.
        """
        # Step 1 — Classify and resolve routing parameters.
        complexity: str = self.router.classify_complexity(query)

        resolved_model: str = model or self.router.get_model(complexity)
        resolved_max_tokens: int = max_tokens or self.router.get_max_tokens(complexity)
        resolved_temperature: float = (
            temperature if temperature is not None
            else self.router.get_temperature(complexity)
        )

        log.debug(
            "complete(): complexity=%s model=%s max_tokens=%d temperature=%.2f",
            complexity,
            resolved_model,
            resolved_max_tokens,
            resolved_temperature,
        )

        # Step 2 — Build cache-optimised messages.
        messages = self.prompt_cache.build_messages(
            user_query=query,
            system_override=system_override,
        )

        # Step 3 — Execute via FallbackChain.
        result: dict[str, Any] = await self.fallback.call(
            messages=messages,
            preferred_model=resolved_model,
            max_tokens=resolved_max_tokens,
            temperature=resolved_temperature,
        )

        # Step 4 — Track metrics.
        actual_model: str = result["model"]
        cost: float = result["cost"]
        input_tokens: int = result["tokens"]["input"]
        output_tokens: int = result["tokens"]["output"]

        self._call_count += 1
        self._total_cost += cost
        self._total_tokens += input_tokens + output_tokens

        entry = self._ledger[actual_model]
        entry["cost"] += cost
        entry["calls"] += 1
        entry["input_tokens"] += input_tokens
        entry["output_tokens"] += output_tokens

        if _PROMETHEUS_AVAILABLE and _COST_COUNTER is not None:
            _COST_COUNTER.labels(model=actual_model, complexity=complexity).inc(cost)

        if result["fallback_used"] and _PROMETHEUS_AVAILABLE and _FALLBACK_COUNTER is not None:
            _FALLBACK_COUNTER.labels(complexity=complexity).inc()

        # Step 5 — Inject complexity into result and return.
        result["complexity"] = complexity
        return result

    # ------------------------------------------------------------------
    # Discord commands
    # ------------------------------------------------------------------

    @commands.group(name="llm")
    @commands.admin_or_permissions(administrator=True)
    async def llm_group(self, ctx: commands.Context) -> None:
        """NEXUS LLM management commands (admin only)."""
        if ctx.invoked_subcommand is None:
            await ctx.send_help(ctx.command)

    @llm_group.command(name="status")
    async def llm_status(self, ctx: commands.Context) -> None:
        """Show LLM subsystem status — models, costs, circuit breakers.

        Displays each provider's circuit state, session call count, total
        cost, token usage, and the current fallback ratio.
        """
        circuit_states = self.fallback.circuit_breaker.get_status()

        embed = discord.Embed(
            title="NEXUS LLM — Subsystem Status",
            colour=discord.Colour.blurple(),
            timestamp=discord.utils.utcnow(),
        )

        # Circuit breaker states.
        state_emoji: dict[str, str] = {
            "closed": "\u2705",   # green check
            "open": "\U0001f534",  # red circle
            "half_open": "\U0001f7e1",  # yellow circle
        }
        if circuit_states:
            lines = [
                f"{state_emoji.get(state, '\u26aa')} **{m}** — `{state}`"
                for m, state in circuit_states.items()
            ]
            embed.add_field(
                name="Circuit Breakers",
                value="\n".join(lines),
                inline=False,
            )
        else:
            embed.add_field(
                name="Circuit Breakers",
                value="No calls made yet — all circuits implicitly closed.",
                inline=False,
            )

        # Session summary.
        embed.add_field(name="Total Calls", value=str(self._call_count), inline=True)
        embed.add_field(
            name="Total Cost",
            value=f"${self._total_cost:.6f}",
            inline=True,
        )
        embed.add_field(
            name="Total Tokens",
            value=f"{self._total_tokens:,}",
            inline=True,
        )
        embed.add_field(
            name="Fallback Ratio",
            value=f"{self.fallback.fallback_ratio:.1%}",
            inline=True,
        )
        embed.add_field(
            name="Static Cache Est.",
            value=f"{self.prompt_cache.get_static_token_estimate():,} tokens",
            inline=True,
        )

        cache_stats = self.prompt_cache.stats
        embed.add_field(
            name="Cache Hits / Misses",
            value=f"{cache_stats['hits']} / {cache_stats['misses']}",
            inline=True,
        )

        embed.set_footer(
            text="closed = healthy | open = failing | half_open = recovering"
        )
        await ctx.send(embed=embed)

    @llm_group.command(name="test")
    async def llm_test(self, ctx: commands.Context, *, query: str) -> None:
        """Test LLM routing — shows which model would be selected.

        Runs the full routing pipeline for the given query and reports
        the complexity classification, selected model, response preview,
        token counts, cost, and whether a fallback was used.

        Args:
            query: The test query string to route and execute.
        """
        async with ctx.typing():
            start = time.monotonic()
            try:
                result = await self.complete(query=query)
                elapsed = time.monotonic() - start
            except Exception as exc:
                await ctx.send(f"\u274c Query failed: `{exc}`")
                return

        embed = discord.Embed(
            title="NEXUS LLM — Test Result",
            description=result["content"][:4000],
            colour=discord.Colour.blurple(),
        )
        embed.add_field(name="Complexity", value=result["complexity"], inline=True)
        embed.add_field(name="Model", value=result["model"], inline=True)
        embed.add_field(
            name="Fallback Used",
            value="\u2705" if result["fallback_used"] else "\u274c",
            inline=True,
        )
        embed.add_field(
            name="Tokens",
            value=f"{result['tokens']['input']} in / {result['tokens']['output']} out",
            inline=True,
        )
        embed.add_field(name="Cost", value=f"${result['cost']:.6f}", inline=True)
        embed.add_field(name="Latency", value=f"{elapsed:.2f}s", inline=True)

        await ctx.send(embed=embed)

    @llm_group.command(name="cost")
    async def llm_cost(self, ctx: commands.Context) -> None:
        """Show cumulative LLM cost breakdown.

        Reports total session cost and a per-model breakdown of calls,
        input/output tokens, and USD cost.
        """
        embed = discord.Embed(
            title="NEXUS LLM — Session Cost Breakdown",
            colour=discord.Colour.green(),
            timestamp=discord.utils.utcnow(),
        )

        embed.add_field(
            name="Session Total",
            value=(
                f"**${self._total_cost:.6f}**\n"
                f"{self._call_count} calls\n"
                f"{self._total_tokens:,} tokens"
            ),
            inline=False,
        )

        if self._ledger:
            model_lines: list[str] = []
            for mdl, data in sorted(
                self._ledger.items(),
                key=lambda kv: kv[1]["cost"],
                reverse=True,
            ):
                model_lines.append(
                    f"**{mdl}**: ${data['cost']:.6f} "
                    f"({data['calls']} calls, "
                    f"{data['input_tokens']:,}+{data['output_tokens']:,} tok)"
                )
            embed.add_field(
                name="By Model",
                value="\n".join(model_lines),
                inline=False,
            )
        else:
            embed.add_field(name="By Model", value="No calls recorded yet.", inline=False)

        embed.set_footer(text="Costs are estimated via litellm pricing tables.")
        await ctx.send(embed=embed)
