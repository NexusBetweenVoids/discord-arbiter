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
the conversation, and gives a **short, decisive** answer. Most summons are questions and get an
answer; asked to settle an argument ("who won the discussion?") it **always picks a winner**.

Not intended for public distribution.

## 2. Core principles

1. **Passive by default.** Reads and stores messages in watched channels; never speaks unless summoned.
2. **No AI unless summoned.** Nothing is sent to an AI model outside a summon or explicit command. Passive work (storage, alias heuristics) is local only.
3. **Strict channel isolation.** A summon only uses messages from the channel (or thread) it was summoned in. Never cross-channel, never cross-guild. Aliases are scoped per guild.
4. **Short output.** Verdicts/answers: max 2–3 lines; tl;drs and summaries grow with the amount of chat (§3.5). Status/quick responses: 1 line.
5. **Answer by default; always a winner when asked to rule** (see §4.4).
6. **Fast.** Minimise latency at every step (§8).
7. **Enough context first.** A question gets the whole window; input cost is secondary to a right answer (owner decision 2026-12-27, reversing the 2026-11-30 question cap).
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
- Bare `@Arbiter` (no text) → answers the question in the replied-to message, else the summoner's own latest message if it asks something, else asks (§4.5). It never yields a verdict: nobody asked for one (a ⚖️ reaction, §3.8, does ask).
- Summons in non-watched channels → one-line hint to use `/watch` (ephemeral where possible; for @mentions at most once per member and channel every 10 min). An @mention while the server is paused gets "⏸️ … an admin can run /arbiter resume" with the same throttle.

### 3.3 Commands (v1)
The README's command table (with options) is checked against the registered command tree by
`tests/test_docs.py`. There are no context-menu commands.

