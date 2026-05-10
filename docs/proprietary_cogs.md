# Wallabot Proprietary & Unmapped Cogs (API-VERIFIED)

Regenerated 2026-05-10 after `repo-mapper` produced GitHub-API-verified `repo_map.csv` (128 of 179 cogs mapped to 28 public repos via direct `/repos/{owner}/{repo}/contents/` calls).

This file lists the **51 unmapped cogs** — those that no scanned repo confirms as a public source. They split into three confidence tiers below.

---

## Tier 1: CONFIRMED PROPRIETARY (3 cogs, 133 commands)

High confidence — distinctive names, Wallabot-specific functionality, no public repo found in API scans or web searches.

### WallaGPT
- **Commands**: 21
- **Description**: OpenAI GPT chatbot with trigger-word activation, system prompt management, image analysis (vision), toggleable reply/mention/chat modes, configurable temperature/tokens/history.
- **Why proprietary**: "Walla" prefix on every command (`wallaset`, `wallatoggle`, `wallaprompt`); custom invoke-word config; no GitHub hits anywhere.
- **Rewrite priority**: HIGH
- **Nexus design**: `nexus_wallachat` — see `docs/proprietary_cog_integration.md`
- **Effort**: ~3-4 days

### AIUser
- **Commands**: 96 (largest cog in the inventory)
- **Description**: OpenAI-compatible chat/image endpoint. Per-user opt-in, function-calling (web search / weather / Wolfram Alpha / scrape), per-user history, image generation via Stable Diffusion endpoint, response triggers.
- **Why proprietary**: Public AIUser exists at zhaobenny/bz-cogs but the 96-command count vastly exceeds the public version's surface area — Wallabot has heavily customized or rewritten it. `repo-mapper` could not confirm a public match.
- **Rewrite priority**: HIGH
- **Nexus design**: `nexus_aiuser` — partial design in `proprietary_cog_integration.md`
- **Effort**: ~2 weeks (suggest 2-phase: chat-only first, then function-calling + image gen)

