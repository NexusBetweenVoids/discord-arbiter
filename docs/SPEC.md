# Discord Arbiter Bot — Specification (v1.0)

> Status: **v1.0 — describes the behaviour implemented on `main` after round 17 (2026-11-30).**
> v0.3 (approved by the owner 2026-11-29, incorporating the "Pre-build Decisions" in
> [PERSONA_REVIEW.md](PERSONA_REVIEW.md)) was refined by rounds 4–16; see §16 History.
> Bot name: **Arbiter**. Repo: `NexusBetweenVoids/discord-arbiter` (public, AGPL-3.0).
>
> Where this spec and the code disagree, the code wins and this file is the bug. Operator
> reference (every setting, command, status field, exit code): [README](../README.md);
> procedures: [RUNBOOK](RUNBOOK.md); undecided points: [OPEN_QUESTIONS](OPEN_QUESTIONS.md).

## 1. Purpose

A self-hosted Discord bot for a handful of small private servers (owner's and friends').
It silently records messages in channels it is told to watch, and when summoned
(slash command or @mention) it figures out what is being asked, picks the relevant part of
the conversation, and gives a **short, decisive** answer — typically settling arguments
("who won the discussion?") by **always picking a winner**.

Not intended for public distribution.

## 2. Core principles

1. **Passive by default.** Reads and stores messages in watched channels; never speaks unless summoned.
2. **No AI unless summoned.** Nothing is sent to an AI model outside a summon or explicit command. Passive work (storage, alias heuristics) is local only.
3. **Strict channel isolation.** A summon only uses messages from the channel (or thread) it was summoned in. Never cross-channel, never cross-guild. Aliases are scoped per guild.
4. **Short output.** Verdicts/answers: max 2–3 lines. Status/quick responses: 1 line.
5. **Always a winner** in a dispute (see §4.4).
6. **Fast.** Minimise latency at every step (§8).
7. **Token-frugal.** Only send what is relevant for the current summon.
8. **English only.** All bot output is English.
9. **Consent by presence.** Being in a watched channel is consent to being logged and judged; there is no per-user opt-out (people can leave the channel). Users are aware of this.

## 3. Functional requirements

### 3.1 Watching channels
- `/watch` — start watching the current channel. `/unwatch` — stop watching (stored data is kept; see §6).
- Restricted to **Manage Channels** or **Administrator**.
- On `/watch` the bot posts a one-line public notice that the channel is now being logged.
- **Full history import on `/watch`:** the channel's entire history, plus its threads/forum posts (including archived ones), is imported in a background job.
  - Newest-first, so recent context is usable within seconds; older history fills in behind it.
  - Respects Discord rate limits; resumable after restarts (checkpoint per channel/thread).
  - Progress in the logs; one-line public notice when the import finishes ("Imported 412k messages back to 2016").
  - The bot answers normally while importing.
- On startup/reconnect: gap-fill each watched channel from its last stored message.
- **Threads and forum posts** under a watched channel are watched automatically. Each thread/post is its **own isolated context** (never merged with the parent or siblings). Archived threads are not gap-filled.
- Mirrors **edits** and **deletes**: deleted messages are removed from storage and never reach the AI in new summons (verdict snapshots: §4.4).

