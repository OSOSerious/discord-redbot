# Proprietary Cog Integration Designs

> **STATUS UPDATE (2026-05-10, post API-verification):**
>
> This document was originally produced before `repo-mapper` finished GitHub-API verification.
> The new authoritative `scripts/repo_map.csv` and `docs/proprietary_cogs.md` reshape which
> designs are still relevant. Per-design status:
>
> | Design | Cog | Status | Action |
> |---|---|---|---|
> | `nexus_wallachat` | WallaGPT | ✅ STILL VALID | Confirmed proprietary (Tier 1). Proceed when ready. |
> | `nexus_aiuser` | AIUser | ✅ STILL VALID | Confirmed proprietary (Tier 1). Proceed when ready; phase the work. |
> | `nexus_aiemote` | AIEmote | ✅ STILL VALID | Confirmed proprietary (Tier 1). Small surface; good pattern-validation cog. |
> | `nexus_qofthed` | QoftheD | ⚠️ RE-EXAMINE | repo-mapper could not find public source; QoftheD is now Tier 2 (likely proprietary). Design likely valid; verify before rewriting. |
> | `nexus_psycheval` | PsychEval | ⚠️ RE-EXAMINE | Same as above — Tier 2 (likely proprietary). Design likely valid; verify. |
> | `nexus_voicetotext` | VoiceToText | ✅ STILL VALID | Tier 2 (likely proprietary, no public Whisper cog found). Whisper-specific design (`litellm.atranscription` + `raw_get` cache by attachment.id) is correct. |
> | `nexus_backpack` (trio) | Backpack+Dig+Fisherman | ⚠️ PARTIAL OVERLAP | **Backpack itself now maps to aikaterna/gobcog** (RPG inventory module). Consider installing gobcog and wrapping only the custom `Dig` (2 cmds) and `Fisherman` (12 cmds, currently unmapped) cogs. The full trio rewrite may be unnecessary. |
>
> **Net effect:** 4 of 6 designs proceed unchanged; 2 need re-examination; 1 (Backpack trio) should be scoped down.
> See `docs/proprietary_cogs.md` for the API-verified proprietary classification.

> **Source (original):** Based on `/Users/oso/nexus-bot/docs/proprietary_cogs.md` from `proprietary-finder`.
> Covers the 4 high-priority LLM rewrites + the Backpack/Dig/Fisherman economy trio (top 5
> by impact). Medium/low-priority cogs (Shootout, WordRush, SharedCooldowns, RoleInventory)
> are out of scope for this document.

## Summary

| Cog | Source Wallabot cog(s) | Commands | LLM tier | Priority |
|-----|------------------------|----------|----------|----------|
| `nexus_wallachat` | WallaGPT (21 cmds) | 14 | standard/advanced | High — LLM |
| `nexus_qofthed` | QoftheD (5 cmds) | 5 | advanced | High — LLM |
| `nexus_psycheval` | PsychEval (13 cmds) | 10 | research | High — LLM |
| `nexus_voicetotext` | VoiceToText (5 cmds) | 5 | whisper (audio) | High — LLM |
| `nexus_backpack` | Backpack + Dig + Fisherman (22 cmds) | 22 | none | Medium — Economy |

**Excluded from this document (confirmed public repos):** AIUser, AIEmote → `bz-cogs`
(zhaobenny); Cashdrop → `flare-cogs` (flaree). Install via `[p]repo add`.

---

## nexus_wallachat

WallaGPT provides per-channel LLM chat via trigger-word activation, system prompt
management (named presets, file upload), per-guild reply/mention toggles, and configurable
generation parameters. It is the largest proprietary LLM cog (21 commands, all `walla*`-
prefixed). The nexus rewrite replaces the OpenAI-only backend with `FallbackChain`
(any litellm provider) and routes complexity through `SmartRouter`.

### Cog skeleton

```
cogs/nexus_wallachat/
├── __init__.py          # setup() → bot.add_cog(NexusWallaChat(bot))
├── wallachat_cog.py     # Commands + on_message listener
├── prompt_store.py      # CRUD for named system prompts (Red Config backend)
└── history.py           # MessageHistory: sliding window with time-gap cutoff
```

- Class name: `NexusWallaChat`
- Logger: `logging.getLogger("red.nexus.wallachat")`

