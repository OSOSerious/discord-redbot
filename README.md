# NEXUS-PRIME

A multi-agent AI research orchestrator built as a [Red-DiscordBot](https://github.com/Cog-Creators/Red-DiscordBot) v3.5+ cog system. NEXUS-PRIME runs a 4-stage pipeline (Scout → Analyst → Validator → Synthesizer) with fan-out/fan-in concurrency, semantic caching, smart LLM routing, and rich Discord embed output.

## Purpose

Turn a Discord chat command into a budgeted, cached, source-cited research report. A user runs `/research "topic"` and the bot fans out parallel `ScoutAgent` web searches, hands the results to an `AnalystAgent`, cross-references with a `ValidatorAgent`, and synthesizes a paginated report — all under a per-command USD budget cap and with two-layer caching so identical (or semantically similar) queries return instantly.

## Setup

### Prerequisites

- Python ≥ 3.12 (tested on 3.14)
- Redis 7 (or Docker)
- A Discord bot token ([create one](https://discord.com/developers/applications))
- At least one of: `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`

### Local install

```bash
git clone <repo> nexus-bot
cd nexus-bot

python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env
$EDITOR .env            # fill in DISCORD_TOKEN + at least one LLM key
```

### Docker (recommended)

```bash
cp .env.example .env
$EDITOR .env
docker compose up -d
docker compose logs -f bot
```

This brings up Redis 7 and the bot together on a private bridge network. Redis is bound to `127.0.0.1:6379` (loopback only); Prometheus metrics are exposed on `127.0.0.1:9090`.

## Usage

### Discord commands

All commands work as both prefix (`!`) and slash (`/`) hybrids.

| Command | Description | Default budget |
|---|---|---|
| `quickscan <topic>` | Single-pass shallow scan, 1–2 scouts | $0.01 |
| `research <topic>` | Standard 5-scout pipeline with full validation | $0.05 |
| `deepdive <topic>` | 10-scout deep synthesis with citations | $0.25 |
| `verify <claim>` | Fact-check a specific claim | $0.02 |
| `sources` | Show sources from the most recent report |  |
| `nexus_status` | Bot health, cost spent, cache hit rate, redacted config |  |
| `nexus_cost` | Per-model cost breakdown |  |
| `cache_stats` / `cache_clear` | L1+L2 cache inspection / flush |  |
| `llm_status` / `model_info` | Current router state + per-tier model |  |

Budgets are enforced as hard caps **before** the LLM call; exceeding the per-command or `NEXUS_BUDGET_MONTHLY_CAP` returns an error to the user.

### Local development

```bash
# run as a configured Red instance (set REDBOT_INSTANCE_NAME=nexus-prime)
nexus-prime
# or, equivalent:
python launcher.py
```

### Quality gates

```bash
pytest                           # tests with coverage; fails under 75%
pytest --no-cov                  # quick run
pytest tests/test_cache.py -v    # specific module
ruff check cogs/ tests/          # lint
ruff check --fix cogs/ tests/    # auto-fix
ruff format cogs/ tests/         # format
mypy cogs/                       # strict type check
```

## Architecture

### Cog layout

```
cogs/
├── nexus_core/      → aiohttp pool, bounded_gather, Prometheus metrics,
│                       cost tracking, spawn_tracked() background tasks
├── nexus_research/  → Discord commands + 4-agent pipeline orchestration
│                       (research, quickscan, deepdive, verify, sources)
├── nexus_llm/       → SmartRouter (7-tier model classifier), FallbackChain,
│                       PromptCacheManager (Anthropic cache_control blocks)
├── nexus_cache/     → Two-layer cache: in-process LRU + Redis L2,
│                       fastembed ONNX embeddings + cosine similarity
└── nexus_memory/    → (stub — not yet implemented)
```

Each cog is loaded independently by Red-DiscordBot via the `setup()` entry point in its `__init__.py`.

### Request flow

1. User sends `/research query:topic` (or `!research "topic"`)
2. `nexus_research/research.py` defers the interaction and selects a depth profile
3. `pipeline.py` fans out N `ScoutAgent` instances via `bounded_gather()` (semaphore-limited `asyncio.gather`)
4. Each scout cascades through Tavily → Serper → DuckDuckGo for web search, then trafilatura for content extraction (no API keys required for the DuckDuckGo path)
5. `AnalystAgent` synthesizes findings → `ValidatorAgent` cross-references → `SynthesizerAgent` builds the final report
6. `formatter.py` splits the report into paginated Discord embeds with navigation buttons
7. Result keys are stored in L1 (in-process LRU) + L2 (Redis with TTL) under semantic-similarity keys (cosine ≥ `NEXUS_SIMILARITY_THRESHOLD`, default 0.92)

### Model routing (`nexus_llm/router.py`)

Seven tiers with escalating cost/quality, classified by keyword heuristics:

| Tier | Default model | Use case |
|---|---|---|
| nano | `gemini-2.0-flash-lite` | trivial lookups |
| fast | `gpt-4.1-nano` | short queries |
| standard | `claude-haiku-4-5` | explanations |
| advanced | `claude-sonnet-4-6` | complex reasoning |
| research | `claude-opus-4-6` | deep synthesis |
| code | `claude-sonnet-4-6` (temp=0.2) | code-specific |
| verification | `gpt-4.1-nano` (temp=0.0) | fact-checking |

`FallbackChain` retries through `NEXUS_FALLBACK_CHAIN` (left-to-right) on retryable errors. `PromptCacheManager` emits Anthropic multi-block system messages with `cache_control: {"type": "ephemeral"}`.

### Key patterns

- **`bounded_gather`** — semaphore-limited `asyncio.gather`, prevents unbounded concurrency
- **`spawn_tracked`** — background-task registry with `add_done_callback(discard)` so orphaned tasks can't escape supervision
- **Web search cascade** — `BaseAgent._web_search()` Tavily → Serper → DuckDuckGo (graceful degradation)
- **Content extraction** — trafilatura (F1 = 0.958 vs readability) with naive HTML fallback
- **LLM calls** — wrapped in `run_in_executor` to avoid blocking the event loop
- **Cost tracking** — `_estimate_cost()` per call, accumulated by model + command type, exposed via Prometheus

## Cog ecosystem

nexus-prime is a Red-DiscordBot instance, so it also benefits from the broader Red community-cog ecosystem. We distinguish three layers:

1. **Built-in cogs** (19) — ship with Red itself: `admin`, `mod`, `audio`, `economy`, `permissions`, `trivia`, etc. Loaded with `[p]load <name>`.

2. **Curated public cogs** (128 cogs across 28 third-party repos) — installed via Red's Downloader. The `scripts/install_cogs.txt` file is a Discord-runnable script that registers every recommended repo and installs the cogs we use. The full mapping is in `scripts/repo_map.csv` (verified via direct GitHub API directory listings); the `scripts/repo_map_summary.md` is the human-readable digest.

3. **Custom nexus cogs** (built in this repo) — `nexus_core`, `nexus_research`, `nexus_llm`, `nexus_cache`, plus the planned roadmap in `docs/custom_cogs.md`. The architectural designs for the next wave of custom cogs (`nexus_chat`, `nexus_aiuser`, `nexus_aiemote`, `nexus_qotd`, `nexus_psych_eval`, `nexus_voice_to_text`, `nexus_dig`) live in `docs/cog_integration_designs.md` — each follows the convention guide so they share the aiohttp pool, semantic cache, cost ledger, and budget gates.

To bootstrap the ecosystem on a fresh instance: run the bot, then paste the contents of `scripts/install_cogs.txt` into a channel where you have owner permissions. Adjust the `[p]load` lines at the bottom to match the cogs you actually want active.

## Configuration

All runtime configuration lives in `.env` (copied from `.env.example`). Key env vars:

| Variable | Required | Description |
|---|---|---|
| `DISCORD_TOKEN` | yes | Bot token from the Discord developer portal |
| `REDBOT_INSTANCE_NAME` | yes | Must match the Red instance name (default: `nexus-prime`) |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | one+ | At least one LLM provider |
| `REDIS_URL` | yes | `redis://redis:6379/0` under Compose; external URL otherwise |
| `NEXUS_BUDGET_*` | no | Per-command USD caps |
| `NEXUS_BUDGET_MONTHLY_CAP` | no | Global monthly USD ceiling (0 = disabled) |
| `NEXUS_SIMILARITY_THRESHOLD` | no | Semantic-cache cosine threshold (default 0.92) |
| `NEXUS_METRICS_PORT` | no | Prometheus scrape endpoint (default 9090; 0 disables) |
| `TAVILY_API_KEY` / `SERPER_API_KEY` | no | Boost web-search quality (DuckDuckGo fallback works without either) |
| `SENTRY_DSN` | no | Error tracking |

See `.env.example` for the full list with inline documentation.

## Testing

Tests use stubs instead of real dependencies. `tests/conftest.py` injects fake `redbot`, `discord`, and `prometheus_client` modules into `sys.modules` before collection; Redis is mocked with an in-memory dict. No fakeredis or live services are required to run the suite.

Currently `tests/test_cache.py` (57 tests) is the only test file — coverage is concentrated in `nexus_cache`. Other cogs have no test coverage yet; the 75% gate in `pyproject.toml` is satisfied because the coverage source is restricted to `cogs/` overall and the cache module compensates.

## Security notes

- Secrets are read from environment variables only; nothing is hardcoded in source.
- `NexusConfig.__repr__` and the `nexus_status` embed both redact API keys to prevent log leakage.
- Redis and the metrics endpoint bind to `127.0.0.1` under Docker Compose — neither is reachable from the WAN by default.
- The Dockerfile uses a multi-stage build with a non-root runtime user.
- For production, inject secrets via your platform's secrets manager (GCP Secret Manager, AWS Secrets Manager, HashiCorp Vault) rather than a `.env` file on disk, and rotate any key that has ever been exposed.

## License

MIT — see `pyproject.toml` for the canonical declaration.
