"""
NEXUS Research Pipeline — fan-out / fan-in orchestration engine.

ResearchPipeline drives the full multi-agent research workflow:

  INIT → FAN_OUT (scouts) → ANALYZE → VALIDATE → SYNTHESIZE → DELIVER

Pipeline depth profiles control how many scout agents are spawned and
therefore how much context is gathered before analysis begins.

  quickscan : 1 scout   — fast overview, minimal cost
  research  : 2 scouts  — standard balanced profile
  deepdive  : 4+ scouts — maximum breadth, higher cost
  verify    : 1 scout + 2 validators — claim verification priority
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import aiohttp

from .agents import (
    AgentResult,
    AnalystAgent,
    Finding,
    ScoutAgent,
    Source,
    SynthesizerAgent,
    ValidatorAgent,
)

log = logging.getLogger("red.nexus.pipeline")

# ---------------------------------------------------------------------------
# Report data structures
# ---------------------------------------------------------------------------


@dataclass
class ReportMetadata:
    """Execution statistics for a completed ResearchReport.

    Attributes:
        agents_used: Total number of agent executions.
        sources_scanned: Unique sources aggregated across all agents.
        confidence_score: Overall confidence (weighted average).
        cache_hit: True if the result was served from cache.
        cost_usd: Total estimated LLM token cost.
        duration_seconds: End-to-end wall-clock time.
        processing_mode: Always "PARALLEL" for fan-out pipelines.
    """

    agents_used: int
    sources_scanned: int
    confidence_score: float
    cache_hit: bool
    cost_usd: float
    duration_seconds: float
    processing_mode: str = "PARALLEL"


@dataclass
class ResearchReport:
    """The complete output of a ResearchPipeline execution.

    Attributes:
        query: Original research query string.
        intent: One-sentence description of what was answered.
        key_findings: Top-level findings, ordered by confidence descending.
        deep_analysis: Multi-paragraph analytical narrative.
        validated_facts: Subset of key_findings with confidence >= 0.9.
        sources: All unique sources consulted across all agents.
        recommendations: Actionable next steps or conclusions.
        metadata: Execution statistics.
    """

    query: str
    intent: str
    key_findings: list[Finding]
    deep_analysis: str
    validated_facts: list[Finding]
    sources: list[Source]
    recommendations: list[str]
    metadata: ReportMetadata


# ---------------------------------------------------------------------------
# Depth profile configuration
# ---------------------------------------------------------------------------

# Maps depth name → (num_web_scouts, num_academic_scouts, num_code_scouts)
_DEPTH_SCOUT_PROFILES: dict[str, tuple[int, int, int]] = {
    "quickscan": (1, 0, 0),
    "research": (1, 1, 0),
    "deepdive": (2, 2, 2),
    "verify": (1, 0, 0),
}

# Maps source_type slot → ScoutAgent constructor kwarg value
_SOURCE_TYPES: list[str] = ["web", "academic", "code"]

# Model selection per agent role — ordered from cheapest to best
_DEFAULT_SCOUT_MODEL = "gpt-4o-mini"
_DEFAULT_ANALYST_MODEL = "gpt-4o-mini"
_DEFAULT_VALIDATOR_MODEL = "gpt-4o-mini"
_DEFAULT_SYNTH_MODEL = "gpt-4o-mini"

# Budget abort threshold: stop spawning further agents at this fraction of budget
_BUDGET_ABORT_FRACTION = 0.95

# Maximum parallel agent coroutines in flight at once
_MAX_CONCURRENCY = 10


# ---------------------------------------------------------------------------
# Sub-query generation helper
# ---------------------------------------------------------------------------


def _generate_sub_queries(query: str, source_type: str, index: int) -> str:
    """Derive a focused sub-query for a specific scout slot.

    Each scout receives a slightly different angle on the original query so
    that parallel scouts do not simply duplicate each other's work.

    Args:
        query: Original user query.
        source_type: "web", "academic", or "code".
        index: Zero-based scout index within the same source_type.

    Returns:
        A modified query string biased toward the scout's focus area.
    """
    suffixes: dict[str, list[str]] = {
        "web": [
            "",
            " recent news and developments",
            " expert opinions and analysis",
        ],
        "academic": [
            " research papers and studies",
            " peer-reviewed evidence and data",
        ],
        "code": [
            " implementation examples and libraries",
            " best practices and benchmarks",
        ],
    }
    suffix_list = suffixes.get(source_type, [""])
    suffix = suffix_list[index % len(suffix_list)]
    return f"{query}{suffix}".strip()


# ---------------------------------------------------------------------------
# ResearchPipeline
# ---------------------------------------------------------------------------


class ResearchPipeline:
    """Orchestrates the full multi-agent research workflow.

    The pipeline is stateless between ``execute()`` calls and safe to reuse
    across concurrent requests.  Each ``execute()`` call creates its own
    shared context dict and agent instances.

    Args:
        session: Shared aiohttp ClientSession for all HTTP/LLM calls.
        scout_model: litellm model for ScoutAgent instances.
        analyst_model: litellm model for AnalystAgent.
        validator_model: litellm model for ValidatorAgent.
        synth_model: litellm model for SynthesizerAgent.
    """

    def __init__(
        self,
        session: Optional[aiohttp.ClientSession] = None,
        scout_model: str = _DEFAULT_SCOUT_MODEL,
        analyst_model: str = _DEFAULT_ANALYST_MODEL,
        validator_model: str = _DEFAULT_VALIDATOR_MODEL,
        synth_model: str = _DEFAULT_SYNTH_MODEL,
    ) -> None:
        self._session = session
        self._scout_model = scout_model
        self._analyst_model = analyst_model
        self._validator_model = validator_model
        self._synth_model = synth_model
        self._semaphore = asyncio.Semaphore(_MAX_CONCURRENCY)

    @property
    def session(self) -> aiohttp.ClientSession:
        """Return (creating if necessary) a shared aiohttp ClientSession."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def execute(
        self,
        query: str,
        depth: str = "research",
        budget: float = 0.05,
        cache_lookup: Optional[Any] = None,
    ) -> ResearchReport:
        """Run the complete research pipeline and return a ResearchReport.

        Args:
            query: The research question or claim to investigate.
            depth: One of "quickscan", "research", "deepdive", "verify".
            budget: Maximum USD to spend on LLM tokens across all agents.
            cache_lookup: Optional pre-fetched cache result (ResearchReport).
                          If provided and truthy, it is returned immediately
                          with cache_hit=True.

        Returns:
            A fully populated ResearchReport.
        """
        pipeline_start = time.monotonic()

        # ------------------------------------------------------------------
        # Phase 0: INIT — validate depth, check cache, set up context
        # ------------------------------------------------------------------
        if depth not in _DEPTH_SCOUT_PROFILES:
            log.warning("Unknown depth %r — falling back to 'research'", depth)
            depth = "research"

        if cache_lookup is not None:
            log.info("Cache hit for query: %r", query[:60])
            if isinstance(cache_lookup, ResearchReport):
                # Stamp cache_hit flag
                cache_lookup.metadata.cache_hit = True
                return cache_lookup

        context: dict[str, Any] = {
            "depth": depth,
            "budget": budget,
            "cumulative_cost": 0.0,
            "budget_exhausted": False,
            "scout_results": [],
            "analyst_result": None,
            "validator_result": None,
            "synthesizer_result": None,
            "deep_analysis": "",
            "intent": query,
            "recommendations": [],
            "contradictions": [],
            "single_source_flags": [],
        }

        log.info("Pipeline INIT: query=%r depth=%s budget=$%.4f", query[:60], depth, budget)

        # ------------------------------------------------------------------
        # Phase 1: FAN_OUT — parallel scout agents
        # ------------------------------------------------------------------
        scout_results = await self._phase_fan_out(query, depth, context)
        context["scout_results"] = [r for r in scout_results if isinstance(r, AgentResult)]

        # ------------------------------------------------------------------
        # Phase 2: ANALYZE
        # ------------------------------------------------------------------
        analyst_result = await self._phase_analyze(query, context)
        context["analyst_result"] = analyst_result

        # ------------------------------------------------------------------
        # Phase 3: VALIDATE
        # ------------------------------------------------------------------
        validator_result = await self._phase_validate(query, depth, context)
        context["validator_result"] = validator_result

        # ------------------------------------------------------------------
        # Phase 4: SYNTHESIZE
        # ------------------------------------------------------------------
        synth_result = await self._phase_synthesize(query, context)
        context["synthesizer_result"] = synth_result

        # ------------------------------------------------------------------
        # Phase 5: DELIVER — assemble ResearchReport
        # ------------------------------------------------------------------
        report = self._phase_deliver(query, depth, context, pipeline_start)
        log.info(
            "Pipeline complete: duration=%.2fs cost=$%.5f agents=%d sources=%d",
            report.metadata.duration_seconds,
            report.metadata.cost_usd,
            report.metadata.agents_used,
            report.metadata.sources_scanned,
        )
        return report

    # ------------------------------------------------------------------
    # Private phase implementations
    # ------------------------------------------------------------------

    async def _phase_fan_out(
        self,
        query: str,
        depth: str,
        context: dict[str, Any],
    ) -> list[AgentResult | BaseException]:
        """Spawn N scout agents in parallel with bounded concurrency.

        Args:
            query: Original research query.
            depth: Pipeline depth profile.
            context: Shared pipeline context dict.

        Returns:
            List of AgentResult instances (or BaseException on agent failure).
        """
        web_count, academic_count, code_count = _DEPTH_SCOUT_PROFILES[depth]

        tasks: list[asyncio.Task[AgentResult]] = []

        async def _limited_scout(sub_query: str, source_type: str) -> AgentResult:
            """Run a single scout under the shared semaphore."""
            async with self._semaphore:
                if context.get("budget_exhausted"):
                    log.info("Budget exhausted — skipping scout for %r", sub_query[:40])
                    return AgentResult(
                        agent_name=f"Scout-{source_type.capitalize()}",
                        findings=[],
                        confidence=0.0,
                        sources=[],
                        token_cost=0.0,
                        duration_seconds=0.0,
                    )
                agent = ScoutAgent(
                    source_type=source_type,
                    model=self._scout_model,
                    session=self.session,
                )
                result = await agent.execute(sub_query, context)
                self._accrue_cost(result.token_cost, context)
                return result

        scout_definitions: list[tuple[str, str]] = []
        for i in range(web_count):
            scout_definitions.append(
                (_generate_sub_queries(query, "web", i), "web")
            )
        for i in range(academic_count):
            scout_definitions.append(
                (_generate_sub_queries(query, "academic", i), "academic")
            )
        for i in range(code_count):
            scout_definitions.append(
                (_generate_sub_queries(query, "code", i), "code")
            )

        if not scout_definitions:
            return []

        tasks = [
            asyncio.create_task(_limited_scout(sq, st))
            for sq, st in scout_definitions
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for i, r in enumerate(results):
            if isinstance(r, BaseException):
                log.error("Scout[%d] raised: %s", i, r)

        return list(results)

    async def _phase_analyze(
        self,
        query: str,
        context: dict[str, Any],
    ) -> AgentResult:
        """Run AnalystAgent on all scout results.

        Args:
            query: Original research query.
            context: Shared pipeline context with populated ``scout_results``.

        Returns:
            AgentResult from AnalystAgent.
        """
        if context.get("budget_exhausted"):
            log.info("Budget exhausted — skipping analysis phase")
            return AgentResult(
                agent_name="Analyst",
                findings=[],
                confidence=0.0,
                sources=[],
                token_cost=0.0,
                duration_seconds=0.0,
            )

        async with self._semaphore:
            agent = AnalystAgent(
                model=self._analyst_model,
                session=self.session,
            )
            result = await agent.execute(query, context)
            self._accrue_cost(result.token_cost, context)
            return result

    async def _phase_validate(
        self,
        query: str,
        depth: str,
        context: dict[str, Any],
    ) -> AgentResult:
        """Run validation — single validator normally, two in parallel for verify mode.

        Args:
            query: Original research query.
            depth: Pipeline depth (determines validator count).
            context: Shared pipeline context.

        Returns:
            AgentResult with calibrated confidence scores.
        """
        if context.get("budget_exhausted"):
            log.info("Budget exhausted — skipping validation phase")
            return AgentResult(
                agent_name="Validator",
                findings=[],
                confidence=0.0,
                sources=[],
                token_cost=0.0,
                duration_seconds=0.0,
            )

        if depth == "verify":
            # Two validators in parallel for higher cross-reference quality
            async def _limited_validator(v_query: str) -> AgentResult:
                async with self._semaphore:
                    agent = ValidatorAgent(
                        model=self._validator_model,
                        session=self.session,
                    )
                    r = await agent.execute(v_query, dict(context))
                    self._accrue_cost(r.token_cost, context)
                    return r

            v1_task = asyncio.create_task(_limited_validator(query))
            v2_task = asyncio.create_task(
                _limited_validator(f"{query} — alternative perspective check")
            )
            v1, v2 = await asyncio.gather(v1_task, v2_task, return_exceptions=True)

            if isinstance(v1, BaseException):
                log.error("Validator[0] raised: %s", v1)
                v1 = AgentResult("Validator-1", [], 0.0, [], 0.0, 0.0)
            if isinstance(v2, BaseException):
                log.error("Validator[1] raised: %s", v2)
                v2 = AgentResult("Validator-2", [], 0.0, [], 0.0, 0.0)

            # Merge both validator results by taking the lower of each claim's confidence
            merged_findings = self._merge_validator_findings(v1.findings, v2.findings)
            merged_sources: list[Source] = []
            seen_urls: set[str] = set()
            for src in v1.sources + v2.sources:
                if src.url not in seen_urls:
                    merged_sources.append(src)
                    seen_urls.add(src.url)

            avg_conf = (
                sum(f.confidence for f in merged_findings) / len(merged_findings)
                if merged_findings
                else 0.0
            )
            return AgentResult(
                agent_name="Validator(dual)",
                findings=merged_findings,
                confidence=avg_conf,
                sources=merged_sources,
                token_cost=v1.token_cost + v2.token_cost,
                duration_seconds=max(v1.duration_seconds, v2.duration_seconds),
            )

        # Standard single validator
        async with self._semaphore:
            agent = ValidatorAgent(
                model=self._validator_model,
                session=self.session,
            )
            result = await agent.execute(query, context)
            self._accrue_cost(result.token_cost, context)
            return result

    async def _phase_synthesize(
        self,
        query: str,
        context: dict[str, Any],
    ) -> AgentResult:
        """Run SynthesizerAgent to produce the final report structure.

        Args:
            query: Original research query.
            context: Shared pipeline context with validator result.

        Returns:
            AgentResult carrying deduplicated key findings.
        """
        if context.get("budget_exhausted"):
            log.info("Budget exhausted — returning validator findings as final")
            vr: Optional[AgentResult] = context.get("validator_result")
            return AgentResult(
                agent_name="Synthesizer",
                findings=vr.findings if vr else [],
                confidence=vr.confidence if vr else 0.0,
                sources=vr.sources if vr else [],
                token_cost=0.0,
                duration_seconds=0.0,
            )

        async with self._semaphore:
            agent = SynthesizerAgent(
                model=self._synth_model,
                session=self.session,
            )
            result = await agent.execute(query, context)
            self._accrue_cost(result.token_cost, context)
            return result

    def _phase_deliver(
        self,
        query: str,
        depth: str,
        context: dict[str, Any],
        pipeline_start: float,
    ) -> ResearchReport:
        """Assemble the final ResearchReport from context data.

        Args:
            query: Original research query.
            depth: Pipeline depth used.
            context: Fully populated pipeline context.
            pipeline_start: monotonic timestamp at pipeline start.

        Returns:
            Assembled ResearchReport.
        """
        synth: Optional[AgentResult] = context.get("synthesizer_result")
        validator: Optional[AgentResult] = context.get("validator_result")
        scout_results: list[AgentResult] = context.get("scout_results", [])

        key_findings: list[Finding] = []
        if synth and synth.findings:
            key_findings = sorted(
                synth.findings, key=lambda f: f.confidence, reverse=True
            )
        elif validator and validator.findings:
            key_findings = sorted(
                validator.findings, key=lambda f: f.confidence, reverse=True
            )

        validated_facts = [f for f in key_findings if f.confidence >= 0.9]

        # Collect all unique sources
        all_sources: list[Source] = []
        seen_urls: set[str] = set()
        for result in (
            scout_results
            + ([context.get("analyst_result")] if context.get("analyst_result") else [])
            + ([validator] if validator else [])
            + ([synth] if synth else [])
        ):
            if isinstance(result, AgentResult):
                for src in result.sources:
                    if src.url not in seen_urls:
                        all_sources.append(src)
                        seen_urls.add(src.url)

        # Sort sources by reliability descending
        all_sources.sort(key=lambda s: s.reliability, reverse=True)

        # Agent count: scouts + analyst + validator(s) + synthesizer
        agents_used = (
            len(scout_results)
            + (1 if context.get("analyst_result") else 0)
            + (1 if validator else 0)
            + (1 if synth else 0)
        )

        overall_confidence = (
            sum(f.confidence for f in key_findings) / len(key_findings)
            if key_findings
            else 0.0
        )

        metadata = ReportMetadata(
            agents_used=agents_used,
            sources_scanned=len(all_sources),
            confidence_score=overall_confidence,
            cache_hit=False,
            cost_usd=context.get("cumulative_cost", 0.0),
            duration_seconds=time.monotonic() - pipeline_start,
            processing_mode="PARALLEL",
        )

        return ResearchReport(
            query=query,
            intent=context.get("intent", query),
            key_findings=key_findings,
            deep_analysis=context.get("deep_analysis_final", context.get("deep_analysis", "")),
            validated_facts=validated_facts,
            sources=all_sources,
            recommendations=context.get("recommendations", []),
            metadata=metadata,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _accrue_cost(self, cost: float, context: dict[str, Any]) -> None:
        """Add ``cost`` to cumulative_cost and flag budget exhaustion if needed.

        Args:
            cost: USD cost of the most recent LLM call.
            context: Shared pipeline context to mutate.
        """
        context["cumulative_cost"] = context.get("cumulative_cost", 0.0) + cost
        budget: float = context.get("budget", float("inf"))
        if context["cumulative_cost"] >= budget * _BUDGET_ABORT_FRACTION:
            if not context.get("budget_exhausted"):
                log.warning(
                    "Budget cap reached: $%.5f of $%.5f — aborting further agents",
                    context["cumulative_cost"],
                    budget,
                )
            context["budget_exhausted"] = True

    @staticmethod
    def _merge_validator_findings(
        findings_a: list[Finding],
        findings_b: list[Finding],
    ) -> list[Finding]:
        """Merge two validator finding lists, taking the lower confidence per claim.

        When two independent validators assess the same claim, a conservative
        merge uses the *minimum* confidence to avoid false positives.

        Args:
            findings_a: Findings from first validator.
            findings_b: Findings from second validator.

        Returns:
            Merged list of findings.
        """
        if not findings_b:
            return findings_a
        if not findings_a:
            return findings_b

        merged: list[Finding] = []
        used_b: set[int] = set()

        for fa in findings_a:
            # Find best matching finding in b by content similarity (simple prefix match)
            best_match: Optional[int] = None
            best_overlap = 0
            for ib, fb in enumerate(findings_b):
                if ib in used_b:
                    continue
                # Jaccard over word sets as a lightweight similarity
                words_a = set(fa.content.lower().split())
                words_b = set(fb.content.lower().split())
                if not words_a or not words_b:
                    continue
                overlap = len(words_a & words_b) / len(words_a | words_b)
                if overlap > best_overlap and overlap > 0.35:
                    best_overlap = overlap
                    best_match = ib

            if best_match is not None:
                fb = findings_b[best_match]
                used_b.add(best_match)
                merged.append(
                    Finding(
                        content=fa.content,
                        confidence=min(fa.confidence, fb.confidence),
                        sources=list(set(fa.sources + fb.sources)),
                        category=fa.category,
                    )
                )
            else:
                # No match — keep with a slight penalty for unconfirmed
                merged.append(
                    Finding(
                        content=fa.content,
                        confidence=fa.confidence * 0.85,
                        sources=fa.sources,
                        category=fa.category,
                    )
                )

        # Append any findings from b that were not matched
        for ib, fb in enumerate(findings_b):
            if ib not in used_b:
                merged.append(
                    Finding(
                        content=fb.content,
                        confidence=fb.confidence * 0.85,
                        sources=fb.sources,
                        category=fb.category,
                    )
                )

        merged.sort(key=lambda f: f.confidence, reverse=True)
        return merged