### Env vars (added to NexusConfig)

| Variable | Purpose | Default |
|----------|---------|---------|
| `NEXUS_CHAT_INVOKE_WORD` | Trigger word that causes bot to reply | `"wally"` |
| `NEXUS_CHAT_HISTORY_LENGTH` | Max messages included in context | `10` |
| `NEXUS_CHAT_HISTORY_TIME_GAP` | Max seconds between msgs to include | `300` |
| `NEXUS_BUDGET_CHAT` | Per-session USD budget cap | `0.03` |

Add to `NexusConfig._build_budget_caps()`:
```python
"chat": _parse_cap("NEXUS_BUDGET_CHAT", 0.03),
```
Add `"chat"` to `known_command_types` in `NexusConfig._validate()`.

### Sibling cog dependencies

- **NexusCore**
  - `track_cost(model, input_tokens, output_tokens)` — after each LLM reply
  - `agent_context()` — wraps the reply coroutine
  - `spawn_tracked(coro, name=f"wallachat-{message.id}")` — non-blocking reply dispatch
- **NexusCache**
  - `semantic_get(query)` — deduplicate near-identical questions (threshold 0.92)
  - `semantic_set(query, response, ttl=3600)` — cache factual answers for 1 h
- **NexusLLM**
  - `SmartRouter.classify_complexity(message.content)` → defaults `"standard"`;
    escalates to `"advanced"` for messages exceeding 60 words
  - `FallbackChain.call(messages, preferred_model, max_tokens, temperature=0.7)` —
    multi-provider call replacing WallaGPT's direct `openai.ChatCompletion`

### Commands (mirror Wallabot's)

| Wallabot | Nexus | Notes |
|----------|-------|-------|
| `[p]wallaset model` | removed | SmartRouter handles model selection |
| `[p]wallaset apikey` | removed | keys from `NexusConfig` env vars |
| `[p]wallaset maxtokens` | `[p]chatset maxtokens` | per-guild override |
| `[p]wallaset temperature` | `[p]chatset temperature` | per-guild Red Config |
| `[p]wallaset top_p` | `[p]chatset top_p` | per-guild Red Config |
| `[p]wallaset frequency` | `[p]chatset frequency_penalty` | per-guild Red Config |
| `[p]wallaset presence` | `[p]chatset presence_penalty` | per-guild Red Config |
| `[p]wallaset history` | `[p]chatset history` | context window length |
| `[p]wallaset invoke` | `[p]chatset invoke` | trigger word per-guild |
| `[p]wallatoggle reply` | `[p]chattoggle reply` | reply-to-bot trigger |
| `[p]wallatoggle chat` | `[p]chattoggle chat` | channel listener |
| `[p]wallatoggle mention` | `[p]chattoggle mention` | @mention trigger |
| `[p]wallaprompt add` | `[p]chatprompt add` | saves named system prompt |
| `[p]wallaprompt set` | `[p]chatprompt set` | activates named prompt |
| `[p]wallaprompt view` | `[p]chatprompt view` | shows active prompt |
| `[p]wallaprompt list` | `[p]chatprompt list` | lists all named prompts |
| `[p]wallaprompt delete` | `[p]chatprompt delete` | removes a named prompt |
| `[p]wallaprompt uploadfile` | `[p]chatprompt upload` | load from .txt attachment |

Slash equivalents via `@commands.hybrid_command`: `/chatset`, `/chatprompt`.

### Core integration sketch

```python
# wallachat_cog.py (on_message excerpt)
@commands.Cog.listener()
async def on_message(self, message: discord.Message) -> None:
    if not self._should_respond(message):   # bot check, channel whitelist, invoke word
        return
    core = self._get_core()
    cache = self._get_cache()

    cached = await cache.semantic_get(message.content)
    if cached:
        core.record_cache_access(hit=True)
        await message.reply(cached)
        return
    core.record_cache_access(hit=False)

    async with core.agent_context():
        complexity = self._router.classify_complexity(message.content)
        model_cfg = self._router.get_config(complexity)
        system_prompt = await self._prompt_store.get_active(message.guild.id)
        history_msgs = self._history.build_messages(message, system_prompt)

        result = await self._fallback.call(
            messages=history_msgs,
            preferred_model=model_cfg["model"],
            max_tokens=model_cfg["max_tokens"],
            temperature=model_cfg["temperature"],
        )
        core.track_cost(result["model"], result["tokens"]["input"],
                        result["tokens"]["output"])
        await cache.semantic_set(message.content, result["content"], ttl=3600)
        await message.reply(result["content"])
```

