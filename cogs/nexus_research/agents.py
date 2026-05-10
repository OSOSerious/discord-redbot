"""
NEXUS Research Agent swarm.

Defines the agent hierarchy used by ResearchPipeline:
  ScoutAgent     — web/academic/code search via LLM tool-use
  AnalystAgent   — extracts patterns and insights from raw scout output
  ValidatorAgent — cross-references claims and assigns confidence scores
  SynthesizerAgent — deduplicates and assembles the final report structure

All agents are async, stateless per-execution, and share an aiohttp
ClientSession injected at construction time.  LLM calls go through
litellm so that the model name can be swapped via config without code
changes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

import aiohttp

log = logging.getLogger("red.nexus.agents")

# ---------------------------------------------------------------------------
# Data transfer objects
# ---------------------------------------------------------------------------


@dataclass
class Source:
    """A single information source returned by an agent.

    Attributes:
        url: Canonical URL of the source.
        title: Human-readable title.
        reliability: Star rating 0.0–5.0 derived from domain heuristics.
    """

    url: str
    title: str
    reliability: float = 3.0

    def __post_init__(self) -> None:
        self.reliability = max(0.0, min(5.0, self.reliability))


@dataclass
class Finding:
    """A single atomic insight extracted by an agent.

    Attributes:
        content: The insight text (one or two sentences).
        confidence: Probability estimate in [0.0, 1.0].
        sources: List of source URLs that support this finding.
        category: Semantic category label, e.g. "fact", "trend", "risk".
    """

    content: str
    confidence: float
    sources: list[str] = field(default_factory=list)
    category: str = "fact"

    def __post_init__(self) -> None:
        self.confidence = max(0.0, min(1.0, self.confidence))


@dataclass
class AgentResult:
    """Structured output returned by every agent after execution.

    Attributes:
        agent_name: Identifies which agent produced this result.
        findings: Ordered list of atomic findings.
        confidence: Aggregate confidence across all findings.
        sources: All unique sources consulted.
        token_cost: Estimated USD cost of LLM tokens consumed.
        duration_seconds: Wall-clock time for the execute() call.
    """

    agent_name: str
    findings: list[Finding]
    confidence: float
    sources: list[Source]
    token_cost: float
    duration_seconds: float

    def __post_init__(self) -> None:
        self.confidence = max(0.0, min(1.0, self.confidence))
        self.token_cost = max(0.0, self.token_cost)
        self.duration_seconds = max(0.0, self.duration_seconds)


# ---------------------------------------------------------------------------
# LLM helper
# ---------------------------------------------------------------------------

# Token cost table (USD per 1 000 tokens, input+output blended estimate).
# Used for budget accounting when litellm cost tracking is unavailable.
_COST_PER_1K: dict[str, float] = {
    "gpt-4.1": 0.002,
    "gpt-4.1-mini": 0.0004,
    "gpt-4.1-nano": 0.0001,
    "claude-haiku-4-5": 0.0008,
    "claude-sonnet-4-6": 0.003,
    "claude-opus-4-6": 0.015,
    "gemini/gemini-2.0-flash": 0.0001,
    "gemini/gemini-2.0-flash-lite": 0.000075,
}
_DEFAULT_COST_PER_1K = 0.002


def _estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Return a USD cost estimate for the given token counts.

    Args:
        model: litellm model identifier.
        prompt_tokens: Number of input tokens.
        completion_tokens: Number of output tokens.

    Returns:
        Estimated cost in USD.
    """
    rate = _COST_PER_1K.get(model, _DEFAULT_COST_PER_1K)
    total_tokens = prompt_tokens + completion_tokens
    return (total_tokens / 1000.0) * rate


