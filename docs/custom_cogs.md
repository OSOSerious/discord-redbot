# nexus-prime Custom Cogs

Cogs we'll build ourselves because no maintained public Red-DiscordBot source provides equivalent functionality. The 51 candidates below were identified by cross-referencing our target feature set against `scripts/repo_map.csv` (a GitHub-API-verified mapping of 128 cogs across 28 public repos).

This document is the rewrite roadmap. For architectural designs of the highest-priority cogs, see `docs/cog_integration_designs.md`.

---

## Tier 1: CONFIRMED CUSTOM (3 cogs)

High confidence — no public Red cog provides these features. Rewrite in nexus-prime style following `docs/cog_integration_designs.md`.

### `nexus_chat` (AI chatbot)
- **Target commands**: ~21
- **Functionality**: Per-channel LLM chat with trigger-word activation, system-prompt management, image analysis (vision), toggleable reply/mention/chat modes, configurable temperature/tokens/history.
- **Why custom**: All comparable public cogs are tied to a single LLM provider; nexus-prime's `FallbackChain` + `SmartRouter` give us multi-provider resilience and cost-tier routing.
- **Rewrite priority**: HIGH
- **Effort**: ~3-4 days
- **Design**: in `docs/cog_integration_designs.md`

### `nexus_aiuser` (AI assistant with function-calling)
- **Target commands**: ~30 (collapsed from ~96 in similar bots; many are config redundancy)
- **Functionality**: Per-user opt-in conversation, function-calling (web search via existing nexus_research, weather, scrape), per-user history with TTL, optional image generation via Stable Diffusion endpoint.
- **Why custom**: Tight integration with `nexus_research` (fan-out scout pipeline) is the differentiator; existing public AI-user cogs don't share infrastructure with research orchestration.
- **Rewrite priority**: HIGH
- **Effort**: ~2 weeks (suggest 2-phase: chat-only first, then function-calling, then image gen)
- **Design**: partial in `docs/cog_integration_designs.md`

### `nexus_aiemote` (sentiment-driven reactions)
- **Target commands**: ~16
- **Functionality**: OpenAI-powered automatic emoji reactions to messages based on sentiment classification. Per-channel opt-in, configurable per-user opt-out, per-emoji training set.
- **Why custom**: Nano-tier LLM call per reaction is dirt cheap if cached aggressively — a perfect demonstration of `nexus_cache.semantic_get` + the `nano` LLM tier. Public alternatives don't share our caching layer.
- **Rewrite priority**: MEDIUM
- **Effort**: ~2 days

---

## Tier 2: LIKELY CUSTOM (28 cogs)

No public source confirmed after API scans of 28 major Red-cog repos. May exist in smaller / older / private repos, but until found they default to "we'll build it ourselves."

### Game / engagement (high rewrite value)
| Cog name | Approx. cmds | Notes |
|---|---|---|
| `nexus_wordrush` | 8 | Turn-based word game with lives/elimination |
| `nexus_shootout` | 10 | Quick-draw economy game with lobby |
| `nexus_role_inventory` | 6 | Roles-as-shop-inventory bridge for RoleTools |
| `nexus_shared_cooldowns` | 7 | Named cooldown groups across multiple commands |
| `nexus_session` | 4 | Generic session/lobby management primitive |

### Economy add-ons (pair with Backpack from gobcog and Red Economy)
| Cog name | Approx. cmds | Notes |
|---|---|---|
| `nexus_dig` | 2 | Dig-for-items mini-game; feeds inventory (Backpack maps to gobcog public RPG) |
| `nexus_payday_extended` | 25 | Streaks / role bonuses on top of Red's Economy.payday |
| `nexus_tick_changer` | 2 | Custom currency display |

### Mod / utility
| Cog name | Approx. cmds | Notes |
|---|---|---|
| `nexus_advanced_blacklist` | 27 | Global+local blacklist with reasons + log channel |
| `nexus_jail` | 5 | Jail role/channel system |
| `nexus_flash_deleter` | 2 | Fast bulk deletion |
| `nexus_react_bomb` | 7 | Custom reaction-bombs to trigger phrases |
| `nexus_react_leaderboard` | 3 | Reaction-usage leaderboard |
| `nexus_sticker_stealer` | 3 | Convert/manage stickers from other servers |
| `nexus_haiku_detector` | 3 | Detect 5-7-5 pattern in chat |
| `nexus_hi_only` | 3 | Channel filter — only "hi" messages allowed |