### Test surface

New stubs in `tests/conftest.py`:
- `fake_wallachat_config` — Red Config stub: `invoke_word`, `enabled_channels`,
  `history_length`, `active_prompt`, `toggles`
- `fake_prompt_store` — in-memory dict-backed `PromptStore` stub
- `fake_message_history` — returns a fixed 3-message history list

Coverage target: **≥75% branch** on `wallachat_cog.py`, `prompt_store.py`, `history.py`

Key test cases:
1. Bot author → no reply (guard)
2. Non-whitelisted channel → no reply (guard)
3. Cache hit → `FallbackChain.call` NOT called; `record_cache_access(hit=True)`
4. Cache miss → `FallbackChain.call` called; result stored in semantic cache
5. `track_cost()` called with model + token counts from `result`
6. `chatprompt add` + `chatprompt set` → active prompt returned by `get_active()`
7. Budget exhausted (`record_cost` > `budget_for("chat")`) → error embed, no LLM call

---

## nexus_qofthed

QoftheD generates unique GPT-4o conversation-starter questions on a schedule, deduplicates
against history, and pings a configured role. This is the smallest LLM cog (5 commands) and
the ideal demonstration of nexus_llm's scheduled-task pattern with `spawn_tracked`.

### Cog skeleton

```
cogs/nexus_qofthed/
├── __init__.py        # setup() → bot.add_cog(NexusQoftheD(bot))
└── qofthed_cog.py     # Commands + scheduled task loop
```

- Class name: `NexusQoftheD`
- Logger: `logging.getLogger("red.nexus.qofthed")`

### Env vars (added to NexusConfig)

| Variable | Purpose | Default |
|----------|---------|---------|
| `NEXUS_QOFTHED_SCHEDULE_HOUR` | UTC hour to post the daily question (0–23) | `9` |
| `NEXUS_QOFTHED_HISTORY_SIZE` | Number of past questions held for deduplication | `30` |
| `NEXUS_BUDGET_QOFTHED` | Per-question USD budget cap | `0.01` |

Add `"qofthed"` to `NexusConfig` budget caps and `known_command_types`.

### Sibling cog dependencies

- **NexusCore**
  - `track_cost(model, input_tokens, output_tokens)` — after each generation
  - `spawn_tracked(self._daily_loop(), name="qofthed-daily-loop")` — in `cog_load`;
    the loop sleeps until `NEXUS_QOFTHED_SCHEDULE_HOUR` UTC each day
  - `agent_context()` — wraps each generation call
- **NexusCache**
  - `raw_get("qofthed:history:{guild_id}")` — load past-question list (pickle/json bytes)
  - `raw_set("qofthed:history:{guild_id}", data, ttl=0)` — persist; no TTL (owner-reset only)
  - `semantic_get(proposed_question)` — check cosine similarity against past questions
    (reuses the semantic index already built from research queries; threshold 0.85 is
    appropriate here — questions can share topic but not phrasing)
- **NexusLLM**
  - `SmartRouter` → `"advanced"` tier hardcoded (GPT-4o quality expectation per original)
  - `FallbackChain.call(messages, preferred_model="claude-sonnet-4-6", max_tokens=200,
    temperature=0.9)` — high temperature for question creativity; short output

### Commands (mirror Wallabot's)

| Wallabot | Nexus | Notes |
|----------|-------|-------|
| `[p]qofthed start` | `[p]qofthed start` | activates daily loop for this guild |
| `[p]qofthed stop` | `[p]qofthed stop` | deactivates; loop skips guild |
| `[p]qofthed post` | `[p]qofthed post` | force-post immediately (admin) |
| `[p]qofthed setqotdrole <role>` | `[p]qofthed setrole <role>` | configures pinged role |
| (implicit) | `[p]qofthed status` | shows next scheduled time + history count |

### Scheduled loop sketch

