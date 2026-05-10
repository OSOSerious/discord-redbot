"""
SmartRouter — classifies query complexity and selects the appropriate LLM.

Classification uses a keyword-based heuristic combined with query length
to assign one of five complexity tiers. Each tier maps to a specific model
configuration optimised for cost, latency, and quality.
"""

from __future__ import annotations

import re
from typing import Any

# ---------------------------------------------------------------------------
# Model configuration
# ---------------------------------------------------------------------------

MODEL_CONFIG: dict[str, dict[str, Any]] = {
    "nano": {
        "model": "gemini/gemini-2.0-flash-lite",
        "max_tokens": 1000,
        "temperature": 0.3,
        "cost_per_1k_input": 0.000075,
        "cost_per_1k_output": 0.0003,
    },
    "fast": {
        "model": "gpt-4.1-nano",
        "max_tokens": 2000,
        "temperature": 0.4,
        "cost_per_1k_input": 0.0001,
        "cost_per_1k_output": 0.0004,
    },
    "standard": {
        "model": "claude-haiku-4-5",
        "max_tokens": 4000,
        "temperature": 0.5,
        "cost_per_1k_input": 0.0008,
        "cost_per_1k_output": 0.004,
    },
    "advanced": {
        "model": "claude-sonnet-4-6",
        "max_tokens": 8000,
        "temperature": 0.7,
        "cost_per_1k_input": 0.003,
        "cost_per_1k_output": 0.015,
    },
    "research": {
        "model": "claude-opus-4-6",
        "max_tokens": 16000,
        "temperature": 0.7,
        "cost_per_1k_input": 0.015,
        "cost_per_1k_output": 0.075,
    },
    "code": {
        "model": "claude-sonnet-4-6",
        "max_tokens": 8000,
        "temperature": 0.2,
        "cost_per_1k_input": 0.003,
        "cost_per_1k_output": 0.015,
    },
    "verification": {
        "model": "gpt-4.1-nano",
        "max_tokens": 2000,
        "temperature": 0.0,
        "cost_per_1k_input": 0.0001,
        "cost_per_1k_output": 0.0004,
    },
}

# ---------------------------------------------------------------------------
# Keyword sets per tier (lower-priority tiers checked first so more-specific
# tiers can override via ordering in classify_complexity).
# ---------------------------------------------------------------------------

_CODE_KEYWORDS: frozenset[str] = frozenset(
    {
        "code",
        "function",
        "class",
        "method",
        "variable",
        "debug",
        "error",
        "exception",
        "traceback",
        "import",
        "module",
        "library",
        "api",
        "endpoint",
        "sql",
        "query",
        "script",
        "program",
        "algorithm",
        "implement",
        "refactor",
        "syntax",
        "compile",
        "runtime",
        "async",
        "await",
        "decorator",
        "generator",
        "iterator",
        "lambda",
        "regex",
        "parse",
        "serialize",
        "deserialize",
        "json",
        "xml",
        "yaml",
        "toml",
        "dockerfile",
        "kubernetes",
        "terraform",
        "bash",
        "shell",
        "cli",
        "git",
        "repository",
        "branch",
        "merge",
        "rebase",
        "unit test",
        "integration test",
        "mock",
        "fixture",
        "pytest",
        "unittest",
    }
)

_COMPLEX_KEYWORDS: frozenset[str] = frozenset(
    {
        "analyze",
        "analyse",
        "evaluate",
        "compare",
        "contrast",
        "critique",
        "synthesize",
        "synthesise",
        "hypothesize",
        "hypothesise",
        "reason",
        "infer",
        "deduce",
        "argue",
        "justify",
        "explain why",
        "what causes",
        "implications",
        "consequences",
        "trade-offs",
        "tradeoffs",
        "pros and cons",
        "weigh",
        "strategy",
        "framework",
        "philosophy",
        "ethics",
        "moral",
        "nuance",
        "complex",
        "multifaceted",
        "comprehensive",
        "in-depth",
        "research",
        "literature review",
        "systematic",
        "methodology",
    }
)

_ANALYTICAL_KEYWORDS: frozenset[str] = frozenset(
    {
        "summarize",
        "summarise",
        "describe",
        "explain",
        "overview",
        "breakdown",
        "list",
        "enumerate",
        "outline",
        "define",
        "difference between",
        "how does",
        "what is",
        "why does",
        "when should",
        "steps",
        "process",
        "workflow",
        "procedure",
    }
)

_VERIFICATION_KEYWORDS: frozenset[str] = frozenset(
    {
        "verify",
        "validate",
        "check",
        "confirm",
        "fact-check",
        "fact check",
        "is it true",
        "is this correct",
        "double-check",
        "double check",
        "accurate",
        "accuracy",
    }
)

# Thresholds for length-based heuristic (word count)
_SHORT_QUERY_WORDS: int = 15
_LONG_QUERY_WORDS: int = 60
_RESEARCH_QUERY_WORDS: int = 80