async def _llm_complete(
    session: aiohttp.ClientSession,
    model: str,
    messages: list[dict[str, str]],
    temperature: float = 0.3,
    max_tokens: int = 2048,
    response_format: Optional[dict[str, str]] = None,
) -> tuple[str, float]:
    """Call the litellm proxy (or direct API) and return (text, cost_usd).

    This function calls litellm via its REST proxy if available, falling
    back to a direct litellm Python import.  The REST proxy path avoids
    importing litellm in the event loop thread, which can block on first
    import due to module-level network calls.

    Args:
        session: Shared aiohttp session.
        model: litellm model identifier string.
        messages: OpenAI-style chat message list.
        temperature: Sampling temperature.
        max_tokens: Maximum completion tokens.
        response_format: Optional JSON schema constraint.

    Returns:
        A tuple of (completion_text, cost_usd).
    """
    try:
        import litellm  # type: ignore[import-untyped]

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if response_format is not None:
            kwargs["response_format"] = response_format

        loop = asyncio.get_event_loop()
        response = await loop.run_in_executor(
            None,
            lambda: litellm.completion(**kwargs),
        )
        text: str = response.choices[0].message.content or ""
        usage = getattr(response, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", 500) if usage else 500
        completion_tokens = getattr(usage, "completion_tokens", 200) if usage else 200

        # litellm >= 1.x exposes cost on the response object
        cost: float
        try:
            cost = float(litellm.completion_cost(completion_response=response))
        except Exception:
            cost = _estimate_cost(model, prompt_tokens, completion_tokens)

        return text, cost

    except ImportError:
        log.warning("litellm not installed — returning stub response")
        stub_text = json.dumps(
            {
                "findings": [
                    {
                        "content": f"[stub] No LLM available for query via {model}",
                        "confidence": 0.0,
                        "sources": [],
                        "category": "error",
                    }
                ],
                "sources": [],
                "summary": "litellm not installed",
            }
        )
        return stub_text, 0.0


def _parse_json_block(text: str) -> Any:
    """Extract and parse the first JSON object or array in ``text``.

    Args:
        text: Raw LLM output that may contain prose before/after JSON.

    Returns:
        Parsed Python object.

    Raises:
        ValueError: If no valid JSON block is found.
    """
    # Strip markdown fences
    cleaned = re.sub(r"```(?:json)?\s*", "", text).strip()
    cleaned = cleaned.replace("```", "").strip()

    # Try direct parse
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # Find first { or [ and balance braces
    for start_char, end_char in (("{", "}"), ("[", "]")):
        start = cleaned.find(start_char)
        if start == -1:
            continue
        depth = 0
        for i, ch in enumerate(cleaned[start:], start):
            if ch == start_char:
                depth += 1
            elif ch == end_char:
                depth -= 1
            if depth == 0:
                try:
                    return json.loads(cleaned[start : i + 1])
                except json.JSONDecodeError:
                    break

    raise ValueError(f"No parseable JSON found in LLM output: {text[:200]!r}")


# ---------------------------------------------------------------------------
# Domain reliability heuristics
# ---------------------------------------------------------------------------

_HIGH_RELIABILITY_DOMAINS: frozenset[str] = frozenset(
    {
        "arxiv.org",
        "nature.com",
        "science.org",
        "pubmed.ncbi.nlm.nih.gov",
        "scholar.google.com",
        "github.com",
        "docs.python.org",
        "developer.mozilla.org",
        "stackoverflow.com",
        "wikipedia.org",
        "nytimes.com",
        "reuters.com",
        "bbc.com",
        "theguardian.com",
    }
)

_LOW_RELIABILITY_DOMAINS: frozenset[str] = frozenset(
    {
        "reddit.com",
        "twitter.com",
        "x.com",
        "quora.com",
        "yahoo.com",
        "buzzfeed.com",
    }
)


def _domain_reliability(url: str) -> float:
    """Estimate source reliability from the URL domain.

    Args:
        url: Full URL string.

    Returns:
        Reliability score in [0.0, 5.0].
    """
    try:
        from urllib.parse import urlparse

        domain = urlparse(url).netloc.lower().lstrip("www.")
    except Exception:
        return 2.5

    for high in _HIGH_RELIABILITY_DOMAINS:
        if domain == high or domain.endswith("." + high):
            return 4.5

    for low in _LOW_RELIABILITY_DOMAINS:
        if domain == low or domain.endswith("." + low):
            return 1.5

    return 3.0


# ---------------------------------------------------------------------------
# Abstract base
# ---------------------------------------------------------------------------


class BaseAgent(ABC):
    """Abstract base class for all NEXUS research agents.

    Subclasses implement ``execute()`` and may override ``_build_prompt()``
    to customise the system/user message pair sent to the LLM.

    Attributes:
        name: Human-readable agent name used in reports.
        role: Short role descriptor ("scout", "analyst", etc.).
        model: litellm model identifier used for LLM calls.
        session: Shared aiohttp session for HTTP requests.
    """

    def __init__(
        self,
        name: str,
        role: str,
        model: str,
        session: aiohttp.ClientSession,
    ) -> None:
        self.name = name
        self.role = role
        self.model = model
        self.session = session

    @abstractmethod
    async def execute(self, query: str, context: dict[str, Any]) -> AgentResult:
        """Run the agent and return structured findings.

        Args:
            query: The research question or input data for this agent.
            context: Shared pipeline context (previous agent results, config, etc.).

        Returns:
            AgentResult populated with findings, sources, cost, and duration.
        """

    # ------------------------------------------------------------------
    # Web search cascade: Tavily → Serper → DuckDuckGo
    # ------------------------------------------------------------------

    async def _web_search(self, query: str, max_results: int = 5) -> list[dict[str, str]]:
        """Search the web using a cascading fallback chain.

        Tries APIs in order: Tavily → Serper → DuckDuckGo (no key needed).
        Returns a list of dicts with keys: title, url, snippet.
        """
        import os

        # Tavily
        tavily_key = os.environ.get("TAVILY_API_KEY", "")
        if tavily_key:
            try:
                return await self._search_tavily(query, tavily_key, max_results)
            except Exception as exc:
                log.warning("Tavily search failed, falling back: %s", exc)

        # Serper
        serper_key = os.environ.get("SERPER_API_KEY", "")
        if serper_key:
            try:
                return await self._search_serper(query, serper_key, max_results)
            except Exception as exc:
                log.warning("Serper search failed, falling back: %s", exc)

        # DuckDuckGo (no API key required)
        try:
            return await self._search_duckduckgo(query, max_results)
        except Exception as exc:
            log.warning("DuckDuckGo search failed: %s", exc)

        return []

    async def _search_tavily(
        self, query: str, api_key: str, max_results: int
    ) -> list[dict[str, str]]:
        """Search via Tavily API."""
        async with self.session.post(
            "https://api.tavily.com/search",
            json={
                "api_key": api_key,
                "query": query,
                "max_results": max_results,
                "include_raw_content": False,
            },
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()
            return [
                {
                    "title": r.get("title", ""),
                    "url": r.get("url", ""),
                    "snippet": r.get("content", "")[:500],
                }
                for r in data.get("results", [])
            ]

    async def _search_serper(
        self, query: str, api_key: str, max_results: int
    ) -> list[dict[str, str]]:
        """Search via Serper.dev API."""
        async with self.session.post(
            "https://google.serper.dev/search",
            json={"q": query, "num": max_results},
            headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()
            return [
                {
                    "title": r.get("title", ""),
                    "url": r.get("link", ""),
                    "snippet": r.get("snippet", "")[:500],
                }
                for r in data.get("organic", [])
            ]

    async def _search_duckduckgo(
        self, query: str, max_results: int
    ) -> list[dict[str, str]]:
        """Search via duckduckgo-search library (no API key)."""
        loop = asyncio.get_event_loop()

        def _sync_search() -> list[dict[str, str]]:
            try:
                from duckduckgo_search import DDGS
            except ImportError:
                return []
            with DDGS() as ddgs:
                results = list(ddgs.text(query, max_results=max_results))
            return [
                {
                    "title": r.get("title", ""),
                    "url": r.get("href", ""),
                    "snippet": r.get("body", "")[:500],
                }
                for r in results
            ]

        return await loop.run_in_executor(None, _sync_search)

    # ------------------------------------------------------------------
    # Content extraction with trafilatura fallback
    # ------------------------------------------------------------------

    async def _extract_content(self, url: str, max_chars: int = 5000) -> str:
        """Fetch a URL and extract clean text content.

        Uses trafilatura for high-quality extraction (F1=0.958).
        Falls back to raw HTML truncation if trafilatura is unavailable.
        """
        try:
            async with self.session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=10),
                headers={"User-Agent": "NEXUS-PRIME/0.1.0 (research bot)"},
            ) as resp:
                if resp.status != 200:
                    return ""
                html = await resp.text(encoding="utf-8", errors="replace")
        except Exception as exc:
            log.debug("Failed to fetch %s: %s", url, exc)
            return ""

        loop = asyncio.get_event_loop()

        def _extract(raw_html: str) -> str:
            try:
                import trafilatura
                text = trafilatura.extract(
                    raw_html,
                    include_comments=False,
                    include_tables=True,
                    no_fallback=False,
                )
                return (text or "")[:max_chars]
            except ImportError:
                # Fallback: strip tags naively
                import re as _re
                clean = _re.sub(r"<[^>]+>", " ", raw_html)
                clean = _re.sub(r"\s+", " ", clean).strip()
                return clean[:max_chars]

        return await loop.run_in_executor(None, _extract, html)


# ---------------------------------------------------------------------------
# ScoutAgent
# ---------------------------------------------------------------------------

_SCOUT_SYSTEM = """\
You are a NEXUS Scout Agent. Your job is to find factual, up-to-date information
on the given topic using your knowledge and reasoning.

Respond ONLY with valid JSON in this exact schema:
{
  "findings": [
    {
      "content": "<one concise insight>",
      "confidence": <0.0-1.0>,
      "sources": ["<url>"],
      "category": "<fact|trend|risk|data|code>"
    }
  ],
  "sources": [
    {"url": "<url>", "title": "<title>"}
  ]
}

Rules:
- Include 3-8 findings depending on topic richness.
- Confidence reflects how well-established the fact is (0.9+ = near-certain).
- Use real, plausible URLs when you can cite them; omit if unsure.
- source_type hint: {source_type}
"""

_SCOUT_USER = """\
Research topic: {query}

Provide comprehensive findings covering key facts, recent developments,
and any notable risks or caveats.
"""


class ScoutAgent(BaseAgent):
    """Performs broad information gathering on a query.

    A ScoutAgent is spawned multiple times in parallel during FAN_OUT
    with slightly varied sub-queries to maximise coverage.

    Args:
        source_type: One of "web", "academic", "code" — biases the prompt.
        model: litellm model identifier.
        session: Shared aiohttp session.
    """

    def __init__(
        self,
        source_type: str = "web",
        model: str = "gpt-4o-mini",
        session: Optional[aiohttp.ClientSession] = None,
    ) -> None:
        super().__init__(
            name=f"Scout-{source_type.capitalize()}",
            role="scout",
            model=model,
            session=session or aiohttp.ClientSession(),
        )
        self.source_type = source_type

    async def execute(self, query: str, context: dict[str, Any]) -> AgentResult:
        """Search for information on ``query`` and return raw findings.

        Performs live web search first, then feeds results to the LLM
        for structured extraction and analysis.

        Args:
            query: The research question.
            context: Pipeline context; unused by ScoutAgent directly.

        Returns:
            AgentResult with raw findings and source URLs.
        """
        started = time.monotonic()

        # Live web search — feed real results to the LLM
        web_results = await self._web_search(query, max_results=5)
        web_context = ""
        if web_results:
            snippets = []
            for i, r in enumerate(web_results, 1):
                snippets.append(
                    f"[{i}] {r['title']}\n    URL: {r['url']}\n    {r['snippet']}"
                )
            web_context = (
                "\n\nLive web search results to incorporate:\n"
                + "\n\n".join(snippets)
            )

        system_msg = _SCOUT_SYSTEM.format(source_type=self.source_type)
        user_msg = _SCOUT_USER.format(query=query) + web_context

        messages = [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": user_msg},
        ]

        try:
            raw_text, cost = await _llm_complete(
                session=self.session,
                model=self.model,
                messages=messages,
                temperature=0.4,
                max_tokens=2048,
            )
            data = _parse_json_block(raw_text)
        except Exception as exc:
            log.error("ScoutAgent(%s) LLM call failed: %s", self.source_type, exc)
            duration = time.monotonic() - started
            return AgentResult(
                agent_name=self.name,
                findings=[
                    Finding(
                        content=f"Scout failed: {exc}",
                        confidence=0.0,
                        sources=[],
                        category="error",
                    )
                ],
                confidence=0.0,
                sources=[],
                token_cost=0.0,
                duration_seconds=duration,
            )

        findings: list[Finding] = []
        for raw_f in data.get("findings", []):
            findings.append(
                Finding(
                    content=str(raw_f.get("content", "")),
                    confidence=float(raw_f.get("confidence", 0.5)),
                    sources=list(raw_f.get("sources", [])),
                    category=str(raw_f.get("category", "fact")),
                )
            )

        sources: list[Source] = []
        for raw_s in data.get("sources", []):
            url = str(raw_s.get("url", ""))
            title = str(raw_s.get("title", url))
            sources.append(
                Source(url=url, title=title, reliability=_domain_reliability(url))
            )

        avg_conf = (
            sum(f.confidence for f in findings) / len(findings) if findings else 0.0
        )
        duration = time.monotonic() - started

        return AgentResult(
            agent_name=self.name,
            findings=findings,
            confidence=avg_conf,
            sources=sources,
            token_cost=cost,
            duration_seconds=duration,
        )


# ---------------------------------------------------------------------------
# AnalystAgent
# ---------------------------------------------------------------------------

_ANALYST_SYSTEM = """\
You are a NEXUS Analyst Agent. You receive raw findings from one or more
Scout Agents and your job is to:

1. Extract the most significant patterns and insights.
2. Identify relationships between findings.
3. Flag any gaps or areas needing deeper investigation.

Respond ONLY with valid JSON in this exact schema:
{
  "findings": [
    {
      "content": "<synthesised insight>",
      "confidence": <0.0-1.0>,
      "sources": ["<url>"],
      "category": "<insight|pattern|gap|risk|opportunity>"
    }
  ],
  "deep_analysis": "<3-6 paragraph analytical narrative>",
  "gaps": ["<gap description>"]
}
"""

_ANALYST_USER = """\
Original research query: {query}

Raw findings from Scout Agents:
{scout_findings}

Analyse these findings and extract higher-level insights.
"""


class AnalystAgent(BaseAgent):
    """Processes raw scout output into higher-level insights.

    Args:
        model: litellm model identifier.
        session: Shared aiohttp session.
    """

    def __init__(
        self,
        model: str = "gpt-4o-mini",
        session: Optional[aiohttp.ClientSession] = None,
    ) -> None:
        super().__init__(
            name="Analyst",
            role="analyst",
            model=model,
            session=session or aiohttp.ClientSession(),
        )

    async def execute(self, query: str, context: dict[str, Any]) -> AgentResult:
        """Analyse scout results collected in ``context["scout_results"]``.

        Args:
            query: The original research question.
            context: Must contain ``scout_results: list[AgentResult]``.

        Returns:
            AgentResult with synthesised insights and a narrative analysis.
        """
        started = time.monotonic()

        scout_results: list[AgentResult] = context.get("scout_results", [])

        # Serialise findings for the prompt
        finding_blocks: list[str] = []
        for result in scout_results:
            for i, f in enumerate(result.findings, 1):
                block = (
                    f"[{result.agent_name} #{i}]\n"
                    f"  Content: {f.content}\n"
                    f"  Confidence: {f.confidence:.2f}\n"
                    f"  Category: {f.category}\n"
                    f"  Sources: {', '.join(f.sources) or 'none'}"
                )
                finding_blocks.append(block)

        scout_findings_text = "\n\n".join(finding_blocks) or "No scout findings available."

        messages = [
            {"role": "system", "content": _ANALYST_SYSTEM},
            {
                "role": "user",
                "content": _ANALYST_USER.format(
                    query=query,
                    scout_findings=scout_findings_text,
                ),
            },
        ]

        try:
            raw_text, cost = await _llm_complete(
                session=self.session,
                model=self.model,
                messages=messages,
                temperature=0.3,
                max_tokens=3000,
            )
            data = _parse_json_block(raw_text)
        except Exception as exc:
            log.error("AnalystAgent LLM call failed: %s", exc)
            duration = time.monotonic() - started
            return AgentResult(
                agent_name=self.name,
                findings=[
                    Finding(
                        content=f"Analysis failed: {exc}",
                        confidence=0.0,
                        sources=[],
                        category="error",
                    )
                ],
                confidence=0.0,
                sources=[],
                token_cost=0.0,
                duration_seconds=duration,
            )

        findings: list[Finding] = []
        for raw_f in data.get("findings", []):
            findings.append(
                Finding(
                    content=str(raw_f.get("content", "")),
                    confidence=float(raw_f.get("confidence", 0.6)),
                    sources=list(raw_f.get("sources", [])),
                    category=str(raw_f.get("category", "insight")),
                )
            )

        # Store narrative in context for downstream agents
        context["deep_analysis"] = data.get("deep_analysis", "")
        context["analysis_gaps"] = data.get("gaps", [])

        # Collect all sources from scout inputs
        all_sources: list[Source] = []
        seen_urls: set[str] = set()
        for r in scout_results:
            for src in r.sources:
                if src.url not in seen_urls:
                    all_sources.append(src)
                    seen_urls.add(src.url)

        avg_conf = (
            sum(f.confidence for f in findings) / len(findings) if findings else 0.0
        )
        duration = time.monotonic() - started

        return AgentResult(
            agent_name=self.name,
            findings=findings,
            confidence=avg_conf,
            sources=all_sources,
            token_cost=cost,
            duration_seconds=duration,
        )


# ---------------------------------------------------------------------------
# ValidatorAgent
# ---------------------------------------------------------------------------

_VALIDATOR_SYSTEM = """\
You are a NEXUS Validator Agent. Your job is critical: verify claims by
cross-referencing multiple sources, detect contradictions, and assign
calibrated confidence scores.

For each claim provided:
- HIGH confidence (0.9-1.0): Supported by 3+ independent reputable sources, no contradictions.
- MEDIUM confidence (0.6-0.89): Supported by 1-2 sources OR minor caveats exist.
- LOW confidence (0.3-0.59): Single source only, speculative, or conflicting information.
- UNVERIFIED (0.0-0.29): No supporting sources, contradicted, or highly suspect.

Respond ONLY with valid JSON in this exact schema:
{
  "validated_findings": [
    {
      "content": "<original claim, possibly refined>",
      "confidence": <0.0-1.0>,
      "sources": ["<url>"],
      "category": "<fact|claim|speculation|contradiction>",
      "validation_note": "<why this score was assigned>"
    }
  ],
  "contradictions": [
    {"claim_a": "...", "claim_b": "...", "resolution": "..."}
  ],
  "single_source_flags": ["<claim content that has only one source>"]
}
"""

_VALIDATOR_USER = """\
Original query: {query}

Claims and findings to validate:
{findings_text}

Cross-reference these claims. Flag contradictions and single-source claims.
Assign calibrated confidence scores.
"""


class ValidatorAgent(BaseAgent):
    """Cross-checks findings and assigns calibrated confidence scores.

    Args:
        model: litellm model identifier (prefer a reasoning-capable model).
        session: Shared aiohttp session.
    """

    def __init__(
        self,
        model: str = "gpt-4o-mini",
        session: Optional[aiohttp.ClientSession] = None,
    ) -> None:
        super().__init__(
            name="Validator",
            role="validator",
            model=model,
            session=session or aiohttp.ClientSession(),
        )

    async def execute(self, query: str, context: dict[str, Any]) -> AgentResult:
        """Validate findings from ``context["analyst_result"]`` and scout results.

        Args:
            query: Original research question.
            context: Must contain ``analyst_result: AgentResult`` and
                     ``scout_results: list[AgentResult]``.

        Returns:
            AgentResult where findings have calibrated confidence scores.
        """
        started = time.monotonic()

        all_findings: list[Finding] = []
        for key in ("analyst_result", "scout_results"):
            val = context.get(key)
            if isinstance(val, AgentResult):
                all_findings.extend(val.findings)
            elif isinstance(val, list):
                for r in val:
                    if isinstance(r, AgentResult):
                        all_findings.extend(r.findings)

        # Deduplicate by content before sending to LLM
        seen_content: set[str] = set()
        unique_findings: list[Finding] = []
        for f in all_findings:
            key_text = f.content[:80].lower()
            if key_text not in seen_content:
                unique_findings.append(f)
                seen_content.add(key_text)

        findings_text = "\n\n".join(
            f"Claim #{i}: {f.content}\n"
            f"  Initial confidence: {f.confidence:.2f}\n"
            f"  Sources: {', '.join(f.sources) or 'none'}\n"
            f"  Category: {f.category}"
            for i, f in enumerate(unique_findings, 1)
        ) or "No findings to validate."

        messages = [
            {"role": "system", "content": _VALIDATOR_SYSTEM},
            {
                "role": "user",
                "content": _VALIDATOR_USER.format(
                    query=query,
                    findings_text=findings_text,
                ),
            },
        ]

        try:
            raw_text, cost = await _llm_complete(
                session=self.session,
                model=self.model,
                messages=messages,
                temperature=0.2,
                max_tokens=3000,
            )
            data = _parse_json_block(raw_text)
        except Exception as exc:
            log.error("ValidatorAgent LLM call failed: %s", exc)
            duration = time.monotonic() - started
            # Fall back: return original findings with a confidence penalty
            fallback = [
                Finding(
                    content=f.content,
                    confidence=f.confidence * 0.7,
                    sources=f.sources,
                    category=f.category,
                )
                for f in unique_findings
            ]
            return AgentResult(
                agent_name=self.name,
                findings=fallback,
                confidence=0.5,
                sources=[],
                token_cost=0.0,
                duration_seconds=time.monotonic() - started,
            )

        validated: list[Finding] = []
        for raw_f in data.get("validated_findings", []):
            validated.append(
                Finding(
                    content=str(raw_f.get("content", "")),
                    confidence=float(raw_f.get("confidence", 0.5)),
                    sources=list(raw_f.get("sources", [])),
                    category=str(raw_f.get("category", "fact")),
                )
            )

        # Store contradiction info in context
        context["contradictions"] = data.get("contradictions", [])
        context["single_source_flags"] = data.get("single_source_flags", [])

        # Aggregate sources
        all_sources: list[Source] = []
        seen_urls: set[str] = set()
        for key in ("analyst_result", "scout_results"):
            val = context.get(key)
            result_list: list[AgentResult] = (
                [val] if isinstance(val, AgentResult) else (val if isinstance(val, list) else [])
            )
            for r in result_list:
                if isinstance(r, AgentResult):
                    for src in r.sources:
                        if src.url not in seen_urls:
                            all_sources.append(src)
                            seen_urls.add(src.url)

        avg_conf = (
            sum(f.confidence for f in validated) / len(validated)
            if validated
            else 0.0
        )
        duration = time.monotonic() - started

        return AgentResult(
            agent_name=self.name,
            findings=validated,
            confidence=avg_conf,
            sources=all_sources,
            token_cost=cost,
            duration_seconds=duration,
        )


# ---------------------------------------------------------------------------
# SynthesizerAgent
# ---------------------------------------------------------------------------

_SYNTH_SYSTEM = """\
You are a NEXUS Synthesizer Agent. You receive validated findings from all
prior agents and produce a final, publication-quality research report.

Your responsibilities:
1. Deduplicate overlapping information.
2. Build a coherent, well-structured narrative.
3. Ensure all claims are backed by cited sources.
4. Generate actionable recommendations.
5. Provide a concise intent/scope statement.

Respond ONLY with valid JSON in this exact schema:
{
  "intent": "<one sentence describing what the research answered>",
  "key_findings": [
    {
      "content": "<concise key finding>",
      "confidence": <0.0-1.0>,
      "sources": ["<url>"],
      "category": "<fact|insight|trend|risk|opportunity>"
    }
  ],
  "deep_analysis": "<comprehensive analytical narrative, 4-8 paragraphs>",
  "recommendations": ["<actionable recommendation>"],
  "deduplication_note": "<brief note on any merges performed>"
}
"""

_SYNTH_USER = """\
Original research query: {query}

Validated findings:
{validated_text}

Analytical narrative from Analyst:
{deep_analysis}

Produce the final synthesised report. Prioritise high-confidence findings.
Include 3-7 key findings and 3-5 recommendations.
"""


class SynthesizerAgent(BaseAgent):
    """Builds the final research report from all upstream agent output.

    Args:
        model: litellm model identifier (prefer a high-quality model).
        session: Shared aiohttp session.
    """

    def __init__(
        self,
        model: str = "gpt-4o-mini",
        session: Optional[aiohttp.ClientSession] = None,
    ) -> None:
        super().__init__(
            name="Synthesizer",
            role="synthesizer",
            model=model,
            session=session or aiohttp.ClientSession(),
        )

    async def execute(self, query: str, context: dict[str, Any]) -> AgentResult:
        """Synthesise all agent output into a final report structure.

        Args:
            query: Original research question.
            context: Must contain ``validator_result: AgentResult`` and
                     optionally ``deep_analysis: str``.

        Returns:
            AgentResult carrying deduplicated, coherent final findings and
            a ``recommendations`` key injected into ``context``.
        """
        started = time.monotonic()

        validator_result: Optional[AgentResult] = context.get("validator_result")
        deep_analysis: str = context.get("deep_analysis", "")

        validated_findings: list[Finding] = (
            validator_result.findings if validator_result else []
        )

        validated_text = "\n\n".join(
            f"Finding #{i} (conf={f.confidence:.2f}, cat={f.category}):\n  {f.content}\n"
            f"  Sources: {', '.join(f.sources) or 'none'}"
            for i, f in enumerate(validated_findings, 1)
        ) or "No validated findings."

        messages = [
            {"role": "system", "content": _SYNTH_SYSTEM},
            {
                "role": "user",
                "content": _SYNTH_USER.format(
                    query=query,
                    validated_text=validated_text,
                    deep_analysis=deep_analysis or "Not available.",
                ),
            },
        ]

        try:
            raw_text, cost = await _llm_complete(
                session=self.session,
                model=self.model,
                messages=messages,
                temperature=0.3,
                max_tokens=4000,
            )
            data = _parse_json_block(raw_text)
        except Exception as exc:
            log.error("SynthesizerAgent LLM call failed: %s", exc)
            duration = time.monotonic() - started
            # Return the validated findings as-is with error note
            context["intent"] = "Synthesis failed — returning validated findings."
            context["recommendations"] = ["Review raw findings manually."]
            context["deep_analysis_final"] = deep_analysis
            return AgentResult(
                agent_name=self.name,
                findings=validated_findings,
                confidence=validator_result.confidence if validator_result else 0.0,
                sources=validator_result.sources if validator_result else [],
                token_cost=0.0,
                duration_seconds=time.monotonic() - started,
            )

        key_findings: list[Finding] = []
        for raw_f in data.get("key_findings", []):
            key_findings.append(
                Finding(
                    content=str(raw_f.get("content", "")),
                    confidence=float(raw_f.get("confidence", 0.7)),
                    sources=list(raw_f.get("sources", [])),
                    category=str(raw_f.get("category", "fact")),
                )
            )

        # Inject synthesised data into shared context for ResearchReport assembly
        context["intent"] = data.get("intent", query)
        context["recommendations"] = data.get("recommendations", [])
        context["deep_analysis_final"] = data.get(
            "deep_analysis", deep_analysis
        )

        # Merge sources from all agents
        all_sources: list[Source] = []
        seen_urls: set[str] = set()
        for key in ("scout_results", "analyst_result", "validator_result"):
            val = context.get(key)
            result_list: list[AgentResult] = (
                [val] if isinstance(val, AgentResult) else (val if isinstance(val, list) else [])
            )
            for r in result_list:
                if isinstance(r, AgentResult):
                    for src in r.sources:
                        if src.url not in seen_urls:
                            all_sources.append(src)
                            seen_urls.add(src.url)

        avg_conf = (
            sum(f.confidence for f in key_findings) / len(key_findings)
            if key_findings
            else 0.0
        )
        duration = time.monotonic() - started

        return AgentResult(
            agent_name=self.name,
            findings=key_findings,
            confidence=avg_conf,
            sources=all_sources,
            token_cost=cost,
            duration_seconds=duration,
        )