```python
# qofthed_cog.py (loop excerpt)
async def _daily_loop(self) -> None:
    while True:
        try:
            now = datetime.utcnow()
            target_hour = self.config.qofthed_schedule_hour
            secs_until = self._secs_until_next(now, target_hour)
            await asyncio.sleep(secs_until)
            await self._post_to_all_active_guilds()
        except asyncio.CancelledError:
            return
        except Exception:
            log.exception("qofthed daily loop error")
            await asyncio.sleep(60)   # backoff before retry

async def _generate_question(self, guild_id: int) -> str:
    cache = self._get_cache()
    for attempt in range(5):   # max 5 tries to get a non-duplicate
        result = await self._fallback.call(
            messages=[{"role": "user", "content": QUESTION_PROMPT}],
            preferred_model="claude-sonnet-4-6",
            max_tokens=200, temperature=0.9,
        )
        question = result["content"].strip()
        self._get_core().track_cost(result["model"], result["tokens"]["input"],
                                    result["tokens"]["output"])
        cached = await cache.semantic_get(question)
        if cached is None:   # genuinely new question
            await cache.semantic_set(question, question, ttl=0)
            return question
        log.debug("qofthed: duplicate detected (attempt %d), regenerating", attempt + 1)
    return question   # use last attempt if all 5 were "similar"
```

### Test surface

New stubs in `tests/conftest.py`:
- `fake_qofthed_config` — per-guild Red Config: `active`, `channel_id`, `role_id`,
  `schedule_hour`
- `mock_sleep` — patches `asyncio.sleep` to return immediately in loop tests

Coverage target: **≥75% branch** on `qofthed_cog.py`

Key test cases:
1. `start` → guild marked active; loop would post at next schedule
2. `post` (admin force) → `_generate_question` called; message sent with role ping
3. Duplicate detection → semantic cache checked; up to 5 retries before fallback
4. Budget exhausted → `_post_to_all_active_guilds` logs warning, no post
5. Loop `CancelledError` → exits cleanly (for `cog_unload`)

---

## nexus_psycheval

PsychEval fetches up to 2000 of a user's recent messages and runs them through a
configurable ChatGPT prompt to produce a psychological evaluation. It supports multiple
named prompt presets, channel blacklisting, model selection, and paginated embed output.
This is the highest-token-cost proprietary cog — it needs strict budget gating.

### Cog skeleton

```
cogs/nexus_psycheval/
├── __init__.py          # setup() → bot.add_cog(NexusPsychEval(bot))
├── psycheval_cog.py     # Commands
├── message_scraper.py   # Async backread of user messages across channels
└── formatter.py         # PaginatedEvalView (mirrors nexus_research formatter pattern)
```

- Class name: `NexusPsychEval`
- Logger: `logging.getLogger("red.nexus.psycheval")`

### Env vars (added to NexusConfig)

| Variable | Purpose | Default |
|----------|---------|---------|
| `NEXUS_PSYCHEVAL_MAX_MESSAGES` | Upper bound on messages scraped per eval | `2000` |
| `NEXUS_PSYCHEVAL_MAX_TOKENS` | Max tokens for evaluation response | `2000` |
| `NEXUS_BUDGET_PSYCHEVAL` | Per-invocation USD budget cap | `0.15` |
| `NEXUS_PSYCHEVAL_OPTIN_REQUIRED` | If `"true"`, target user must opt in | `"true"` |

Add `"psycheval"` to `NexusConfig` budget caps and `known_command_types`.

### Sibling cog dependencies

- **NexusCore**
  - `get_session()` — not needed (Discord API via discord.py, not HTTP directly)
  - `track_cost(model, input_tokens, output_tokens)` — after the single large LLM call
  - `agent_context()` — wraps the full eval coroutine (can run 30–60 s)
  - `spawn_tracked(coro, name=f"psycheval-{ctx.author.id}-{target.id}")` — run eval
    in background; send result when done rather than deferring the interaction
  - `bounded_gather(*channel_reads, limit=5)` — parallel channel history reads in
    `message_scraper.py` to stay within Discord rate limits
- **NexusCache**
  - `semantic_get(cache_key)` where `cache_key = f"psycheval:{target.id}:{preset_name}"` —
    cache eval results for 30 min to prevent duplicate expensive calls on the same user
  - `semantic_set(cache_key, eval_text, ttl=1800)`