class SmartRouter:
    """Routes queries to the most cost-effective LLM for a given complexity.

    Classification is intentionally lightweight — keyword matching + length —
    so it adds sub-millisecond overhead before the actual LLM call.
    """

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def classify_complexity(self, query: str) -> str:
        """Classify a query into one of the seven complexity tiers.

        Priority (highest wins):
        1. code — detected by code-specific vocabulary
        2. verification — detected by fact-check vocabulary
        3. research — keyword AND long query (>80 words) or "deep dive"
        4. advanced — complex reasoning keywords OR long query (>60 words)
        5. standard — analytical keywords OR medium query (15–60 words)
        6. fast — short queries with moderate complexity signals
        7. nano — default for trivial lookups

        Args:
            query: The raw user query string.

        Returns:
            One of: "nano", "fast", "standard", "advanced", "research",
            "code", "verification".
        """
        normalised = self._normalise(query)
        word_count = len(normalised.split())
        tokens = set(normalised.split())

        # Code check — highest priority.
        if self._matches_keywords(tokens, normalised, _CODE_KEYWORDS):
            return "code"

        # Verification — needs deterministic, low-temperature output.
        if self._matches_keywords(tokens, normalised, _VERIFICATION_KEYWORDS):
            return "verification"

        # Research — deep multi-agent synthesis, long complex queries.
        has_complex = self._matches_keywords(tokens, normalised, _COMPLEX_KEYWORDS)
        if has_complex and word_count > _RESEARCH_QUERY_WORDS:
            return "research"
        if any(phrase in normalised for phrase in ("deep dive", "comprehensive analysis", "literature review")):
            return "research"

        # Advanced — complex reasoning keywords or very long queries.
        if has_complex:
            return "advanced"
        if word_count > _LONG_QUERY_WORDS:
            return "advanced"

        # Standard — structured explanation/summary tasks.
        if self._matches_keywords(tokens, normalised, _ANALYTICAL_KEYWORDS):
            return "standard"
        if word_count > _SHORT_QUERY_WORDS:
            return "standard"

        # Fast — queries with some substance but not complex.
        if word_count > 5:
            return "fast"

        # Nano — trivial lookups, one-word questions.
        return "nano"

    def get_model(self, complexity: str) -> str:
        """Return the litellm model identifier for a complexity tier.

        Args:
            complexity: One of the five tier keys from MODEL_CONFIG.

        Returns:
            The litellm model string (e.g. "gpt-4o-mini").

        Raises:
            KeyError: If complexity is not a recognised tier.
        """
        return MODEL_CONFIG[complexity]["model"]

    def get_max_tokens(self, complexity: str) -> int:
        """Return the max_tokens budget for a complexity tier.

        Args:
            complexity: One of the five tier keys from MODEL_CONFIG.

        Returns:
            Integer max token limit.

        Raises:
            KeyError: If complexity is not a recognised tier.
        """
        return MODEL_CONFIG[complexity]["max_tokens"]

    def get_temperature(self, complexity: str) -> float:
        """Return the sampling temperature for a complexity tier.

        Args:
            complexity: One of the five tier keys from MODEL_CONFIG.

        Returns:
            Float temperature value in [0.0, 1.0].

        Raises:
            KeyError: If complexity is not a recognised tier.
        """
        return MODEL_CONFIG[complexity]["temperature"]

    def get_config(self, complexity: str) -> dict[str, Any]:
        """Return the full configuration dict for a complexity tier.

        Useful when callers need all three values in one lookup.

        Args:
            complexity: One of the five tier keys from MODEL_CONFIG.

        Returns:
            Dict with keys: model, max_tokens, temperature.

        Raises:
            KeyError: If complexity is not a recognised tier.
        """
        return dict(MODEL_CONFIG[complexity])

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _normalise(text: str) -> str:
        """Lowercase and strip punctuation for consistent keyword matching.

        Args:
            text: Raw query string.

        Returns:
            Normalised string suitable for token splitting.
        """
        text = text.lower()
        # Replace punctuation with spaces to keep word boundaries intact.
        text = re.sub(r"[^\w\s]", " ", text)
        # Collapse multiple spaces.
        text = re.sub(r"\s+", " ", text).strip()
        return text

    @staticmethod
    def _matches_keywords(
        tokens: set[str],
        normalised_text: str,
        keywords: frozenset[str],
    ) -> bool:
        """Return True if any keyword appears in the token set or raw text.

        Single-word keywords are matched against the token set (O(1)).
        Multi-word phrases are matched via substring search on the
        normalised text.

        Args:
            tokens: Set of individual words from the normalised query.
            normalised_text: Full normalised query string for phrase matching.
            keywords: Frozenset of keywords / phrases to search for.

        Returns:
            True if at least one keyword/phrase is found.
        """
        for kw in keywords:
            if " " in kw:
                # Multi-word phrase — substring match.
                if kw in normalised_text:
                    return True
            else:
                # Single word — O(1) set lookup.
                if kw in tokens:
                    return True
        return False
