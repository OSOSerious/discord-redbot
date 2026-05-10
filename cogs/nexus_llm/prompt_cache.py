"""
PromptCacheOptimizer — builds cache-friendly message arrays.

Anthropic's prompt caching works by marking static content with a
cache_control breakpoint. The server caches the longest common static
prefix across requests, yielding ~90% input-token cost savings and
~85% latency reduction on cache hits.

Strategy
--------
1. Maintain a registry of named static components (system prompts,
   few-shot examples, instruction blocks).
2. On each call, assemble a system message from those static components
   in insertion order (or a caller-supplied override).
3. Append any extra context messages, then the dynamic user query last.
4. Mark the system message with ``cache_control`` so Anthropic caches it.
   litellm forwards these markers to Anthropic and silently drops them
   for other providers.
5. Track cache hit/miss counters (updated by the caller — the optimizer
   itself has no visibility into whether a specific call was a cache hit).

Token estimation uses a simple chars/4 heuristic — sufficient for cache
savings estimates; do not use for billing calculations.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("red.nexus_llm.prompt_cache")

# Average English token density for GPT-family tokenizers.
_CHARS_PER_TOKEN: float = 4.0


def _estimate_tokens(text: str) -> int:
    """Approximate token count for a text string.

    Args:
        text: Raw text to estimate.

    Returns:
        Estimated token count (at least 1).
    """
    return max(1, int(len(text) / _CHARS_PER_TOKEN))


class PromptCacheOptimizer:
    """Optimizes message arrays for LLM prompt caching.

    Anthropic prompt caching: place static content (system prompts,
    instructions, few-shot examples) before dynamic content (user query).
    Static prefix is cached server-side → 90% input token savings,
    85% latency reduction on cache hits.

    Strategy:
    1. Maintain a registry of static prompt components.
    2. On each call, construct messages with static content first.
    3. Append the dynamic user query last.
    4. Track cache hit/miss metrics (caller-driven).

    Attributes:
        _static_components: Ordered mapping of name → content.
        _component_order: Insertion-order list of component names.
        _cache_hits: Number of times the caller has reported a cache hit.
        _cache_misses: Number of times the caller has reported a cache miss.
    """

    def __init__(self) -> None:
        self._static_components: dict[str, str] = {}
        self._component_order: list[str] = []
        self._cache_hits: int = 0
        self._cache_misses: int = 0

    # ------------------------------------------------------------------
    # Component registry
    # ------------------------------------------------------------------

    def register_component(
        self,
        name: str,
        content: str,
        position: int | None = None,
    ) -> None:
        """Register a named static prompt component.

        If ``name`` already exists, its content is updated in-place
        (position is not changed on update). If ``position`` is supplied
        for a new component, it is inserted at that index in the order
        list; otherwise it is appended.

        Args:
            name: Unique identifier for this component (e.g. "system",
                "format", "examples").
            content: The static text content of the component.
            position: Optional 0-based index in the component order list.
                If None, the component is appended to the end.
        """
        if name in self._static_components:
            # Update content; preserve existing position.
            self._static_components[name] = content
            log.debug("Updated static component '%s'.", name)
            return

        self._static_components[name] = content

        if position is not None:
            # Insert at the requested index, clamping to valid range.
            idx = max(0, min(position, len(self._component_order)))
            self._component_order.insert(idx, name)
        else:
            self._component_order.append(name)

        log.debug(
            "Registered static component '%s' at position %s.",
            name,
            position if position is not None else "end",
        )

    def remove_component(self, name: str) -> None:
        """Remove a registered static component by name.

        No-op if the component does not exist.

        Args:
            name: Component identifier to remove.
        """
        self._static_components.pop(name, None)
        try:
            self._component_order.remove(name)
        except ValueError:
            pass

    # ------------------------------------------------------------------
    # Message construction
    # ------------------------------------------------------------------

    def build_messages(
        self,
        user_query: str,
        system_override: str | None = None,
        extra_context: list[dict[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        """Build an optimised message array for an LLM call.

        Message layout (static → dynamic):
        1. System message: registered components joined with double newlines,
           or ``system_override`` if supplied. Marked with
           ``cache_control: {type: ephemeral}`` for Anthropic caching.
        2. Extra context messages (if any), inserted verbatim in order.
        3. User message containing ``user_query`` — always last (dynamic).

        The ``cache_control`` markers are Anthropic-specific.
        litellm strips them silently for other providers.

        Args:
            user_query: The dynamic user question or instruction. Always
                placed last so cached prefix is maximised.
            system_override: If supplied, replaces the assembled static
                components as the system message content.
            extra_context: Optional list of additional messages to insert
                between the system message and the user query. Each dict
                must have "role" and "content" keys.

        Returns:
            List of message dicts in OpenAI/Anthropic format, with
            ``cache_control`` markers on the static system block.
        """
        messages: list[dict[str, Any]] = []

        # ---- System message (static, cached) ----------------------------
        if system_override is not None:
            system_text = system_override
        elif self._component_order:
            system_text = "\n\n".join(
                self._static_components[name]
                for name in self._component_order
                if name in self._static_components
            )
        else:
            system_text = ""

        if system_text:
            messages.append(
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": system_text,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                }
            )

        # ---- Extra context messages (caller-supplied) --------------------
        if extra_context:
            messages.extend(extra_context)

        # ---- User query (dynamic, always last) --------------------------
        messages.append({"role": "user", "content": user_query})

        return messages

    # ------------------------------------------------------------------
    # Token estimation
    # ------------------------------------------------------------------

    def get_static_token_estimate(self) -> int:
        """Estimate the token count of all registered static components.

        Uses the chars/4 heuristic — suitable for cache savings estimates.

        Returns:
            Approximate token count for the combined static prefix.
        """
        combined = "\n\n".join(
            self._static_components[name]
            for name in self._component_order
            if name in self._static_components
        )
        return _estimate_tokens(combined)

    # ------------------------------------------------------------------
    # Cache hit/miss tracking (caller-driven)
    # ------------------------------------------------------------------

    def record_cache_hit(self) -> None:
        """Increment the cache hit counter.

        Call this when litellm / Anthropic reports that the cached prefix
        was used (i.e., ``cache_read_input_tokens`` > 0 in the response).
        """
        self._cache_hits += 1

    def record_cache_miss(self) -> None:
        """Increment the cache miss counter.

        Call this when a call populated the cache rather than reading it.
        """
        self._cache_misses += 1

    @property
    def stats(self) -> dict[str, int]:
        """Return cumulative cache hit and miss counts.

        Returns:
            Dict with keys "hits" and "misses".
        """
        return {
            "hits": self._cache_hits,
            "misses": self._cache_misses,
        }

    # ------------------------------------------------------------------
    # Utility
    # ------------------------------------------------------------------

    def build_anthropic_system_blocks(
        self,
        system_override: str | None = None,
    ) -> list[dict[str, Any]]:
        """Build a multi-block Anthropic system message with cache breakpoints.

        Anthropic supports multiple content blocks in the system message,
        each with its own ``cache_control`` marker. This enables caching
        individual components separately — if one component changes, only
        that block's cache is invalidated.

        Place the most stable content (system prompt, few-shot examples)
        first and the most volatile last for optimal cache hit rates.

        Args:
            system_override: If supplied, returns a single cached block.

        Returns:
            List of content block dicts suitable for Anthropic's system
            message format.
        """
        if system_override is not None:
            return [
                {
                    "type": "text",
                    "text": system_override,
                    "cache_control": {"type": "ephemeral"},
                }
            ]

        blocks: list[dict[str, Any]] = []
        for name in self._component_order:
            content = self._static_components.get(name)
            if not content:
                continue
            blocks.append(
                {
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }
            )
        return blocks

    @property
    def component_names(self) -> list[str]:
        """Return the ordered list of registered component names.

        Returns:
            List of component name strings in rendering order.
        """
        return list(self._component_order)