| Command | Who | Behaviour |
|---|---|---|
| `@Arbiter …` / `/ask` | anyone | Answer, or a verdict when the summoner asks for one; 2–3 lines max |
| `/appeal [argument]` | a party the last verdict went against | Re-judges the last verdict in this channel; **max 1 appeal per party per verdict**, only by the losing side (any party when nobody clearly lost); the first ruling is final for everyone |
| `/tldr` | anyone | Public gist of the current/most recent discussion: 1 line (≤200 chars) for a short chat, up to 6 lines for a long one (§3.5); optional `topic` and `period` (`auto`, `1h`, `6h`, `today`, `24h`, `3d`, `7d`) |
| `/tldr-private` | anyone | Same, ephemeral (only the requester sees it) |
| `/summarize` | anyone | Public summary, 5–12 lines by the amount of chat (§3.5), covering all topics of the current/most recent conversation, or of the chosen `period`; optional `topic` narrows it |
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
- **Limits** live in one table (`arbiter.reply_limits`), used for the prompt, the streamed partials, header kinds and the final cut. Tl;drs / summaries scale with the estimated tokens of chat covered: ≤ 1.5k → 1 line, 200 chars / 5 lines, 600; ≤ 10k → 3, 550 / 8, 1100; more → 6, 1000 / 12, 1700 (the model is asked for a little less in the larger sizes). Everything fits Discord's 2000 characters.
- A leading ⚖️ is stripped by code from any reply that is not a verdict.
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
| Reaction summon | `REACTION_SUMMON` (`false`), `REACTION_SUMMON_EMOJI` (`⚖️`) | The first ⚖️ on a message in a watched channel summons a judgement anchored there (as replying to it with "who's right?"); adds the non-privileged Guild Message Reactions intent |
| Welcome | `WELCOME_MESSAGE` (`false`) | One ≤4-line, ping-free message per server, on join or first `/watch` |
| Guild allowlist | `ALLOWED_GUILD_IDS` (empty = every server) | Only the listed guilds: elsewhere (and in DMs) message/reaction/thread/member events are ignored, slash commands, autocomplete, buttons and modals get one private "🔒 Arbiter isn't enabled on this server." line, a new join is logged and left (no welcome), and startup gap-fill / history import / button sweep skip them. Guilds the bot is already in are only logged (WARNING) at startup, never left automatically |
| Evidence links | `EVIDENCE_LINKS` (`false`) | One code-built jump link to the deciding message under a new verdict (never a model-written URL) |
| Personality | `/arbiter personality [neutral\|spicy\|roast\|based]` per server (Manage Server; no option = view); `PERSONALITY_DEFAULT` (`neutral`) | Tone of every user-facing reply (verdict, answer, tl;dr, summary, clarify, appeal, recall, Why? reason), as a fragment appended **last** to the arbiter system prompt (stable shared prefix; selector and recall planner untouched). `neutral` appends nothing (byte-identical prompts). `spicy`: a sharp, dry-witted friend in the group chat — confident, no hedging, swearing fine, humour from specifics in the chat, deadpan understatement and precise burns, no memes/catchphrases/forced slang (slang only mirroring the chat's own words), no emoji spam, never explains the joke; `roast`: spicy + harsh roast of the loser and a closing roast line; both keep the evidence-based winner. `based`: roast's tone and may pick the more based/funny/contrarian side even when factually wrong (the verdict rules' fact check is relaxed with it), but the verdict must say so in character ("(factually wrong, spiritually correct)"). All keep the functional rules (no @mentions, header/trailer format, length caps; the output filter is unchanged). The fragments are about tone and winner selection only: content safety is left to the model provider and Discord's moderation (owner decision 2026-11-30) |
| Verdict buttons | `VERDICT_BUTTONS` (`true`), `VERDICT_BUTTONS_HOURS` (`24`) | **Appeal** (losing parties only, once each, same gate as `/appeal`) and **Why?** (private stored reason, no AI call) under new verdict replies. **No button may delete, hide or dismiss a verdict**; the retired `arb:v:del:<id>` custom id on older replies only gets a private "no longer available" line and a re-drawn view |

## 4. AI pipeline

```
question ─► window ─► arbiter ─► filter ─► edit reply                       (1 call)
                         └─ need_history ─► planner ─► local search ─► recall answer (3 calls)
ruling   ─► window ─► [selector, big windows] ─► arbiter ─► filter ─► edit reply (1–2 calls)
tl;dr    ─► latest conversation or period ─► arbiter ─► filter ─► edit reply  (1 call)
```

### 4.1 Local candidate window (no AI)
Stored messages in this channel/thread within the window (default last 24 h), newest first, up to `MAX_CONTEXT_TOKENS`. Rendered compactly: `#<short-id> HH:MM <name>: <text>`. The window start moves only in coarse steps (time cutoff snapped up to 30 min; a token-budget cut snapped up to 5 min unless that would drop more than a quarter of the budget), so short ids — counted from the window start — and the prompt prefix stay identical between summons a few minutes apart. Prompts put this stable content first and the per-summon fields (time, summoner, request, topic) last, for providers that cache prompt prefixes. System prompts are prefix-stable too: all start with the same security block, all arbiter modes share one core (plus the verdict rules for verdict/appeal/auto), and only the mode's task, limit and trailer request differ at the end.

**What a summon gets** (owner decision 2026-12-27):
- **Question** (the default: every mention or `/ask` that is not a tldr/summary keyword or a clear ruling request) — the whole window, straight to the arbiter in one call. The model decides whether the chat matters; nothing is cut on a guess that a question is "general". `QUESTION_MAX_MSGS`, `QUESTION_MAX_TOKENS` and `QUESTION_TONE_MSGS` can cap it again; their defaults are larger than any window (not `0`, which older images read as "no messages").
- **Ruling** — recognised locally only when unmistakable (`window.ruling_request`: "judge/settle/rule on this", "who's right", "who won (the … argument)", "rate X's take", "whose fault"), a ⚖️ reaction, or a re-judge of a verdict. A big window goes through the selector (§4.2). The arbiter still decides whether it is one.
- **Any other wording or language** — the arbiter may return a verdict, but before anything is shown or stored `Pipeline.asks_for_ruling` asks a tiny separate call that sees **only the summoner's words**. Not confirmed (or the check fails) → answered in question mode, where code never stores a verdict. A chat message therefore cannot bring about a verdict.
- **Tl;dr / summary** — without a `period`: the latest conversation of the window, back to the first gap over `SUMMARY_GAP_MINUTES` (90) that no Discord reply bridges (a reply to the burst right before a gap continues it), at least 30 messages. With a `period` (option, or in the mention: "last 3 days", "tldr 24h", "since Monday", "since 14:30", "this morning", "last weekend", "Friday's chat" …; at most 7 days; `arbiter.periods`): everything in it. A period never starts in the future: "tonight" just after midnight is the evening before. A request that is **nothing but** a catch-up ("what did I miss?", "catch me up since Friday") is a summary request; without a time it covers the last 24 h, not just the latest conversation. A question about somebody's summary ("did Kim read the summary?", "where is the summary Kim posted?") is a question. Anything more ("did I miss something, why is Kim mad?", "what's happening tonight?", "what happened in the last race?") is a question with the whole window, which the model may still answer with a summary; a time named in a question never narrows the window. A `topic` is narrowed by the arbiter itself. Up to `SUMMARY_MAX_TOKENS` (120k); if older messages had to be left out, or the start was moved up to 7 days ago, code appends a line saying what was covered; also when the request names a time that isn't understood.

A message the summon **replies to** is always included, with up to 10 messages before and after it, even when it is older than the window; so are the messages of a verdict a follow-up question is about. They are kept first when `MAX_CONTEXT_TOKENS`, the ceiling of every answer, verdict and re-judge, cuts. The summon log line records `scope=` (window | history | selector-question | fallback | capped | general) and the number of chat messages sent as `context_msgs=`.

Arbiter output: line 1 is a one-line JSON header `{"kind","winner"}`, then the reply, then — on the selector-skip path only, after a verdict or with alias findings — a one-line JSON trailer `{"ids":[…],"aliases":{…}}` (so the visible reply starts sooner). Any other object of exactly the header's shape (a known `kind` and only header/trailer keys; for `need_history` any keys; also malformed JSON) is cut out of the text too, also from streamed partials: a late `need_history` still starts the search while one is allowed (replacing what was streamed), and a late, malformed or missing verdict header never makes a verdict: when a ruling was asked for (and the reply looks like one, not like a plain answer), the call is repeated once, and if no proper header comes the reply is shown as a plain answer (nothing stored, no buttons, no appeal), like any reply without a header. If the chat itself contains such an object, one inside a line is a quote: no signal, shown as "(a JSON snippet)". Other JSON stays. The old single-header form with ids/aliases on line 1 is still accepted. Any `{"ids"…`/`{"aliases"…` object is cut out of the reply wherever it appears (fenced, pretty-printed, mid-line) and never shown, also not while streaming; a reply cut off inside its trailer is kept as is (no retry).

### 4.2 Call 1 — Selector (skipped for small windows)
- Only for rulings. **Skipped** when the window is ≤ `SELECTOR_SKIP_MESSAGES` (100) messages **and** ≤ `SELECTOR_SKIP_TOKENS` (10k) tokens (it runs as soon as either limit is exceeded); the arbiter then receives the whole window and does intent inference itself. A local keyword check ("tldr", "tl;dr", "summarize", "summary", "recap") picks the tldr/summary mode before the call; in auto mode the arbiter may also answer with header kind `tldr`/`summary`, whose caps are then applied.
- Otherwise: input = summon text, nearby messages, compact candidate list, candidate aliases. Output (strict JSON, schema-validated):
  - `intent`: verdict | question | tldr | summary | recall | unclear (decided by the summon text only; `question` → the whole window, answered; `recall` → §4.6, with the planner's approval)
  - `topic`, `confidence`
  - `message_ids`: relevant ids, may be **non-contiguous across time gaps**; a fully relevant run may be written as an inclusive range `"12-40"`; validated against the candidate set (unknown ids dropped, ranges clamped to it, expansion capped at 5000)
  - `aliases`: confirmations, rejections, new observations, abuse flags

### 4.3 Call 2 — Arbiter
Input: selected messages (chronological, resolved names, confirmed aliases), the question, system prompt with brevity, English-only, winner and safety rules. **Temperature 0.**

### 4.4 Verdict rules
- **Only on request.** A verdict needs the summoner to ask for one (§4.1). "Is X better than Y?", "is Kim right?", "what do you think of …" and "did Kim or Bob book it?" are questions: the answer may say plainly who or what is correct, without ⚖️, a stored verdict or an appeal.
- Asked to rule on a real dispute with ≥2 parties → **always exactly one winner**, no draws.
- Asked to rate a single person/claim with no counterparty ("rate X's take") → the arbiter **constructs the strongest counter-arguments itself** and judges the person against those (still picks a winner: the person or "the counter-argument").
- Factual question → direct answer, no winner.
- **Basis:** the messages a verdict is stored with, whose authors are its parties, are the selector's pick or the ids in the arbiter's trailer. Without either (the selector failed, no ids), they are the messages of the winner and losers the header names, else the newest; never more than 200.
- **Verdict cache:** same channel + same selected message set within 10 min → returns the cached verdict marked "(already ruled)". No re-rolls.
- **Losers (schema v8):** the arbiter's verdict header names who the ruling goes against (`"losers": [...]`, never bystanders); the names are matched to the verdict's parties and stored. Missing or unmatchable → every party but the matched winner; no matchable winner either → `[]` (no clear loser). Verdicts from before v8 are derived the same way.
- **Appeal:** `/appeal` (or the verdict's Appeal button) re-judges with the appellant's argument added. Only a party the verdict went against may appeal (any party when there is no clear loser); winners, bystanders and the summoner (unless they lost) get a one-line refusal. Max one per party per verdict; the first appeal ruling is final for everyone and may flip the result. **Public:** the appeal's message shows `⚖️ **<name>** appeals:` with the argument quoted (output-filtered, one line, ≤ 500 chars, no mentions), then the final ruling; refusals stay private and never show the argument; an error after admission is shown publicly under it (the appellant keeps the appeal).
- **Final means final:** a summon replying to an appeal ruling, or to a verdict that was appealed, that asks for a re-judgement is refused ("⚖️ That ruling came from an appeal and is final — …"); follow-up questions about it are still answered.
- Verdict + quoted text are snapshotted at verdict time; later edits don't re-trigger judgement. When an appeal or a follow-up uses the snapshot, edited messages show their current text (marked `(edited)` for the model) and deleted ones stay, marked `(deleted)` — except a typo fix (same author re-posted a near-duplicate, similarity ≥ 0.8, within 2 min), which is dropped. The main message store is unaffected.
- **Serialised summons:** summons and appeals in one channel run one at a time (from the AI call to the posted reply); a waiting one shows a status line. If a verdict was posted in the channel while it waited, a clear ruling request (`ruling_request` or a ⚖️ reaction; not a follow-up or clarify answer; and replying to a message that verdict covered — without that anchor it runs normally) gets a link to that verdict, without an AI call. After 60 s of waiting: "⏳ I'm still busy … — try again in a minute."
- **Free follow-up:** one cooldown-free follow-up per verdict and user, only for the verdict's parties and summoner and only within 30 min of the verdict; anyone else (or later) goes through the normal cooldown.

### 4.5 Unclear summons
If it can't tell what is wanted, the bot asks a one-line clarifying question ("What do you want to know?"; for a ruling with nothing to rule on, "What should I rule on?"); the line is only the question (text after the first `?` is dropped). The summoner's reply to it (within 5 min, no @mention needed) continues the summon.

### 4.6 Recall (old history)
`/recall <query>`, or automatically for a mention or `/ask`:
- **The window doesn't hold the answer.** The arbiter replies with only the header `{"kind":"need_history"}`; the bot stops reading, shows nothing of it, and searches everything older than the window through the path below. Because the arbiter had read the chat when it said so, the planner (which sees no messages: only the summoner's question, the date and the channel members' names and nicknames) must confirm with `about_chat` that the question is about this chat; otherwise, or when the planner fails, nothing is searched and the question is answered from the window. At most one search per summon (also after an unasked verdict was turned down); the prompt after it no longer offers it. If nothing was searched, the reply only speaks of the recent messages. Nothing found → "I couldn't find anything about that in this channel's history". Without Read Message History only the member's own messages are used, exactly as with `/recall`.
- **Plainly about the past.** A local hint ("when did someone first…", "who first said…", "when was the last time…", "did anyone ever…") plus a local FTS check goes straight to recall when older history has a match (for "first" questions) or only older history matches (for last-time/ever questions).
1. **Query planner** (1 cheap AI call, selector model): turns the query into FTS5 keywords/phrases (with alias expansion), an optional date range, and optional authors.
2. **Local search (no AI):**
   - SQLite FTS5 over this channel only, filtered by date and author.
   - If there are no keywords (e.g. "what happened in March 2019?"), it picks the busiest conversation bursts in the date range.
   - Returns the top hits with a few surrounding messages each, capped at `RECALL_MAX_TOKENS`.
3. **Answer** (arbiter model): 2–3 lines, citing dates, e.g. "14 Mar 2019 — Bob vs Kim over pineapple pizza; Kim won." Same output filter and injection rules apply.

Two AI calls in total (three when the arbiter asked for it); still channel-isolated.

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
  `max_retries=0`) against the Messages API: model `claude-opus-5-6` by default (needs 30-day data retention)
  (`claude-sonnet-5-6`, `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`, `claude-fable-5-2`, `claude-fable-5-1` also priced), explicit `output_config.effort`
  (default `low`), no sampling parameters, no `thinking` field (adaptive thinking can't be
  disabled on these models; thinking blocks are ignored, only text deltas stream), system prompt
  as a cached block (`cache_control: ephemeral`) followed by the uncached personality fragment,
  server-side refusal fallback (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`)
  on Opus/Sonnet 5.6 and 5.5 and Fable 5.2/5.1 only, `max_tokens` = answer budget + 2048 thinking headroom.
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
- What goes to the AI on a summon: the whole candidate window (up to `MAX_CONTEXT_TOKENS`) for a question, or the period (up to `SUMMARY_MAX_TOKENS`) for a tl;dr/summary; for a ruling in a big window the selector sees the window and the arbiter the selected messages. An automatic history search adds the excerpts it found. OpenRouter routing restricted to providers that don't keep data; with `LLM_PROVIDER=anthropic` the data goes to Anthropic's API under the account's data-retention settings.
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
- One AI call for questions, tl;drs and most rulings; the selector only for rulings in big windows.
- Persistent HTTP client to the provider.
- Target: first visible feedback < 1 s; final answer typically < 5–8 s (model-dependent); a history search or a summary of several days takes longer.
- A summon is stopped after 120 s in total (a constant in `arbiter.pipeline`; an `LLM_DEADLINE_SECONDS` over 110 raises it to 10 s more), whatever number of calls it makes: "timed out", or during a history search that it isn't in the recent messages and the search took too long. Nothing is stored and no quota is used. Appeals make one call and keep the per-call deadline. Each arbiter call ends sooner (at most 110 s; with a fallback model, after 50 s without any text), so the circuit breaker and the fallback see a provider that only sends keep-alives.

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
| — | (this PR) | 2026-12-27 | Question first: answers by default, rulings only on request, whole window for questions, automatic history search, tl;dr/summary periods and scaled length, Opus 5.6 |

Details per round: [CHANGELOG.md](../CHANGELOG.md).
