# Arbiter — Operator runbook

Procedures for the production stack. Reference material (settings, status fields, log
format, exit codes) is in the [README](../README.md#operations).

| | |
|---|---|
| Host | `joey@docker` (SSH), Dockhand environment **home**, stack **discord-arbiter** |
| Compose file | [deploy/compose.yaml](../deploy/compose.yaml) |
| Container | `discord-arbiter`, uid 10001, read-only root, healthcheck `python -m arbiter.healthcheck` |
| Data | host `/opt/discord-arbiter/data` = container `/data` (`arbiter.sqlite3`, `backups/`, `heartbeat`, `arbiter.lock`) |
| Image | `ghcr.io/nexusbetweenvoids/discord-arbiter:<ARBITER_TAG>` |

Commands below that start with `docker` run on the Docker host. `docker exec` needs the bot
running; a restore needs it **stopped**.

## Deploy or redeploy

1. Pick the image tag: every merge to `main` publishes `sha-<7-char commit>` (see the
   `Publish image` workflow run or the GHCR package page); releases also publish `vX.Y.Z`.
   Never run `main` in production — it moves with every merge.
2. Before an upgrade, optionally take a fresh backup:
   `docker exec discord-arbiter python -m arbiter.admin backup`.
3. In Dockhand open the stack, set `ARBITER_TAG` in the env editor to the new tag, and
   **Deploy** (Dockhand pulls the image and recreates the container). If the compose file
   itself changed in the release, paste the new `deploy/compose.yaml` first.
   Without Dockhand: in the stack folder, `docker compose pull && docker compose up -d`.
4. Check it came up:
   - `docker logs --tail 50 discord-arbiter` shows `Logged in as …` and no ERROR lines; a
     schema change also logs `writing pre-migration backup …` and `Applying schema migration vN`.
   - `docker ps` shows the container `healthy` after about a minute.
   - In Discord, `/version` shows the new commit and model; `/arbiter status` shows the model's
     price and the spend so far.

A deploy stops the old container with SIGTERM (30 s grace): the bot closes the gateway and the
database cleanly, removes its heartbeat, and the crash-loop history is cleared.

**First deploy** on a new host: create the data folder first
(`sudo mkdir -p /opt/discord-arbiter/data && sudo chown 10001:10001 /opt/discord-arbiter/data`),
then set at least `ARBITER_TAG`, `DISCORD_TOKEN` and `LLM_API_KEY` (or `LLM_PROVIDER=anthropic`
and `ANTHROPIC_API_KEY`).

## Switch the AI provider to Anthropic (and back)

The bot talks to OpenRouter unless `LLM_PROVIDER=anthropic`. Switching needs no new image beyond
one that has the setting, and no data migration.

1. Create an API key in the Anthropic Console (Settings → API keys).
2. In Dockhand (environment "home", stack `discord-arbiter`) add `ANTHROPIC_API_KEY` as a
   **secret** stack variable. Don't paste it anywhere else.
3. Set `LLM_PROVIDER=anthropic` and `LLM_MODEL` (`claude-opus-5-6`; or `claude-sonnet-5-6` /
   `claude-haiku-5-5`, or `claude-fable-5-2` at $8 / $40 per M tokens; empty =
   `claude-opus-5-6`). Opus 5.6 and Fable need 30-day data retention on the account: with zero
   data retention every call is a 400, so use `claude-opus-5-5` there. Clear `SELECTOR_MODEL` and
   `LLM_FALLBACK_MODEL` if they hold OpenRouter ids (`vendor/model`), or set them to Claude
   models (e.g. `SELECTOR_MODEL=claude-haiku-5-5`, `LLM_FALLBACK_MODEL=claude-sonnet-5-6`):
   an OpenRouter-style id with `anthropic` stops the bot with exit 2. Optional: `LLM_EFFORT`
   (`low` default; `medium` = better, slower), `SELECTOR_EFFORT`.
4. Deploy. The start line logs `provider anthropic; model claude-…`; `/version` shows the
   model and `/arbiter status` its price (not `price unknown`). Summon once and check the `summon …` log line:
   `outcome=ok`, a `cost=` value, and `cached_tokens>0` from the second summon within 5 minutes.
   `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_REASONING`, `SELECTOR_BASE_URL`/`_API_KEY` and
   `LLM_FALLBACK_BASE_URL`/`_API_KEY` are ignored while the provider is `anthropic`.

**Roll back:** set `LLM_PROVIDER=openrouter` (or remove it), restore `LLM_MODEL` (empty = the
DeepSeek default) and the old `SELECTOR_MODEL` / `LLM_FALLBACK_MODEL`, make sure `LLM_API_KEY`
is still set, and Deploy. `ANTHROPIC_API_KEY` can stay (unused) or be deleted.

## Roll back to a previous image

1. Find the last good tag (the previous `ARBITER_TAG` in Dockhand, or an older `sha-…` on GHCR).
2. Check whether the bad release migrated the schema: look for `pre-migrate-v<a>-to-v<b>-…`
   files newer than that release in `/opt/discord-arbiter/data/backups/`, or
   `Applying schema migration` in its logs.
   - **No migration:** set `ARBITER_TAG` back to the good tag and Deploy. Done.
   - **Migration happened:** an older image does *not* refuse a newer schema; it starts and
     ignores tables/columns it doesn't know. Migrations so far only add tables and columns,
     so running the older image is normally fine. If the release notes say otherwise, or the
     old image misbehaves, [restore](#restore-from-a-backup) the `pre-migrate-…` snapshot
     (gap-fill re-imports the messages posted since then on the next start) and then deploy the old tag.
3. Verify as in [Deploy](#deploy-or-redeploy) step 4.

### Rolling back below the question-first release (2026-12-27)

No migration, so step 2 doesn't apply. Together with `ARBITER_TAG`:

1. Set `LLM_MODEL=claude-opus-5-5`. The older image has no price and no refusal fallback for
   `claude-opus-5-6` (it would work, with `price unknown`), and its own default is Opus 5.5.
2. Restore the previous `compose.yaml` (from Git at the old tag's commit) to get the old
   behaviour exactly. If you keep the new file the old image still starts and answers, but
   questions get the whole window through an extra selector call; to avoid that set
   `QUESTION_MAX_MSGS=100`, `QUESTION_MAX_TOKENS=8000`, `QUESTION_TONE_MSGS=10` and
   `SUMMARY_GAP_MINUTES=45`. Never set the `QUESTION_*` values to `0`: that is "no messages".
3. When rolling forward again, remove those four values and set `LLM_MODEL` back.

## Restore from a backup

The bot holds an exclusive lock on `/data/arbiter.lock` while running, so a restore only works
with the stack **stopped**.

1. Choose a backup and check it (bot may still be running):

   ```sh
   ls -l /opt/discord-arbiter/data/backups/
   docker exec discord-arbiter python -m arbiter.admin verify-backup /data/backups/<file>
   # → OK: …: integrity ok · schema v8 · 412,345 messages
   ```

   `arbiter-<stamp>.sqlite3` are nightly backups, `pre-migrate-…` were taken before a schema
   upgrade, `pre-restore-…` before an earlier restore.
2. **Stop** the stack in Dockhand (or `docker compose stop arbiter` in the stack folder). Wait
   until `docker ps` no longer lists `discord-arbiter`.
3. Restore in a one-off container (same image, uid 10001, same data folder):

   ```sh
   # in the stack folder (uses the stack's env):
   docker compose run --rm --no-deps arbiter python -m arbiter.admin restore /data/backups/<file>
   # or without the compose env (needs no tokens):
   docker run --rm --user 10001:10001 -v /opt/discord-arbiter/data:/data \
     ghcr.io/nexusbetweenvoids/discord-arbiter:<ARBITER_TAG> \
     python -m arbiter.admin restore /data/backups/<file>
   ```

   It verifies the backup, saves the current database as `backups/pre-restore-<stamp>Z.sqlite3`
   (never auto-pruned), copies the backup into place atomically, removes the old `-wal`/`-shm`
   and prints `OK: restored … (schema vN, M messages, size)`. Exit codes: `0` ok, `1` failed
   (nothing changed), `3` the bot appears to be running.
4. **Start** the stack in Dockhand. A backup with an older schema is migrated on start (after
   its own pre-migrate backup). A backup from a newer schema is refused — use a newer image.
5. Check logs and `/version` as after a deploy. Messages posted after the backup are
   re-imported by gap-fill on start (not in archived threads); messages deleted since the
   backup was taken stay in the restored copy.

`--force` skips only the heartbeat check (after a crash left `/data/heartbeat` fresh) and, if
the current database is too damaged to snapshot, keeps a raw copy as `pre-restore-…`. It never
overrides the instance lock.

Restoring from the second copy: files in `$BACKUP_COPY_DIR/$ARBITER_INSTANCE/` are the same
verified databases; copy one into `/opt/discord-arbiter/data/backups/` (owned by 10001, mode
600) and restore it from there.

## Deleted data and retention

What happens when someone deletes a message (owner decision 2026-11-30):

- **Live database:** the row is removed from `messages` and the full-text index at once (the
  bot mirrors Discord's delete event). `PRAGMA secure_delete=ON` overwrites the freed pages
  with zeros, so the text doesn't linger in free pages of `arbiter.sqlite3`.
- **Full-text index:** FTS5 keeps a "deleted" marker in its segments until they are merged.
  The daily maintenance after the 03:00 UTC backup merges the index incrementally in short
  steps (2-minute budget; an unfinished merge continues the next day), which drops those
  markers. No FTS5 `'optimize'` (it would rewrite the whole index under the write lock);
  `maintenance.last` in the log shows the steps.
- **Verdict snapshots** keep a deleted message (marked deleted for appeals/follow-ups) unless it
  was a typo fix the author re-posted within ~2 minutes. `purge-channel` removes them with the
  channel's verdicts.
- **Backups are not rewritten.** A deleted message stays in the nightly backups — and in the
  `BACKUP_COPY_DIR` copy — until those rotate out: **at most `BACKUP_KEEP` days** (default 7).
  `pre-migrate-…` and `pre-restore-…` copies are never pruned automatically: delete them by
  hand once you no longer need them for a rollback. A restore brings back messages deleted
  after that backup was taken.

To remove a whole channel's data now: `python -m arbiter.admin purge-channel <id> --yes`, then
wait `BACKUP_KEEP` days (or delete older backups by hand) for it to leave the backups too.

### Rolling back below schema v8

`/arbiter verdicts off` run on an image older than schema v8 (after a rollback) does not set
`verdicts_explicit`. Threads still inherit correctly after rolling forward, but a thread you
turned on/off *in the thread itself* while rolled back would follow its parent again: re-run
`/arbiter verdicts` in such threads (and channels) once the v8 image is back.

## Reading status and logs

- **`/arbiter status`** (Manage Server, only you see it) — costs only: the current model, its
  price per million tokens and this server's spend today / 7 d / 30 d / all time, with summons
  and the average cost per summon. `≥ $x` means some calls had no known price (the real spend is
  higher); `price unknown` means the model is not in the price table. Field reference:
  [README](../README.md#arbiter-status). Health is in the logs below (it is no longer in
  `/arbiter status`): grep for `circuit`, `Database write failed`, `backup` and `WARNING`.
- **Big or slow answers:** the `summon …` line has `scope=` (why the chat context has its size:
  `window`, `history`, `selector-question`, `fallback`, `capped`, `general`) and `context_msgs=`
  (messages sent to the arbiter). A question normally shows `scope=window llm_calls=1` with the
  whole window; `scope=history llm_calls=3` means the answer was not in it and older history was
  searched. To make questions smaller again set `QUESTION_MAX_MSGS=100`,
  `QUESTION_MAX_TOKENS=8000`, `QUESTION_TONE_MSGS=10` (the caps before 2026-12-27), or lower
  `MAX_CONTEXT_TOKENS`. Slow long summaries: lower `SUMMARY_MAX_TOKENS`
  ([README](../README.md#context-and-pipeline)). Values set in Dockhand override new defaults.
- **Logs:** `docker logs --since 1h discord-arbiter`, or only problems:
  `docker logs --since 24h discord-arbiter 2>&1 | grep -E ' (WARNING|ERROR) '`.
  With `LOG_FORMAT=json`: `docker logs discord-arbiter 2>&1 | jq -c 'select(.level!="INFO")'`.
  Every summon logs one `summon … outcome=…` line; failures show `outcome=error:<kind>`.
- **Health:** `docker inspect --format '{{.State.Health.Status}}' discord-arbiter`. Unhealthy
  means the heartbeat is older than 3 minutes (not connected to Discord). Backups never affect
  health.

## Live eval run

Compares the previous code with this one, and Opus 5.5 with 5.6, on the labelled cases in
`evals/` (invented chats only). It makes paid API calls: about 47 cases × 3 repeats × 3 runs.
The Docker host needs neither `uv` nor Python. From a checkout, with the older commit in `OLD`:

```sh
OLD=origin/main
CTX=$(mktemp -d) && mkdir "$CTX/new" "$CTX/old"
git archive HEAD | tar x -C "$CTX/new"
git archive "$OLD" | tar x -C "$CTX/old"
rm -r "$CTX/old/evals" && cp -r "$CTX/new/evals" "$CTX/old/evals"
tar c -C "$CTX" . | docker build -t arbiter-evals -f new/evals/live.Dockerfile -
```

(Build on another host by piping the `tar` through `ssh <host> docker build …`.) On that host,
with `ANTHROPIC_API_KEY` already in the shell's environment:

```sh
mkdir -p ~/arbiter-evals && docker run --rm --name arbiter-evals \
  --user "$(id -u):$(id -g)" --cap-drop ALL --security-opt no-new-privileges \
  -e ANTHROPIC_API_KEY -v ~/arbiter-evals:/out arbiter-evals
docker rmi arbiter-evals
```

`-e ANTHROPIC_API_KEY` without a value passes the variable on without putting the key in the
command line or shell history; nothing in the container prints it. While the container runs, the
key is visible to anyone who may run `docker inspect` there; `--rm` removes it afterwards. The
run starts with one tiny call per model and stops (exit 3) with the reason when that fails, e.g.
the 400 for missing 30-day data retention. Only that check: append
`sh -c 'cd /new && .venv/bin/python -m evals.run --preflight --model claude-opus-5-6'`. A subset:
append `sh /new/evals/live.sh -k 'look_back|ruling'`; fewer repeats: `-e REPEAT=1`. The largest
summary (~120k estimated tokens, left out by default) alone: `sh /new/evals/live.sh -k near_cap`. Results:
`comparison.txt`, `old.json` and `new.<model>.json` in `~/arbiter-evals`.

## Feature switches

Set in Dockhand's env editor, then **Deploy** (restart) — see the
[README](../README.md#configuration) for details.

| Setting | Default | Effect |
|---|---|---|
| `VERDICT_BUTTONS` | `true` | **Appeal** / **Why?** buttons under new verdicts; `VERDICT_BUTTONS_HOURS` (24) until they are removed. There is no delete button. Set `false` to stop adding them; existing buttons then answer "turned off" privately and are removed on click |
| `EVIDENCE_LINKS` | `false` | Jump link to the deciding message under new verdicts |
| `REACTION_SUMMON` | `false` | ⚖️ reaction (`REACTION_SUMMON_EMOJI`) summons a judgement; adds the non-privileged reactions intent (no portal change) |
| `WELCOME_MESSAGE` | `false` | One welcome per server on join or first `/watch` |
| `ALLOWED_GUILD_IDS` | empty | Only these servers (comma-separated guild ids); empty = every server. Other servers: messages ignored, commands answered privately "not enabled", newly joined ones left. Check the startup log for `ALLOWED_GUILD_IDS active` and a WARNING listing servers the bot is in but that are not on the list (it does **not** leave those: kick it manually) |
| `PERSONALITY_DEFAULT` | `neutral` | Reply tone (`neutral`, `spicy`, `roast`, `based`) where no admin ran `/arbiter personality`; a server's own choice always wins. `based` may rule on vibes over facts (and says so) |
| `LEDGER_DEFAULT_ENABLED` | `false` | `/record` + `/leaderboard` where no admin ran `/arbiter ledger on\|off` |

A verdict reply posted before 2026-11-30 may still show a 🗑 button. Clicking it deletes
nothing: the clicker sees "📭 That button is no longer available." and the reply's buttons are
re-drawn without it.

## Common failures

### Token invalid (exit 3)

Log: `Discord rejected DISCORD_TOKEN (login failed)`. The token was reset (manually, or by
Discord after a leak or too many logins). Developer Portal → Bot → **Reset Token**, put the new
value in Dockhand's `DISCORD_TOKEN`, Deploy. See [Rotating secrets](#rotating-secrets).

### Privileged intents missing (exit 4)

Log: `Privileged intents not enabled`. Developer Portal → Bot → enable **Message Content
Intent** and **Server Members Intent** → save, then start the stack again. Nothing else to change.

### Invalid configuration (exit 2)

Log: `Invalid configuration (check .env): …` naming each bad setting and why (values are never
logged). Fix that variable
in Dockhand and Deploy. Settings reference: [README](../README.md#configuration).

### AI provider outage / circuit breaker open

Symptoms: users see `⚠️ The AI provider is failing right now — try again in a minute.` or
timeouts; status shows `LLM: ⚠️ provider failing — fast-fail for Ns more`; logs show ERROR
`LLM circuit … OPEN after N consecutive provider failures …` and `outcome=error:llm_*` summon
lines.

- The breaker closes by itself after `LLM_BREAKER_COOLDOWN_SECONDS` once a probe call succeeds.
  Nothing to restart.
- Check the provider's status page and the OpenRouter activity page (or the Anthropic
  Console usage page) for the key.
- `error:llm_auth` (401/403) is not an outage: the API key is wrong or out of credit — rotate
  or top it up. Auth errors never go to the fallback.
- For longer outages set `LLM_FALLBACK_MODEL` (and, for another provider,
  `LLM_FALLBACK_BASE_URL` / `LLM_FALLBACK_API_KEY`) and Deploy; status then shows how often the
  fallback answered. With `LLM_PROVIDER=anthropic` the fallback is another Claude model on the
  same API (e.g. `claude-sonnet-5-5`); for a full Anthropic outage switch back to OpenRouter
  ([above](#switch-the-ai-provider-to-anthropic-and-back)).
- `error:llm_refused` (Anthropic): the model or its safety classifier declined that request
  (users see a one-line "declined" message). Not an outage; nothing to do unless it is frequent.
- Timeouts with reasoning on: lower `LLM_REASONING` or raise `LLM_DEADLINE_SECONDS`.

### Disk full / read-only storage

Symptoms: status `⚠️ Storage: database full — N write(s) failed since HH:MM` or `DB:` showing
read-only / I/O; ERROR logs every 10 minutes; nightly backup `⚠ failed`. The bot keeps
answering from what it has but stops recording.

1. `df -h /opt/discord-arbiter/data` and `du -sh /opt/discord-arbiter/data/backups/*`.
2. Free space: delete old `pre-migrate-…` / `pre-restore-…` files you no longer need (they are
   never pruned automatically), lower `BACKUP_KEEP`, or grow the disk.
3. Read-only: check the mount and that the folder is still owned by `10001:10001`.
4. The warning clears with the next successful write; no restart needed. Messages posted while
   writes failed are re-imported by gap-fill on the next restart.

### Corrupt database (exit 6)

Log: `Not starting: the database … is damaged (…). Nothing was changed.` The startup check
(`DB_STARTUP_CHECK`) found damage. Docker keeps restarting it, harmlessly.

1. Stop the stack.
2. Optional: keep the damaged files for later salvage:
   `sudo cp -a /opt/discord-arbiter/data/arbiter.sqlite3* /root/arbiter-damaged/`.
3. [Restore](#restore-from-a-backup) the newest backup that passes `verify-backup` (run it via
   `docker compose run --rm --no-deps arbiter python -m arbiter.admin verify-backup …` while
   stopped). If the current file can't be snapshotted, use `restore --force`.
4. Start the stack. `DB_STARTUP_CHECK=off` starts on a damaged file — only for salvage.

### Storage unusable (exit 5)

Log says which: `Not starting: …arbiter.lock — another Arbiter (or an admin restore) is using
this database` (stop the other instance or wait for the restore); `Cannot open database …`
(permissions: `sudo chown -R 10001:10001 /opt/discord-arbiter/data`); or the pre-migration
backup failed (`The database was NOT migrated` — free disk space, check `backups/` is writable).

### Crash-loop guard

Log: `Restarted after 3 unclean exits in 15 min: waiting Ns before connecting to Discord
(crash-loop guard)`. The bot crashed repeatedly (exit 1, tracebacks above in the log) and now
delays each Discord login (30 s, 60 s, … 5 min) to protect the daily login budget. Fix the
cause (usually deploy the previous tag), then a clean stop/start clears the history. A
`docker stop` during the wait stops it immediately.

### Slash commands missing or outdated

Commands re-register when they, the application id or the build change (or once a day). Set
`FORCE_COMMAND_SYNC=true`, Deploy, then set it back. Global commands can take up to an hour
to appear; Discord clients may need a restart (Ctrl+R).

### Arbiter ignores a channel

Run `/watch` there (it says if the channel is already watched). Members without Read Message
History can still summon, but the answers only use their own messages (and the one they replied
to); the bot needs View Channel, Send Messages and Read Message History there. Check
`⏸️ paused` (mentions get a throttled one-line hint) and `verdicts off` (threads follow their
parent channel unless `/arbiter verdicts` was run in the thread).

## Rotating secrets

| Secret | Where to get a new one | Steps |
|---|---|---|
| `DISCORD_TOKEN` | Developer Portal → Bot → Reset Token (the old one stops working at once) | Update in Dockhand → Deploy |
| `LLM_API_KEY` (and `SELECTOR_API_KEY`, `LLM_FALLBACK_API_KEY` if set) | OpenRouter → Keys: create the new key first | Update in Dockhand → Deploy → check a summon works → delete the old key |
| `ANTHROPIC_API_KEY` | Anthropic Console → API keys: create the new key first | Update the Dockhand secret → Deploy → check a summon works → delete the old key |
| Tester bot token | Developer Portal of the tester app | `sudo` write it to `/opt/discord-arbiter/.tester-token` (mode 600) |

Secrets live only in Dockhand's env (or a `.env` next to the compose file) on the host — never
in the repository. Logs never print them. If a secret leaked, rotate it first, then check the
provider's usage for the leak window.

## Live integration run

The live harness ([tests/integration/](../tests/integration/)) drives the real bot from the
tester bot. Run it on the Docker host in a throwaway container as uid 10001 (the bot's
database is mode 600); the tester token never leaves the host:

```sh
D=$(mktemp -d); git archive HEAD | tar -x -C "$D"          # or copy a working tree
sudo chown -R 10001:10001 "$D"
E=$(umask 077; mktemp); { printf 'ARBITER_TEST_TOKEN=%s\n' "$(sudo cat /opt/discord-arbiter/.tester-token)"
  echo ARBITER_TEST_BOT_ID=<arbiter id>; echo ARBITER_TEST_CHANNEL_A=<id>; echo ARBITER_TEST_CHANNEL_B=<id>
  echo ARBITER_TEST_DB_DIR=/arbdata; echo ARBITER_TEST_REPORT=/w/report.jsonl
  echo UV_CACHE_DIR=/tmp/uvcache; echo UV_PROJECT_ENVIRONMENT=/tmp/venv; echo HOME=/tmp; } > "$E"
docker run --rm --user 10001:10001 -v "$D:/w" -v /opt/discord-arbiter/data:/arbdata:ro \
  -w /w --env-file "$E" ghcr.io/astral-sh/uv:python3.12-bookworm-slim \
  sh -c 'uv sync --locked -q && uv run pytest -m integration tests/integration -v -s'
sudo rm -rf "$D"; rm -f "$E"
```

A run takes about 10 minutes and makes about 14 real summons (it respects the 20 s cooldown).
Every message in channel A stays in the 24 h window, so run it at most a few times a day.
Afterwards `tests/integration/cleanup.py` deletes the tester's threads and both bots' messages
in the two test channels (keeping the watch notice); `ARBITER_TEST_NO_CLEANUP=1` keeps them.
The tester bot needs the Message Content intent, View/Send/Read History/Create Public Threads
plus Manage Messages and Manage Threads in both channels, and its id in `TRUSTED_BOT_IDS`.
Slash commands can't be driven by a bot; check `/appeal`, `/recall`, the `-private` variants
and the admin commands by hand.
