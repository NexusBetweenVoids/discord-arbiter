<div align="center">

# ⚖️ Arbiter

**The self-hosted Discord bot that settles arguments in two lines — and always picks a winner.**

</div>

Your group chat has been arguing about the GPU for forty minutes. Mention `@Arbiter` and it
reads the thread, finds the part that matters, and rules: who's right, why, done. It runs on
your own box with your own API key, keeps the chat history in a local SQLite file, and gives
each side exactly one `/appeal` — after that, the ruling stands.

<div align="center">

[![CI](https://github.com/NexusBetweenVoids/discord-arbiter/actions/workflows/ci.yml/badge.svg)](https://github.com/NexusBetweenVoids/discord-arbiter/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-green)](LICENSE)

</div>

**Contents:** [What it does](#what-it-does) · [Quick start](#quick-start) ·
[Discord setup](#discord-setup) · [Configuration](#configuration) · [Commands](#commands) ·
[How it works](#how-it-works) · [Privacy & data](#privacy--data) · [Operations](#operations) ·
[Development](#development) · [License](#license)

More docs: [design spec](docs/SPEC.md) · [operator runbook](docs/RUNBOOK.md) ·
[open questions](docs/OPEN_QUESTIONS.md) · [changelog](CHANGELOG.md) ·
[contributing](CONTRIBUTING.md) · [security](SECURITY.md)

## What it does

- **Records quietly.** Channels enrolled with `/watch` (plus their threads and forum posts,
  each its own isolated context) are logged to a local SQLite file. The whole history is
  imported in the background, newest first; gaps are filled after restarts. Edits and deletes
  are mirrored.
- **Answers only when summoned.** `@Arbiter …` or `/ask` → a 2–3 line answer, from the last 24
  hours of the chat or from general knowledge. When the recent chat doesn't hold the answer it
  searches the older history itself, and says so when there is nothing there either.
- **Rules when you ask for it.** "Who's right?", "settle this", "rate my take", "whose fault is
  it?" get a verdict: exactly one winner, a lone take is judged against the strongest
  counter-argument. Anything else, such as "is X better than Y?" or "is Kim right?", gets a plain
  answer. A mention without text answers the message it replies to, or your own last question,
  and otherwise asks what you want to know; it never produces a verdict.
- **Catches you up.** `/tldr` and `/summarize` cover the current conversation, or a period you
  pick (the last hour up to 7 days; "@Arbiter tldr of the last 3 days",
  "summarise yesterday" or "what did I miss since Monday?" work too;
  any other question stays a question). A short chat
  gets one line, a busy week up to 12. `/recall` searches the channel's entire history (keywords, dates, authors).
- **No re-rolls.** The same messages within 10 minutes return the cached verdict
  "(already ruled)". Whoever a verdict went against may `/appeal` once (everyone in the
  dispute when nobody clearly lost); the appeal ruling is final and can't be re-judged.
- **Has a personality** (per server, `/arbiter personality`): `neutral` (the original terse
  referee), `spicy` (blunt, dry wit), `roast` (spicy + roasts the loser) or `based` (roast +
  may rule on vibes over facts — and says so).
- **Learns nicknames** per server ("Al" = Alice) without extra AI calls; admins can correct
  them with `/alias`.
- **Safe by default.** Never pings anyone, never posts links that weren't in the chat, treats
  chat text as untrusted data (prompt-injection hardening), stays inside the channel it was
  asked in, and keeps every file owner-only.
- **Bounded.** Per-user and per-channel cooldowns, a per-server daily cap, a hard deadline on
  every AI call, an optional fallback model and a circuit breaker.

## Quick start

Images: `ghcr.io/nexusbetweenvoids/discord-arbiter` (multi-arch, signed; tags `main`,
`sha-<commit>`, and `vX.Y.Z` / `X.Y` on releases). Run a pinned `sha-…` or `vX.Y.Z` tag, never
`main`.

1. Set up the Discord application ([Discord setup](#discord-setup)) and get an
   [OpenRouter](https://openrouter.ai) (or other OpenAI-compatible) API key, or an
   [Anthropic API](https://platform.claude.com) key for `LLM_PROVIDER=anthropic`.
2. Create the data folder, owned by the container's non-root uid **10001**:

   ```sh
   sudo mkdir -p /opt/discord-arbiter/data && sudo chown 10001:10001 /opt/discord-arbiter/data
   ```

3. Deploy [deploy/compose.yaml](deploy/compose.yaml) with at least `ARBITER_TAG`,
   `DISCORD_TOKEN` and `LLM_API_KEY` set (or `LLM_PROVIDER=anthropic` and
   `ANTHROPIC_API_KEY`):

   ```sh
   cd deploy && cp ../.env.example .env   # fill in ARBITER_TAG, DISCORD_TOKEN, LLM_API_KEY
   docker compose up -d && docker compose logs -f
   ```

4. In Discord, run `/watch` in a channel, then try `@Arbiter who's right?` or `/help`.

**Dockhand.** On the owner's Docker host the stack is managed in Dockhand (environment
**home**, stack **discord-arbiter**): paste `deploy/compose.yaml` and set the variables in
Dockhand's env editor. The compose file passes every setting through explicitly, so no `.env`
file is needed (one next to it is still read if present). Step-by-step deploy, rollback and
restore: [docs/RUNBOOK.md](docs/RUNBOOK.md).

The container runs as uid 10001 with a read-only root filesystem, no capabilities and
`no-new-privileges`, restarts `unless-stopped`, and is healthy while the bot touches
`/data/heartbeat` (every 30 s while connected; stale after 3 minutes).

## Discord setup

1. [Developer Portal](https://discord.com/developers/applications) → **New Application** →
   **Bot** → reset/copy the token into `DISCORD_TOKEN`. Keep it only on the Docker host.
2. On the same page enable the privileged intents **Message Content Intent** and **Server
   Members Intent**. Without them the bot exits with code 4 and names both. With
   `REACTION_SUMMON=true` the bot also subscribes to **Guild Message Reactions** — not
   privileged, nothing to switch on and no extra invite permission.
3. Invite it with scopes `bot` + `applications.commands` and permissions integer
   **274877991936** = View Channels, Send Messages, Send Messages in Threads, Embed Links,
   Read Message History:

   ```
   https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot+applications.commands&permissions=274877991936
   ```

   Optional: add **Manage Threads** (integer **292057861120**) to import *private* archived
   threads.
4. Optional: set `DEV_GUILD_ID` to a test server for instant command registration. Global
   commands can take up to an hour to appear the first time.

## Configuration

Settings come from the environment (or a `.env` file next to the process; see
[.env.example](.env.example)). Empty values mean the default. Only `DISCORD_TOKEN` and the
provider's key are required: `LLM_API_KEY` with `LLM_PROVIDER=openrouter` (the default),
`ANTHROPIC_API_KEY` with `LLM_PROVIDER=anthropic`. An invalid value stops the bot at start with
exit code 2 and the name of the offending setting (never its value).

### Discord and AI provider

| Variable | Default | Meaning |
|---|---|---|
| `DISCORD_TOKEN` | required | Bot token |
| `DEV_GUILD_ID` | empty | Register slash commands in this server only (instant); empty = global |
| `WELCOME_MESSAGE` | `false` | Post one ≤ 4-line, ping-free welcome per server (what is stored and for how long, how to summon, `/arbiter pause`): when the bot joins (system channel, else the first channel it can post in) or, failing that, on the server's first `/watch` (in that channel). Remembered in the `meta` table, so never twice |
| `ALLOWED_GUILD_IDS` | empty | Comma-separated server (guild) ids Arbiter works in; empty = every server. See [Guild allowlist](#guild-allowlist) |
| `LLM_PROVIDER` | `openrouter` | `openrouter`: any OpenAI-compatible endpoint at `LLM_BASE_URL` (OpenRouter by default). `anthropic`: the Anthropic API directly through the official `anthropic` SDK ([Anthropic provider](#anthropic-provider)); the selector and the fallback model use it too |
| `LLM_BASE_URL` | `https://openrouter.ai/api/v1` | OpenAI-compatible endpoint for the arbiter call (`openrouter` only) |
| `LLM_API_KEY` | empty | Key for `LLM_BASE_URL`; required with `LLM_PROVIDER=openrouter` |
| `ANTHROPIC_API_KEY` | empty | Anthropic API key; required with `LLM_PROVIDER=anthropic` |
| `LLM_MODEL` | empty | Arbiter model; empty = `deepseek/deepseek-v4.1-flash-1017` (`openrouter`, a pinned snapshot of DeepSeek V4.1 Flash) or `claude-opus-5-6` (`anthropic`). With `anthropic` an OpenRouter-style `vendor/model` id is a config error |
| `LLM_EFFORT` | `low` | `anthropic` only: `output_config.effort` of the arbiter call and the fallback: `low`, `medium`, `high`, `xhigh`, `max`. `low` keeps replies fast (chat bot); `medium` is better quality but slower. With `LLM_FALLBACK_MODEL` set, a call that has shown no text after 50 s goes to the fallback, and that time includes thinking: at `high` and above set `LLM_DEADLINE_SECONDS`, which turns this cut-off off |
| `SELECTOR_BASE_URL` | empty | Selector / recall-planner endpoint; empty = `LLM_BASE_URL` (`openrouter` only) |
| `SELECTOR_API_KEY` | empty | Selector key; empty = `LLM_API_KEY` (`openrouter` only) |
| `SELECTOR_MODEL` | empty | Selector model; empty = `LLM_MODEL` (e.g. `claude-haiku-5-5` for a cheaper, faster selector) |
| `SELECTOR_EFFORT` | empty | `anthropic` only: effort of the selector / recall planner; empty = `LLM_EFFORT` |
| `OPENROUTER_PROVIDER_PREFS` | `{"data_collection": "deny"}` | OpenRouter `provider` routing object (JSON). Empty = the default; `{}` = send none. Sent only to `LLM_BASE_URL` and OpenRouter URLs |
| `LLM_REASONING` | `off` | OpenRouter `reasoning` control for both calls: `off`, `minimal`/`low`/`medium`/`high`, a reasoning-token cap (e.g. `512`), or `default` (send nothing). Reasoning tokens count against each call's output budget; models with mandatory reasoning need `minimal` or a cap. Ignored with `anthropic` (use `LLM_EFFORT`) |

#### Anthropic provider

`LLM_PROVIDER=anthropic` calls the Anthropic Messages API with the official SDK
(`AsyncAnthropic`), never through an OpenAI-compatible shim. Recommended models:
`claude-opus-5-6` (the default), `claude-sonnet-5-6`, `claude-haiku-5-5` (exact ids, no date
suffix). `claude-opus-5-5` and `claude-sonnet-5-5` stay supported. **Opus 5.6 requires 30-day
data retention** on the Anthropic account (Opus 5.5 and Sonnet 5.6 don't): an organization with
zero data retention gets a 400 and should set `LLM_MODEL=claude-opus-5-5`. `claude-fable-5-2` (and the previous `claude-fable-5-1`) are also priced, at a higher
cost per token (Fable needs 30-day data retention on the account: a ZDR org gets a 400). Every request sets `output_config.effort` explicitly (`LLM_EFFORT` / `SELECTOR_EFFORT`)
and sends no `temperature`/`top_p`/`top_k` and no `thinking` field: these models think
adaptively (Opus and Sonnet 5.6 / 5.5 can't turn it off), effort is the control, and only text
reaches Discord. The stable system prompt
is sent first with a prompt-cache breakpoint; a server's personality comes after it, so all
servers share the cached prefix (the summon log line's `cached_tokens` counts cache reads).
Opus and Sonnet 5.6 / 5.5 and Fable (`claude-fable-5-2`, `claude-fable-5-1`)
requests opt in to Anthropic's server-side refusal fallback (`fallbacks: "default"`); `claude-haiku-5-5` has none. A refusal that still comes back
is a one-line error in Discord; it is not a provider failure, so it is not retried and never
goes to `LLM_FALLBACK_MODEL`. With `anthropic`, `SELECTOR_BASE_URL`/`_API_KEY`,
`LLM_FALLBACK_BASE_URL`/`_API_KEY` and the reasoning settings are ignored (a warning at start
names any that are set). Cost is computed from the response's token usage with a price
table (another model id: cost unknown, nothing breaks):

| Model | Input | Output | Cache read | Cache write (5 min) |
| --- | --- | --- | --- | --- |
| `claude-opus-5-6`, `claude-opus-5-5` | $4 | $20 | $0.20 | $5 |
| `claude-sonnet-5-6`, `claude-sonnet-5-5` | $2 | $10 | $0.10 | $2.50 |
| `claude-haiku-5-5` (prompt ≤ 100K) | $0.10 | $0.50 | $0.01 | $0.125 |
| `claude-haiku-5-5` (prompt > 100K) | $0.50 | $2.50 | $0.05 | $0.625 |
| `claude-fable-5-2` | $8 | $40 | $0.20 | $10 |
| `claude-fable-5-1` | $10 | $50 | $0.25 | $12.50 |
| `claude-opus-5`, `claude-opus-4-8` (fallback targets) | $5 | $25 | $0.50 | $6.25 |
| `claude-sonnet-5` (fallback target) | $2 | $10 | $0.20 | $2.50 |

USD per million tokens. The models a server-side fallback can land on are in the table, so
a declined call stays priced; any other model leaves that call's cost unknown. Retries, the
deadlines, the circuit breaker and `LLM_FALLBACK_MODEL` (another Claude model) work exactly as
with OpenRouter; the SDK's own retries are off.

### Resilience

| Variable | Default | Meaning |
|---|---|---|
| `LLM_TIMEOUT_SECONDS` | `30` | Idle (read) timeout of the arbiter call |
| `SELECTOR_TIMEOUT_SECONDS` | `10` | Idle timeout of the selector / recall planner (no HTTP retries; the pipeline retries once, then falls back) |
| `LLM_DEADLINE_SECONDS` | `0` (auto) | Hard total time per LLM call; SSE keep-alives don't extend it. `0`/empty = 60 s with reasoning off, 180 s with it on, +1 s per 40 tokens above a 1600-token budget, but at most 110 s so that a stuck provider reaches the circuit breaker. With `LLM_FALLBACK_MODEL` set, a model that has sent no text after 50 s is given up for the fallback (not with an explicit deadline). A whole summon, however many calls it takes, is stopped after 120 s (or 10 s more than this value, if that is higher) with a one-line error, so it can't hold its channel for minutes. The selector gets max(30 s, 3 × its timeout) |
| `LLM_FALLBACK_MODEL` | empty | Fallback model for the arbiter call on provider-side failures (5xx, 429, 404, timeouts, unreachable); never on 400/401/403/413. Empty = off |
| `LLM_FALLBACK_BASE_URL` | empty | Fallback endpoint; empty = `LLM_BASE_URL` (`openrouter` only; with `anthropic` the fallback is another Claude model on the same API) |
| `LLM_FALLBACK_API_KEY` | empty | Fallback key; empty = `LLM_API_KEY` (`openrouter` only) |
| `LLM_FALLBACK_REASONING` | empty | Fallback's reasoning control (values as `LLM_REASONING`); empty = inherit on `LLM_BASE_URL`/OpenRouter URLs, none elsewhere |
| `LLM_BREAKER_THRESHOLD` | `5` | Consecutive provider failures that open the circuit breaker; `0` disables it |
| `LLM_BREAKER_WINDOW_SECONDS` | `120` | Window in which those failures must happen |
| `LLM_BREAKER_COOLDOWN_SECONDS` | `60` | How long summons fail fast (or go straight to the fallback) before one probe call |
| `FORCE_COMMAND_SYNC` | `false` | Re-register slash commands on every start (normally only when they, the app id or the build changed, or once a day) |
| `DB_STARTUP_CHECK` | `quick` | Database check before anything writes: `quick` (`PRAGMA quick_check`), `full` (`integrity_check`) or `off`. A damaged file → exit 6 |

### Context and pipeline

| Variable | Default | Meaning |
|---|---|---|
| `CONTEXT_WINDOW_HOURS` | `24` | How far back a summon looks |
| `MAX_CONTEXT_TOKENS` | `30000` | Token cap on the candidate window, and the hard ceiling on the chat context of every answer, verdict and re-judge. Estimated at ~4 characters per token; Claude counts roughly 1.5× as many |
| `SELECTOR_SKIP_MESSAGES` | `100` | Rulings only: the selector, an extra AI call that finds the dispute, runs when the window has more messages than this **or** … |
| `SELECTOR_SKIP_TOKENS` | `10000` | … more tokens than this; it is skipped only when the window is within both. Questions, tl;drs and summaries never use it. When the selector fails or names nothing, the whole window is used |
| `QUESTION_MAX_MSGS` | `100000` | A question gets at most the newest this many messages of the window. The default is larger than any window: no cap |
| `QUESTION_MAX_TOKENS` | `1000000` | Same, in tokens. The default is no cap either |
| `QUESTION_TONE_MSGS` | `100000` | A question that looks standalone ("what's the capital of France?") gets only the newest this many messages (`0` = none). With the default the model decides whether the chat matters. `100` / `8000` / `10` for these three restore the caps used before 2026-12-27 |
| `VERDICT_CACHE_MINUTES` | `10` | The same message set within this time returns the cached verdict |
| `EVIDENCE_LINKS` | `false` | Proposal: append a jump link to the one deciding message under each new verdict ([details](#commands)) |
| `SUMMARY_GAP_MINUTES` | `90` | Without a `period`, `/tldr` and `/summarize` cover back to the first quiet gap longer than this that nobody replied across (at least the last 30 messages, at most the window) |
| `SUMMARY_MAX_TOKENS` | `120000` | Token cap (estimated like `MAX_CONTEXT_TOKENS`) on the chat one tl;dr or summary reads. When a period holds more, the newest part is covered and the reply says from when. Lower it for a model with a context window under ~500k tokens, or for faster long summaries |
| `REACTION_SUMMON` | `false` | Reacting with `REACTION_SUMMON_EMOJI` on a message in a watched channel summons a judgement anchored there ([details](#commands)); adds the non-privileged Guild Message Reactions intent |
| `REACTION_SUMMON_EMOJI` | `⚖️` | The summon emoji; a custom emoji may be given as `<:name:id>`, `name:id`, its id or name. Empty = `⚖️` |
| `RECALL_MAX_TOKENS` | `15000` | Token cap on the excerpts `/recall` sends to the model |
| `IMPORT_FULL_HISTORY` | `true` | Import a channel's whole history on `/watch` |
| `DISPLAY_TIMEZONE` | `UTC` | IANA timezone for HH:MM timestamps shown to the model and in answers |
| `VERDICT_BUTTONS` | `true` | **Appeal** / **Why?** buttons under each new verdict reply; no button removes a verdict ([details](#commands)) |
| `VERDICT_BUTTONS_HOURS` | `24` | How long those buttons work before they are removed (> 0, at most 336) |

### Usage limits

| Variable | Default | Meaning |
|---|---|---|
| `LIMITS_ENABLED` | `true` | Master switch for all limits below |
| `USER_COOLDOWN_SECONDS` | `20` | Per-user cooldown between summons |
| `CHANNEL_COOLDOWN_SECONDS` | `5` | Per-channel cooldown |
| `GUILD_DAILY_REQUEST_CAP` | `200` | Summons per server per UTC day (override per server with `/arbiter cap`) |
| `GUILD_DAILY_CAP_MAX` | `1000` | Upper bound for `/arbiter cap <value>` |
| `LEDGER_DEFAULT_ENABLED` | `false` | `/record` and `/leaderboard` in servers that never ran `/arbiter ledger on\|off` (opt-in: off until an admin turns it on; see [Commands](#commands)) |
| `PERSONALITY_DEFAULT` | `neutral` | Reply tone in servers that never ran `/arbiter personality`: `neutral`, `spicy`, `roast` or `based` ([details](#commands)) |

### Storage, backups and logging

| Variable | Default | Meaning |
|---|---|---|
| `DB_PATH` | `/data/arbiter.sqlite3` | SQLite database; backups go to `backups/` next to it |
| `HEARTBEAT_PATH` | empty | Heartbeat file for the healthcheck; empty = `heartbeat` next to `DB_PATH` |
| `BACKUP_KEEP` | `7` | Nightly backups kept (pre-migrate / pre-restore copies are never pruned) |
| `BACKUP_COPY_DIR` | empty | Existing directory (e.g. a NAS bind mount) that receives a verified copy of each nightly backup; empty = off |
| `ARBITER_INSTANCE` | `arbiter` | Subfolder of `BACKUP_COPY_DIR` this instance writes and prunes |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `LOG_FORMAT` | `text` | `text` or `json` (one object per line) |
| `TRUSTED_BOT_IDS` | empty | Comma-separated bot user ids treated like humans — only for the integration tester bot |

### Guild allowlist

`ALLOWED_GUILD_IDS=111,222` (comma-separated server ids, spaces allowed; a non-numeric entry
stops the bot at start with exit code 2) limits Arbiter to those servers. Empty (the default)
changes nothing. With a list set:

- Messages (mentions, replies, recording), ⚖️ reactions and thread/member events from other
  servers — and DMs — are ignored. Edits and deletions still reach already stored messages.
- Slash commands, autocomplete, verdict buttons and the appeal form from other servers (or a
  DM) only get a private "🔒 Arbiter isn't enabled on this server."
- Added to another server: logged and the bot leaves it at once (no welcome message).
- At startup the active list is logged (INFO) and servers the bot is already in but that are
  not on it are listed as a WARNING — they are **not** left automatically, so a typo can't make
  the bot kick itself out; remove it there by hand.
- Background work (startup gap-fill, history import, verdict-button sweep) skips them.

### Deployment variables

Read by [deploy/compose.yaml](deploy/compose.yaml) or baked into the image, not by the bot's
settings:

| Compose variable | Default | Meaning |
|---|---|---|
| `ARBITER_TAG` | required | Image tag to run (`sha-<commit>` or `vX.Y.Z`) |
| `ARBITER_DATA_DIR` | `/opt/discord-arbiter/data` | Host folder bind-mounted at `/data` (owned by 10001:10001) |
| `ARBITER_VERSION` | image build arg | Version shown by `/version` |
| `GIT_COMMIT` | image build arg | Commit shown by `/version` |

## Commands

| Command | Options | Who | What |
|---|---|---|---|
| `/ask` | `question` | anyone | Same as `@Arbiter …`: an answer, or a verdict when you ask for one, 2–3 lines |
| `/appeal` | `argument` | whoever the last verdict went against | Re-judge the last verdict once; your argument and the final ruling are posted publicly |
| `/tldr` | `topic`, `period` | anyone | Gist of the current conversation, or of a `period`: last hour, 6 hours, today, 24 hours, 3 days, 7 days (public). One line, up to 6 for a lot of chat |
| `/tldr-private` | `topic`, `period` | anyone | Same, only you see it |
| `/summarize` | `topic`, `period` | anyone | Summary of the current conversation or of a `period` (public): up to 5 lines, up to 12 for a lot of chat |
| `/summarize-private` | `topic`, `period` | anyone | Same, only you see it |
| `/recall` | `query` | anyone | Questions about old history in this channel, answered with dates |
| `/aliases list` | — | anyone | Known nickname → member mappings (only you see it) |
| `/alias set` | `member`, `alias` | yourself; Manage Server for others | Add a nickname for a member |
| `/alias remove` | `member`, `alias` | yourself; Manage Server for others | Remove a nickname (autocompletes) |
| `/alias ignore` | `word` | Manage Server | Never treat a word as a nickname (in-jokes) |
| `/watch` | `channel` | Manage Channels | Start logging a channel, forum or thread (default: this one) and import its history |
| `/unwatch` | `channel` | Manage Channels | Stop logging (stored data is kept) |
| `/arbiter status` | — | Manage Server (ephemeral) | Current model, its price and this server's spend ([fields](#arbiter-status)) |
| `/arbiter cap` | `value`, `reset` | Manage Server (ephemeral) | View or set this server's daily summon cap (1–`GUILD_DAILY_CAP_MAX`); `reset` returns to `GUILD_DAILY_REQUEST_CAP` |
| `/arbiter pause` | — | Manage Server (public) | Stop answering in this server (still records) |
| `/arbiter resume` | — | Manage Server (public) | Resume answering |
| `/arbiter verdicts` | `mode` | Manage Server (public) | `off`: no winners in this channel (answers and summaries still work); `on`. Threads follow their parent unless set in the thread |
| `/arbiter ledger` | `mode` | Manage Server (ephemeral) | Turn `/record` + `/leaderboard` `on`/`off` in this server (default `LEDGER_DEFAULT_ENABLED`, off) |
| `/arbiter personality` | `mode` | Manage Server (view ephemeral, change public) | View the tone, or set it: `neutral`, `spicy`, `roast`, `based` (default `PERSONALITY_DEFAULT`) |
| `/record` | `user`, `private` | anyone (when the ledger is on) | Wins / losses / appeals won / current streak from stored verdicts |
| `/leaderboard` | `period` | anyone (when the ledger is on) | Top 10 by verdicts won: `week`, `month` or `all` (plain names, no pings) |
| `/help` | — | anyone (ephemeral) | What Arbiter does, with examples |
| `/version` | — | anyone (ephemeral) | Version, git commit and model ids |

There are no context-menu commands. Options are optional except `question`, `query`,
`member`, `alias`, `word` and `mode`.

**Mentions.** `@Arbiter <question>` in a watched channel works like `/ask`; a bare `@Arbiter`
infers the question from recent messages or the message it replies to. Replying to an Arbiter
message only summons it if the reply text contains an explicit `@Arbiter` (Discord's automatic
reply-ping doesn't count) — except when answering its clarifying question within 5 minutes.
`@Arbiter why?` in reply to a verdict follows up on that verdict.

**Ledger.** `/record` and `/leaderboard` are computed from stored verdicts only (no AI call,
nothing posted unprompted). A verdict counts when its named winner matches one of its parties;
the winner gets a win and every other party a loss. A verdict and its appeal are one dispute:
when the appeal names a winner, that result replaces the original (an appeal is *won* when the
appellant wins after having lost). `week`/`month` mean the last 7/30 days. The per-server switch
is stored in the `meta` table (no schema change).

**Personality** (`/arbiter personality [mode]`, default `PERSONALITY_DEFAULT=neutral`) sets
the tone of every reply in the server — verdicts, answers, tl;drs, summaries, clarifying
questions, appeal rulings, `/recall` answers and the **Why?** reason. `neutral` is the original
voice (its prompts are unchanged). `spicy` is a sharp, dry-witted friend in the group chat:
confident, no both-sidesing, swearing allowed, humour from what people actually said rather than
memes or stock slang; `roast` adds a roast of the loser and a closing roast line. Both still
pick the evidence-backed winner — only the wording changes. `based` is roast's tone and may
pick the more based, funny or contrarian side even when it is factually wrong, but must say
so in the verdict (e.g. "⚖️ Bob wins (factually wrong, spiritually correct)"); such verdicts
count in the ledger like any other. Every personality keeps the functional rules (no pings, the
header/trailer format, the length caps) and the output filter; content moderation is left to the
model provider and Discord (owner decision: extra content rules made the replies worse). Only an admin can change
it (chat text can't). Stored in the `meta` table (no schema change); verdicts cached before a
change are not re-served as "(already ruled)". `/help` shows the current one.

**Reaction summon** (optional, `REACTION_SUMMON=true`): reacting with ⚖️
(`REACTION_SUMMON_EMOJI`) on a message in a watched channel works like replying to that message
with a bare `@Arbiter` — the reactor is the summoner, the reacted message is the anchor, and the
same pause / Read Message History / cooldown / daily-cap rules apply (cooldown and cap refusals
are posted as a reply; the rest is silent; without Read Message History the model only sees the
reactor's own messages and the reacted-on one). Only the first ⚖️ on a message triggers (remembered
in the `meta` table for 7 days); reactions by bots, on Arbiter's own messages, on messages older
than 7 days, or in unwatched channels are ignored.

**Evidence links** (proposal, off; `EVIDENCE_LINKS=true`) append one line under each new
verdict: `🔗 Deciding message: <https://discord.com/channels/…>` (no embed). The arbiter only
names the deciding message by its hidden short id; the bot maps it to the real message and
builds the link itself, and only for a message of this channel that the arbiter was shown.
Anything else (no id, a range, an unknown id) means no line. Cached "(already ruled)" replies
and appeals have no link.

**Verdict buttons** (on by default; `VERDICT_BUTTONS=false` turns them off) put two buttons
under each new verdict reply: **Appeal** (only those the verdict went against, once each — same
rules as `/appeal`, with an optional argument in a pop-up) and **Why?** (a private one-line reason the
arbiter wrote into its hidden header at verdict time; no extra AI call). There is deliberately
no button to delete, hide or dismiss a verdict; a 🗑 left on a reply posted by an earlier
version only answers privately "no longer available" and the buttons are re-drawn without it.
Appeals are public, from the button or `/appeal`: the appeal's message starts with
`⚖️ **<name>** appeals:` and the argument as a quote, then the final ruling below it, so the
whole channel sees what was argued and what came of it. The argument passes the same filter
as the arbiter's output (no pings, links, invites, headings, invisible characters or
trailer JSON; markdown escaped; folded onto one line; at most 500 characters). Refusals —
not on the losing side, already appealed, already final, cooldown, daily cap, paused, buttons
expired or off — stay private one-liners and never show the argument. An error after the
appeal was admitted (e.g. the AI provider timed out) is shown publicly under the argument, and
the appellant keeps their appeal.
Buttons survive restarts and are removed after `VERDICT_BUTTONS_HOURS`; their state lives in
the `meta` table. No new permissions or intents.

**Replies and refusals** are one line saying what happened and what to do next (`⏳ Cooldown:
try again in 12s.`, `🛑 Daily limit reached (200/200) — resets 00:00 UTC (in 3h 12m).`); on
slash commands only you see refusals and permission errors. A failure of the AI provider
(`⚠️ The AI provider timed out — try again.`) on a public command (`/ask`, `/appeal`, `/tldr`,
…) is shown publicly, where the answer would have been. An @mention while the server is paused
gets one line (`⏸️ … an admin can run /arbiter resume`) at most once per member and channel
every 10 minutes, like the "not watching this channel" hint. Every fixed string lives in
[src/arbiter/messages.py](src/arbiter/messages.py). `/arbiter …`, `/watch` and `/unwatch` are
hidden from members without Manage Server / Manage Channels and checked again server-side.

**Follow-ups and re-judging.** Reply to a verdict with `@Arbiter why?` to ask about it. The
verdict's parties and its summoner get one such follow-up per verdict free of the cooldown
within 30 minutes of the verdict; anyone else, or later, goes through the normal cooldown.
`@Arbiter judge it again` re-judges a verdict — except an appeal ruling or a verdict that was
appealed: those are final (`⚖️ That ruling came from an appeal and is final — …`).

**One summon at a time per channel.** Summons (and appeals) in the same channel run one after
the other; a waiting one shows `⚖️ Waiting for the summon before this one…`. If a verdict on
the same dispute was posted while it waited, a "who's right?" that replies to one of that
verdict's messages gets a link to it instead of a second AI call (without such a reply it runs
normally). A summon that can't start within 60 s gets `⏳ I'm still busy … —
try again in a minute.`

**Without Read Message History** a member can still summon (and appeal) in a watched channel,
but the model then only sees that member's own messages plus the message they replied to (or
reacted on) — never history Discord hides from them.

**Verdicts off** (`/arbiter verdicts off`) is per channel; threads and forum posts follow their
parent channel unless `/arbiter verdicts` was run in the thread itself.

## How it works

- **Ingest.** Every message in a watched channel or thread is stored (text only; attachments
  become `[image]`/`[attachment]` placeholders). Edits update, deletes remove. Other bots are
  ignored.
- **Window.** A summon loads the last `CONTEXT_WINDOW_HOURS` of *this* channel or thread, up to
  `MAX_CONTEXT_TOKENS`, rendered compactly with short ids (`#12 14:02 Bob: …`). No Discord
  history fetch at summon time.
- **Selector (call 1).** For larger windows a cheap model picks the relevant (possibly
  non-contiguous) messages, the intent and alias feedback. Small windows skip it.
- **Arbiter (call 2).** The answer model gets only the selected messages and strict rules
  (brevity, one winner, English, untrusted data), at temperature 0, and streams the reply.
- **Filter and deliver.** Line/char caps, mentions stripped, links only if they appeared in
  the source messages, internal ids removed; sent with no pings. The status line
  (`🔍 Reading 143 messages…` → `⚖️ Deliberating…`) is edited into the answer.
- **Recall** is separate: a planner call turns the question into an FTS5 query over the
  channel's whole history, then the arbiter answers from the excerpts.

```mermaid
flowchart LR
    D[Discord message / slash command] --> I[Ingest → SQLite + FTS5]
    S[Summon] --> L{Limits, permissions,\nwatched?}
    L -->|refused| R[One-line reply]
    L --> W[Candidate window\nthis channel only]
    W -->|large| SEL[Selector call]
    W -->|small| ARB
    SEL --> ARB[Arbiter call\nstreamed]
    ARB --> F[Output filter] --> O[Edited reply\nno pings]
    I -.-> W
```

Design details: [docs/SPEC.md](docs/SPEC.md).

## Privacy & data

- **What is stored** (SQLite, WAL mode, on `/data`): watched channels and threads, messages
  (author id and name, text, timestamps, reply links) with a full-text index, member names, aliases,
  verdicts with a snapshot of the judged messages, appeals, daily usage counters, per-server
  settings, import checkpoints and daily metrics rollups (counts, tokens, cost — no content).
- **Retention: unlimited.** `/unwatch` stops recording but keeps the data. To delete a channel's
  data use `python -m arbiter.admin purge-channel <channel_id> --yes` (irreversible; nightly
  backups keep it for up to `BACKUP_KEEP` days).
- **Edits and deletes are mirrored.** Deleted messages are removed from the message table and
  the full-text index and never reach the AI in new summons. On disk, SQLite's
  `secure_delete` overwrites the freed pages with zeros, and the daily maintenance merges the
  full-text index incrementally, which drops the deleted messages' index entries. **Backups
  are not rewritten:** a deleted message stays in the nightly backups (and the
  `BACKUP_COPY_DIR` copy) until they rotate out, i.e. for up to `BACKUP_KEEP` days (default 7);
  `pre-migrate-…` / `pre-restore-…` copies are never pruned automatically.
- **Verdict snapshots** keep the messages a verdict was based on. When an appeal or a
  follow-up uses one, edited messages show their current text (marked "edited" for the AI) and
  deleted ones are kept, marked "deleted" — except a typo fix (the author re-posted a nearly
  identical message within ~2 minutes), which is dropped.
- **What reaches the AI:** nothing outside a summon or command. The selector sees the candidate
  window; the arbiter sees only the selected messages (or the whole small window). OpenRouter
  requests ask for providers that don't keep data (`OPENROUTER_PROVIDER_PREFS`).
- **Permissions checks:** a summoner without Read Message History in the channel only gets
  answers built from their own messages and the one they replied to / reacted on;
  `/watch` checks Manage Channels in the *target* channel and refuses unless the consent
  notice can be posted there; admin commands re-check Manage Server server-side.
- **Files are owner-only:** the database, its `-wal`/`-shm`, backups and `BACKUP_COPY_DIR`
  copies are mode 600 (umask 077; `backups/` is 700).
- **Logs** never contain message content, member names or channel names, at any level
  (`LOG_LEVEL=DEBUG` adds token counts and timings; the HTTP/SQL/gateway libraries stay at INFO).
- **Backups:** nightly at 03:00 UTC to `/data/backups` (verified, atomic), the last
  `BACKUP_KEEP` kept, optionally copied to `BACKUP_COPY_DIR`. Plan disk space for roughly
  `(BACKUP_KEEP + 1) × database size`.

Consent is by presence: `/watch` posts a public notice, and there is no per-user opt-out.

## Operations

Day-to-day procedures (deploy, rollback, restore, failure playbook, secret rotation) are in
[docs/RUNBOOK.md](docs/RUNBOOK.md). Reference:

### Logs

Written to stderr (`docker logs discord-arbiter`), one logger per module (`arbiter.<module>`).
**DEBUG** detail (each LLM call's tokens/finish reason) · **INFO** lifecycle (start, login,
command sync, backups, maintenance, migrations) plus exactly one `summon` line per summon ·
**WARNING** degraded but working (retry, fallback, selector fallback, failed copy, stale
backup) · **ERROR** needs attention (auth, circuit open, backup failed, storage errors).
Identical WARNING/ERROR lines within 60 s are collapsed into `… (repeated N× in the last 60 s)`.

`LOG_FORMAT=text`: `2026-11-30 01:29:07,865 INFO arbiter.telemetry: summon …`.
`LOG_FORMAT=json`: one object per line with `ts` (UTC ISO 8601), `level`, `logger`, `msg`, the
structured fields and `exc` (traceback) — for Loki, Vector or `jq`.

The summon line (logger `arbiter.telemetry`) is the source of every metric:

```
summon kind=verdict path=selector guild=1000 channel=111 window_msgs=212 window_tokens=11873 scope=window context_msgs=14 selector_ms=812 ttft_ms=1430 total_ms=4210 prompt_tokens=9120 completion_tokens=310 cached_tokens=4096 cost=0.00123 model=deepseek/deepseek-v4.1-flash-1017 fallback=false llm_calls=2 outcome=ok
```

| Field | Meaning |
|---|---|
| `kind` | `verdict`, `question`, `tldr`, `summary`, `recall`, `appeal`, `clarify`, `follow-up`; for refusals what was asked for |
| `path` | `skip` (no selector), `selector`, `rejudge` (reply to a verdict), `cached`, `direct` (`/recall`, `/appeal`), `none` (refused) |
| `guild`, `channel` | ids only — never names or content |
| `window_msgs`, `window_tokens` | candidate window (recall: excerpts; appeal: messages re-read) |
| `scope` | why the chat context has its size: `window` (the whole window, the selector's pick for a ruling, or the summarised period), `history` (not in the window: older history was searched), `selector-question` (the selector said it is no ruling after all), `fallback` (selector failed: whole window), `capped` / `general` (only when `QUESTION_*` caps are set); `-` for `/recall` and `/appeal` |
| `context_msgs` | chat messages sent to the arbiter call |
| `selector_ms`, `ttft_ms`, `total_ms` | selector call, first streamed token, whole summon (ms) |
| `prompt_tokens`, `completion_tokens`, `cached_tokens` | summed over all LLM calls of the summon |
| `cost` | USD when the provider reports it (OpenRouter `usage.cost`) or it is computed from the price table (`LLM_PROVIDER=anthropic`), else `-` |
| `model`, `fallback`, `llm_calls` | answering model, whether the fallback answered, number of calls |
| `outcome` | `ok`, `error:<kind>` (`llm_timeout`, `llm_rate_limited`, `llm_auth`, `llm_unreachable`, `llm_http_<status>`, `llm_empty`, `llm_unexpected`, `summon_timeout` (the summon's overall limit), `circuit_open`, `no_answer`, `discord`, `internal`, `deliver`, `cancelled`) or `refused:<kind>` (`not_watched`, `no_history`, `paused`, `cooldown`, `channel_cooldown`, `daily_cap`, `verdicts_off`, `empty_window`, `no_verdict`, `appeal_final`, `not_party`, `already_appealed`) |

### `/arbiter status`

Ephemeral, Manage Server only. Just the costs: the current model, its price and what this server
has spent.

```
**Arbiter costs** · anthropic · model `claude-opus-5-6`
Price: $4.00 in · $20.00 out · $0.20 cache read per 1M tokens
Selector `claude-haiku-5-5`: $0.10 in · $0.50 out · $0.01 cache read per 1M tokens ($0.50 / $2.50 above 100k prompt tokens)
Spend in this server (UTC days):
• Today: $0.42 · 12 summons · avg $0.035
• 7 days: $3.10 · 80 summons · avg $0.039
• 30 days: ≥ $9.80 · 300 summons · avg ≥ $0.033
• All time (since 2026-10-01): ≥ $12.40 · 410 summons · avg ≥ $0.030
≥: some calls had no known price, so the real spend is higher.
```

| Line | Shows |
|---|---|
| Header | provider (`LLM_PROVIDER`) and arbiter model (`LLM_MODEL`) |
| Price | input / output / cache-read USD per million tokens from the built-in price table (`LLM_PROVIDER=anthropic`); `price unknown` for a model not in it and for OpenRouter (which reports a cost per call instead) |
| Selector | only when `SELECTOR_MODEL` differs from the arbiter model |
| Spend | today, last 7 and 30 UTC days and all time: cost, summons, average cost per summon — from the `metrics_daily` rollups (survive restarts) plus not yet flushed ones. `≥` marks a period with LLM calls whose cost was unknown (unpriced model, or the provider reported none). All time is "since" the first recorded day; rollups older than 400 days are folded into one carry-over row, so the total is kept |

Health details that used to be here (gateway, breaker, DB, backups, storage, channel list) are
in the logs: the `summon …` line per summon, `WARNING`/`ERROR` lines for provider, storage and
backup problems, and `docker inspect` health ([runbook](docs/RUNBOOK.md#reading-status-and-logs)).

### Backups, restore and maintenance

- **Nightly backup** at 03:00 UTC (and at start-up if the newest is older than 24 h):
  `/data/backups/arbiter-<UTC stamp>.sqlite3`, written to a temp file, `integrity_check`ed,
  fsynced and renamed — every `*.sqlite3` there is a complete single-file database. The newest
  `BACKUP_KEEP` are kept. Optional verified copy to `$BACKUP_COPY_DIR/$ARBITER_INSTANCE/` (never
  created by the bot; a failed copy is a WARNING, never a failed backup).
- **Pre-migration backup** `pre-migrate-v<a>-to-v<b>-<stamp>Z.sqlite3` before any schema
  migration; if it fails the bot refuses to start (exit 5). Never pruned.
- **Maintenance** after the nightly backup: bounded `PRAGMA optimize`, daily incremental FTS5
  merge (2-minute budget, short steps), `wal_checkpoint(TRUNCATE)` when the WAL exceeds
  64 MB.
  `PRAGMA optimize` also runs on clean shutdown.
- **Admin CLI** (`python -m arbiter.admin`, inside the container):

  | Subcommand | Does |
  |---|---|
  | `backup [--keep N]` | Write a verified backup now (prints `OK`/`FAILED`) |
  | `verify-backup <file>` | Integrity, schema version, message count (never migrates the file) |
  | `restore <file> [--force]` | Replace the database with a backup — **bot stopped** ([runbook](docs/RUNBOOK.md#restore-from-a-backup)); exit 0 ok, 1 failed (nothing changed), 3 bot appears to be running |
  | `set-cap <guild_id> <n\|default>` | Same as `/arbiter cap` |
  | `purge-channel <channel_id> --yes` | Delete a channel's (and its threads') stored messages — irreversible |

  For host-level backups copy `/opt/discord-arbiter/data/backups/`, not the live database.

### Exit codes

| Code | Meaning | Fix |
|---|---|---|
| 0 | Clean stop (SIGTERM) | — |
| 1 | Unexpected crash | Read the traceback; Docker restarts it |
| 2 | Invalid configuration | Fix the named setting |
| 3 | Discord rejected `DISCORD_TOKEN` | New token ([runbook](docs/RUNBOOK.md#token-invalid-exit-3)) |
| 4 | Privileged intents disabled | Enable Message Content + Server Members |
| 5 | Storage unusable (instance lock held, DB not openable, pre-migration backup failed) | Check `/data` ownership/space, stop the second instance |
| 6 | Database damaged (startup check failed) | Restore a backup |

Codes 2–6 need operator action; restarting won't fix them.

### Resilience

- **LLM calls** have an idle timeout and a hard deadline; transient failures (429/5xx/408,
  connection errors) are retried once before any output with jittered backoff (`Retry-After`
  honoured up to 20 s); timeouts are not retried. Then the optional fallback model, then a
  one-line error. The circuit breaker fails fast while a provider is down; the selector falls
  back to the whole window, the recall planner to a keyword search.
- **SQLite:** every write is a transaction rolled back on failure; `database is locked` is
  retried twice; disk full / read-only / I/O errors are logged once (then every 10 min), and
  the bot keeps running.
- **Background loops** (heartbeat, backup + maintenance, history import) are supervised and
  restarted with backoff (2 s … 5 min).
- **Reconnects** run a single-flight, idempotent gap-fill.
- **Crash-loop guard:** after 3 unclean exits within 15 minutes the bot waits 30 s, 60 s … up
  to 5 min before logging in to Discord (protects the daily IDENTIFY budget). A clean stop
  clears the history; SIGTERM still stops it at once.
- **Command sync** only when commands, app id or build changed (or daily); a failed sync no
  longer stops start-up.
- **Memory:** all in-memory maps are bounded.

## Development

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
cp .env.example .env              # DISCORD_TOKEN, LLM_API_KEY; DB_PATH=./data/arbiter.sqlite3 locally
uv run python -m arbiter
uv run ruff check src tests evals && uv run ruff format --check src tests evals
uv run pyright                    # strict for src/, basic for tests/ and evals/
uv run pytest -n auto             # unit suite, mocked LLM; integration tests skip themselves
uvx pre-commit install            # optional: gitleaks + ruff hooks
```

- **Unit tests** cover storage, channel isolation (explicit no-leak tests), import/resume,
  aliases, selector validation, verdict cache, appeals, clarify, recall, limits, the output
  filter, a prompt-injection corpus, fault injection (round 12), property tests (Hypothesis) and
  the docs themselves ([tests/test_docs.py](tests/test_docs.py) checks that the tables above
  match the code).
- **Mutation testing** (optional): `uv run --with mutmut mutmut run "arbiter.output*"`.
- **Fake LLM server** for deterministic manual runs:

  ```sh
  uv run python -m tests.fakes.openai_server --port 8999 --script tests/fakes/example_script.json
  LLM_BASE_URL=http://127.0.0.1:8999/v1 LLM_API_KEY=x OPENROUTER_PROVIDER_PREFS={} uv run python -m arbiter
  ```

- **Live integration harness** ([tests/integration/](tests/integration/)): a second "tester"
  bot drives the real bot on a test server and asserts on behaviour. Marked `integration`,
  skipped unless `ARBITER_TEST_TOKEN`, `ARBITER_TEST_BOT_ID`, `ARBITER_TEST_CHANNEL_A` and
  `ARBITER_TEST_CHANNEL_B` are set (optional `ARBITER_TEST_DB_DIR`, `ARBITER_TEST_REPORT`,
  `ARBITER_TEST_NO_CLEANUP`). The tester bot needs the Message Content intent, must be in
  `TRUSTED_BOT_IDS`, and cleans up its threads and messages afterwards
  (`python -m tests.integration.cleanup [--dry-run] [--all]`). How to run it on the Docker
  host: [docs/RUNBOOK.md](docs/RUNBOOK.md#live-integration-run).
- **Offline evals** ([evals/](evals/)): 53 labelled cases built from the chat fixtures and
  invented chats (question words such as "better"/"wrong", answers hours back or older than the
  window, rulings in unusual words, long and tiny tl;drs, verdict winners, planted factual errors, factual Q&A, clarify, single-person judgements,
  injection attempts, recall, tl;dr/summary coverage, follow-ups, appeal). They run the real
  pipeline (prompts, rendering, output filter, personality) on a temporary database, through
  the bot's real client for `--provider openrouter|anthropic`, and score correctness, raw
  format compliance (header, trailer, line/char caps, no ids), output tokens, latency, the
  input-token inventory and prompt caching (the cacheable system block must be byte-stable;
  blocks under Anthropic's 512-token minimum are flagged). Offline (the default) a scripted
  model answers through an in-process SDK stand-in, no network or key; CI runs that for both
  providers (`tests/test_evals.py`). `--live` is opt-in and reads keys from the environment
  only:

  ```sh
  uv run python -m evals.run --provider anthropic         # offline, scripted answers
  uv run python -m evals.run --personality based          # neutral (default) / spicy / roast / based
  ANTHROPIC_API_KEY=… uv run python -m evals.run --provider anthropic --live --json evals-live.json
  LLM_API_KEY=… LLM_MODEL=deepseek/deepseek-v4.1-flash-1017 \
    uv run python -m evals.run --provider openrouter --live --json evals-live.json
  uv run --with tiktoken python -m evals.run --inventory  # o200k token counts instead of len/4
  ```

  `--model A --model B` runs both and prints accuracy, latency and tokens side by side;
  `--compare old.json new.json` does the same for two saved runs, e.g. of old and new code (copy
  `evals/` into a checkout of the old commit: options it doesn't know are left out).
  Cases whose right outcome changed by design are counted apart. Times run from the summon to
  the first visible text and to the final reply. A live anthropic run starts with one tiny
  preflight call per model (`--preflight` does only that) and stops with the reason if it fails;
  it uses the bot's own timeouts. `-k near_cap` runs one summary of ~120k estimated tokens, which
  is left out otherwise.
  To run a before/after in a throwaway container see the
  [runbook](docs/RUNBOOK.md#live-eval-run).
  `-k <regex>` picks cases by id/category (e.g. `-k planted`), `--repeat N` reruns them. Live
  anthropic also reads `LLM_MODEL` (default `claude-opus-5-6`), `LLM_EFFORT` (default `low`),
  `SELECTOR_MODEL` / `SELECTOR_EFFORT`; live openrouter `LLM_BASE_URL`, `LLM_REASONING` and
  `OPENROUTER_PROVIDER_PREFS`. Under `based`, a verdict that admits a vibes ruling ("factually
  wrong, spiritually correct") passes the winner checks.

Images are built by the `Publish image` workflow: multi-arch, cosign keyless-signed, with SBOM
and SLSA provenance. Verify with cosign v3+:

```sh
IMG=ghcr.io/nexusbetweenvoids/discord-arbiter:sha-XXXXXXX
cosign verify "$IMG" \
  --certificate-identity-regexp 'https://github.com/NexusBetweenVoids/discord-arbiter/.*' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## License

[AGPL-3.0-only](LICENSE).