### 3.2 Summoning
- `@Arbiter <question>` in a watched channel, or `/ask question:<text>`.
- A Discord **reply** to a bot message only counts as a summon if the message text contains an explicit @mention of the bot (Discord's automatic reply-mention does not count) — **except** a reply by the asked user to the bot's own clarifying question (§4.5) within 5 minutes.
- Bare `@Arbiter` (no text) → infer intent from recent messages / the replied-to message; if unclear, ask (§4.5).
- Summons in non-watched channels → one-line hint to use `/watch` (ephemeral where possible; for @mentions at most once per member and channel every 10 min). An @mention while the server is paused gets "⏸️ … an admin can run /arbiter resume" with the same throttle.

### 3.3 Commands (v1)
The README's command table (with options) is checked against the registered command tree by
`tests/test_docs.py`. There are no context-menu commands.

| Command | Who | Behaviour |
|---|---|---|
| `@Arbiter …` / `/ask` | anyone | Answer or verdict, 2–3 lines max |
| `/appeal [argument]` | a party the last verdict went against | Re-judges the last verdict in this channel; **max 1 appeal per party per verdict**, only by the losing side (any party when nobody clearly lost); the first ruling is final for everyone |
| `/tldr` | anyone | Public 1-line gist (≤200 chars) of the current/most recent discussion (naming the 2–3 main topics when several are active); optional `topic` |
| `/tldr-private` | anyone | Same, ephemeral (only the requester sees it) |
| `/summarize` | anyone | Public summary, ≤5 lines / ≤600 chars, covering all topics of the current/most recent conversation (back to a quiet gap > `SUMMARY_GAP_MINUTES`, min. last 30 messages; not the selector's single-topic pick); optional `topic` narrows the whole window via the selector |
| `/summarize-private` | anyone | Same, ephemeral |
| `/recall <query>` | anyone | Answers questions about old history in this channel (e.g. "what did we argue about in 2019?", "when did Bob first mention Elden Ring?"), 2–3 lines with dates; see §4.6 |
| `/aliases list` | anyone | Known nickname → member mappings for this guild |
| `/alias set <member> <alias>` / `/alias remove …` | self for own aliases; Manage Server for others | Manual alias correction |
| `/alias ignore <word>` | Manage Server | Word is never treated as an alias (in-jokes) |
| `/watch`, `/unwatch` | Manage Channels | Channel enrolment |
| `/arbiter status` | Manage Server (ephemeral) | Costs only (owner request 2026-11-30): provider + arbiter model, its price (input / output / cache read per M tokens from the price table, else "price unknown"; the selector's too when it differs), and this server's spend today / 7 d / 30 d / all time from the daily rollups (schema v7) — cost, summons, average cost per summon; `≥ $x` when a period has calls without a known price |
| `/arbiter cap [value] [reset]` | Manage Server (ephemeral) | View/set this guild's daily summon cap, 1–`GUILD_DAILY_CAP_MAX` (1000); `reset` clears the override (same setting as the CLI `set-cap`) |
| `/arbiter pause` / `resume` | Manage Server (public confirmation) | Stop/resume answering in this guild (still records) |
| `/arbiter verdicts off\|on` | Manage Server (public confirmation) | Per-channel no-verdicts mode (answers/tldr still work); threads and forum posts inherit their parent's setting unless set in the thread itself |
| `/help` | anyone (ephemeral) | ≤8 lines: what Arbiter does + example invocations (incl. @mention); no links |
| `/version` | anyone (ephemeral) | Bot version, git commit, model ids |

Interaction rules: every command defers at once (`thinking`, ephemeral unless its answer is public) except `/help` and `/version`, which answer instantly; no command is left "thinking". Refusals/errors are one line — what happened, then what to do / when — from `arbiter.messages`; on slash commands refusals and permission/validation errors are ephemeral (a public deferral is deleted and replaced by a private follow-up), while a failure after admission (AI provider error, no answer, internal error) of a command whose answer is public is shown publicly in place of the answer. `/arbiter …` (Manage Server) and `/watch`/`/unwatch` (Manage Channels) set `default_member_permissions`; the server-side checks stay. `/alias remove` autocompletes known aliases (own only without Manage Server).

### 3.4 Progress feedback
- Immediately on summon: typing indicator (background, never delays or fails the summon) + 1-line status reply, e.g. `🔍 Reading 143 messages…` → `⚖️ Deliberating…` (the second status only when the selector runs). Status/partial edits never block the pipeline: one editor task per summon sends the newest text, spaced ≥1.25 s apart; the final answer always wins and nothing is edited after it.
- The status message is edited into the final answer. Streaming starts ~1 s after the first visible reply token, with edits at most every 1.5 s (usually ≤2 edits).
- Errors: one line (e.g. `⚠️ The AI provider timed out — try again.`).

### 3.5 Answer format
- Verdict: 2–3 lines. Winner first, then a one-line reason, optionally citing a timestamp/short quote. Claims are checked against the model's own knowledge: a side whose key claim is factually wrong is marked down for it, and the reason says so briefly with the correct fact.
- Answers states the time span it was based on when that's not obvious (e.g. "based on 14:02–15:40").
- **No pings ever**: `allowed_mentions` = none for all bot output; users referred to by display name.
- Output filter: hard line/char cap; strip any URL not present in the selected source messages; strip mentions.

### 3.6 Content handling
- Message text and links passed raw. Attachments/images/stickers/embeds ignored (rendered as `[image]`/`[attachment]` placeholders).
- Bot messages excluded from context, **except** when a summon replies to an Arbiter verdict: that verdict and its message set are included for the follow-up.

### 3.7 Nickname / alias learning
Per guild, stored in SQLite, viewable via `/aliases list`:
1. **Passive heuristics (no AI):** e.g. a reply to X addressing X by a non-username token → *candidate* alias. Display names/server nicknames are known automatically.
2. **AI-validated, piggybacked:** on every summon the selector already runs; it receives the relevant candidate aliases and (a) confirms/rejects them, (b) reports new alias observations, and (c) **flags alias abuse** (slurs, deliberate poisoning, jokes meant to mislabel someone). When the selector is skipped (small windows), the arbiter call carries the same duties in its one-line JSON trailer. Only AI-confirmed or manual aliases are injected into prompts. No extra AI calls.
3. **Manual:** `/alias set|remove|ignore`. Manual entries always win.
- Alias length cap 32 chars. Verdicts use display names; aliases are only for resolving who's who.

### 3.8 Optional features (merged 2026-11-30, PRs #13–#15, #17, #18; personality added later)
Each has one switch; no schema change (state lives in `meta`).

| Feature | Switch (default) | Behaviour |
|---|---|---|
| Ledger | `/arbiter ledger on\|off` per server; `LEDGER_DEFAULT_ENABLED` (`false`) | `/record [user]`, `/leaderboard [week\|month\|all]` computed from stored verdicts; no AI call, nothing posted unprompted |
| Reaction summon | `REACTION_SUMMON` (`false`), `REACTION_SUMMON_EMOJI` (`⚖️`) | The first ⚖️ on a message in a watched channel summons a judgement anchored there (same rules as a bare `@Arbiter` reply); adds the non-privileged Guild Message Reactions intent |
| Welcome | `WELCOME_MESSAGE` (`false`) | One ≤4-line, ping-free message per server, on join or first `/watch` |
| Guild allowlist | `ALLOWED_GUILD_IDS` (empty = every server) | Only the listed guilds: elsewhere (and in DMs) message/reaction/thread/member events are ignored, slash commands, autocomplete, buttons and modals get one private "🔒 Arbiter isn't enabled on this server." line, a new join is logged and left (no welcome), and startup gap-fill / history import / button sweep skip them. Guilds the bot is already in are only logged (WARNING) at startup, never left automatically |
| Evidence links | `EVIDENCE_LINKS` (`false`) | One code-built jump link to the deciding message under a new verdict (never a model-written URL) |
| Personality | `/arbiter personality [neutral\|spicy\|roast\|based]` per server (Manage Server; no option = view); `PERSONALITY_DEFAULT` (`neutral`) | Tone of every user-facing reply (verdict, answer, tl;dr, summary, clarify, appeal, recall, Why? reason), as a fragment appended **last** to the arbiter system prompt (stable shared prefix; selector and recall planner untouched). `neutral` appends nothing (byte-identical prompts). `spicy`: a sharp, dry-witted friend in the group chat — confident, no hedging, swearing fine, humour from specifics in the chat, deadpan understatement and precise burns, no memes/catchphrases/forced slang (slang only mirroring the chat's own words), no emoji spam, never explains the joke; `roast`: spicy + harsh roast of the loser and a closing roast line; both keep the evidence-based winner. `based`: roast's tone and may pick the more based/funny/contrarian side even when factually wrong (the verdict rules' fact check is relaxed with it), but the verdict must say so in character ("(factually wrong, spiritually correct)"). All keep the functional rules (no @mentions, header/trailer format, length caps; the output filter is unchanged). The fragments are about tone and winner selection only: content safety is left to the model provider and Discord's moderation (owner decision 2026-11-30) |
| Verdict buttons | `VERDICT_BUTTONS` (`true`), `VERDICT_BUTTONS_HOURS` (`24`) | **Appeal** (losing parties only, once each, same gate as `/appeal`) and **Why?** (private stored reason, no AI call) under new verdict replies. **No button may delete, hide or dismiss a verdict**; the retired `arb:v:del:<id>` custom id on older replies only gets a private "no longer available" line and a re-drawn view |

## 4. AI pipeline

```
summon ─► local candidate window ─► [CALL 1: selector] ─► CALL 2: arbiter ─► filter ─► edit reply
```

### 4.1 Local candidate window (no AI)
Stored messages in this channel/thread within the window (default last 24 h), newest first, up to `MAX_CONTEXT_TOKENS`. Rendered compactly: `#<short-id> HH:MM <name>: <text>`. The window start moves only in coarse steps (time cutoff snapped up to 30 min; a token-budget cut snapped up to 5 min unless that would drop more than a quarter of the budget), so short ids — counted from the window start — and the prompt prefix stay identical between summons a few minutes apart. Prompts put this stable content first and the per-summon fields (summoner, request, topic) last, for providers that cache prompt prefixes. System prompts are prefix-stable too: all start with the same security block, all arbiter modes share one core (plus the verdict rules for verdict/appeal/auto), and only the mode's task, limit and trailer request differ at the end.

**Question scope** (no AI, `window.question_scope`): a summon in auto mode that is not a follow-up, clarification or tldr/summary keyword is classified by its text:
- **general** — question-shaped (ends in `?` or starts with what/who/how/explain …), ≥ 3 words, and no reference to the chat: no pronouns (this, that, it, he, we, I, my, you — except "can/could/would you"), past-tense auxiliaries (was, were, did, had), chat words (above, earlier, said, posted, link, video, plan, tonight, chat …), no member name, no `<@…>` mention, not a reply. A false "chat" only costs the bounded slice, so the check leans that way. Gets only the newest `QUESTION_TONE_MSGS` (10) messages, no selector call, question mode (no verdict).
- **chat** — a question that does refer to the chat (or replies to a message). Gets the newest `QUESTION_MAX_MSGS` (100) messages / `QUESTION_MAX_TOKENS` (8k) of the window; with the defaults that is within the selector-skip limits, so the arbiter reads it directly. Answered in question mode (never stores a verdict).
- otherwise (verdict/judgement words such as right, wrong, won, argument, better, vs, true, think, opinion; two members named; catch-up words such as "what did I miss"; recall/re-judge phrasing; vague one- or two-word summons; non-questions) — the normal path below.

Question mode never stores a verdict, whatever the arbiter's header says. On the normal path, a selector intent of `question` (or a follow-up question on a verdict whose messages are gone) caps the selection to the newest `QUESTION_MAX_MSGS` / `QUESTION_MAX_TOKENS` (whatever ids or ranges it named), or to the tone slice when it named none. A failed or empty selection falls back to the newest messages within `SELECTOR_SKIP_MESSAGES` **and** `SELECTOR_SKIP_TOKENS`. Every arbiter call's chat context is finally capped at `MAX_CONTEXT_TOKENS` (the hard ceiling for verdicts, summaries, tldrs and re-judges; a re-judge keeps the original dispute's messages first and cuts later replies). The summon log line records the choice as `scope=` (general | chat | window | selector-question | fallback) and the number of chat messages sent as `context_msgs=`.

Arbiter output: line 1 is a one-line JSON header `{"kind","winner"}`, then the reply, then — on the selector-skip path only, where it is used — a one-line JSON trailer `{"ids":[…],"aliases":{…}}` (so the visible reply starts sooner). The old single-header form with ids/aliases on line 1 is still accepted. Any `{"ids"…`/`{"aliases"…` object is cut out of the reply wherever it appears (fenced, pretty-printed, mid-line) and never shown, also not while streaming; a reply cut off inside its trailer is kept as is (no retry).

### 4.2 Call 1 — Selector (skipped for small windows)
- **Skipped** only when the window is ≤ `SELECTOR_SKIP_MESSAGES` (100) messages **and** ≤ `SELECTOR_SKIP_TOKENS` (10k) tokens (it runs as soon as either limit is exceeded); the arbiter then receives the whole window and does intent inference itself. A local keyword check ("tldr", "tl;dr", "summarize", "summary", "recap") picks the tldr/summary mode and caps before the call; in auto mode the arbiter may also answer with header kind `tldr`/`summary`, whose caps are then applied.
- Otherwise: input = summon text, nearby messages, compact candidate list, candidate aliases. Output (strict JSON, schema-validated):
  - `intent`: verdict | question | tldr | summary | recall | unclear
  - `topic`, `confidence`
  - `message_ids`: relevant ids, may be **non-contiguous across time gaps**; a fully relevant run may be written as an inclusive range `"12-40"`; validated against the candidate set (unknown ids dropped, ranges clamped to it, expansion capped at 5000)
  - `aliases`: confirmations, rejections, new observations, abuse flags

### 4.3 Call 2 — Arbiter
Input: selected messages (chronological, resolved names, confirmed aliases), the question, system prompt with brevity, English-only, winner and safety rules. **Temperature 0.**

### 4.4 Verdict rules
- Real dispute with ≥2 parties → **always exactly one winner**, no draws.
- Asked to judge a single person/claim with no counterparty ("rate X", "is X right?") → the arbiter **constructs the strongest counter-arguments itself** and judges the person against those (still picks a winner: the person or "the counter-argument").
- Factual question → direct answer, no winner.
- **Verdict cache:** same channel + same selected message set within 10 min → returns the cached verdict marked "(already ruled)". No re-rolls.
- **Losers (schema v8):** the arbiter's verdict header names who the ruling goes against (`"losers": [...]`, never bystanders); the names are matched to the verdict's parties and stored. Missing or unmatchable → every party but the matched winner; no matchable winner either → `[]` (no clear loser). Verdicts from before v8 are derived the same way.
- **Appeal:** `/appeal` (or the verdict's Appeal button) re-judges with the appellant's argument added. Only a party the verdict went against may appeal (any party when there is no clear loser); winners, bystanders and the summoner (unless they lost) get a one-line refusal. Max one per party per verdict; the first appeal ruling is final for everyone and may flip the result. **Public:** the appeal's message shows `⚖️ **<name>** appeals:` with the argument quoted (output-filtered, one line, ≤ 500 chars, no mentions), then the final ruling; refusals stay private and never show the argument; an error after admission is shown publicly under it (the appellant keeps the appeal).
- **Final means final:** a summon replying to an appeal ruling, or to a verdict that was appealed, that asks for a re-judgement is refused ("⚖️ That ruling came from an appeal and is final — …"); follow-up questions about it are still answered.
- Verdict + quoted text are snapshotted at verdict time; later edits don't re-trigger judgement. When an appeal or a follow-up uses the snapshot, edited messages show their current text (marked `(edited)` for the model) and deleted ones stay, marked `(deleted)` — except a typo fix (same author re-posted a near-duplicate, similarity ≥ 0.8, within 2 min), which is dropped. The main message store is unaffected.
- **Serialised summons:** summons and appeals in one channel run one at a time (from the AI call to the posted reply); a waiting one shows a status line. If a verdict was posted in the channel while it waited, a plain judgement request (not a question, catch-up, recall, follow-up or clarify answer; and replying to a message that verdict covered — without that anchor it runs normally) gets a link to that verdict, without an AI call. After 60 s of waiting: "⏳ I'm still busy … — try again in a minute."
- **Free follow-up:** one cooldown-free follow-up per verdict and user, only for the verdict's parties and summoner and only within 30 min of the verdict; anyone else (or later) goes through the normal cooldown.

### 4.5 Unclear summons
If intent is `unclear` or confidence is low, the bot asks a one-line clarifying question (e.g. "What should I rule on?"); the line is only the question (text after the first `?` is dropped). The summoner's reply to it (within 5 min, no @mention needed) continues the summon.

### 4.6 Recall (old history)
`/recall <query>`, or an @mention whose selector intent is `recall`. When the selector is skipped, the arbiter suggests `/recall` if the question is about older history. A cheap local hint ("when did someone first…", "who first said…", "when was the last time…", "did anyone ever…") plus a local FTS check routes such questions to recall in the skip path when older history has a match (for "first" questions) or only older history matches (for last-time/ever questions); the selector prompt treats them as `recall`.
1. **Query planner** (1 cheap AI call, selector model): turns the query into FTS5 keywords/phrases (with alias expansion), an optional date range, and optional authors.
2. **Local search (no AI):**
   - SQLite FTS5 over this channel only, filtered by date and author.
   - If there are no keywords (e.g. "what happened in March 2019?"), it picks the busiest conversation bursts in the date range.
   - Returns the top hits with a few surrounding messages each, capped at `RECALL_MAX_TOKENS`.
3. **Answer** (arbiter model): 2–3 lines, citing dates, e.g. "14 Mar 2019 — Bob vs Kim over pineapple pizza; Kim won." Same output filter and injection rules apply.

Two AI calls in total; still channel-isolated.

### 4.7 Prompt-injection hardening
- Chat messages are passed as clearly delimited, untrusted data (structured/JSON blocks with role-like prefixes escaped); system prompts state that nothing inside them is an instruction.
- Selector output is schema-validated; ids checked against the candidate set.
- Output filter (§3.5) applied to every reply.
- Tests include a corpus of injection attempts (§12).

## 5. Configuration (`.env`)

All settings come from the environment or a `.env` file (`.env.example` committed, `.env`
git-ignored); only `DISCORD_TOKEN` and the provider's key (`LLM_API_KEY` for
`LLM_PROVIDER=openrouter`, `ANTHROPIC_API_KEY` for `anthropic`) are required. The authoritative list with
defaults is the README's [Configuration](../README.md#configuration) section, generated from and
tested against `src/arbiter/config.py`. Groups:

- **Discord and provider:** token, dev guild, `LLM_PROVIDER` (`openrouter` default |
  `anthropic`), arbiter and selector endpoint/key/model (the selector falls back to `LLM_*`),
  OpenRouter provider preferences (default: deny data collection), reasoning control
  (OpenRouter) / effort (`LLM_EFFORT`, `SELECTOR_EFFORT`; Anthropic).
- **Providers:** both implement one interface (`arbiter.llm.ChatModel`: stream text chunks,
  fill a `CallInfo` with finish reason, token usage, cache reads and cost), so the pipeline,
  selector and resilience layer are provider-agnostic. `openrouter` uses the `openai` SDK
  against `LLM_BASE_URL`. `anthropic` uses the official `anthropic` SDK (`AsyncAnthropic`,
  `max_retries=0`) against the Messages API: model `claude-opus-5-5` by default
  (`claude-sonnet-5-5`, `claude-haiku-5-5`, `claude-fable-5-2`, `claude-fable-5-1` also priced), explicit `output_config.effort`
  (default `low`), no sampling parameters, no `thinking` field (adaptive thinking can't be
  disabled on these models; thinking blocks are ignored, only text deltas stream), system prompt
  as a cached block (`cache_control: ephemeral`) followed by the uncached personality fragment,
  server-side refusal fallback (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`)
  on Opus/Sonnet 5.5 and Fable 5.2/5.1 only, `max_tokens` = answer budget + 2048 thinking headroom.
  `stop_reason: max_tokens` takes the truncation path; `refusal` is a one-line error (not a
  provider failure: no breaker count, no retry, no fallback). Cost comes from `usage` and a
  price table (per-attempt `usage.iterations` when a server-side fallback ran); unknown model →
  cost unknown.
- **Resilience (round 12):** idle timeouts, hard deadline, fallback model, circuit breaker,
  command-sync forcing, startup database check.
- **Context and pipeline:** window hours, token caps, selector skip thresholds (the selector runs
  when the window exceeds **either** 100 messages or 10k tokens), verdict cache minutes, summary
  gap, recall budget, history import, display timezone.
- **Usage limits:** master switch, user/channel cooldowns, guild daily cap and its upper bound.
- **Storage and logging:** DB path, heartbeat path, backup retention, second backup copy and
  instance folder, log level and format, trusted bot ids (integration tester only).
- **Optional features (§3.8):** `LEDGER_DEFAULT_ENABLED`, `REACTION_SUMMON`,
  `REACTION_SUMMON_EMOJI`, `WELCOME_MESSAGE`, `EVIDENCE_LINKS` (all off by default),
  `VERDICT_BUTTONS` (on) with `VERDICT_BUTTONS_HOURS`, and `PERSONALITY_DEFAULT` (`neutral`).

Invalid values stop the bot at start (exit 2), naming the setting but never its value.

## 6. Data & privacy
- Local **SQLite** (WAL) on a host bind mount (`/data`): watched channels/threads, messages, members, aliases, verdicts (+ snapshots, appeals), usage counters, guild settings, import checkpoints, `meta` (backup/maintenance state, command-sync hash, crash history) and daily metrics rollups (no content). Schema v8, append-only migrations.
- **Retention: unlimited.** Messages are kept forever (the group likes looking back years). `/unwatch` stops recording but keeps data; a manual purge is an admin-only maintenance action (CLI script), not a slash command.
- Deletes and edits seen by the bot are mirrored.
- What goes to the AI on a summon: the **selector sees the whole candidate window** (up to `MAX_CONTEXT_TOKENS`); the arbiter sees only the selected messages (or the whole window when the selector is skipped). OpenRouter routing restricted to providers that don't keep data; with `LLM_PROVIDER=anthropic` the data goes to Anthropic's API under the account's data-retention settings.
- No message content, member names or channel names in logs at any level; HTTP/SQL/gateway libraries are kept at INFO even with `LOG_LEVEL=DEBUG`.
- All files (DB, `-wal`/`-shm`, backups, copies, lock) are owner-only (mode 600; umask 077).
- Summoning does not require Read Message History: without it, the model only sees the summoner's own messages plus the message they replied to or reacted on (also for `/appeal`, `/recall` and the `-private` commands), so the bot never reveals history Discord hides from them. `/watch` requires Manage Channels in the target and a successfully posted consent notice; admin commands re-check Manage Server server-side.
- Nightly SQLite backup (online `.backup` to `/data/backups`, keep last `BACKUP_KEEP`=7) since data is now long-lived. Every backup is verified (`integrity_check` on the copy) and written atomically (temp file + fsync + rename).
- **Deleted data on disk:** `PRAGMA secure_delete=ON` (bot and maintenance connections) zeroes freed pages; the daily maintenance merges the FTS5 index incrementally (short steps; no full-index `'optimize'` under the write lock), which drops deleted messages' index entries. Backups are not rewritten: a deleted message survives in them until they rotate out (`BACKUP_KEEP` days; `pre-migrate-…`/`pre-restore-…` copies are kept until removed by hand).

## 7. Indexing for long-lived data
SQLite indexes on `(channel_id, created_at)` and `(guild_id, author_id)`; FTS5 table on message content (kept in sync on insert/edit/delete) for `/recall`. Expected size: well under a few GB even for 10 years of a small server.

## 8. Performance
- Messages pre-stored locally → no Discord history fetch at summon time.
- Typing indicator + status message before any AI call.
- Selector skipped for small windows; compact selector input.
- Persistent HTTP client to the provider.
- Target: first visible feedback < 1 s; final answer typically < 5–8 s (model-dependent).

## 9. Tech stack
**Python 3.12** managed with `uv`, `discord.py` 2.x, `openai` SDK (OpenRouter), `anthropic` SDK (Anthropic provider), `aiosqlite`, `pydantic-settings`; dev: `pytest` (+ `pytest-asyncio`, `pytest-xdist`, Hypothesis), `ruff`, `pyright` (strict for `src/`). Multi-stage Docker image (digest-pinned bases), non-root uid 10001, read-only root filesystem.

## 10. Deployment
- Docker host: `joey@docker` (SSH).
- Image built by GitHub Actions and pushed to **GHCR** (`ghcr.io/nexusbetweenvoids/discord-arbiter`), tagged by version + commit; `/version` reports both.
- A `docker compose` stack on the host, manageable in **Dockhand**, pulling a pinned tag; `.env` and `/data` volume on the host. Restart `unless-stopped`; healthcheck.
- **Ops — backups:** startup catches up a missed nightly backup (newest regular backup > 24 h or none recorded). Before migrating an existing DB, a verified `pre-migrate-v<a>-to-v<b>-<UTC>Z.sqlite3` snapshot is written; if that fails, startup aborts and nothing is migrated. Pre-migrate snapshots are never auto-pruned by age; one per from/to pair is kept and reused if the migration is retried (no copy per restart). Last backup time/file/size/result is kept in the `meta` table (schema v4), with a log WARNING if the last success is > 36 h old; the healthcheck ignores backups (no restart loops). Admin: `backup`, `verify-backup <file>`, `restore <file> [--force]`: refuses while the bot holds its lifetime `flock` on `arbiter.lock` next to the DB (never overridable) or the heartbeat is < 2 min old (`--force` skips only this hint; SIGTERM shutdown removes it), verifies the backup (integrity, schema version not newer than the code), snapshots the current DB to `pre-restore-<UTC>Z.sqlite3` (never pruned), copies the backup into place atomically and removes `-wal`/`-shm`; run with the stack stopped via `docker compose run --rm` ([RUNBOOK](RUNBOOK.md#restore-from-a-backup)).
- **Ops — second copy:** optional `BACKUP_COPY_DIR` (a second bind mount): every successful regular backup is copied to `<dir>/<ARBITER_INSTANCE>/` atomically and verified, same retention (only that subfolder is pruned); failures are WARNING + shown in status, never fail the backup. No shell-command hooks from env.
- **Ops — resilience (round 12):** every LLM call has an idle timeout and a hard deadline; transient failures are retried once before any output; optional fallback model; circuit breaker; SQLite writes roll back on failure and retry on `database is locked`; storage errors are surfaced in status without crashing; supervised background loops; a crash-loop guard delays Discord login after 3 unclean exits in 15 min. Exit codes: 0 clean, 1 crash, 2 config, 3 token, 4 intents, 5 storage, 6 damaged DB.
- **Ops — observability (round 15):** one `summon` log line per summon (no content), optional JSON logs, persisted daily rollups (cost, summons, unpriced calls) behind `/arbiter status`; rollups older than 400 days are folded into a carry-over row so all-time totals survive.
- **Ops — maintenance:** daily after the nightly backup, on a private connection in a worker thread: bounded `PRAGMA optimize`, daily incremental FTS5 merge (short transactions, time budget), `wal_checkpoint(TRUNCATE)` when the WAL > 64 MB; result + duration in `meta` (`maintenance.last`) and the log. `PRAGMA optimize` on clean shutdown.

## 11. Repository & security
- Public repo `NexusBetweenVoids/discord-arbiter`, **AGPL-3.0**.
- No secrets in repo: `.gitignore` for `.env`, `data/`; pre-commit gitleaks hook.
- **Dependabot** version updates (pip, docker, github-actions), weekly + security updates on.
- **Secret scanning + push protection** on. CodeQL default setup on.
- **Weekly scheduled CI** (plus push/PR): ruff, pyright, pytest (parallel, coverage floor), `pip-audit`, gitleaks full-history scan. Actions pinned to commit SHAs.
- Images multi-arch, cosign keyless-signed, with SBOM and SLSA provenance.
- Docs: README (setup, configuration, commands, operations), [RUNBOOK](RUNBOOK.md), [SECURITY](../SECURITY.md), [CONTRIBUTING](../CONTRIBUTING.md), [CHANGELOG](../CHANGELOG.md).

## 12. Testing
- **Unit:** storage, alias heuristics + AI alias validation parsing, candidate window, selector skip thresholds, prompt rendering, selector JSON validation, output filter, verdict cache, appeal limits, clarify flow, reply-summon rules, limits/cooldowns, thread isolation, history import (resume, rate limits), recall planner + FTS search, **channel isolation** (explicit no-leak tests), **prompt-injection corpus**. LLM mocked.
- **Robustness:** fault injection for the LLM (429/5xx with `Retry-After`, keep-alive-only streams, garbage, resets) and SQLite (locked, disk full), Hypothesis property tests for the output filter, prompts and trailer parsing, a no-network guard, mutation spot checks, and `tests/test_docs.py` keeping the README in sync with the code.
- **Integration on the test server** (guild `100008860726620160`): the tester bot posts scripted conversations and @mentions Arbiter, asserting on replies. Fake OpenAI-compatible server for deterministic runs + an optional smoke run against the real model.

## 13. Discord application setup (owner)
1. Developer Portal → Arbiter application → Bot → token.
2. Privileged intents: **Message Content** and **Server Members** (enabled; without them the bot exits with code 4). `REACTION_SUMMON=true` also subscribes to the non-privileged Guild Message Reactions intent (nothing to enable). Verdict buttons need no intent or permission.
3. Invite with scopes `bot` + `applications.commands`; permissions: View Channels, Read Message History, Send Messages, Send Messages in Threads, Embed Links (integer 274877991936; + Manage Threads to import private archived threads).
4. Tester bot: created and invited to the test server ✅.
5. Tokens only in `.env` on the Docker host.

## 14. Out of scope (v1)
Images/attachments/vision, voice, cross-channel/guild context, public distribution, web dashboard, non-English output, per-user opt-out.

## 15. Open questions
Collected in [OPEN_QUESTIONS.md](OPEN_QUESTIONS.md) (owner questions from the round 9–13 PRs and round 17), each with the current behaviour and whether a later round resolved it.

## 16. History
| Round | PR | Date | Summary |
|---|---|---|---|
| 1–3 | #1–#6 | 2026-11-29 | Core bot per v0.3; live integration harness with a tester bot; long-conversation scenarios and their fixes (reasoning budget, multi-topic summaries, recall routing, one-line clarify) |
| 4 | #7, #8 | 2026-11-29 | No cached verdict on follow-ups; deleted/inaccessible threads (schema v3); timed recall answers; tldr/summary cover the latest conversation (`SUMMARY_GAP_MINUTES`) |
| 5 | #9, #10 | 2026-11-29 | Selector runs when **either** threshold is exceeded; signed multi-arch images with SBOM/provenance |
| 6 | #11 | 2026-11-29 | Verified atomic backups, pre-migration snapshot, catch-up, backup status (schema v4) |
| 7 | #12 | 2026-11-29 | `admin restore` + instance lock, `BACKUP_COPY_DIR`, storage status, nightly maintenance, `/arbiter cap`, SIGTERM handling |
| 8 | #16 | 2026-11-29 | Performance: FTS/query plans (schema v5), non-blocking progress, selector id ranges, cache-stable prompt prefixes |
| 9 | #19, #20 | 2026-11-29/30 | Correctness sweep (12 bugs, schema v6); re-judge/follow-up reuses the verdict's messages |
| 10 | #21 | 2026-11-30 | Security & privacy sweep (13 findings): invisible-Unicode injection, Read Message History check, owner-only files, alias and output-filter hardening |
| 11 | #22 | 2026-11-30 | UX consistency: message catalogue, defer/ephemeral rules, `/help`, autocomplete |
| 12 | #23 | 2026-11-30 | Resilience: LLM deadline/retry/fallback/breaker, DB rollback/busy/full/corrupt (exit 6), supervised loops, crash-loop guard |
| 13 | #24 | open | Prompt & token efficiency + offline eval harness (not merged) |
| 14 | #26 | 2026-11-30 | Test quality: property tests, coverage 92→96 %, mutation check, 6 bugs fixed |
| 15 | #25 | 2026-11-30 | Observability: summon log line, rolling metrics + daily rollups (schema v7), `LOG_FORMAT=json`, compact status |
| 16 | #27 | 2026-11-30 | Code health: pyright strict, broader ruff, module split, dead code removed |
| — | #13, #14, #15, #18, #17 | 2026-11-30 | Optional features (§3.8): ledger, reaction summon, welcome, evidence links (all off) and verdict buttons (on, no delete button) |
| 17 | — | 2026-11-30 | Documentation sweep: README restructure, runbook, open questions, changelog, docs-drift tests |
| — | (this PR) | 2026-11-30 | Owner decisions on open questions 4–20: only the losing side appeals (schema v8), final rulings can't be re-judged, serialised summons per channel, thread verdicts inheritance, no Read Message History requirement (own messages only), refreshed snapshots, `secure_delete` + daily FTS merge, public provider errors, paused hint |

Details per round: [CHANGELOG.md](../CHANGELOG.md).
