# nexus-prime Custom Cog Integration Designs

Architectural designs for the custom cogs identified in `docs/custom_cogs.md`. Each design follows nexus-prime's strict conventions:

- Async `setup(bot)` entry point with `await bot.add_cog(...)`
- `commands.Cog` subclass with sync `__init__`; async init in `cog_load`
- Logger: `logging.getLogger("red.nexus.<name>")`
- Config: env vars via `NexusConfig` (extend `from_env` and `_build_budget_caps`)
- Reuse shared utilities: `bounded_gather`, `spawn_tracked`, `NexusCore.get_session()`, `track_cost`, `NexusCache.semantic_get/set`
- LLM calls go through `nexus_llm.FallbackChain` (never litellm directly)
- Type annotations on every function; `mypy --strict` clean
- Tests: extend `tests/conftest.py` stubs; ≥75% branch coverage

---

## Summary

| Cog | Tier | Commands | LLM tier | Priority | Status |
|-----|------|----------|----------|----------|--------|
| `nexus_chat` | T1 | ~14 (collapsed from 21) | standard | High | Ready |
| `nexus_aiuser` | T1 | ~30 (collapsed from 96) | standard / advanced | High | Ready (phased) |
| `nexus_aiemote` | T1 | ~9 (collapsed from 16) | nano | High | Ready |
| `nexus_qotd` | T2 | ~5 | advanced | Medium | Ready |
| `nexus_psych_eval` | T2 | ~9 (collapsed from 13) | research | Medium | Ready |
| `nexus_voice_to_text` | T2 | 5 | n/a (Whisper) | Medium | Ready (Whisper-specific) |
| `nexus_dig` | T2 | 2 | none | Low | Ready (trivial) |

---

## `nexus_chat`

A multi-provider AI chat cog. Replaces the typical OpenAI-direct pattern with `FallbackChain` for resilience, routes by message complexity through `SmartRouter`, dedupes near-identical questions via `NexusCache.semantic_get/set`, and gates spend at `NEXUS_BUDGET_CHAT=$0.03/conversation`.

### Cog skeleton

```
cogs/nexus_chat/
├── __init__.py          # setup() → bot.add_cog(NexusChat(bot))
├── chat_cog.py          # commands + on_message listener
├── prompt_store.py      # CRUD for named system prompts (Red Config backend)
└── history.py           # MessageHistory: sliding window with time-gap cutoff
```

### Env vars (added to NexusConfig)

| Variable | Purpose | Default |
|----------|---------|---------|
| `NEXUS_CHAT_INVOKE_WORD` | Trigger word that prompts a reply | `"hey"` |
| `NEXUS_CHAT_HISTORY_LENGTH` | Max messages in context window | `10` |
| `NEXUS_CHAT_HISTORY_TIME_GAP` | Max seconds between msgs to include in context | `300` |
| `NEXUS_CHAT_MAX_TOKENS` | Override SmartRouter max_tokens for chat tier | `""` (use router) |
| `NEXUS_BUDGET_CHAT` | Per-conversation USD budget cap | `0.03` |
| `NEXUS_CHAT_REACT_PERCENT` | Probability of replying to non-trigger msgs | `0.0` |

Add to `NexusConfig._build_budget_caps()`:
```python
"chat": _parse_cap("NEXUS_BUDGET_CHAT", 0.03),
```

### Sibling cog dependencies

- **NexusCore**: `track_cost`, `agent_context`, `spawn_tracked` for fire-and-forget reply tasks
- **NexusCache**: `semantic_get/set` for cross-session deduplication (default cosine ≥ 0.92)
- **NexusLLM**: `SmartRouter.classify_complexity` defaults to `"standard"`; escalates to `"advanced"` for messages over 60 words. `FallbackChain.call(...)` replaces direct `openai.ChatCompletion`.

### Commands

| Command | Pattern |
|---------|---------|
| `[p]chatset maxtokens N` | Per-guild override of `NEXUS_CHAT_MAX_TOKENS` |
| `[p]chatset temperature F` | Per-guild Red Config |
| `[p]chatset top_p F` | Per-guild Red Config |
| `[p]chatset frequency F` | Per-guild Red Config |
| `[p]chatset presence F` | Per-guild Red Config |
| `[p]chatset history N` | History window length |
| `[p]chatset invoke WORD` | Trigger word per-guild |
| `[p]chattoggle reply` | Reply-to-bot |
| `[p]chattoggle chat` | Channel listener |
| `[p]chattoggle mention` | @mention trigger |
| `[p]chatprompt add NAME` | Save named system prompt |
| `[p]chatprompt set NAME` | Activate named prompt |
| `[p]chatprompt view` | Show active prompt |
| `[p]chatprompt list` | List all named prompts |
| `[p]chatprompt delete NAME` | Remove a named prompt |
| `[p]chatprompt upload` | Load prompt from .txt attachment |

Slash equivalents via `@commands.hybrid_command` + `@app_commands.describe`.

### Core integration sketch

