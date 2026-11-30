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

## How it works

Arbiter quietly records messages in channels it is told to watch. When summoned
(`@Arbiter …` or `/ask`) it picks the relevant part of the conversation and replies
with a short, decisive answer, typically naming the winner of a dispute.
Full design: [docs/SPEC.md](docs/SPEC.md).

## Features

- **Passive logging** of watched channels, including their threads and forum posts (each its
  own isolated context). Edits and deletes are mirrored; deleted messages never reach the AI.
- **Full history import** on `/watch` (newest first, resumable, rate-limit aware, progress in
  `/arbiter status`, one-line notice when done) and **gap-fill** after restarts.
- **Two-step AI pipeline**: a selector picks the relevant (possibly non-contiguous) messages
  from the last 24 h, then the arbiter answers in 2–3 lines. The selector is skipped only for small
  windows (≤ 100 messages and ≤ 10k tokens). Temperature 0.
- **Verdict rules**: exactly one winner in a real dispute; single-person "rate X" summons are
  judged against the strongest counter-argument; factual questions get plain answers.
- **No re-rolls**: the same message set within 10 minutes returns the cached verdict
  "(already ruled)". `/appeal` once per party per verdict; the result is final.
- **Clarifying questions** for unclear summons; the summoner's reply (within 5 min, no
  @mention needed) continues the summon.
- **`/recall`** over the channel's whole history via SQLite FTS5 (keywords, dates, authors,
  or the busiest conversation bursts in a period).
- **Nickname learning** per guild: local heuristics propose candidates; the selector (no extra
  calls) confirms or rejects them and flags abuse (slurs, poisoning, mocking nicknames). There
  is no hard-coded blocklist or observer threshold — the AI judges abuse. Manual overrides and
  an ignore list (`/alias ignore`) always win.
- **Safety**: chat data is sent as delimited, escaped JSON marked untrusted; selector output is
  schema-validated and ids are checked against the candidate set; every reply goes through an
  output filter (line/char caps, mentions stripped, links only if they appeared in the source
  messages) and is sent with `allowed_mentions=none`. Invisible Unicode (zero-width, bidi,
  tag characters) is stripped both ways; emoji/script joiners, soft hyphens and the subdivision
  flags are kept where they carry meaning. Only members who can read the channel's history
  (View Channel + Read Message History) can summon Arbiter there.
- **Usage limits**: per-user (20 s) and per-channel (5 s) cooldowns, per-guild daily cap (200,
  overridable per guild via the admin CLI), all switchable with `LIMITS_ENABLED`. A follow-up
  reply to a verdict skips the cooldowns once per member and verdict.
- **Private files**: the database, its `-wal`/`-shm` and every backup / `BACKUP_COPY_DIR` copy
  are created owner-only (mode 600; umask 077).
- Status reply within a second (`🔍 Reading 143 messages…` → `⚖️ Deliberating…`), edited into
  the answer; streaming edits only after ~2 s and at most every 1.5 s.

## Commands

