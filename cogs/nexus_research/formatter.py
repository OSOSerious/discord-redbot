"""
NEXUS Report Formatter.

Converts a ResearchReport into Discord-ready text output in three formats:

  full   — Complete structured report with all sections and metadata
  compact — 3-5 bullet summary for quick results
  verify — Confidence-weighted fact-check layout

Discord's message limit is 2 000 characters per message and embed
description limit is 4 096 characters.  All formatters respect these
limits via _truncate_for_discord().
"""

from __future__ import annotations

import math
from typing import Optional

import discord

from .pipeline import ResearchReport


# ---------------------------------------------------------------------------
# Button Pagination View
# ---------------------------------------------------------------------------

class PaginatedView(discord.ui.View):
    """Paginated embed view with Back/Next/Save buttons.

    Args:
        pages: List of discord.Embed pages.
        timeout: Seconds before the view stops accepting interactions.
    """

    def __init__(self, pages: list[discord.Embed], timeout: int = 300) -> None:
        super().__init__(timeout=timeout)
        self.pages = pages
        self.current = 0
        self._update_buttons()

    def _update_buttons(self) -> None:
        self.prev_btn.disabled = self.current == 0
        self.next_btn.disabled = self.current >= len(self.pages) - 1
        self.page_label.label = f"{self.current + 1}/{len(self.pages)}"

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, disabled=True)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.current = max(0, self.current - 1)
        self._update_buttons()
        await interaction.response.edit_message(embed=self.pages[self.current], view=self)

    @discord.ui.button(label="1/1", style=discord.ButtonStyle.secondary, disabled=True)
    async def page_label(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        pass

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.current = min(len(self.pages) - 1, self.current + 1)
        self._update_buttons()
        await interaction.response.edit_message(embed=self.pages[self.current], view=self)

    @discord.ui.button(label="Save", style=discord.ButtonStyle.success, row=1)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        try:
            full_text = "\n\n---\n\n".join(p.description or "" for p in self.pages)
            for i in range(0, len(full_text), 1900):
                await interaction.user.send(full_text[i:i + 1900])
            await interaction.response.send_message("Report sent to your DMs!", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message(
                "Could not DM you. Enable DMs from server members.", ephemeral=True
            )


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DISCORD_HARD_LIMIT = 2000
_EMBED_DESCRIPTION_LIMIT = 4096
_DEFAULT_MAX_LENGTH = 4000  # safe default for embed descriptions

_STARS: dict[int, str] = {
    5: "★★★★★",
    4: "★★★★☆",
    3: "★★★☆☆",
    2: "★★☆☆☆",
    1: "★☆☆☆☆",
    0: "☆☆☆☆☆",
}

_FULL_DIVIDER = "───────────────────────────────────────"
_OUTER_BORDER = "═══════════════════════════════════════"


def _star_rating(reliability: float) -> str:
    """Convert a 0–5 reliability float to a Unicode star string.

    Args:
        reliability: Float in [0.0, 5.0].

    Returns:
        Five-character star string, e.g. "★★★★☆".
    """
    clamped = max(0.0, min(5.0, reliability))
    rounded = int(math.floor(clamped + 0.5))
    return _STARS.get(rounded, "★★★☆☆")


def _confidence_bar(confidence: float, width: int = 10) -> str:
    """Render a mini ASCII progress bar for a confidence value.

    Args:
        confidence: Float in [0.0, 1.0].
        width: Total bar width in characters.

    Returns:
        String like "[████████░░] 80%".
    """
    filled = round(confidence * width)
    bar = "█" * filled + "░" * (width - filled)
    pct = int(confidence * 100)
    return f"[{bar}] {pct}%"


# ---------------------------------------------------------------------------
# ReportFormatter
# ---------------------------------------------------------------------------


class ReportFormatter:
    """Converts ResearchReport objects into formatted Discord message strings.

    All public methods return a str that is safe to send directly as a
    Discord message or embed description.  Content is truncated
    automatically to respect Discord character limits.

    Usage::

        formatter = ReportFormatter()
        text = formatter.format_full(report)
        await ctx.send(text)
    """

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def format_full(self, report: ResearchReport) -> str:
        """Render the complete NEXUS research report.

        Sections included:
          header, query info, key findings, deep analysis,
          validated facts, sources, recommendations, metadata footer.

        Args:
            report: Completed ResearchReport from ResearchPipeline.

        Returns:
            Formatted string, truncated to _DEFAULT_MAX_LENGTH characters.
        """
        sections: list[str] = []

        # Header
        sections.append(
            f"{_OUTER_BORDER}\n"
            "🔬 NEXUS RESEARCH REPORT\n"
            f"{_OUTER_BORDER}"
        )

        # Query info block
        depth = report.metadata.processing_mode
        cost = report.metadata.cost_usd
        agent_names = self._agent_name_list(report)
        sections.append(
            f"📌 **Query:** {report.query}\n"
            f"🎯 **Scope:** {depth} | **Budget:** ${cost:.4f}\n"
            f"⚡ **Agents:** {agent_names}"
        )

        # Key findings
        if report.key_findings:
            findings_lines = [
                f"{_FULL_DIVIDER}\n📊 **KEY FINDINGS**\n{_FULL_DIVIDER}"
            ]
            for i, finding in enumerate(report.key_findings[:8], 1):
                pct = int(finding.confidence * 100)
                cat_tag = f"[{finding.category.upper()}]" if finding.category else ""
                findings_lines.append(
                    f"{i}. {finding.content}\n"
                    f"   Confidence: {pct}% {cat_tag}"
                )
            sections.append("\n".join(findings_lines))

        # Deep analysis
        if report.deep_analysis:
            analysis_text = report.deep_analysis
            sections.append(
                f"{_FULL_DIVIDER}\n🔍 **DEEP ANALYSIS**\n{_FULL_DIVIDER}\n"
                f"{analysis_text}"
            )

        # Validated facts
        if report.validated_facts:
            facts_lines = [
                f"{_FULL_DIVIDER}\n✅ **VALIDATED FACTS** (confidence ≥ 90%)\n{_FULL_DIVIDER}"
            ]
            for fact in report.validated_facts[:6]:
                src_snippet = ""
                if fact.sources:
                    src_snippet = f" — [{fact.sources[0]}]"
                pct = int(fact.confidence * 100)
                facts_lines.append(f"• {fact.content}{src_snippet} `{pct}%`")
            sections.append("\n".join(facts_lines))

        # Sources
        if report.sources:
            sources_lines = [
                f"{_FULL_DIVIDER}\n📎 **SOURCES**\n{_FULL_DIVIDER}"
            ]
            for i, src in enumerate(report.sources[:10], 1):
                stars = _star_rating(src.reliability)
                title_display = src.title[:60] if src.title else src.url[:60]
                sources_lines.append(f"[{i}] {title_display} — {stars}")
            sections.append("\n".join(sources_lines))

        # Recommendations
        if report.recommendations:
            rec_lines = [
                f"{_FULL_DIVIDER}\n🚀 **RECOMMENDATIONS**\n{_FULL_DIVIDER}"
            ]
            for rec in report.recommendations[:5]:
                rec_lines.append(f"→ {rec}")
            sections.append("\n".join(rec_lines))

        # Metadata footer
        meta = report.metadata
        cache_label = "HIT" if meta.cache_hit else "MISS"
        conf_pct = int(meta.confidence_score * 100)
        footer = (
            f"{_FULL_DIVIDER}\n📈 **METADATA**\n{_FULL_DIVIDER}\n"
            f"Agents: {meta.agents_used} | "
            f"Sources: {meta.sources_scanned} | "
            f"Confidence: {conf_pct}%\n"
            f"Cache: {cache_label} | "
            f"Cost: ${meta.cost_usd:.5f} | "
            f"Time: {meta.duration_seconds:.1f}s\n"
            f"{_OUTER_BORDER}"
        )
        sections.append(footer)

        full_text = "\n\n".join(sections)
        return self._truncate_for_discord(full_text, _DEFAULT_MAX_LENGTH)

    def format_compact(self, report: ResearchReport) -> str:
        """Render a compact 3-5 bullet summary.

        Intended for quickscan results or situations where a concise
        answer is preferred over a comprehensive report.

        Args:
            report: Completed ResearchReport from ResearchPipeline.

        Returns:
            Compact formatted string, truncated to 1800 characters.
        """
        lines: list[str] = []

        lines.append("⚡ **NEXUS QUICKSCAN**")
        lines.append(f"📌 *{report.query}*\n")

        top_findings = sorted(
            report.key_findings, key=lambda f: f.confidence, reverse=True
        )[:5]

        if top_findings:
            for i, finding in enumerate(top_findings, 1):
                pct = int(finding.confidence * 100)
                lines.append(f"**{i}.** {finding.content} `{pct}%`")
        else:
            lines.append("No findings available.")

        if report.recommendations:
            lines.append(f"\n**Recommendation:** {report.recommendations[0]}")

        meta = report.metadata
        lines.append(
            f"\n*Agents: {meta.agents_used} | "
            f"Cost: ${meta.cost_usd:.5f} | "
            f"Time: {meta.duration_seconds:.1f}s*"
        )

        return self._truncate_for_discord("\n".join(lines), 1800)

    def format_verify(self, report: ResearchReport) -> str:
        """Render a verification/fact-check report with confidence bars.

        Optimised for the ``verify`` pipeline depth.  Each claim is shown
        with a visual confidence bar and any single-source warnings.

        Args:
            report: Completed ResearchReport from ResearchPipeline.

        Returns:
            Verification formatted string, truncated to _DEFAULT_MAX_LENGTH.
        """
        lines: list[str] = []

        lines.append(
            f"{_OUTER_BORDER}\n"
            "🔍 NEXUS FACT-CHECK REPORT\n"
            f"{_OUTER_BORDER}\n"
        )

        lines.append(f"**Claim under review:** {report.query}\n")
        lines.append(f"**Intent:** {report.intent}\n")

        # Overall verdict
        avg_conf = report.metadata.confidence_score
        if avg_conf >= 0.9:
            verdict = "✅ VERIFIED"
        elif avg_conf >= 0.65:
            verdict = "⚠️ PARTIALLY VERIFIED"
        elif avg_conf >= 0.35:
            verdict = "❓ UNCERTAIN"
        else:
            verdict = "❌ UNVERIFIED / CONTRADICTED"

        overall_bar = _confidence_bar(avg_conf)
        lines.append(f"**Overall Verdict:** {verdict}")
        lines.append(f"**Confidence:** {overall_bar}\n")

        if report.validated_facts:
            lines.append(f"{_FULL_DIVIDER}\n✅ **VERIFIED CLAIMS**\n{_FULL_DIVIDER}")
            for fact in report.validated_facts[:5]:
                bar = _confidence_bar(fact.confidence, 8)
                src_count = len(fact.sources)
                src_note = f"({src_count} source{'s' if src_count != 1 else ''})"
                lines.append(f"• {fact.content}")
                lines.append(f"  {bar} {src_note}\n")

        unverified = [
            f for f in report.key_findings if f.confidence < 0.65
        ]
        if unverified:
            lines.append(f"{_FULL_DIVIDER}\n⚠️ **LOW-CONFIDENCE CLAIMS**\n{_FULL_DIVIDER}")
            for f in unverified[:4]:
                bar = _confidence_bar(f.confidence, 8)
                warning = " ⚠️ Single-source" if len(f.sources) <= 1 else ""
                lines.append(f"• {f.content}")
                lines.append(f"  {bar}{warning}\n")

        if report.sources:
            lines.append(f"{_FULL_DIVIDER}\n📎 **SOURCES CONSULTED**\n{_FULL_DIVIDER}")
            for i, src in enumerate(report.sources[:8], 1):
                stars = _star_rating(src.reliability)
                title_display = src.title[:55] if src.title else src.url[:55]
                lines.append(f"[{i}] {title_display} {stars}")

        meta = report.metadata
        lines.append(
            f"\n{_FULL_DIVIDER}\n"
            f"Agents: {meta.agents_used} | Sources: {meta.sources_scanned} | "
            f"Cost: ${meta.cost_usd:.5f} | Time: {meta.duration_seconds:.1f}s\n"
            f"{_OUTER_BORDER}"
        )

        return self._truncate_for_discord("\n".join(lines), _DEFAULT_MAX_LENGTH)

    def format_sources_only(self, report: ResearchReport) -> str:
        """Render only the sources section with reliability ratings.

        Args:
            report: Completed ResearchReport from ResearchPipeline.

        Returns:
            Formatted source list string.
        """
        if not report.sources:
            return "No sources were identified for this topic."

        lines: list[str] = [
            f"📎 **Sources for:** *{report.query}*\n",
            f"{_FULL_DIVIDER}",
        ]
        for i, src in enumerate(report.sources[:15], 1):
            stars = _star_rating(src.reliability)
            title_display = src.title[:70] if src.title else src.url[:70]
            lines.append(f"**[{i}]** {title_display}")
            lines.append(f"    {stars}  `reliability: {src.reliability:.1f}/5.0`")
            if src.url and src.url != src.title:
                lines.append(f"    <{src.url}>")
            lines.append("")

        meta = report.metadata
        lines.append(
            f"*{meta.sources_scanned} total sources | "
            f"Time: {meta.duration_seconds:.1f}s | "
            f"Cost: ${meta.cost_usd:.5f}*"
        )

        return self._truncate_for_discord("\n".join(lines), _DEFAULT_MAX_LENGTH)

    def format_status(
        self,
        active_tasks: int,
        queue_depth: int,
        cache_hits: int,
        cache_misses: int,
        total_cost_usd: float,
        uptime_seconds: float,
    ) -> str:
        """Render the NEXUS system status panel.

        Args:
            active_tasks: Number of currently executing research tasks.
            queue_depth: Number of tasks waiting to start.
            cache_hits: Cumulative cache hit count.
            cache_misses: Cumulative cache miss count.
            total_cost_usd: Cumulative LLM spend since startup.
            uptime_seconds: Seconds since cog was loaded.

        Returns:
            Formatted status string.
        """
        total_requests = cache_hits + cache_misses
        hit_rate = (cache_hits / total_requests * 100) if total_requests > 0 else 0.0
        uptime_str = self._format_duration(uptime_seconds)

        lines = [
            f"{_OUTER_BORDER}",
            "⚙️ **NEXUS SYSTEM STATUS**",
            f"{_OUTER_BORDER}\n",
            f"🔄 **Active Tasks:** {active_tasks}",
            f"📋 **Queue Depth:** {queue_depth}",
            f"\n**Cache Performance:**",
            f"  Hits: {cache_hits} | Misses: {cache_misses} | Hit Rate: {hit_rate:.1f}%",
            f"\n**Financials:**",
            f"  Total Spend: ${total_cost_usd:.5f}",
            f"\n**Uptime:** {uptime_str}",
            f"\n{_OUTER_BORDER}",
        ]

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _truncate_for_discord(
        self,
        text: str,
        max_length: int = _DEFAULT_MAX_LENGTH,
    ) -> str:
        """Truncate ``text`` to ``max_length`` characters, preserving structure.

        A truncation notice is appended when content is cut so the user
        knows the report was clipped.

        Args:
            text: Input string to potentially truncate.
            max_length: Maximum character count (default 4000).

        Returns:
            The original string if within limit, or truncated with notice.
        """
        if len(text) <= max_length:
            return text

        notice = "\n\n*... [Report truncated — use /nexus_status for full output]*"
        cut_at = max_length - len(notice)
        # Try to cut at a newline boundary
        last_newline = text.rfind("\n", 0, cut_at)
        if last_newline > cut_at - 200:
            cut_at = last_newline

        return text[:cut_at] + notice

    @staticmethod
    def _agent_name_list(report: ResearchReport) -> str:
        """Produce a comma-separated agent name string from metadata.

        Args:
            report: ResearchReport to derive agent count from.

        Returns:
            String like "Scout x3, Analyst, Validator, Synthesizer".
        """
        meta = report.metadata
        n = meta.agents_used
        # Heuristic reconstruction from agent count
        if n <= 1:
            return "Scout"
        elif n == 2:
            return "Scout, Analyst"
        elif n == 3:
            return "Scout, Analyst, Validator"
        elif n == 4:
            return "Scout x2, Analyst, Validator"
        elif n == 5:
            return "Scout x2, Analyst, Validator, Synthesizer"
        else:
            scout_count = max(1, n - 3)
            return f"Scout x{scout_count}, Analyst, Validator, Synthesizer"

    @staticmethod
    def _format_duration(seconds: float) -> str:
        """Format a duration in seconds to a human-readable string.

        Args:
            seconds: Duration in seconds.

        Returns:
            String like "2h 15m 30s".
        """
        s = int(seconds)
        hours, remainder = divmod(s, 3600)
        minutes, secs = divmod(remainder, 60)
        parts: list[str] = []
        if hours:
            parts.append(f"{hours}h")
        if minutes:
            parts.append(f"{minutes}m")
        parts.append(f"{secs}s")
        return " ".join(parts) if parts else "0s"
