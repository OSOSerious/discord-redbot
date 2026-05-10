# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

NEXUS-PRIME is a multi-agent AI research orchestrator built as a Red-DiscordBot v3.5+ cog system. It runs a 4-agent pipeline (Scout → Analyst → Validator → Synthesizer) with fan-out/fan-in concurrency, semantic caching, smart LLM routing, and rich Discord embed output.

## Commands

```bash
# Setup
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Tests (57 tests, cache cog only — other cogs need test suites)
pytest                           # runs with --cov, fails at 75% threshold
pytest --no-cov                  # skip coverage check
pytest tests/test_cache.py -v    # run specific test file
pytest -k "test_lru_eviction"    # run single test by name

# Lint + format
ruff check cogs/ tests/          # lint
ruff check --fix cogs/ tests/    # lint with auto-fix
ruff format cogs/ tests/         # format

# Type check
mypy cogs/

# Docker
docker compose up -d             # starts redis + bot
docker compose logs -f bot       # tail bot logs

# Run standalone (requires Red-DiscordBot configured)
nexus-prime                      # uses "nexus-prime" instance name
python launcher.py               # equivalent
```

## Architecture

### Cog System

Four cogs loaded independently by Red-DiscordBot via `setup()` in each `__init__.py`:

```
cogs/
├── nexus_core/     → NexusCore: aiohttp session pool, bounded_gather(),
│                     Prometheus metrics, cost tracking, event loop monitor,
│                     spawn_tracked() for background tasks
│   ├── core.py     → Main cog class, commands: nexus_status, nexus_cost
│   └── config.py   → NexusConfig dataclass, loads from env vars + Red Config
│
├── nexus_research/ → NexusResearch: Discord commands + pipeline orchestration
│   ├── research.py → Hybrid commands: research, quickscan, deepdive, verify, sources
│   ├── pipeline.py → ResearchPipeline: INIT→FAN_OUT→ANALYZE→VALIDATE→SYNTHESIZE→DELIVER
│   ├── agents.py   → BaseAgent + 4 agent classes, web search cascade, trafilatura extraction
│   └── formatter.py→ ReportFormatter, PaginatedView (discord.ui.View with navigation)
│
├── nexus_llm/      → NexusLLM: model routing + resilience
│   ├── llm_cog.py  → Commands: llm_status, model_info
│   ├── router.py   → SmartRouter: 7-tier keyword classifier (nano→research+code+verification)
│   ├── fallback.py → FallbackChain: ordered model retry with error classification
│   └── prompt_cache.py → PromptCacheManager: component-based system prompt assembly,
│                          Anthropic multi-block cache_control support
│
├── nexus_cache/    → NexusCache: two-layer cache with semantic similarity
│   ├── nexus_cache_cog.py → Commands: cache_stats, cache_clear
│   ├── multi_layer.py     → _L1Cache (OrderedDict LRU) + Redis L2
│   └── semantic_cache.py  → fastembed ONNX embeddings + cosine similarity
│
└── nexus_memory/   → (stub — not yet implemented)
```

### Request Flow

1. User sends `!research "topic"` or `/research query:topic` (hybrid command)
2. `research.py` defers the interaction, selects pipeline depth profile
3. `pipeline.py` fans out N `ScoutAgent` instances in parallel via `bounded_gather()`
4. Each scout runs `_web_search()` (Tavily→Serper→DuckDuckGo cascade), then feeds results to LLM
5. `AnalystAgent` synthesizes scout findings → `ValidatorAgent` cross-references → `SynthesizerAgent` builds final report
6. `formatter.py` splits report into paginated Discord embeds with navigation buttons
7. Results cached in L1 (in-process LRU) + L2 (Redis) with semantic similarity keys

### Key Patterns

- **bounded_gather**: `core.py` semaphore-limited `asyncio.gather` preventing unbounded concurrency
- **spawn_tracked**: Background task registry with `add_done_callback(discard)` — prevents orphaned tasks
- **Web search cascade**: `BaseAgent._web_search()` tries Tavily → Serper → DuckDuckGo (no API key needed)
- **Content extraction**: `BaseAgent._extract_content()` uses trafilatura (F1=0.958) with naive HTML fallback
- **LLM calls**: All go through `_llm_complete()` in `agents.py` which wraps litellm in `run_in_executor` to avoid blocking the event loop
- **Cost tracking**: `_estimate_cost()` in `agents.py` + `track_cost()` in `core.py` with per-model USD rates
- **Prompt caching**: `build_anthropic_system_blocks()` emits multi-block system messages with `cache_control: {"type": "ephemeral"}`

### Testing

Tests use stubs instead of real dependencies. `conftest.py` injects fake `redbot`, `discord`, and `prometheus_client` modules into `sys.modules` before collection. Redis is mocked with an in-memory dict. No fakeredis or live services needed.

Only `tests/test_cache.py` exists (57 tests). Other cogs have zero test coverage.

### Environment

Required env vars (see `.env.example`):
- `DISCORD_TOKEN` — bot token
- `REDIS_URL` — defaults to `redis://redis:6379/0`
- At least one of `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`
- Optional: `TAVILY_API_KEY`, `SERPER_API_KEY` for web search (falls back to DuckDuckGo)
- `NEXUS_BUDGET_*` — per-command USD caps (quickscan: $0.01, research: $0.05, deepdive: $0.25)

### Model Routing (router.py)

7 tiers with escalating cost/quality:

| Tier | Model | Use Case |
|------|-------|----------|
| nano | gemini-2.0-flash-lite | trivial lookups |
| fast | gpt-4.1-nano | short queries |
| standard | claude-haiku-4-5 | explanations |
| advanced | claude-sonnet-4-6 | complex reasoning |
| research | claude-opus-4-6 | deep synthesis |
| code | claude-sonnet-4-6 (temp=0.2) | code-specific |
| verification | gpt-4.1-nano (temp=0.0) | fact-checking |

### Config

- `pyproject.toml` — ruff (line-length=100), mypy (strict=true), pytest (asyncio_mode=auto)
- Python >=3.12 required, tested on 3.14
- uvloop used on Linux only (conditional import in `launcher.py`)