| Command | Who | What |
|---|---|---|
| `@Arbiter …` / `/ask question` | anyone | Answer or verdict, 2–3 lines |
| `/appeal [argument]` | a party in the last verdict | Re-judge once; result is final |
| `/tldr [topic]` / `/tldr-private [topic]` | anyone | 1-line gist (public / only you) |
| `/summarize [topic]` / `/summarize-private [topic]` | anyone | ≤ 5 lines summary (public / only you) |
| `/recall query` | anyone | Questions about old history in this channel, with dates |
| `/aliases list` | anyone | Known nickname → member mappings (only you see it) |
| `/alias set member alias` / `/alias remove member alias` | yourself; Manage Server for others | Manual alias correction |
| `/alias ignore word` | Manage Server | Never treat a word as a nickname |
| `/watch [channel]` / `/unwatch [channel]` | Manage Channels | Start/stop logging (data is kept) |
| `/arbiter status` | Manage Server (ephemeral) | Version/uptime, gateway latency, usage/cap, 24 h summons/latency, tokens & cost today/7 d, LLM + DB health, last backup/maintenance, DB/WAL size, free disk, watched channels + import progress ([Operations](#arbiter-status)) |
| `/arbiter cap [value] [reset]` | Manage Server (ephemeral) | View or set this server's daily summon cap (1–`GUILD_DAILY_CAP_MAX`, 1000); `reset` returns to `GUILD_DAILY_REQUEST_CAP` |
| `/arbiter pause` / `/arbiter resume` | Manage Server (public confirmation) | Stop/resume answering in this server (still records) |
| `/arbiter verdicts on\|off` | Manage Server (public confirmation) | Per-channel no-verdicts mode |
| `/help` | anyone (ephemeral) | What Arbiter does, with example invocations |
| `/version` | anyone (ephemeral) | Version, git commit, model ids |

Refusals and errors are one line saying what happened and what to do next (e.g. `⏳ Cooldown:
try again in 12s.`, `🛑 Daily limit reached (200/200) — resets 00:00 UTC (in 3h 12m).`); on
slash commands only you see them. Every fixed string lives in `src/arbiter/messages.py`
(snapshot-tested). `/arbiter …`, `/watch` and `/unwatch` are hidden from members without
Manage Server / Manage Channels (still checked server-side).

Replying to an Arbiter message only summons it if the reply text contains an explicit
`@Arbiter` (Discord's automatic reply-ping doesn't count) — except when answering its
clarifying question. Replying to a verdict with `@Arbiter why?` includes that verdict as context.

## Configuration

Copy `.env.example` to `.env` and fill in `DISCORD_TOKEN` and `LLM_API_KEY`. All keys are
documented there and in [docs/SPEC.md §5](docs/SPEC.md). Notable defaults:

| Key | Default |
|---|---|
| `LLM_BASE_URL` | `https://openrouter.ai/api/v1` |
| `LLM_MODEL` / `SELECTOR_MODEL` | `deepseek/deepseek-v4.1-flash-1017` (pinned snapshot of DeepSeek V4.1 Flash) |
| `OPENROUTER_PROVIDER_PREFS` | `{"data_collection": "deny"}` (also when empty) — sent as OpenRouter's `provider` routing object; set `{}` for non-OpenRouter endpoints |
| `LLM_REASONING` | `off` — OpenRouter `reasoning` control for both calls: `off` sends `{"effort":"none"}`; `minimal`/`low`/`medium`/`high` send that effort (reasoning text excluded); a number caps reasoning tokens (`{"max_tokens":N}`); `default` sends nothing (model default). Reasoning tokens count against each call's `max_tokens`, which is what cut answers short; an empty or `finish_reason=length` reply is retried once with reasoning off and twice the budget. Models whose reasoning is mandatory reject `effort: none`; use `minimal` or a small cap for those |
| `CONTEXT_WINDOW_HOURS` | 24 |
| `SUMMARY_GAP_MINUTES` | 45 — `/tldr`, `/summarize` (and @mention tldr/summary) cover the current/most recent conversation: from the newest message back to the first quiet gap longer than this, at least the last 30 messages, at most `MAX_CONTEXT_TOKENS`; all topics within it. With a `topic`, the selector searches the whole window |
| `DB_PATH` | `/data/arbiter.sqlite3` |
| `LLM_DEADLINE_SECONDS` | empty = auto (see [Resilience](#resilience)) |
| `LLM_FALLBACK_MODEL` | empty (off) |
| `LLM_BREAKER_THRESHOLD` / `_WINDOW_SECONDS` / `_COOLDOWN_SECONDS` | 5 / 120 / 60 |
| `DB_STARTUP_CHECK` | `quick` |
| `LOG_LEVEL` / `LOG_FORMAT` | `INFO` / `text` (`json`: one object per line, see [Operations](#operations)) |

**Selector skip rule.** The selector call *runs* when the candidate window has more than
`SELECTOR_SKIP_MESSAGES` (100) messages **or** more than `SELECTOR_SKIP_TOKENS` (10 000) tokens
(`should_skip_selector` in `src/arbiter/pipeline.py`). It is skipped only when the window is
within **both** limits; such small windows go to the arbiter whole. Raise both limits to send
larger windows straight to the arbiter; lower either to make the selector kick in earlier.

Optional extras beyond the spec: `DISPLAY_TIMEZONE` (IANA name for HH:MM timestamps, default
`UTC`), `HEARTBEAT_PATH` (default `heartbeat` next to the DB), `TRUSTED_BOT_IDS` (bot accounts
treated as humans — only for the integration tester bot), `BACKUP_KEEP` (7), `BACKUP_COPY_DIR`
(empty; see [Backups & restore](#backups--restore)), `ARBITER_INSTANCE` (`arbiter`, the
subfolder of `BACKUP_COPY_DIR`), `GUILD_DAILY_CAP_MAX` (1000, upper bound
for `/arbiter cap`).

### Resilience

Every external call is bounded; failures end in one line for the user, never a hang.

- **LLM deadline.** `LLM_TIMEOUT_SECONDS` is an *idle* timeout: a provider that keeps sending
  SSE keep-alives (`: OPENROUTER PROCESSING`) would never trip it. Every call also has a hard
  total deadline, `LLM_DEADLINE_SECONDS` (auto: 60 s with reasoning off, 180 s with reasoning on,
  +1 s per 40 tokens above a 1600-token budget; the selector gets 3× `SELECTOR_TIMEOUT_SECONDS`,
  at least 30 s). Hitting it shows the usual "timed out" line.
- **Retries.** Only before any output, only transient failures (HTTP 429/5xx/408, connection
  errors): one retry for the arbiter call with full-jitter backoff, or the provider's
  `Retry-After` when ≤ 20 s (longer: fail/fall back instead of waiting). Timeouts are not
  retried. The OpenAI SDK's own retries are off, so nothing retries twice. Discord 429s are left
  to discord.py.
- **Fallback model** (`LLM_FALLBACK_MODEL`, off by default; `LLM_FALLBACK_BASE_URL` /
  `LLM_FALLBACK_API_KEY` default to the primary's). Used for the arbiter call when the primary
  fails provider-side (5xx, 429, 404, timeouts, unreachable, garbage) before streaming anything —
  never for request/config errors (400/401/403/413). Logged as WARNING and shown in
  `/arbiter status` (`fallback \`model\` used N× (last … ago)`) for 24 h. The selector keeps its
  own fallback (recent window / keyword search). OpenRouter-only request parameters (the
  `provider` routing object, `reasoning`) go to `LLM_BASE_URL` and other OpenRouter URLs only:
  a fallback or selector on another endpoint gets neither, unless `LLM_FALLBACK_REASONING` is
  set for the fallback.
- **Circuit breaker.** `LLM_BREAKER_THRESHOLD` (5) consecutive provider failures within
  `LLM_BREAKER_WINDOW_SECONDS` (120) open the circuit: summons fail fast with "⚠️ The AI
  provider is failing right now — try again in a minute." (or go straight to the fallback) for
  `LLM_BREAKER_COOLDOWN_SECONDS` (60); then one probe call decides. Selector and arbiter share
  one breaker when they use the same endpoint and model. `/arbiter status` shows `LLM: ⚠️
  provider failing — fast-fail for Ns more` while open.
- **SQLite.** `busy_timeout` 5 s; a write that still finds the database locked is rolled back
  and retried twice (jittered). Every failed write is rolled back, so a half-done transaction
  never lingers on the shared connection. Disk full / read-only / I/O errors are logged once
  with what to do (then a reminder every 10 min with the count), shown in `/arbiter status`
  (`⚠️ Storage: database full — N write(s) failed since HH:MM`) and cleared by the next
  successful write; the bot keeps running (no crash loop). Event handlers that fail on such
  errors log one line every 5 min instead of a traceback per message.
- **Startup check.** An existing database gets `PRAGMA quick_check` before anything writes to
  it (`DB_STARTUP_CHECK=full` for `integrity_check`, `off` to skip). A damaged file → exit 6
  with a pointer to [Restore](#restore); nothing is changed.
- **Background loops** (heartbeat, nightly backup + maintenance, history importer) are
  supervised: a crash is logged with its traceback and the loop restarts with exponential
  backoff (2 s … 5 min). All are cancelled cleanly on shutdown.
- **Reconnects.** `on_ready` and `on_resumed` run the gap-fill pass single-flight (a reconnect
  during a pass queues exactly one more); gap-fill is idempotent (`INSERT OR IGNORE`).
- **Crash loops.** Slash commands are re-registered only when they, the application id or the
  build changed (or once a day; `FORCE_COMMAND_SYNC=true` on every start), and a failed sync
  no longer stops startup. After 3 unclean exits within 15 min the bot waits 30 s, 60 s … 5 min
  before logging in to Discord again (protects the daily IDENTIFY budget; SIGTERM still stops
  it at once). A clean stop (e.g. a deploy) clears that history. Docker's restart backoff
  applies on top.
- **Memory.** All in-memory maps are bounded: per-channel locks are dropped when idle,
  cooldown stamps are pruned, pending clarifications are capped at 1000, follow-up/hint/
  deleted-id memories at 10 000.

### Privacy

- Data lives in a local SQLite file (WAL) on the `/data` volume; retention is unlimited.
  A nightly backup (03:00 UTC) is written to `/data/backups`, keeping the last `BACKUP_KEEP` (7);
  see [Backups & restore](#backups--restore). Plan disk space for roughly
  `(BACKUP_KEEP + 1) × database size` plus one copy per schema upgrade and per restore.
- Nothing is sent to the AI except during a summon/command. The selector sees the candidate
  window (up to `MAX_CONTEXT_TOKENS`); the arbiter sees only the selected messages.
- No message content, member names or channel names are logged, at any level (DEBUG adds
  per-call token counts and timings only; the HTTP/SQL/gateway libraries stay at INFO even
  with `LOG_LEVEL=DEBUG`). See [Operations](#operations).

## Discord application setup

1. Developer Portal → your application → **Bot** → reset/copy the token into `.env`.
2. Enable the privileged intents **Message Content Intent** and **Server Members Intent**
   (the bot exits with a clear error if they are off).
3. Invite with scopes `bot` + `applications.commands` and permissions: View Channels,
   Read Message History, Send Messages, Send Messages in Threads, Embed Links.
   (Manage Threads is optional and only needed to import *private* archived threads.)
4. Set `DEV_GUILD_ID` to a test server for instant command sync; leave empty for global sync
   (can take up to an hour to appear).
5. Keep tokens only in `.env` on the Docker host.

## Deployment

Images are published to `ghcr.io/nexusbetweenvoids/discord-arbiter`
(tags: `main`, `sha-<commit>`, and `vX.Y.Z` / `X.Y` on releases); `/version` reports the
version and commit baked into the image.

On the Docker host (`joey@docker`) the stack is managed in **Dockhand** with
[deploy/compose.yaml](deploy/compose.yaml). All data lives on the host in
`/opt/discord-arbiter/data` (bind-mounted at `/data`; no Docker named volume).

1. Create the host data folder, owned by the container's non-root uid:

   ```sh
   sudo mkdir -p /opt/discord-arbiter/data && sudo chown 10001:10001 /opt/discord-arbiter/data
   ```

2. In Dockhand, create a stack in environment **home** named **discord-arbiter**, paste
   `deploy/compose.yaml`, and set the variables in Dockhand's env editor: at least
   `ARBITER_TAG` (a pinned tag such as `sha-abc1234` — not `main`), `DISCORD_TOKEN` and
   `LLM_API_KEY`; optionally anything else from `.env.example`. The compose file passes every
   setting through explicitly, so no `.env` file is required (one next to the compose file is
   still picked up if present). Optional: `ARBITER_DATA_DIR` to use another host folder.
3. Deploy. The container runs as uid 10001 with a read-only root filesystem, restarts
   `unless-stopped`, and reports health via `python -m arbiter.healthcheck`, which checks
   that the bot touched `/data/heartbeat` (i.e. `/opt/discord-arbiter/data/heartbeat`) within
   the last 3 minutes while connected to Discord.

**Host backups:** if you back up `/opt`, copy the consistent snapshots in
`/opt/discord-arbiter/data/backups/` rather than the live `arbiter.sqlite3` — in WAL mode the
live file (plus `-wal`/`-shm`) can be inconsistent mid-write. `docker exec discord-arbiter python
-m arbiter.admin backup` writes a fresh snapshot on demand.

### Backups & restore

Backups live in `/data/backups` (host: `/opt/discord-arbiter/data/backups`), which must be
writable by uid 10001. Every backup is an online SQLite copy written to a temp file, checked
with `PRAGMA integrity_check`, fsynced and then renamed into place, so every `*.sqlite3` there is
a complete, verified, single-file database (no `-wal`/`-shm` needed).
Backups and the instance lock are owner-only (files 600, `backups/` 700); on startup the bot
also tightens older backups (from before round 10) in `backups/` (before connecting) and in
`$BACKUP_COPY_DIR/$ARBITER_INSTANCE/` (in the background, given up after 30 s so a stuck NAS
can't block startup); best effort, logged only when a mode changed.

- `arbiter-<UTC stamp>.sqlite3`: nightly at 03:00 UTC, plus on startup when the newest one is
  older than 24 h (missed night). Only the newest `BACKUP_KEEP` (7) are kept.
- `pre-migrate-v<from>-to-v<to>-<UTC stamp>Z.sqlite3`: written before any schema migration of an
  existing database. If it cannot be written or verified the bot **refuses to start** (exit 5,
  nothing migrated). If the migration itself fails, the next start reuses that copy instead of
  writing another (only the newest copy per from/to pair is kept). They are otherwise **never
  pruned** — delete old ones by hand. Temp files left by a killed backup are swept after 1 h.
- `/arbiter status` shows the last result (`✓ 12.3 MB` or `⚠ failed: reason`) and warns when the
  last successful backup is older than 36 h (also logged as WARNING). A stale backup does not
  make the container unhealthy.

**Second copy (`BACKUP_COPY_DIR`).** Set it to a directory inside the container, typically a
second bind mount on another disk or a NAS share (uncomment the example volume in
`deploy/compose.yaml`, e.g. `/mnt/nas/arbiter:/backup-copy`, and set
`BACKUP_COPY_DIR=/backup-copy`; the host folder must be writable by uid 10001). After every
successful regular backup the verified file is copied atomically (temp file, size +
`integrity_check`, fsync, rename) into `$BACKUP_COPY_DIR/$ARBITER_INSTANCE/` (default
subfolder `arbiter`), and only that subfolder is pruned to the same `BACKUP_KEEP`. Use a
dedicated folder for Arbiter backups; if several bot instances share one, give each its own
`ARBITER_INSTANCE` so they never prune each other's files. The
directory is never created by the bot, so a missing mount shows up as an error instead of
silently filling the container. A failed copy is logged as WARNING and shown in `/arbiter status`
(`⚠ copy failed: …`) but never fails the backup. There is deliberately no "post-backup shell
command" hook: running commands from environment variables is not supported.

**Maintenance.** After the nightly backup the bot runs, on a separate connection in a worker
thread: `PRAGMA optimize` (bounded), weekly an incremental FTS5 merge (stepwise `optimize`, short
write transactions with a 2-minute budget), and `PRAGMA wal_checkpoint(TRUNCATE)` if the `-wal`
file exceeds 64 MB. Duration is logged; the last result is kept in the `meta` table.
`PRAGMA optimize` also runs on a clean shutdown. `/arbiter status` shows DB and WAL size, the
server's stored message count and free space on `/data` (⚠ below 1 GB or 10 %).

#### Restore

`python -m arbiter.admin restore <file>` verifies the backup (integrity + schema version),
saves the current database to `backups/pre-restore-<UTC stamp>Z.sqlite3` (verified, one per
restore, **never auto-pruned**), copies the backup into place atomically and removes the old
`-wal`/`-shm`. It refuses to run while the bot is running: the bot holds an exclusive lock on
`/data/arbiter.lock` for its whole lifetime (also while disconnected from Discord; the kernel
drops it when the process exits), and as a secondary hint the heartbeat must be older than 2
minutes (a clean stop — `docker stop` / Dockhand Stop, which sends SIGTERM — removes it). The bot
must be **stopped** — run the restore in a one-off container on the same data folder:

1. Optional, while the bot runs: `docker exec discord-arbiter python -m arbiter.admin verify-backup /data/backups/<file>`
2. **Stop** the stack in Dockhand (or `docker compose stop arbiter` in the stack folder).
3. Restore in a one-off container (same image, uid 10001, `/data` mount):

   ```sh
   # in the stack folder (same env as the stack):
   docker compose run --rm --no-deps arbiter python -m arbiter.admin restore /data/backups/<file>
   # or without the compose env (needs no tokens):
   docker run --rm --user 10001:10001 -v /opt/discord-arbiter/data:/data \
     ghcr.io/nexusbetweenvoids/discord-arbiter:<ARBITER_TAG> \
     python -m arbiter.admin restore /data/backups/<file>
   ```

   It prints `OK: restored … (schema vN, M messages, size)` and where the previous database was
   saved. A backup with an older schema is migrated on the next start (after its own
   pre-migrate backup); a backup from a newer schema is refused (use a newer image).
4. **Start** the stack again in Dockhand.

`--force` skips only the heartbeat check (after a crash, when the heartbeat file is still
fresh) and, if the current database is too damaged to snapshot, keeps a raw copy of its files
as `pre-restore-…` instead of refusing. It **never** overrides the instance lock. A second bot
on the same data folder also refuses to start (exit 5). Exit codes: `0` ok, `1` failed (nothing changed),
`3` bot appears to be running.

### Admin maintenance

```sh
docker exec discord-arbiter python -m arbiter.admin set-cap <guild_id> 500        # or 'default' (= /arbiter cap)
docker exec discord-arbiter python -m arbiter.admin backup                         # prints OK/FAILED
docker exec discord-arbiter python -m arbiter.admin verify-backup /data/backups/<file>
# restore: stack stopped, see "Restore" above
docker compose run --rm --no-deps arbiter python -m arbiter.admin restore /data/backups/<file>
docker exec discord-arbiter python -m arbiter.admin purge-channel <channel_id> --yes  # irreversible
```

## Operations

### Logs

One logger per module (`arbiter.<module>`), written to stderr (`docker logs`). Levels:
**DEBUG** detail (each LLM call's tokens/finish reason, per-channel gap-fill), **INFO**
lifecycle (start, login, command sync, backups, maintenance, migrations) plus exactly **one
`summon` line per summon/command**, **WARNING** degraded but working (LLM retry/fallback,
selector fallback, failed copy), **ERROR** needs attention (auth failure, circuit open, backup
failed, storage errors). Identical WARNING/ERROR lines within 60 s are collapsed (tracebacks
only with the same exception type and message); when the minute is over, one line says
`… (repeated N× in the last 60 s)`.

`LOG_FORMAT=text` (default): `2026-11-30 01:29:07,865 INFO arbiter.telemetry: summon …`.
`LOG_FORMAT=json`: one JSON object per line with `ts` (UTC ISO 8601), `level`, `logger`, `msg`,
any structured fields and `exc` (traceback) — e.g. for Loki/Vector/`jq`.

The summon line (logger `arbiter.telemetry`) is the single source for the metrics below:

```
summon kind=verdict path=selector guild=1000 channel=111 window_msgs=212 window_tokens=11873 selector_ms=812 ttft_ms=1430 total_ms=4210 prompt_tokens=9120 completion_tokens=310 cached_tokens=4096 cost=0.00123 model=deepseek/deepseek-v4.1-flash-1017 fallback=false llm_calls=2 outcome=ok
```

| Field | Meaning |
|---|---|
| `kind` | `verdict`, `question`, `tldr`, `summary`, `recall`, `appeal`, `clarify` (Arbiter asked back), `follow-up` (question about an earlier verdict). For refusals: what was asked for |
| `path` | `skip` (window went straight to the arbiter), `selector`, `rejudge` (reply to a verdict: its messages are reused), `cached` (an earlier verdict on the same messages), `direct` (`/recall`, `/appeal`), `none` (refused before any work) |
| `guild`, `channel` | ids only — never names or content |
| `window_msgs`, `window_tokens` | candidate window (recall: excerpts found; appeal: messages re-read) |
| `selector_ms`, `ttft_ms`, `total_ms` | selector call, first streamed token, whole summon incl. delivery (ms from the start of the summon) |
| `prompt_tokens`, `completion_tokens`, `cached_tokens` | summed over every LLM call of the summon (selector, retries, arbiter) |
| `cost` | USD, when the provider reports it (OpenRouter `usage.cost`; `-` otherwise) |
| `model`, `fallback`, `llm_calls` | model that answered, whether `LLM_FALLBACK_MODEL` did, number of calls |
| `outcome` | `ok`, `error:<kind>` (`llm_timeout`, `llm_rate_limited`, `llm_auth`, `llm_unreachable`, `llm_http_<status>`, `llm_empty`, `llm_unexpected`, `circuit_open`, `no_answer`, `discord`, `internal`, `deliver`, `cancelled`) or `refused:<kind>` (`not_watched`, `no_history`, `paused`, `cooldown`, `channel_cooldown`, `daily_cap`, `verdicts_off`, `empty_window`, `no_verdict`, `appeal_final`, `not_party`, `already_appealed`) |

Requests to OpenRouter URLs carry `usage: {"include": true}` (usage accounting) so the
response reports `usage.cost`; other endpoints never get that field.

### `/arbiter status`

Ephemeral, Manage Server only. A compact block; lines without anything to say are left out:

```
**Arbiter status** · ▶️ active · limits on · v0.1.0 (abc1234) · up 3 h 05 min
Usage today: 37/200 · model `deepseek/deepseek-v4.1-flash-1017`
Gateway 87 ms · watching 3 channel(s) + 12 thread(s) · here: watched
Summons 24 h: 30 (verdict 6, question 6, tldr 6, summary 6) · 28 ok · ⚠️ 1 failed (llm_timeout 1) · 1 refused · 1 via fallback · verdict cache 2/6
Latency p50/p95: 5.2 s / 7.2 s · first token 1.5 s / 2.0 s
Tokens today: 270k in (44% cached) / 9.0k out · $0.03 · 7 d: 1.9M in (41% cached) / 61k out · $0.21
LLM: ✓ ok · last error HTTP 503 (2 h ago) · fallback `other/model` unused
DB: ✓ writes ok
Last backup: 2026-11-30 03:00 UTC ✓ 12.3 MB · copy ✓ · maintenance 11-30 03:00 UTC ✓
Storage: DB 1.2 GB (+WAL 3.1 MB) · 412,345 msgs · free 50.0 GB (42%)
• #general: 400,000 msgs
• 🔒 (a channel you can't view): 12,000 msgs · verdicts off
• 12 threads/posts: 345 msgs
```

- **Header**: paused/active, limits, version (commit) and uptime.
- **Usage today**: this server's summons against its daily cap (`/arbiter cap`), models.
- **Gateway** heartbeat latency, watched channels/threads, and the state of the channel the
  command ran in.
- **Summons 24 h** (this server, in memory, last 24 h, at most 5000 events): by kind and
  outcome, top error kinds, answers by the fallback model, verdict-cache hits / verdicts.
  **Latency** p50/p95 of successful summons (total and time to first token).
- **Tokens** today and over 7 days (UTC days, this server): prompt (share served from the
  provider's prompt cache) / completion tokens and cost when reported. Persisted as daily
  rollups (table `metrics_daily`, schema v7, written every minute and on shutdown, kept 400
  days), so they survive restarts.
- **LLM**: circuit breaker state (`✓ ok`, `⚠️ provider failing — fast-fail for Ns more`,
  `recovering`), breaker trips and the last provider error in 24 h, fallback model state.
- **DB**: `✓ writes ok` or the storage problem (full / read-only / I/O) since when.
- **Backup / maintenance / storage** as before ([Backups & restore](#backups--restore)).
- **Channels**: the first 5 watched channels by name, the rest counted. Channels the invoking
  admin can't view are listed without their name.

The Docker healthcheck is unchanged: `python -m arbiter.healthcheck` only checks that the
heartbeat file is fresh (the bot is connected to the gateway).

## Development

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```sh
cp .env.example .env      # fill in DISCORD_TOKEN, LLM_API_KEY, ...
uv sync
uv run python -m arbiter  # DB_PATH=./data/arbiter.sqlite3 for local runs
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest
uvx pre-commit install    # optional: gitleaks + ruff hooks
```

Exit codes: `0` clean stop, `1` unexpected crash, `2` invalid config, `3` Discord rejected the
token, `4` privileged intents disabled, `5` storage unusable (instance lock held, database not
openable, pre-migration backup failed), `6` database damaged (startup check failed — restore a
backup). Codes 2–6 need operator action; restarting won't fix them (Docker's restart backoff
limits the loop, and the crash-loop guard delays Discord logins).

### Tests

`uv run pytest` runs the unit suite with a mocked LLM (`tests/fakes/llm.py`): storage, channel
isolation (explicit no-leak tests), import/resume/rate limits, aliases, selector validation,
verdict cache, appeals, clarify flow, recall, limits, output filter and a prompt-injection
corpus (`tests/test_injection.py`).

A fake OpenAI-compatible server is included for deterministic integration runs:

```sh
uv run python -m tests.fakes.openai_server --port 8999 --script tests/fakes/example_script.json
# then point the bot at it:
LLM_BASE_URL=http://127.0.0.1:8999/v1 LLM_API_KEY=x OPENROUTER_PROVIDER_PREFS={} uv run python -m arbiter
```

Rules match a regex against the prompt (first match wins); it supports streaming, delays,
error statuses, `GET /_requests` (recorded bodies) and `POST /_script` (replace rules).

### Integration tests on a real server

`tests/integration/` drives the **live** bot from a second "tester" bot account over the
Discord REST API (stdlib only): it posts scripted conversations, @mentions Arbiter, waits for
the status reply to be edited into the final answer and asserts on behaviour (shape, limits,
no pings, DB effects), never exact wording. The tests are marked `integration` and are skipped
unless these are set, so normal CI is unaffected:

| Variable | Meaning |
|---|---|
| `ARBITER_TEST_TOKEN` | tester bot token (keep it on the Docker host only) |
| `ARBITER_TEST_BOT_ID` | Arbiter's user id |
| `ARBITER_TEST_CHANNEL_A` / `_B` | two watched test channels |
| `ARBITER_TEST_DB_DIR` | optional: read-only mount of the bot's `/data` (DB assertions; copied, never opened in place) |
| `ARBITER_TEST_REPORT` | optional: JSON-lines file that receives every bot reply |

Setup: the tester bot needs the **Message Content** intent (else replies read as empty) and must be
in the guild with View/Send/Read History/Create Public Threads (plus Manage Messages and
Manage Threads for cleanup) in both channels, and its id must be in Arbiter's `TRUSTED_BOT_IDS` (otherwise Arbiter ignores
bots). Bots can't invoke slash commands, so only @mention/reply flows are covered; check
`/appeal`, `/tldr-private`, `/summarize-private`, `/recall` etc. by hand.

Run it on the Docker host in a throwaway container. The token never leaves the host: your
shell reads `.tester-token` (mode 600, owned by root or by you, hence `sudo cat`) into a
private env file (umask 077). The Docker CLI reads that file as you and passes the values via
`--env-file`, so the token file itself is never mounted and uid 10001 never needs to read it. The
container runs as **uid 10001**, the bot's user, because Arbiter's database is mode 600 and
owned by it. Under any other uid the DB assertions are skipped with a "cannot read … mode 600"
message. So the throwaway work dir is handed to 10001 first:

```sh
D=$(mktemp -d); git archive HEAD | tar -x -C "$D"          # or copy a working tree
sudo chown -R 10001:10001 "$D"                             # writable by the container user
E=$(umask 077; mktemp); { printf 'ARBITER_TEST_TOKEN=%s\n' "$(sudo cat /opt/discord-arbiter/.tester-token)"
  echo ARBITER_TEST_BOT_ID=<arbiter id>; echo ARBITER_TEST_CHANNEL_A=<id>; echo ARBITER_TEST_CHANNEL_B=<id>
  echo ARBITER_TEST_DB_DIR=/arbdata; echo ARBITER_TEST_REPORT=/w/report.jsonl
  echo UV_CACHE_DIR=/tmp/uvcache; echo UV_PROJECT_ENVIRONMENT=/tmp/venv; echo HOME=/tmp; } > "$E"
docker run --rm --user 10001:10001 -v "$D:/w" -v /opt/discord-arbiter/data:/arbdata:ro \
  -w /w --env-file "$E" ghcr.io/astral-sh/uv:python3.12-bookworm-slim \
  sh -c 'uv sync --locked -q && uv run pytest -m integration tests/integration -v -s'
sudo cat "$D/report.jsonl" > report.jsonl 2>/dev/null       # optional: keep the reply log
sudo rm -rf "$D"; rm -f "$E"
```

A run takes ~10 minutes and makes ~14 summons (real model calls): the driver respects the 20 s
user cooldown instead of disabling limits. Each run uses a unique marker in its messages and
creates a few public threads under channel A for clean contexts. Every message in channel A
stays in the 24 h window, so run at most a few times a day or results drift.

**Cleanup.** At the end of every integration session (also when scenarios fail)
`tests/integration/cleanup.py` deletes the `arbiter-it…` threads the tester bot created (active
and archived) and the tester bot's and Arbiter's messages in the two test channels; Arbiter's
watch notice is always kept. Run it by hand with
`python -m tests.integration.cleanup [--dry-run] [--all]` (`--all` deletes every message in the two
channels except the watch notice); set `ARBITER_TEST_NO_CLEANUP=1` to keep a run's messages for
inspection. The channel allowlist is hard-coded in `cleanup.py` and any other channel is refused.
The tester bot needs **Manage Messages** and **Manage Threads** in those two channels only; if
either is missing, cleanup prints which one and skips without failing the run. Messages under 14
days old are bulk-deleted, older ones one by one; only counts are logged. Arbiter mirrors
deletes, so the cleaned-up messages also leave its database (intended).

## License

[AGPL-3.0-only](LICENSE).

## Verifying images

Images on GHCR are multi-arch (`linux/amd64`, `linux/arm64`), signed with cosign keyless signing by
the `Publish image` workflow, and carry a BuildKit SBOM and SLSA provenance (`mode=max`).

Verification needs **cosign v3 or newer**: v3 stores the signature as a Sigstore bundle attached as
an OCI referrer, and cosign v2 doesn't find it (it reports "no signatures found").

```sh
IMG=ghcr.io/nexusbetweenvoids/discord-arbiter:sha-XXXXXXX
cosign verify "$IMG" \
  --certificate-identity-regexp 'https://github.com/NexusBetweenVoids/discord-arbiter/.*' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
docker buildx imagetools inspect "$IMG" --format '{{ json .SBOM }}'        # SBOM (SPDX)
docker buildx imagetools inspect "$IMG" --format '{{ json .Provenance }}'  # SLSA provenance
```