- **NexusLLM**
  - `SmartRouter` → `"research"` tier hardcoded (large context, deep synthesis)
  - `FallbackChain.call(messages, preferred_model="claude-opus-4-6",
    max_tokens=NEXUS_PSYCHEVAL_MAX_TOKENS, temperature=0.8)` — single call with full
    message corpus as context

### Commands (mirror Wallabot's)

| Wallabot | Nexus | Notes |
|----------|-------|-------|
| `[p]psycheval <user>` | `[p]psycheval <user>` | triggers eval (opt-in checked) |
| `[p]psychset model <model>` | removed | SmartRouter picks `"research"` tier |
| `[p]psychset apikey` | removed | from `NexusConfig` |
| `[p]psychset addprompt <name> <text>` | `[p]psychset addprompt <name> <text>` | saves preset |
| `[p]psychset selectprompt <name>` | `[p]psychset selectprompt <name>` | activates preset |
| `[p]psychset tokens <n>` | `[p]psychset tokens <n>` | overrides `NEXUS_PSYCHEVAL_MAX_TOKENS` |
| `[p]psychset messages <n>` | `[p]psychset messages <n>` | overrides `NEXUS_PSYCHEVAL_MAX_MESSAGES` |
| `[p]psychset addblacklist <#channel>` | `[p]psychset blacklist add <#channel>` | excludes channel from scrape |
| (no equivalent) | `[p]psychset blacklist remove <#channel>` | removes channel exclusion |
| (no equivalent) | `[p]psycheval optin` | user opt-in (if `NEXUS_PSYCHEVAL_OPTIN_REQUIRED`) |
| `/psycheval user:<user>` | `/psycheval user:<user>` | slash hybrid |

### Test surface

New stubs in `tests/conftest.py`:
- `fake_psycheval_config` — per-guild Red Config: `active_preset`, `presets`,
  `blacklisted_channels`, `max_messages`, `max_tokens`, `optin_users`
- `fake_message_scraper` — returns a fixed 50-message list (skips real Discord API calls)
- `fake_paginated_eval_view` — records `send()` calls; does not require a live interaction

Coverage target: **≥75% branch** on `psycheval_cog.py`, `message_scraper.py`

Key test cases:
1. Target not opted-in + `NEXUS_PSYCHEVAL_OPTIN_REQUIRED=true` → rejection embed
2. Budget exceeded (`budget_for("psycheval")`) → rejection embed, no LLM call
3. Cache hit for `(target.id, preset_name)` → cached eval returned, no scrape/LLM call
4. Channel in blacklist → `message_scraper` skips it; scrape result excludes those msgs
5. `bounded_gather` limit=5 respected: mock confirms ≤5 concurrent channel reads
6. `track_cost()` called with actual token counts from `FallbackChain.call` result
7. Paginated output: eval longer than 4096 chars → multiple embed pages created

---

## nexus_voicetotext

VoiceToText transcribes audio from voice recordings or video attachments using the
OpenAI Whisper API. It supports both manual (`[p]vtt scribe`) and automatic (per-guild
listener) transcription. This is the only nexus proprietary cog that calls a non-chat
LLM endpoint; it uses litellm's `transcription()` path rather than `acompletion()`.

### Cog skeleton

```
cogs/nexus_voicetotext/
├── __init__.py          # setup() → bot.add_cog(NexusVoiceToText(bot))
└── voicetotext_cog.py   # Commands + on_message listener for auto-transcription
```

- Class name: `NexusVoiceToText`
- Logger: `logging.getLogger("red.nexus.voicetotext")`

### Env vars (added to NexusConfig)

| Variable | Purpose | Default |
|----------|---------|---------|
| `NEXUS_VTT_MODEL` | litellm Whisper model identifier | `"whisper-1"` |
| `NEXUS_VTT_LANGUAGE` | BCP-47 language hint for Whisper | `""` (auto-detect) |
| `NEXUS_VTT_MAX_FILE_MB` | Max attachment size in MB to attempt transcription | `25` |
| `NEXUS_BUDGET_VTT` | Per-transcription USD budget cap | `0.02` |