### LLM-using (must integrate with nexus_llm budget gates)
| Cog name | Approx. cmds | Notes |
|---|---|---|
| `nexus_psych_eval` | 13 | ChatGPT-driven mock psychological evaluations (opt-in guard required) |
| `nexus_qotd` | 5 | Daily question via OpenAI; spawn_tracked scheduler |
| `nexus_voice_to_text` | 5 | Whisper API transcription via litellm.atranscription |

### Adult / niche (audience-dependent)
| Cog name | Approx. cmds | Notes |
|---|---|---|
| `nexus_toke` | 3 | Smoking/drinking session signal |
| `nexus_jerkoff` | 1 | Joke command |
| `nexus_kill` | 8 | Kill mock command |
| `nexus_penis` | 1 | Joke command |

### Meta / support (likely skip)
| Cog name | Approx. cmds | Notes |
|---|---|---|
| `nexus_cog_count` | 3 | Counts loaded cogs/commands |
| `nexus_cog_list` | 1 | Exports cog list to .txt |
| `nexus_confessor` | 5 | Anonymous confessions |
| `nexus_cooldown` | 3 | Add/remove command cooldowns |
| `nexus_self_time` | 1 | Self-timeout |
| `nexus_word_base` | 10 | Rhymes / reverse dictionary |

---

## Tier 3: UNDETERMINED (20 cogs)

Plausible names that may exist in smaller / older repos we didn't scan. Worth a manual GitHub search before rewriting.

| Cog | Approx. cmds | Possible existing source |
|---|---|---|
| Acro | 1 | AAA3A has 'acronymgame' — name mismatch but probably same |
| AddEmoji | 2 | Common name; could be many repos |
| AnonPoster | 5 | Dav-Cogs has AnonReporter; AnonPoster missing |
| ErrorLogs | 4 | May be newer AAA3A addition not in API snapshot |
| FakeMod | 11 | No match found |
| Fisherman | 12 | Distinct from `Fishing` (which maps to bounty-cogs) |
| InviteLogger | 1 | aikaterna has 'invites' (similar) |
| JoinPing | 7 | flaree has 'joinmessage' (similar) |
| LastLetter | 7 | aikaterna scan didn't show this |
| MessageExporter | 1 | AAA3A has 'exportchannel' (likely same) |
| Nekos | 3 | maxcogs has NekosBest; plain Nekos missing |
| NitroTools | 28 | Not confirmed in AAA3A scan; may be newer |
| Notes | 5 | Generic name; variant or public unknown |
| RepoList | 1 | No match |
| SafeSay | - | No match |
| Sentinel | - | yamikaitou/Sentinel exists; may match |
| ServerCount | - | Kreusada has variants |
| TCGCard | 1 | No public Pokémon TCG cog confirmed |
| TextTools | 10 | Kreusada has 'texteditor' (may be same) |
| UWUify | 1 | PCXCogs has 'uwu' (mapped); UWUify is different cog |

---

## Summary counts

| Tier | Cogs | Approx. commands | Action |
|---|---|---|---|
| **Tier 1: Confirmed custom** | 3 | ~133 | Rewrite (designs ready) |
| **Tier 2: Likely custom** | 28 | ~155 | Investigate then rewrite top 5-10 |
| **Tier 3: Undetermined** | 20 | ~125 | Manual GitHub search before deciding |
| **Total** | **51** | **~413** | |

vs. 128 cogs successfully mapped to 28 public repos (installable via `scripts/install_cogs.txt`).

---

## Recommended rewrite order

1. **`nexus_chat`** (~21 cmds) — biggest user-visible feature; design ready in `cog_integration_designs.md`
2. **`nexus_aiemote`** (~16 cmds) — small surface; validates the integration pattern with `nexus_llm` nano tier
3. **`nexus_dig`** (2 cmds) — wraps gobcog's Backpack inventory; trivial demonstration of cross-cog integration
4. **`nexus_aiuser`** (~30 cmds, phased) — chat-first, then function-calling, then image gen
5. **`nexus_voice_to_text`** (5 cmds) — Whisper bolt-on; proves `litellm.atranscription` path alongside `acompletion`
6. **Investigate Tier 3** — manual GitHub search; possibly install instead of rewriting
7. **Skip the niche/adult content cogs** unless audience requires them

---

## Methodology audit

| Source | Method | Confidence |
|---|---|---|
| `scripts/repo_map.csv` | Direct GitHub API directory listings (29 repos) | High |
| Initial pattern-matched mapping | Heuristic name-to-repo guesses | Low (multiple miscategorizations corrected) |
| Web-search negative-result heuristic | "Zero hits = custom" | Medium (false positives possible) |

This document supersedes any earlier classifications.