```python
# chat_cog.py (excerpt)
class NexusChat(commands.Cog):
    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self._nexus_core: NexusCore | None = None
        self._nexus_cache: NexusCache | None = None
        self._fallback: FallbackChain | None = None
        self._router = SmartRouter()
        self._prompt_store = PromptStore(bot)
        self._history = MessageHistory(max_len=10, time_gap=300)

    async def cog_load(self) -> None:
        self._nexus_core = self.bot.get_cog("NexusCore")
        self._nexus_cache = self.bot.get_cog("NexusCache")
        self._fallback = self.bot.get_cog("NexusLLM").fallback_chain

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not self._should_respond(message):
            return
        cached = await self._nexus_cache.semantic_get(message.content)
        if cached:
            self._nexus_core.record_cache_access(hit=True)
            await message.reply(cached)
            return

        complexity = self._router.classify_complexity(message.content)
        async with self._nexus_core.agent_context():
            response, cost = await self._fallback.call(
                messages=self._history.build(message),
                preferred_tier=complexity,
                temperature=0.7,
            )
        self._nexus_core.track_cost("chat", cost)
        await self._nexus_cache.semantic_set(message.content, response, ttl=3600)
        await message.reply(response)
```

### Tests

- New stubs in `tests/conftest.py`: `_FakeFallbackChain`, `_FakePromptStore`
- Coverage target: ≥75% branch
- Suite name: `tests/test_chat.py` — message routing, cache hits, budget enforcement, prompt CRUD

---

## `nexus_aiuser`

A more elaborate AI cog with per-user opt-in, function-calling against `nexus_research`, optional image generation. Phased rollout recommended:

- **Phase A**: chat-only (mirrors `nexus_chat` but per-user instead of per-channel)
- **Phase B**: function-calling — exposes `nexus_research.quickscan`, weather, scrape, Wolfram Alpha as tools
- **Phase C**: image generation via configurable Stable Diffusion endpoint

Env vars: `NEXUS_AIUSER_OPTIN_ROLE`, `NEXUS_AIUSER_HISTORY_LENGTH`, `NEXUS_AIUSER_FUNCTION_BUDGET`, `NEXUS_BUDGET_AIUSER`.

Cog dependencies: `NexusCore`, `NexusCache`, `NexusLLM`, `NexusResearch` (for function-calling phase B).

---

## `nexus_aiemote`

Sentiment-driven automatic message reactions. Uses the cheapest LLM tier (`nano` — gemini-flash-lite) and aggressively caches by message hash so a popular phrase isn't re-classified.

Env vars: `NEXUS_AIEMOTE_REACT_PERCENT` (default 0.05), `NEXUS_BUDGET_AIEMOTE`.

Pattern: per-message `bounded_gather` with `limit=3` so a busy channel doesn't fan out unbounded.

---

## `nexus_qotd`

Daily Question of the Day via the `advanced` LLM tier. Scheduled via `spawn_tracked(asyncio.sleep + post_question, name="qotd-loop")` registered in `cog_load`. Posts to a configured channel, optionally pings a role. De-duplicates via `NexusCache.semantic_get` against the last 30 days of questions (similarity threshold 0.85).

Env vars: `NEXUS_QOTD_CHANNEL_ID`, `NEXUS_QOTD_ROLE_ID`, `NEXUS_QOTD_HOUR_UTC`, `NEXUS_BUDGET_QOTD=$0.01`.

---

## `nexus_psych_eval`

Mock psychological evaluation by reading up to 2000 of a target user's recent messages and running them through a configurable system prompt. Uses the `research` tier for serious analysis. **Opt-in guard required** — target user must `[p]psycheval optin` before they can be evaluated by anyone.

`bounded_gather(limit=5)` for parallel channel reads. Semantic cache keyed by `(user_id, preset_name)`. Budget gate `NEXUS_BUDGET_PSYCHEVAL=$0.15`.

---

## `nexus_voice_to_text`

Whisper transcription for voice messages and video attachments. **Different code path from chat cogs** — uses `litellm.atranscription()` not `litellm.acompletion()`, since Whisper is a transcription endpoint. Bypasses `FallbackChain` (which is built around chat completions).

Cache keyed by `attachment.id` (raw_get / raw_set, not semantic — audio files are binary blobs where similarity comparison doesn't apply). Budget gate `NEXUS_BUDGET_VTT=$0.02`.

Env vars: `NEXUS_VTT_AUTO_TRANSCRIBE`, `NEXUS_VTT_MAX_DURATION_SEC`, `NEXUS_BUDGET_VTT`.

---

## `nexus_dig`

Tiny mini-game cog. Users run `[p]dig`, receive a random item or junk. Items go to inventory (which is provided by the public `gobcog/Backpack` cog if installed, or skipped otherwise). 2 commands total.

`NexusCache.raw_get/set` for per-user dig cooldowns. No LLM. No budget gate needed. ~0.5 days of work.

---

## Open questions / decisions to make

1. **Should `nexus_aiuser` reuse `nexus_chat`'s prompt store?** Likely yes — refactor `prompt_store.py` to live in `nexus_llm/` and be imported by both.
2. **Does `nexus_psych_eval` need server-level disable?** Yes — guild owners should be able to disable the entire feature, not just opt-in/opt-out per user.
3. **What's the default `nexus_aiemote` reaction probability?** `0.05` (5% of messages) is a reasonable starting point; configurable per channel.
