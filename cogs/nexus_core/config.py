"""
NexusConfig — validated configuration for NEXUS-PRIME.

All secrets are sourced from environment variables; defaults are provided for
non-sensitive settings so the system can start without a fully-populated .env.

Design notes:
- Uses a dataclass rather than Pydantic to avoid adding a mandatory dep to the
  core cog.  Validation logic is explicit and raises ValueError with clear
  messages on misconfiguration.
- ``from_env()`` is the sole constructor used at runtime.  Tests can call
  ``NexusConfig(...)`` directly to inject controlled values.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Optional

log = logging.getLogger("nexus.config")

# ---------------------------------------------------------------------------
# Type aliases for clarity
# ---------------------------------------------------------------------------

# Maps a query complexity label to a concrete model name string.
ModelRouteMap = dict[str, str]

# Maps command type → budget cap in USD.
BudgetCaps = dict[str, float]

# Maps command type → cache TTL in seconds.
CacheTTLs = dict[str, int]

# Maps command type → maximum number of agents to spawn.
MaxAgents = dict[str, int]


# ---------------------------------------------------------------------------
# Dataclass
# ---------------------------------------------------------------------------

@dataclass
class NexusConfig:
    """Centralised configuration container for the NEXUS-PRIME system.

    Attributes:
        anthropic_api_key: API key for Anthropic Claude models.
        openai_api_key: API key for OpenAI models (GPT-4o etc.).
        redis_url: Full Redis connection URL including credentials if required.
        max_concurrent_agents: Global ceiling on concurrent sub-agent coroutines.
        model_routes: Mapping of complexity label → model name used by the
            LiteLLM router.  Keys: ``low``, ``medium``, ``high``, ``ultra``.
        budget_caps: Per-command-type maximum spend in USD.  Agents must check
            this before dispatching inference calls.
        cache_ttls: Per-command-type Redis TTL in seconds.
        max_agents: Per-command-type ceiling on concurrent sub-agents.
        fallback_chain: Ordered list of model names.  LiteLLM will try each in
            sequence if the preceding model returns a retryable error.
        l1_ttl: In-process (L1) cache TTL in seconds.
        l2_ttl: Redis (L2) cache TTL in seconds.
        l1_max_size: Maximum number of entries in the L1 in-process cache.
        semantic_similarity_threshold: Minimum cosine-similarity score (0–1)
            for a cached result to be returned as semantically equivalent.
        connector_limit: Total aiohttp connection pool size.
        connector_limit_per_host: Per-host connection ceiling.
        connector_dns_cache_ttl: DNS resolution cache lifetime in seconds.
        prometheus_port: Port on which the Prometheus metrics HTTP server listens.
        llm_timeout: Hard wall-clock timeout in seconds for a single LLM call.
        circuit_breaker_failure_threshold: Consecutive failures before the
            circuit opens for a given upstream.
        circuit_breaker_recovery_timeout: Seconds to wait in the open state
            before attempting a probe request.
    """

    # Secrets (populated from env; may be empty string in dev/test)
    anthropic_api_key: str
    openai_api_key: str

    # Infrastructure
    redis_url: str = "redis://localhost:6379/0"
    max_concurrent_agents: int = 5

    # Model routing
    model_routes: ModelRouteMap = field(default_factory=dict)

    # Budget caps (USD)
    budget_caps: BudgetCaps = field(default_factory=dict)

    # Cache TTLs (seconds)
    cache_ttls: CacheTTLs = field(default_factory=dict)

    # Concurrency limits
    max_agents: MaxAgents = field(default_factory=dict)

    # Ordered fallback model chain
    fallback_chain: list[str] = field(default_factory=list)

    # Cache layer settings
    l1_ttl: int = 300       # 5 minutes — hot in-process cache
    l2_ttl: int = 3_600     # 1 hour — Redis backing cache
    l1_max_size: int = 1_000

    # Semantic deduplication
    semantic_similarity_threshold: float = 0.92

    # aiohttp connector knobs (mirrored here so other cogs can read them)
    connector_limit: int = 200
    connector_limit_per_host: int = 30
    connector_dns_cache_ttl: int = 300

    # Observability
    prometheus_port: int = 9090

    # LLM call timeout
    llm_timeout: int = 30

    # Circuit-breaker settings
    circuit_breaker_failure_threshold: int = 3
    circuit_breaker_recovery_timeout: int = 60

    # ---------------------------------------------------------------------------
    # Factory
    # ---------------------------------------------------------------------------

    @classmethod
    def from_env(cls) -> "NexusConfig":
        """Construct a ``NexusConfig`` from environment variables.

        Environment variables read:
            ANTHROPIC_API_KEY   — Anthropic Claude API key (required in prod)
            OPENAI_API_KEY      — OpenAI API key (required in prod)
            REDIS_URL           — Full Redis URL (default: redis://localhost:6379)
            NEXUS_LOW_MODEL     — Model for low-complexity queries
            NEXUS_MEDIUM_MODEL  — Model for medium-complexity queries
            NEXUS_HIGH_MODEL    — Model for high-complexity queries
            NEXUS_ULTRA_MODEL   — Model for ultra-complexity queries
            NEXUS_FALLBACK_CHAIN— Comma-separated fallback model list

        Returns:
            A fully-validated ``NexusConfig`` instance.

        Raises:
            ValueError: If a required configuration value is missing or invalid.
        """
        anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        openai_api_key = os.environ.get("OPENAI_API_KEY", "")
        redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

        if not anthropic_api_key:
            log.warning(
                "ANTHROPIC_API_KEY is not set — Anthropic models will be unavailable"
            )
        if not openai_api_key:
            log.warning(
                "OPENAI_API_KEY is not set — OpenAI models will be unavailable"
            )

        model_routes = cls._build_model_routes()
        budget_caps = cls._build_budget_caps()
        cache_ttls = cls._build_cache_ttls()
        max_agents_map = cls._build_max_agents()
        fallback_chain = cls._build_fallback_chain()

        def _env_int(var: str, default: int) -> int:
            raw = os.environ.get(var, "")
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                log.warning("Invalid int for %s=%r — using default %d", var, raw, default)
                return default

        def _env_float(var: str, default: float) -> float:
            raw = os.environ.get(var, "")
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                log.warning("Invalid float for %s=%r — using default %f", var, raw, default)
                return default

        instance = cls(
            anthropic_api_key=anthropic_api_key,
            openai_api_key=openai_api_key,
            redis_url=redis_url,
            max_concurrent_agents=_env_int("NEXUS_MAX_CONCURRENT_AGENTS", 5),
            model_routes=model_routes,
            budget_caps=budget_caps,
            cache_ttls=cache_ttls,
            max_agents=max_agents_map,
            fallback_chain=fallback_chain,
            l1_ttl=_env_int("NEXUS_L1_TTL", 300),
            l2_ttl=_env_int("NEXUS_L2_TTL", 3_600),
            l1_max_size=_env_int("NEXUS_L1_MAX_SIZE", 1_000),
            semantic_similarity_threshold=_env_float(
                "NEXUS_SEMANTIC_SIMILARITY_THRESHOLD", 0.92
            ),
            connector_limit=_env_int("NEXUS_CONNECTOR_LIMIT", 200),
            connector_limit_per_host=_env_int("NEXUS_CONNECTOR_LIMIT_PER_HOST", 30),
            connector_dns_cache_ttl=_env_int("NEXUS_CONNECTOR_DNS_CACHE_TTL", 300),
            prometheus_port=_env_int("NEXUS_PROMETHEUS_PORT", 9090),
            llm_timeout=_env_int("NEXUS_LLM_TIMEOUT", 30),
            circuit_breaker_failure_threshold=_env_int(
                "NEXUS_CB_FAILURE_THRESHOLD", 3
            ),
            circuit_breaker_recovery_timeout=_env_int(
                "NEXUS_CB_RECOVERY_TIMEOUT", 60
            ),
        )
        instance._validate()
        return instance

    # ---------------------------------------------------------------------------
    # Default builders — each reads an optional env override before falling back
    # ---------------------------------------------------------------------------

    @staticmethod
    def _build_model_routes() -> ModelRouteMap:
        """Return a query_complexity → model_name mapping.

        Complexity tiers (5-tier system):
        - ``nano``     : Trivial lookups; ultra-cheap flash model.
        - ``fast``     : Short answers; fast nano-class model.
        - ``standard`` : Balanced reasoning; mid-tier model.
        - ``advanced`` : Complex analysis; flagship-class model.
        - ``research`` : Deep multi-agent synthesis; best available model.
        """
        return {
            "nano": os.environ.get(
                "NEXUS_NANO_MODEL", "gemini/gemini-2.0-flash-lite"
            ),
            "fast": os.environ.get(
                "NEXUS_FAST_MODEL", "gpt-4.1-nano"
            ),
            "standard": os.environ.get(
                "NEXUS_STANDARD_MODEL", "claude-haiku-4-5"
            ),
            "advanced": os.environ.get(
                "NEXUS_ADVANCED_MODEL", "claude-sonnet-4-6"
            ),
            "research": os.environ.get(
                "NEXUS_RESEARCH_MODEL", "claude-opus-4-6"
            ),
        }

    @staticmethod
    def _build_budget_caps() -> BudgetCaps:
        """Return per-command-type spend caps in USD.

        These caps are enforced by the agent orchestrator before dispatching
        inference calls.  Operators can override via environment variables.

        Defaults per command type:
        - quickscan : $0.01  — simple summarisation, one model call
        - research  : $0.05  — multi-step research with tool use
        - deepdive  : $0.25  — extended multi-agent synthesis
        - verify    : $0.02  — adversarial fact-checking pass
        """
        def _parse_cap(env_var: str, default: float) -> float:
            raw = os.environ.get(env_var, "")
            if not raw:
                return default
            try:
                value = float(raw)
            except ValueError:
                log.warning(
                    "Invalid float for %s=%r — using default %.2f",
                    env_var,
                    raw,
                    default,
                )
                return default
            if value < 0:
                raise ValueError(f"{env_var} must be >= 0, got {value}")
            return value

        return {
            "quickscan": _parse_cap("NEXUS_BUDGET_QUICKSCAN", 0.01),
            "research": _parse_cap("NEXUS_BUDGET_RESEARCH", 0.05),
            "deepdive": _parse_cap("NEXUS_BUDGET_DEEPDIVE", 0.25),
            "verify": _parse_cap("NEXUS_BUDGET_VERIFY", 0.02),
        }

    @staticmethod
    def _build_cache_ttls() -> CacheTTLs:
        """Return per-command-type Redis cache TTLs in seconds.

        Defaults:
        - quickscan : 3 600 s  (1 hour)   — factual answers rarely change intra-day
        - research  : 1 800 s  (30 min)   — longer reasoning may become stale faster
        - deepdive  : 7 200 s  (2 hours)  — deep synthesis; cache aggressively
        - verify    : 900 s    (15 min)   — fact-checks need frequent refresh
        """
        def _parse_ttl(env_var: str, default: int) -> int:
            raw = os.environ.get(env_var, "")
            if not raw:
                return default
            try:
                value = int(raw)
            except ValueError:
                log.warning(
                    "Invalid int for %s=%r — using default %d", env_var, raw, default
                )
                return default
            if value < 0:
                raise ValueError(f"{env_var} must be >= 0, got {value}")
            return value

        return {
            "quickscan": _parse_ttl("NEXUS_TTL_QUICKSCAN", 3_600),
            "research": _parse_ttl("NEXUS_TTL_RESEARCH", 1_800),
            "deepdive": _parse_ttl("NEXUS_TTL_DEEPDIVE", 7_200),
            "verify": _parse_ttl("NEXUS_TTL_VERIFY", 900),
        }

    @staticmethod
    def _build_max_agents() -> MaxAgents:
        """Return per-command-type maximum concurrent sub-agent counts.

        Defaults:
        - quickscan : 2  — single-pass; parallelism offers little benefit
        - research  : 5  — moderate fan-out for source gathering
        - deepdive  : 10 — maximum parallelism for synthesis
        - verify    : 3  — adversarial trio (claim, counter, adjudicator)
        """
        def _parse_agents(env_var: str, default: int) -> int:
            raw = os.environ.get(env_var, "")
            if not raw:
                return default
            try:
                value = int(raw)
            except ValueError:
                log.warning(
                    "Invalid int for %s=%r — using default %d", env_var, raw, default
                )
                return default
            if value < 1:
                raise ValueError(f"{env_var} must be >= 1, got {value}")
            return value

        return {
            "quickscan": _parse_agents("NEXUS_MAX_AGENTS_QUICKSCAN", 2),
            "research": _parse_agents("NEXUS_MAX_AGENTS_RESEARCH", 5),
            "deepdive": _parse_agents("NEXUS_MAX_AGENTS_DEEPDIVE", 10),
            "verify": _parse_agents("NEXUS_MAX_AGENTS_VERIFY", 3),
        }

    @staticmethod
    def _build_fallback_chain() -> list[str]:
        """Return an ordered list of model IDs for LiteLLM's fallback router.

        The list is tried left-to-right on retryable errors (rate limits,
        transient 5xx responses).  Operators can override the entire chain via
        the ``NEXUS_FALLBACK_CHAIN`` environment variable as a comma-separated
        list.

        Default order:
        1. claude-sonnet-4-6           — primary; best cost/capability ratio
        2. gpt-4.1                     — OpenAI fallback
        3. gemini/gemini-2.0-flash     — fast, cheap Gemini fallback
        4. claude-haiku-4-5            — cheap emergency fallback
        5. gpt-4.1-nano                — ultra-cheap last resort
        """
        raw = os.environ.get("NEXUS_FALLBACK_CHAIN", "")
        if raw:
            chain = [m.strip() for m in raw.split(",") if m.strip()]
            if not chain:
                raise ValueError(
                    "NEXUS_FALLBACK_CHAIN is set but contains no valid model names"
                )
            return chain

        return [
            "claude-sonnet-4-6",
            "gpt-4.1",
            "gemini/gemini-2.0-flash",
            "claude-haiku-4-5",
            "gpt-4.1-nano",
        ]

    # ---------------------------------------------------------------------------
    # Validation
    # ---------------------------------------------------------------------------

    def _validate(self) -> None:
        """Run cross-field validation after all fields are populated.

        Raises:
            ValueError: On any configuration inconsistency.
        """
        known_command_types = {"quickscan", "research", "deepdive", "verify"}

        if set(self.budget_caps.keys()) != known_command_types:
            raise ValueError(
                f"budget_caps must contain exactly {known_command_types}, "
                f"got {set(self.budget_caps.keys())}"
            )
        if set(self.cache_ttls.keys()) != known_command_types:
            raise ValueError(
                f"cache_ttls must contain exactly {known_command_types}, "
                f"got {set(self.cache_ttls.keys())}"
            )
        if set(self.max_agents.keys()) != known_command_types:
            raise ValueError(
                f"max_agents must contain exactly {known_command_types}, "
                f"got {set(self.max_agents.keys())}"
            )
        if not self.fallback_chain:
            raise ValueError("fallback_chain must not be empty")
        if not self.redis_url.startswith(("redis://", "rediss://", "unix://")):
            raise ValueError(
                f"redis_url must start with redis://, rediss://, or unix://, "
                f"got: {self.redis_url!r}"
            )
        if not 0.0 <= self.semantic_similarity_threshold <= 1.0:
            raise ValueError(
                f"semantic_similarity_threshold must be in [0, 1], "
                f"got {self.semantic_similarity_threshold}"
            )
        if self.l1_max_size < 1:
            raise ValueError(f"l1_max_size must be >= 1, got {self.l1_max_size}")
        if self.max_concurrent_agents < 1:
            raise ValueError(
                f"max_concurrent_agents must be >= 1, got {self.max_concurrent_agents}"
            )
        if self.prometheus_port < 1 or self.prometheus_port > 65535:
            raise ValueError(
                f"prometheus_port must be in [1, 65535], got {self.prometheus_port}"
            )
        if self.llm_timeout < 1:
            raise ValueError(f"llm_timeout must be >= 1, got {self.llm_timeout}")

        log.debug("NexusConfig validated successfully")

    # ---------------------------------------------------------------------------
    # Convenience accessors
    # ---------------------------------------------------------------------------

    def model_for_complexity(self, complexity: str) -> str:
        """Return the model name for a given complexity tier.

        Args:
            complexity: One of ``nano``, ``fast``, ``standard``, ``advanced``, ``research``.

        Returns:
            The model name string.

        Raises:
            KeyError: If *complexity* is not a recognised tier.
        """
        try:
            return self.model_routes[complexity]
        except KeyError:
            known = list(self.model_routes.keys())
            raise KeyError(
                f"Unknown complexity tier {complexity!r}. Known tiers: {known}"
            ) from None

    def budget_for(self, command_type: str) -> float:
        """Return the USD budget cap for *command_type*.

        Args:
            command_type: One of ``quickscan``, ``research``, ``deepdive``, ``verify``.

        Returns:
            Budget cap in USD.

        Raises:
            KeyError: If *command_type* is unknown.
        """
        try:
            return self.budget_caps[command_type]
        except KeyError:
            raise KeyError(
                f"Unknown command_type {command_type!r}. "
                f"Known types: {list(self.budget_caps.keys())}"
            ) from None

    def ttl_for(self, command_type: str) -> int:
        """Return the cache TTL in seconds for *command_type*.

        Args:
            command_type: One of ``quickscan``, ``research``, ``deepdive``, ``verify``.

        Returns:
            TTL in seconds.

        Raises:
            KeyError: If *command_type* is unknown.
        """
        try:
            return self.cache_ttls[command_type]
        except KeyError:
            raise KeyError(
                f"Unknown command_type {command_type!r}. "
                f"Known types: {list(self.cache_ttls.keys())}"
            ) from None

    def max_agents_for(self, command_type: str) -> int:
        """Return the maximum agent count for *command_type*.

        Args:
            command_type: One of ``quickscan``, ``research``, ``deepdive``, ``verify``.

        Returns:
            Integer ceiling on concurrent agents.

        Raises:
            KeyError: If *command_type* is unknown.
        """
        try:
            return self.max_agents[command_type]
        except KeyError:
            raise KeyError(
                f"Unknown command_type {command_type!r}. "
                f"Known types: {list(self.max_agents.keys())}"
            ) from None

    def __repr__(self) -> str:
        # Never include secrets in repr to avoid accidental log exposure.
        return (
            f"NexusConfig("
            f"redis_url={self.redis_url!r}, "
            f"max_concurrent_agents={self.max_concurrent_agents!r}, "
            f"model_routes={self.model_routes!r}, "
            f"budget_caps={self.budget_caps!r}, "
            f"cache_ttls={self.cache_ttls!r}, "
            f"max_agents={self.max_agents!r}, "
            f"fallback_chain={self.fallback_chain!r}, "
            f"l1_ttl={self.l1_ttl!r}, "
            f"l2_ttl={self.l2_ttl!r}, "
            f"l1_max_size={self.l1_max_size!r}, "
            f"semantic_similarity_threshold={self.semantic_similarity_threshold!r}, "
            f"prometheus_port={self.prometheus_port!r}, "
            f"llm_timeout={self.llm_timeout!r}, "
            f"circuit_breaker_failure_threshold={self.circuit_breaker_failure_threshold!r}, "
            f"circuit_breaker_recovery_timeout={self.circuit_breaker_recovery_timeout!r}"
            f")"
        )