Add `"vtt"` to `NexusConfig` budget caps and `known_command_types`.

Whisper pricing is ~$0.006/min of audio. `NEXUS_BUDGET_VTT=0.02` allows ~3.3 min files.

### Sibling cog dependencies

- **NexusCore**
  - `get_session()` — download audio attachment bytes via `session.get(attachment.url)`
  - `track_cost(model, input_tokens=0, output_tokens=len(transcript)//4)` — Whisper
    doesn't report tokens; approximate from transcript character count
  - `spawn_tracked(coro, name=f"vtt-{message.id}")` — auto-transcription is
    fire-and-forget; never stalls `on_message`
  - `agent_context()` — wraps each transcription call
- **NexusCache**
  - `raw_get(f"vtt:{attachment.id}")` — cache transcription by Discord attachment ID;
    avoids re-transcribing the same file if the message is edited/reacted
  - `raw_set(f"vtt:{attachment.id}", transcript.encode(), ttl=3600)` — 1 h TTL
- **NexusLLM**
  - `SmartRouter` — **not used** (Whisper is not a chat model)
  - `FallbackChain` — **not used** for transcription; call `litellm.atranscription()`
    directly with `asyncio.wait_for(timeout=self.config.llm_timeout)`
  - `budget_for("vtt")` — checked before each call; `record_cost("whisper-1", 0, 0)`
    called with explicit USD cost derived from audio duration

### Commands (mirror Wallabot's)

| Wallabot | Nexus | Notes |
|----------|-------|-------|
| `[p]vtt on` | `[p]vtt on` | enable auto-transcription for this guild |
| `[p]vtt off` | `[p]vtt off` | disable auto-transcription |
| `[p]vtt setapi` | removed | API key from `NexusConfig.openai_api_key` |
| `[p]vtt scribe` | `[p]vtt scribe` | manually transcribe reply/last attachment |
| (implicit auto) | `[p]vtt status` | shows on/off + session cost |

### Core integration sketch

```python
# voicetotext_cog.py (auto-transcription excerpt)
@commands.Cog.listener()
async def on_message(self, message: discord.Message) -> None:
    if message.author.bot or not await self._is_enabled(message.guild.id):
        return
    audio_attachment = self._find_audio(message.attachments)
    if audio_attachment is None or audio_attachment.size > self._max_bytes:
        return
    core = self._get_core()
    core.spawn_tracked(
        self._transcribe_and_reply(message, audio_attachment, core),
        name=f"vtt-{message.id}",
    )

async def _transcribe_and_reply(
    self,
    message: discord.Message,
    attachment: discord.Attachment,
    core: NexusCore,
) -> None:
    cache = self._get_cache()
    cached_bytes = await cache.raw_get(f"vtt:{attachment.id}")
    if cached_bytes:
        await message.reply(f"📝 {cached_bytes.decode()}")
        return

    async with core.agent_context():
        session = core.get_session()
        async with session.get(attachment.url) as resp:
            audio_bytes = await resp.read()

        transcript: str = await asyncio.wait_for(
            litellm.atranscription(
                model=self._vtt_model,
                file=("audio.ogg", audio_bytes, "audio/ogg"),
                language=self._language or None,
            ),
            timeout=self.config.llm_timeout,
        )
        duration_min = len(audio_bytes) / (16_000 * 2 * 60)   # rough 16 kHz mono PCM estimate
        cost_usd = duration_min * 0.006
        core.record_cost(model=self._vtt_model, command_type="vtt", cost_usd=cost_usd)

        await cache.raw_set(f"vtt:{attachment.id}", transcript.encode(), ttl=3600)
        embed = discord.Embed(
            title="📝 Transcription",
            description=transcript[:4096],
            colour=discord.Colour.blurple(),
        )
        await message.reply(embed=embed)
```

### Test surface

New stubs in `tests/conftest.py`:
- `fake_vtt_config` — per-guild Red Config: `enabled`, `channel_id`
- `mock_litellm_transcription` — patches `litellm.atranscription` to return
  `"Hello world"` without a real API call
- `fake_audio_attachment` — `discord.Attachment`-like stub with `.size`, `.id`, `.url`

Coverage target: **≥75% branch** on `voicetotext_cog.py`

