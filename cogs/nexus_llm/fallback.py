"""
FallbackChain — resilient LLM calling with per-model circuit breakers.

Implements an ordered fallback chain: each model is tried in sequence.
A CircuitBreaker per model prevents hammering a failing endpoint and
allows automatic recovery after a configurable cooldown window.

All LLM calls are made through litellm.acompletion() so any provider
supported by litellm (Anthropic, OpenAI, Azure, etc.) works transparently.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import litellm

log = logging.getLogger("red.nexus_llm.fallback")

# ---------------------------------------------------------------------------
# CircuitBreakerState
# ---------------------------------------------------------------------------


@dataclass
class CircuitBreakerState:
    """Mutable state container for a single model's circuit breaker.

    Attributes:
        failures: Consecutive failure count since last reset.
        last_failure: Monotonic timestamp of the most recent failure.
        state: Current circuit state. One of "closed", "open", "half_open".
    """

    failures: int = 0
    last_failure: float = 0.0
    state: str = "closed"  # closed (normal), open (tripped), half_open (testing)


# ---------------------------------------------------------------------------
# CircuitBreaker
# ---------------------------------------------------------------------------


class CircuitBreaker:
    """Per-model circuit breaker.

    Tracks consecutive failures for each model independently. Trips to
    "open" after ``failure_threshold`` consecutive failures. Automatically
    transitions to "half_open" once ``recovery_timeout`` seconds have
    elapsed, allowing one probe request through. A successful probe
    resets the circuit to "closed".

    Args:
        failure_threshold: Consecutive failures before the circuit opens.
        recovery_timeout: Seconds to wait before entering half_open.
    """

    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_timeout: float = 60.0,
    ) -> None:
        self._threshold = failure_threshold
        self._recovery_timeout = recovery_timeout
        self._states: dict[str, CircuitBreakerState] = {}

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def is_available(self, model: str) -> bool:
        """Return True if the model's circuit allows a request through.

        Automatically transitions "open" → "half_open" when the recovery
        timeout has elapsed since the last recorded failure.

        Args:
            model: The litellm model identifier to check.

        Returns:
            True if "closed" or "half_open" (probe allowed); False if "open".
        """
        state = self._get_or_create(model)

        if state.state == "closed":
            return True

        if state.state == "open":
            elapsed = time.monotonic() - state.last_failure
            if elapsed >= self._recovery_timeout:
                log.info(
                    "Circuit for %s entering half_open after %.1fs cooldown.",
                    model,
                    elapsed,
                )
                state.state = "half_open"
                return True
            return False

        # half_open: allow one probe through.
        return True

    def record_success(self, model: str) -> None:
        """Record a successful call. Resets the circuit to closed.

        Args:
            model: The litellm model identifier that succeeded.
        """
        state = self._get_or_create(model)
        if state.state != "closed":
            log.info(
                "Circuit for %s closing after successful call (was %s).",
                model,
                state.state,
            )
        state.failures = 0
        state.state = "closed"

    def record_failure(self, model: str) -> None:
        """Record a failure. Opens the circuit if threshold is reached.

        Args:
            model: The litellm model identifier that failed.
        """
        state = self._get_or_create(model)
        state.failures += 1
        state.last_failure = time.monotonic()

        if state.failures >= self._threshold:
            if state.state != "open":
                log.warning(
                    "Circuit for %s OPENING after %d consecutive failures.",
                    model,
                    state.failures,
                )
            state.state = "open"

    def get_status(self) -> dict[str, str]:
        """Return a snapshot of all tracked circuit states.

        Returns:
            Mapping of model identifier → state string
            ("closed", "open", or "half_open").
        """
        return {model: s.state for model, s in self._states.items()}

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_or_create(self, model: str) -> CircuitBreakerState:
        """Return the state for a model, creating a default if absent.

        Args:
            model: The litellm model identifier.

        Returns:
            The mutable CircuitBreakerState for this model.
        """
        if model not in self._states:
            self._states[model] = CircuitBreakerState()
        return self._states[model]


# ---------------------------------------------------------------------------
# FallbackChain
# ---------------------------------------------------------------------------


class FallbackChain:
    """Ordered LLM fallback chain with per-model circuit breakers.

    On each ``call()``:
    1. Build the ordered list starting from ``preferred_model`` (if supplied
       and in the chain), followed by the remaining chain models.
    2. Skip any model whose circuit is open.
    3. Attempt the call wrapped in ``asyncio.wait_for(timeout=self.timeout)``.
    4. On success, record it and return.
    5. On any exception, record the failure and try the next model.
    6. If all models fail, raise RuntimeError.

    Default chain: claude-3-5-sonnet-20241022 → gpt-4o → gpt-4o-mini

    Args:
        chain: Ordered list of litellm model identifiers. Defaults to
            ``DEFAULT_CHAIN``.
        timeout: Per-model call timeout in seconds.
    """

    DEFAULT_CHAIN: list[str] = [
        "claude-3-5-sonnet-20241022",
        "gpt-4o",
        "gpt-4o-mini",
    ]

    def __init__(
        self,
        chain: list[str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.chain: list[str] = chain or list(self.DEFAULT_CHAIN)
        self.timeout: float = timeout
        self.circuit_breaker: CircuitBreaker = CircuitBreaker()
        self._call_count: int = 0
        self._fallback_count: int = 0

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    async def call(
        self,
        messages: list[dict[str, str]],
        preferred_model: str | None = None,
        max_tokens: int = 2000,
        temperature: float = 0.7,
    ) -> dict[str, Any]:
        """Execute an LLM call with automatic fallback.

        Tries models in order (preferred first, then chain order). Skips
        models with open circuits. Wraps each attempt in a timeout.

        Args:
            messages: OpenAI-format message list (role + content dicts).
            preferred_model: Model to try first. If None or not in chain,
                the chain is used as-is. If not in the chain, it is prepended
                as a one-time attempt.
            max_tokens: Maximum completion tokens.
            temperature: Sampling temperature.

        Returns:
            Dict with keys:
                content (str): The LLM response text.
                model (str): The model that actually responded.
                tokens (dict): {"input": int, "output": int}
                cost (float): Estimated USD cost from litellm pricing tables.
                fallback_used (bool): True if preferred model was skipped.

        Raises:
            RuntimeError: If every model in the effective chain fails or is
                circuit-open.
        """
        self._call_count += 1

        # Build the effective order: preferred first, then rest of chain.
        ordered = self._build_order(preferred_model)

        first_model = ordered[0] if ordered else None
        last_error: Exception | None = None

        for idx, model in enumerate(ordered):
            if not self.circuit_breaker.is_available(model):
                log.debug("Skipping %s — circuit is open.", model)
                continue

            is_fallback = model != first_model

            try:
                result = await self._attempt(
                    model=model,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    is_fallback=is_fallback,
                )
                self.circuit_breaker.record_success(model)
                if is_fallback:
                    self._fallback_count += 1
                return result

            except Exception as exc:
                log.warning(
                    "Model %s failed: %s; trying next in chain.",
                    model,
                    exc,
                )
                self.circuit_breaker.record_failure(model)
                last_error = exc
                continue

        raise RuntimeError(
            f"All models in fallback chain failed. Last error: {last_error}"
        )

    @property
    def fallback_ratio(self) -> float:
        """Ratio of calls that used a fallback model to total calls.

        Returns:
            Float in [0.0, 1.0]. Returns 0.0 if no calls have been made.
        """
        if self._call_count == 0:
            return 0.0
        return self._fallback_count / self._call_count

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _build_order(self, preferred_model: str | None) -> list[str]:
        """Build the model try-order with preferred model first.

        Args:
            preferred_model: Optional model to move to the front.

        Returns:
            Ordered list of model identifiers to attempt.
        """
        if preferred_model is None:
            return list(self.chain)

        if preferred_model in self.chain:
            # Move preferred to front, keep relative order of the rest.
            rest = [m for m in self.chain if m != preferred_model]
            return [preferred_model] + rest

        # Preferred is not in the configured chain — prepend as a bonus attempt.
        return [preferred_model] + list(self.chain)

    async def _attempt(
        self,
        model: str,
        messages: list[dict[str, str]],
        max_tokens: int,
        temperature: float,
        is_fallback: bool,
    ) -> dict[str, Any]:
        """Make a single timed LLM call and parse the response.

        Args:
            model: litellm model identifier.
            messages: OpenAI-format message list.
            max_tokens: Maximum completion tokens.
            temperature: Sampling temperature.
            is_fallback: Whether this is a non-primary attempt.

        Returns:
            Standardised result dict (content, model, tokens, cost,
            fallback_used).

        Raises:
            asyncio.TimeoutError: If the call exceeds self.timeout.
            Any litellm exception on API errors.
        """
        raw = await asyncio.wait_for(
            litellm.acompletion(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
            ),
            timeout=self.timeout,
        )

        content: str = raw.choices[0].message.content or ""

        usage = raw.usage
        input_tokens: int = getattr(usage, "prompt_tokens", 0) or 0
        output_tokens: int = getattr(usage, "completion_tokens", 0) or 0

        try:
            cost: float = litellm.completion_cost(completion_response=raw)
        except Exception:
            # Pricing data unavailable — degrade gracefully.
            cost = 0.0

        return {
            "content": content,
            "model": model,
            "tokens": {"input": input_tokens, "output": output_tokens},
            "cost": cost,
            "fallback_used": is_fallback,
        }