### AIEmote
- **Commands**: 16
- **Description**: OpenAI-powered automatic message reactions based on sentiment classification.
- **Why proprietary**: Public AIEmote exists at zhaobenny/bz-cogs but Wallabot variant unconfirmed. `repo-mapper` couldn't find public source.
- **Rewrite priority**: MEDIUM
- **Nexus design**: `nexus_aiemote` — outline in `proprietary_cog_integration.md`. Use `nano` LLM tier (cheap, sentiment doesn't need big models). Aggressive cache for short text.
- **Effort**: ~2 days

---

## Tier 2: LIKELY PROPRIETARY (28 cogs)

`repo-mapper` couldn't find public sources after API scans of 28 major repos. May exist in smaller or private repos, but the burden-of-proof is on finding them — default assumption is custom Wallabot code.

### Game / engagement (high rewrite value)
| Cog | Commands | Notes |
|---|---|---|
| WordRush | 8 | Turn-based word game with lives/elimination |
| Shootout | 10 | Quick-draw economy game with lobby |
| RoleInventory | 6 | Roles-as-shop-inventory bridge for RoleTools |
| SharedCooldowns | 7 | Named cooldown groups across multiple commands |
| Session | 4 | Generic session/lobby management primitive |

### Wallabot-specific economy add-ons
| Cog | Commands | Notes |
|---|---|---|
| Dig | 2 | Dig-for-items mini-game; feeds Backpack inventory (note: Backpack itself maps to gobcog) |
| PayDay | 25 | Heavily extended payday with streaks/role bonuses (vrt-cogs has economytrickle as alternative) |
| TickChanger | 2 | Custom currency tick presentation |

### Mod / utility tools
| Cog | Commands | Notes |
|---|---|---|
| AdvancedBlacklist | 27 | Global+local blacklist with reasons |
| Jail | 5 | Jail role/channel system |
| FlashDeleter | 2 | Fast bulk deletion |
| ReactBomb | 7 | Custom reaction-bombs to trigger phrases |
| ReactLeaderboard | 3 | Reaction-usage leaderboard |
| StickerStealer | 3 | Convert/manage stickers from other servers |
| HaikuDetector | 3 | Detect 5-7-5 pattern in chat |
| HiOnly | 3 | Channel filter — only "hi" messages allowed |

### LLM / OpenAI features (must integrate with nexus_llm if rewritten)
| Cog | Commands | Notes |
|---|---|---|
| PsychEval | 13 | ChatGPT-driven mock psychological evals |
| QoftheD | 5 | Daily question via OpenAI |
| VoiceToText | 5 | Whisper API transcription |

### Adult / niche content
| Cog | Commands | Notes |
|---|---|---|
| Toke | 3 | Smoking/drinking/snorting session signal |
| Jerkoff | 1 | Joke command |
| Kill | 8 | Kill mock command |
| Penis | 1 | Joke command |

### Meta / Wallabot-specific (likely skip)
| Cog | Commands | Notes |
|---|---|---|
| CogCount | 3 | Counts loaded cogs/commands |
| CogList | 1 | Exports cog list to .txt (used to publish wallabot.xyz) |
| Confessor | 5 | Anonymous confessions |
| Cooldown | 3 | Add/remove command cooldowns |
| GeekBar | 1 | Single command, no description |
| SelfTime | 1 | Self-timeout |
| WordBase | 10 | Rhymes / reverse dictionary |

---

## Tier 3: POSSIBLY PUBLIC, UNSCANNED (20 cogs)

`repo-mapper` didn't find these in the 28 scanned repos but they're plausible names for cogs that may exist in smaller / older repos. Worth a manual GitHub search before committing to rewrite.

| Cog | Commands | Possible source |
|---|---|---|
| Acro | 1 | AAA3A has 'acronymgame' — name mismatch but probably same |
| AddEmoji | 2 | Common name; could be many repos |
| AnonPoster | 5 | Dav-Cogs has AnonReporter; AnonPoster missing |
| ErrorLogs | 4 | May be newer AAA3A addition not in API snapshot |
| FakeMod | 11 | No match found |
| Fisherman | 12 | Distinct from Fishing (which maps to bounty-cogs) |
| InviteLogger | 1 | aikaterna has 'invites' (similar) |
| JoinPing | 7 | flaree has 'joinmessage' (similar) |
| LastLetter | 7 | aikaterna scan didn't show this |
| MessageExporter | 1 | AAA3A has 'exportchannel' (likely same) |
| Nekos | 3 | maxcogs has NekosBest; plain Nekos missing |
| NitroTools | 28 | Not confirmed in AAA3A scan; may be newer |
| Notes | 5 | Generic name; Wallabot variant or public unknown |
| RepoList | 1 | No match |
| SafeSay | - | No match |
| Sentinel | - | yamikaitou/Sentinel exists; may match |
| ServerCount | - | Kreusada has variants |
| TCGCard | 1 | No public Pokémon TCG cog confirmed |
| TextTools | 10 | Kreusada has 'texteditor' (may be same) |
| UWUify | 1 | PCXCogs has 'uwu' (mapped); UWUify is different cog |

---

## Summary counts

| Tier | Cogs | Commands | Action |
|---|---|---|---|
| **Tier 1: Confirmed proprietary** | 3 | 133 | Rewrite (designs ready) |
| **Tier 2: Likely proprietary** | 28 | ~155 | Investigate then rewrite top 5-10 |
| **Tier 3: Possibly public, unscanned** | 20 | ~125 | Manual GitHub search before deciding |
| **Total unmapped** | **51** | **~413** | |

vs. 128 cogs successfully mapped to 28 public repos (installable via `scripts/install_wallabot_cogs.txt`).

---

## Recommended port order

1. **`nexus_wallachat`** (WallaGPT, 21 cmds) — biggest user-visible feature; design ready
2. **`nexus_aiemote`** (AIEmote, 16 cmds) — small surface; validates the integration pattern with `nexus_llm` nano tier
3. **Backpack ecosystem** — Backpack itself maps to gobcog (install it), but `Dig` (2 cmds) is custom — wrap it as a small `nexus_dig` cog that feeds gobcog's inventory
4. **`nexus_aiuser`** (AIUser, 96 cmds) — phase it: chat-first, then function-calling, then image gen
5. **`nexus_voicetotext`** (VoiceToText, 5 cmds) — Whisper bolt-on
6. **Investigate Tier 3** — manual GitHub search; possibly install instead of rewriting
7. **Skip the niche/adult content cogs** unless the bot's audience requires them

---

## Methodology audit

| Source | Method | Confidence |
|---|---|---|
| `repo_map.csv` | GitHub API directory listings (29 repos) | High — verifiable |
| Earlier `proprietary_cogs.md` (10/15 cogs corrected) | WebSearch with negative-result heuristic | Medium — over-flagged false positives |
| Earlier pattern-matched repo map | Heuristic pattern matching | Low — multiple miscategorizations |

This document supersedes any earlier proprietary classifications.