Key test cases:
1. Auto-transcription disabled → `spawn_tracked` not called
2. Attachment too large → rejected before download
3. Cache hit by `attachment.id` → no `litellm.atranscription` call
4. Cache miss → `atranscription` called; transcript cached; embed sent
5. `asyncio.TimeoutError` from Whisper → error embed; `error_count` incremented
6. Budget exceeded → `_transcribe_and_reply` returns early with warning embed
7. `[p]vtt scribe` with no audio in context → user-friendly error

---

## nexus_backpack

Backpack (8), Dig (2), and Fisherman (12) form a tightly coupled economy trio. No LLM is
used — this is pure game logic. Integration leverages NexusCache for fast inventory and
cooldown reads, and Red's `redbot.core.bank` for currency.

### Cog skeleton

```
cogs/nexus_backpack/
├── __init__.py          # setup() → bot.add_cog(NexusBackpack(bot))
├── backpack_cog.py      # Discord commands for all three source cogs
├── inventory.py         # InventoryManager: CRUD on Red Config inventory data
├── items.py             # ITEMS registry: {name: {emoji, sell_value, rarity, source}}
└── fishing.py           # FishingGame: cast → bite → hook state machine
```

- Class name: `NexusBackpack`
- Logger: `logging.getLogger("red.nexus.backpack")`

### Env vars (added to NexusConfig)

| Variable | Purpose | Default |
|----------|---------|---------|
| `NEXUS_BACKPACK_DIG_COOLDOWN` | Seconds between dig attempts per user | `300` |
| `NEXUS_BACKPACK_CHEST_COOLDOWN` | Seconds between chest opens per user | `3600` |
| `NEXUS_BACKPACK_FISH_COOLDOWN` | Seconds between fishing casts per user | `60` |
| `NEXUS_BACKPACK_MAX_INVENTORY` | Max items a backpack can hold | `50` |
| `NEXUS_BACKPACK_FISH_BITE_CHANCE` | Probability (0.0–1.0) of fish biting | `0.6` |

### Sibling cog dependencies

- **NexusCore** — no LLM; no HTTP session needed
- **NexusCache**
  - `raw_get(f"backpack:inv:{guild_id}:{user_id}")` — fast inventory read (JSON bytes)
  - `raw_set(f"backpack:inv:{guild_id}:{user_id}", data, ttl=300)` — 5 min write-through
  - `raw_get(f"backpack:cd:{kind}:{guild_id}:{user_id}")` — cooldown check for
    `kind ∈ {dig, chest, fish}`
  - `raw_set(f"backpack:cd:{kind}:{guild_id}:{user_id}", b"1", ttl=<cooldown>)` — set
    cooldown by writing a sentinel key with the configured TTL
- **NexusLLM** — not used
- **Red Economy API** (`redbot.core.bank`)
  - `await bank.deposit_credits(user, amount)` — for `sell` command
  - `await bank.get_balance(user)` — show balance in `backpack` embed

### Commands (consolidated from 3 Wallabot cogs)

| Wallabot | Nexus | Notes |
|----------|-------|-------|
| `[p]backpack` | `[p]backpack` | inventory embed |
| `[p]openchest` | `[p]backpack openchest` | random loot (chest cooldown) |
| `[p]opentimecapsule` | `[p]backpack timecapsule` | reveals old quote |
| `[p]sell <item> <qty>` | `[p]backpack sell <item> <qty>` | sell → bank credits |
| `[p]toss <item> <qty>` | `[p]backpack toss <item> <qty>` | discard item |
| `[p]burybones` | `[p]backpack burybones` | dispose bones item |
| `[p]setitememoji` | `[p]backpackset itememoji` | admin config |
| `[p]setchestemoji` | `[p]backpackset chestemoji` | admin config |
| `[p]dig` | `[p]dig` | item discovery (dig cooldown) |
| `[p]setdigemoji` | `[p]backpackset digemoji` | admin config |
| `[p]fish` | `[p]fish` | cast → wait → hook (fishing cooldown) |
| `[p]fishstats` | `[p]fish stats` | personal catch statistics |
| `[p]fishleaderboard` | `[p]fish leaderboard` | top catches by weight |
| `[p]fishbiggest` | `[p]fish biggest` | personal biggest catch |
| `[p]fishsmallest` | `[p]fish smallest` | personal smallest catch |
| `[p]fishermanadmin setemojis` | `[p]backpackset fishemoji` | cast/bite/hook emojis |
| `[p]fishermanadmin setchance` | `[p]backpackset bitechance` | sets bite probability |
| `[p]fishermanadmin setcasttime` | `[p]backpackset casttime` | wait window seconds |
| `[p]fishermanadmin sethooktime` | `[p]backpackset hooktime` | hook window seconds |
| `[p]fishermanadmin` (manual add) | `[p]backpackset addcatch` | admin adds catch |

