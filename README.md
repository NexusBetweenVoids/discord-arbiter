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
  messages) and is sent with `allowed_mentions=none`.
- **Usage limits**: per-user (20 s) and per-channel (5 s) cooldowns, per-guild daily cap (200,
  overridable per guild via the admin CLI), all switchable with `LIMITS_ENABLED`.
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
| `/arbiter status` | Manage Server (ephemeral) | Watched channels, counts, import progress, usage, model, paused |
| `/arbiter pause` / `/arbiter resume` | Manage Server | Stop/resume answering in this server (still records) |
| `/arbiter verdicts on\|off` | Manage Server | Per-channel no-verdicts mode |
| `/version` | anyone (ephemeral) | Version, git commit, model ids |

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

**Selector skip rule.** The selector call *runs* when the candidate window has more than
`SELECTOR_SKIP_MESSAGES` (100) messages **or** more than `SELECTOR_SKIP_TOKENS` (10 000) tokens
(`should_skip_selector` in `src/arbiter/pipeline.py`). It is skipped only when the window is
within **both** limits; such small windows go to the arbiter whole. Raise both limits to send
larger windows straight to the arbiter; lower either to make the selector kick in earlier.

Optional extras beyond the spec: `DISPLAY_TIMEZONE` (IANA name for HH:MM timestamps, default
`UTC`), `HEARTBEAT_PATH` (default `heartbeat` next to the DB), `TRUSTED_BOT_IDS` (bot accounts
treated as humans — only for the integration tester bot), `BACKUP_KEEP` (7).

### Privacy

- Data lives in a local SQLite file (WAL) on the `/data` volume; retention is unlimited.
  A nightly backup (03:00 UTC) is written to `/data/backups`, keeping the last `BACKUP_KEEP` (7);
  see [Backups & restore](#backups--restore). Plan disk space for roughly
  `(BACKUP_KEEP + 1) × database size` plus one copy per schema upgrade.
- Nothing is sent to the AI except during a summon/command. The selector sees the candidate
  window (up to `MAX_CONTEXT_TOKENS`); the arbiter sees only the selected messages.
- No message content is logged at INFO level.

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

Restore:

```sh
docker exec discord-arbiter python -m arbiter.admin verify-backup /data/backups/<file>
# stop the stack (Dockhand), then on the host:
cd /opt/discord-arbiter/data
cp arbiter.sqlite3 arbiter.sqlite3.broken                     # optional
cp backups/<file> arbiter.sqlite3 && rm -f arbiter.sqlite3-wal arbiter.sqlite3-shm
chown 10001:10001 arbiter.sqlite3
# start the stack; an older schema is migrated (after its own pre-migrate backup)
```

### Admin maintenance

```sh
docker exec discord-arbiter python -m arbiter.admin set-cap <guild_id> 500        # or 'default'
docker exec discord-arbiter python -m arbiter.admin backup                         # prints OK/FAILED
docker exec discord-arbiter python -m arbiter.admin verify-backup /data/backups/<file>
docker exec discord-arbiter python -m arbiter.admin purge-channel <channel_id> --yes  # irreversible
```

## Development

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```sh
cp .env.example .env      # fill in DISCORD_TOKEN, LLM_API_KEY, ...
uv sync
uv run python -m arbiter  # DB_PATH=./data/arbiter.sqlite3 for local runs
uv run ruff check . && uv run ruff format --check . && uv run pytest
uvx pre-commit install    # optional: gitleaks + ruff hooks
```

Exit codes: `2` invalid config, `3` Discord rejected the token, `4` privileged intents
disabled, `5` database not writable.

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

Run it on the Docker host in a throwaway container (the token never leaves the host):

```sh
D=$(mktemp -d); git archive HEAD | tar -x -C "$D"          # or copy a working tree
E=$(umask 077; mktemp); { printf 'ARBITER_TEST_TOKEN=%s\n' "$(cat /opt/discord-arbiter/.tester-token)"
  echo ARBITER_TEST_BOT_ID=<arbiter id>; echo ARBITER_TEST_CHANNEL_A=<id>; echo ARBITER_TEST_CHANNEL_B=<id>
  echo ARBITER_TEST_DB_DIR=/arbdata; echo ARBITER_TEST_REPORT=/w/report.jsonl
  echo UV_CACHE_DIR=/tmp/uvcache; echo UV_PROJECT_ENVIRONMENT=/tmp/venv; echo HOME=/tmp; } > "$E"
docker run --rm --user "$(id -u):$(id -g)" -v "$D:/w" -v /opt/discord-arbiter/data:/arbdata:ro \
  -w /w --env-file "$E" ghcr.io/astral-sh/uv:python3.12-bookworm-slim \
  sh -c 'uv sync --locked -q && uv run pytest -m integration tests/integration -v -s'
rm -rf "$D" "$E"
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
