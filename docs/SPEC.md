# Discord Arbiter Bot — Specification (v0.3)

> Status: **v0.3 — approved by owner 2026-11-29.**
> Bot name: **Arbiter**. Repo: `NexusBetweenVoids/discord-arbiter` (public, AGPL-3.0).
> Updated: 2026-11-29 — incorporates the owner's decisions from the "Arbiter — Pre-build Decisions" doc.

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
  - Progress in `/arbiter status`; one-line public notice when the import finishes ("Imported 412k messages back to 2016").
  - The bot answers normally while importing.
- On startup/reconnect: gap-fill each watched channel from its last stored message.
- **Threads and forum posts** under a watched channel are watched automatically. Each thread/post is its **own isolated context** (never merged with the parent or siblings). Archived threads are not gap-filled.
- Mirrors **edits** and **deletes**: deleted messages are removed from storage and never reach the AI.

### 3.2 Summoning
- `@Arbiter <question>` in a watched channel, or `/ask question:<text>`.
- A Discord **reply** to a bot message only counts as a summon if the message text contains an explicit @mention of the bot (Discord's automatic reply-mention does not count) — **except** a reply by the asked user to the bot's own clarifying question (§4.5) within 5 minutes.
- Bare `@Arbiter` (no text) → infer intent from recent messages / the replied-to message; if unclear, ask (§4.5).
- Summons in non-watched channels → one-line hint to use `/watch` (ephemeral where possible; for @mentions at most once per member and channel every 10 min).

### 3.3 Commands (v1)
| Command | Who | Behaviour |
|---|---|---|
| `@Arbiter …` / `/ask` | anyone | Answer or verdict, 2–3 lines max |
| `/appeal [argument]` | a party in the last verdict | Re-judges the last verdict in this channel; **max 1 appeal per party per verdict**; result labelled final |
| `/tldr` | anyone | Public 1-line gist (≤200 chars) of the current/most recent discussion (naming the 2–3 main topics when several are active); optional `topic` |
| `/tldr-private` | anyone | Same, ephemeral (only the requester sees it) |
| `/summarize` | anyone | Public summary, ≤5 lines / ≤600 chars, covering all topics of the current/most recent conversation (back to a quiet gap > `SUMMARY_GAP_MINUTES`, min. last 30 messages; not the selector's single-topic pick); optional `topic` narrows the whole window via the selector |
| `/summarize-private` | anyone | Same, ephemeral |
| `/recall <query>` | anyone | Answers questions about old history in this channel (e.g. "what did we argue about in 2019?", "when did Bob first mention Elden Ring?"), 2–3 lines with dates; see §4.6 |
| `/aliases list` | anyone | Known nickname → member mappings for this guild |
| `/alias set <member> <alias>` / `/alias remove …` | self for own aliases; Manage Server for others | Manual alias correction |
| `/alias ignore <word>` | Manage Server | Word is never treated as an alias (in-jokes) |
| `/watch`, `/unwatch` | Manage Channels | Channel enrolment |
| `/arbiter status` | Manage Server (ephemeral) | Version/uptime, gateway latency, watched channels (names hidden for channels the admin can't view) + this channel, today's usage/cap, 24 h summons by kind/outcome + latency p50/p95, tokens & cost today/7 d (daily rollups, schema v7), LLM breaker/fallback, DB health, last backup (+ copy) and maintenance, DB/WAL size, free disk (warns < 1 GB or < 10 %) |
| `/arbiter cap [value] [reset]` | Manage Server (ephemeral) | View/set this guild's daily summon cap, 1–`GUILD_DAILY_CAP_MAX` (1000); `reset` clears the override (same setting as the CLI `set-cap`) |
| `/arbiter pause` / `resume` | Manage Server (public confirmation) | Stop/resume answering in this guild (still records) |
| `/arbiter verdicts off\|on` | Manage Server (public confirmation) | Per-channel no-verdicts mode (answers/tldr still work) |
| `/help` | anyone (ephemeral) | ≤8 lines: what Arbiter does + example invocations (incl. @mention); no links |
| `/version` | anyone (ephemeral) | Bot version, git commit, model ids |

Interaction rules: every command defers at once (`thinking`, ephemeral unless its answer is public) except `/help` and `/version`, which answer instantly; no command is left "thinking". Refusals/errors are one line — what happened, then what to do / when — from `arbiter.messages`; on slash commands they are ephemeral (a public deferral is deleted and replaced by a private follow-up). `/arbiter …` (Manage Server) and `/watch`/`/unwatch` (Manage Channels) set `default_member_permissions`; the server-side checks stay. `/alias remove` autocompletes known aliases (own only without Manage Server).

### 3.4 Progress feedback
- Immediately on summon: typing indicator (background, never delays or fails the summon) + 1-line status reply, e.g. `🔍 Reading 143 messages…` → `⚖️ Deliberating…` (the second status only when the selector runs). Status/partial edits never block the pipeline: one editor task per summon sends the newest text, spaced ≥1.25 s apart; the final answer always wins and nothing is edited after it.
- The status message is edited into the final answer. Streaming starts ~1 s after the first visible reply token, with edits at most every 1.5 s (usually ≤2 edits).
- Errors: one line (e.g. `⚠️ The AI provider timed out — try again.`).

### 3.5 Answer format
- Verdict: 2–3 lines. Winner first, then a one-line reason, optionally citing a timestamp/short quote.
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

## 4. AI pipeline

```
summon ─► local candidate window ─► [CALL 1: selector] ─► CALL 2: arbiter ─► filter ─► edit reply
```

### 4.1 Local candidate window (no AI)
Stored messages in this channel/thread within the window (default last 24 h), newest first, up to `MAX_CONTEXT_TOKENS`. Rendered compactly: `#<short-id> HH:MM <name>: <text>`. The window start moves only in coarse steps (time cutoff snapped up to 30 min; a token-budget cut snapped up to 5 min unless that would drop more than a quarter of the budget), so short ids — counted from the window start — and the prompt prefix stay identical between summons a few minutes apart. Prompts put this stable content first and the per-summon fields (summoner, request, topic) last, for providers that cache prompt prefixes.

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
- **Appeal:** `/appeal` by a party re-judges with the appellant's argument added; max one per party per verdict; outcome is final and may flip the result.
- Verdict + quoted text are snapshotted at verdict time; later edits don't re-trigger judgement.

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

| Key | Purpose | Default |
|---|---|---|
| `DISCORD_TOKEN` | Bot token | — (required) |
| `DEV_GUILD_ID` | Instant command sync to the test guild | empty |
| `LLM_BASE_URL` | OpenAI-compatible endpoint | `https://openrouter.ai/api/v1` |
| `LLM_API_KEY` | Key | — (required) |
| `LLM_MODEL` | Arbiter model | exact DeepSeek "flash" id, pinned and verified on OpenRouter at build time |
| `SELECTOR_BASE_URL` / `SELECTOR_API_KEY` / `SELECTOR_MODEL` | Selector; falls back to `LLM_*` | = `LLM_*` |
| `OPENROUTER_PROVIDER_PREFS` | Provider routing, e.g. `data_collection: deny` | deny data collection |
| `LLM_TIMEOUT_SECONDS` | Per-call idle (read) timeout | 30 |
| `LLM_DEADLINE_SECONDS` | Hard total time per LLM call (keep-alives don't extend it); empty/0 = auto: 60 s reasoning off, 180 s on (+1 s per 40 tokens above 1600) | auto |
| `LLM_FALLBACK_MODEL` / `LLM_FALLBACK_BASE_URL` / `LLM_FALLBACK_API_KEY` | Arbiter-call fallback on provider-side failures (not 400/401/403); URL/key default to `LLM_*` | off |
| `LLM_BREAKER_THRESHOLD` / `LLM_BREAKER_WINDOW_SECONDS` / `LLM_BREAKER_COOLDOWN_SECONDS` | Circuit breaker: N consecutive provider failures within the window → fail fast for the cool-off (0 disables) | 5 / 120 / 60 |
| `LLM_FALLBACK_REASONING` | Fallback's reasoning control; empty = inherit `LLM_REASONING` on `LLM_BASE_URL`/OpenRouter URLs, none elsewhere | empty |
| `FORCE_COMMAND_SYNC` | Re-register slash commands on every start (else only when commands, app id or build changed, or daily) | false |
| `DB_STARTUP_CHECK` | `quick` (`PRAGMA quick_check`), `full` (`integrity_check`) or `off`; a damaged DB refuses to start (exit 6) | quick |
| `SELECTOR_TIMEOUT_SECONDS` | Selector / recall-planner timeout; no HTTP retries (the pipeline retries once, then falls back to the recent window / a keyword search) | 10 |
| `LLM_REASONING` | OpenRouter `reasoning` control for both calls: `off`, an effort (`minimal`…`high`), a token cap, or `default` | off |
| `CONTEXT_WINDOW_HOURS` | How far back a summon looks | 24 |
| `IMPORT_FULL_HISTORY` | Import whole history on `/watch` | true |
| `RECALL_MAX_TOKENS` | Cap on recall context | 15000 |
| `MAX_CONTEXT_TOKENS` | Cap on candidate window | 30000 |
| `SELECTOR_SKIP_MESSAGES` / `SELECTOR_SKIP_TOKENS` | Run call 1 when the window exceeds **either**; skip it only when at or below both | 100 / 10000 |
| `VERDICT_CACHE_MINUTES` | Re-ask returns cached verdict | 10 |
| `SUMMARY_GAP_MINUTES` | tldr/summary cover the latest conversation: back to the first quiet gap longer than this (min. last 30 messages) | 45 |
| `LIMITS_ENABLED` | Toggle all usage limits | true |
| `USER_COOLDOWN_SECONDS` | Per-user cooldown | 20 |
| `CHANNEL_COOLDOWN_SECONDS` | Per-channel cooldown | 5 |
| `GUILD_DAILY_REQUEST_CAP` | Per-guild daily summons (overridable per guild via `/arbiter cap`) | 200 |
| `DB_PATH` | SQLite file | `/data/arbiter.sqlite3` |
| `LOG_LEVEL` | Logging | INFO |
| `LOG_FORMAT` | `text` or `json` (one object per line) | text |

`.env.example` committed; `.env` git-ignored.

## 6. Data & privacy
- Local **SQLite** (WAL) on a Docker volume: watched channels/threads, messages, aliases, verdicts (+ snapshots, appeals), usage counters, guild settings.
- **Retention: unlimited.** Messages are kept forever (the group likes looking back years). `/unwatch` stops recording but keeps data; a manual purge is an admin-only maintenance action (CLI script), not a slash command.
- Deletes and edits seen by the bot are mirrored.
- What goes to the AI on a summon: the **selector sees the whole candidate window** (up to `MAX_CONTEXT_TOKENS`); the arbiter sees only the selected messages (or the whole window when the selector is skipped). OpenRouter routing restricted to providers that don't keep data.
- No message content in logs at INFO level.
- Nightly SQLite backup (online `.backup` to `/data/backups`, keep last `BACKUP_KEEP`=7) since data is now long-lived. Every backup is verified (`integrity_check` on the copy) and written atomically (temp file + fsync + rename).

## 7. Indexing for long-lived data
SQLite indexes on `(channel_id, created_at)` and `(guild_id, author_id)`; FTS5 table on message content (kept in sync on insert/edit/delete) for `/recall`. Expected size: well under a few GB even for 10 years of a small server.

## 8. Performance
- Messages pre-stored locally → no Discord history fetch at summon time.
- Typing indicator + status message before any AI call.
- Selector skipped for small windows; compact selector input.
- Persistent HTTP client to the provider.
- Target: first visible feedback < 1 s; final answer typically < 5–8 s (model-dependent).

## 9. Tech stack
**Python 3.12**, `discord.py` 2.x, `openai` SDK, `aiosqlite`, `pydantic-settings`, `pytest` + `pytest-asyncio`, `ruff`. Multi-stage Docker image, non-root user.

## 10. Deployment
- Docker host: `joey@docker` (SSH).
- Image built by GitHub Actions and pushed to **GHCR** (`ghcr.io/nexusbetweenvoids/discord-arbiter`), tagged by version + commit; `/version` reports both.
- A `docker compose` stack on the host, manageable in **Dockhand**, pulling a pinned tag; `.env` and `/data` volume on the host. Restart `unless-stopped`; healthcheck.
- **Ops — backups:** startup catches up a missed nightly backup (newest regular backup > 24 h or none recorded). Before migrating an existing DB, a verified `pre-migrate-v<a>-to-v<b>-<UTC>Z.sqlite3` snapshot is written; if that fails, startup aborts and nothing is migrated. Pre-migrate snapshots are never auto-pruned by age; one per from/to pair is kept and reused if the migration is retried (no copy per restart). Last backup time/file/size/result is kept in the `meta` table (schema v4) and shown in `/arbiter status`, with a warning (and log WARNING) if the last success is > 36 h old; the healthcheck ignores backups (no restart loops). Admin: `backup`, `verify-backup <file>`, `restore <file> [--force]`: refuses while the bot holds its lifetime `flock` on `arbiter.lock` next to the DB (never overridable) or the heartbeat is < 2 min old (`--force` skips only this hint; SIGTERM shutdown removes it), verifies the backup (integrity, schema version not newer than the code), snapshots the current DB to `pre-restore-<UTC>Z.sqlite3` (never pruned), copies the backup into place atomically and removes `-wal`/`-shm`; run with the stack stopped via `docker compose run --rm` (README).
- **Ops — second copy:** optional `BACKUP_COPY_DIR` (a second bind mount): every successful regular backup is copied to `<dir>/<ARBITER_INSTANCE>/` atomically and verified, same retention (only that subfolder is pruned); failures are WARNING + shown in status, never fail the backup. No shell-command hooks from env.
- **Ops — maintenance:** daily after the nightly backup, on a private connection in a worker thread: bounded `PRAGMA optimize`, weekly incremental FTS5 merge (short transactions, time budget), `wal_checkpoint(TRUNCATE)` when the WAL > 64 MB; result + duration in `meta` (`maintenance.last`) and the log. `PRAGMA optimize` on clean shutdown.

## 11. Repository & security
- Public repo `NexusBetweenVoids/discord-arbiter`, **AGPL-3.0**.
- No secrets in repo: `.gitignore` for `.env`, `data/`; pre-commit gitleaks hook.
- **Dependabot** version updates (pip, docker, github-actions), weekly + security updates on.
- **Secret scanning + push protection** on. CodeQL default setup on.
- **Weekly scheduled CI** (plus push/PR): ruff, pytest, `pip-audit`, gitleaks full-history scan.
- README: setup, `.env.example`, Discord bot setup guide, Dockhand deployment.

## 12. Testing
- **Unit:** storage, alias heuristics + AI alias validation parsing, candidate window, selector skip thresholds, prompt rendering, selector JSON validation, output filter, verdict cache, appeal limits, clarify flow, reply-summon rules, limits/cooldowns, thread isolation, history import (resume, rate limits), recall planner + FTS search, **channel isolation** (explicit no-leak tests), **prompt-injection corpus**. LLM mocked.
- **Integration on the test server** (guild `100008860726620160`): the tester bot posts scripted conversations and @mentions Arbiter, asserting on replies. Fake OpenAI-compatible server for deterministic runs + an optional smoke run against the real model.

## 13. Discord application setup (owner)
1. Developer Portal → Arbiter application → Bot → token.
2. Privileged intents: **Message Content** and **Server Members** — *owner unsure these are on; verify before integration tests.*
3. Invite with scopes `bot` + `applications.commands`; permissions: View Channels, Read Message History, Send Messages, Send Messages in Threads, Embed Links.
4. Tester bot: created and invited to the test server ✅.
5. Tokens only in `.env` on the Docker host.

## 14. Out of scope (v1)
Images/attachments/vision, voice, cross-channel/guild context, public distribution, web dashboard, non-English output, per-user opt-out.

## 15. Open questions
None. Spec ready for sign-off.