### Test surface

New stubs in `tests/conftest.py`:
- `fake_inventory_manager` — in-memory `dict[(guild_id, user_id)]`
- `fake_bank` — stub with `deposit_credits()`, `get_balance()`, `withdraw_credits()`
- `fake_backpack_cache` — in-memory dict mimicking `raw_get/raw_set` + TTL behaviour
- `fake_fishing_state` — records phase transitions (cast→bite→hook)

Coverage target: **≥75% branch** on `backpack_cog.py`, `inventory.py`, `fishing.py`

Key test cases:
1. `dig` while on cooldown → cooldown embed; no item granted; `raw_set` NOT called again
2. `dig` success → item added to inventory; cooldown sentinel written with correct TTL
3. `sell` with insufficient quantity → error embed; `bank.deposit_credits` not called
4. `sell` success → correct credit amount deposited; item quantity decremented
5. `openchest` on cooldown → blocked; on success → random item from rarity table
6. Inventory at `max_inventory` → `dig`/`fish`/`openchest` blocked with "full" embed
7. `fish` cast → `fishing.py` state machine progresses; hook window expires → miss

---

## NexusConfig changes summary

```python
# config.py — additions required

# In _build_budget_caps():
"chat":      _parse_cap("NEXUS_BUDGET_CHAT",      0.03),
"qofthed":   _parse_cap("NEXUS_BUDGET_QOFTHED",   0.01),
"psycheval": _parse_cap("NEXUS_BUDGET_PSYCHEVAL",  0.15),
"vtt":       _parse_cap("NEXUS_BUDGET_VTT",        0.02),

# In _validate() — update known_command_types:
known_command_types = {
    "quickscan", "research", "deepdive", "verify",
    "chat", "qofthed", "psycheval", "vtt",  # proprietary rewrites
}

# New env vars read (add to from_env() docstring):
# NEXUS_CHAT_INVOKE_WORD, NEXUS_CHAT_HISTORY_LENGTH, NEXUS_CHAT_HISTORY_TIME_GAP
# NEXUS_QOFTHED_SCHEDULE_HOUR, NEXUS_QOFTHED_HISTORY_SIZE
# NEXUS_PSYCHEVAL_MAX_MESSAGES, NEXUS_PSYCHEVAL_MAX_TOKENS, NEXUS_PSYCHEVAL_OPTIN_REQUIRED
# NEXUS_VTT_MODEL, NEXUS_VTT_LANGUAGE, NEXUS_VTT_MAX_FILE_MB
# NEXUS_BACKPACK_DIG_COOLDOWN, NEXUS_BACKPACK_CHEST_COOLDOWN,
# NEXUS_BACKPACK_FISH_COOLDOWN, NEXUS_BACKPACK_MAX_INVENTORY,
# NEXUS_BACKPACK_FISH_BITE_CHANCE
```

## Prometheus labels to add

All new LLM cogs add labels to the existing module-level counters in `nexus_core/core.py`
— no new metric registrations needed.

```python
# Label usage in each new cog (import from nexus_core.core):
research_duration.labels(command_type="chat").observe(elapsed_secs)
research_duration.labels(command_type="qofthed").observe(elapsed_secs)
research_duration.labels(command_type="psycheval").observe(elapsed_secs)
research_duration.labels(command_type="vtt").observe(elapsed_secs)

token_cost.labels(model=result["model"], command_type="chat").inc(result["cost"])
# ... same pattern for qofthed, psycheval

error_count.labels(category="wallachat_error").inc()
error_count.labels(category="qofthed_error").inc()
error_count.labels(category="psycheval_error").inc()
error_count.labels(category="vtt_timeout").inc()
```
