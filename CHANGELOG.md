# Changelog

All notable changes to Arbiter. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). There is no tagged release yet (the
package version is `0.1.0`); work ships in numbered rounds, each one PR, and every merge to
`main` publishes an image tagged `sha-<commit>`. Rounds are listed newest first; dates are
merge dates (UTC).

## [Unreleased]

### Question-first follow-ups — 2026-12-27

#### Fixed
- A ruling whose reply has no valid verdict header on line 1 (late, malformed or missing) is asked
  for once more, and is shown as a plain answer when that doesn't help. In a big window it was stored as a verdict without a winner, which both sides could
  appeal.
- "Where is the summary Kim posted?" or "what was last week's recap about?" are questions, not
  requests for a summary.

### Question first: answers by default, more context, Opus 5.6 — 2026-12-27

Owner decision after user feedback: most mentions are questions, but they were judged like
disputes, and the bot didn't look back far enough. No schema change.

#### Changed
- **Arbiter answers by default.** A verdict needs the summoner to ask for one ("judge this",
  "who's right?", "rate this claim", "whose fault is it?" …). "Is X better than Y?", "is Kim
  right?", "what do you think of …" or "did Kim or Bob book it?" get a plain answer: no ⚖️, no
  stored verdict, no appeal. Clear wordings are recognised locally; for any other the model
  decides, and a separate check that sees only the summoner's words must confirm it, so a chat
  message can't trigger a verdict. ⚖️ reactions, re-judging, appeals and verdicts-off are
  unchanged.
- **A bare `@Arbiter`** answers the message it replies to or your own last question, else asks
  "🤔 What do you want to know?". It no longer produces a verdict.
- **Questions get the whole window** (24 h / `MAX_CONTEXT_TOKENS`) in one AI call, no selector.
  This reverses the 2026-11-30 question cap: `QUESTION_MAX_MSGS`, `QUESTION_MAX_TOKENS` and
  `QUESTION_TONE_MSGS` now default to values larger than any window; `100` / `8000` / `10` bring it
  back. (Not `0`: that still means "no messages", here and in older images.) **A value set in
  the deployment's environment still wins.**
- A **replied-to message** is always included with 10 messages around it, however old.
- **Tl;dr / summary length grows with the chat**: 1 to 6 lines and 5 to 12 lines. All caps live in
  `arbiter.reply_limits`.
- `SUMMARY_GAP_MINUTES` defaults to `90` (was `45`), and a Discord reply across a gap continues
  the conversation.
- When the selector fails or picks nothing, the ruling uses the whole window instead of the
  newest 100 messages.
- **Default Anthropic model `claude-opus-5-6`** (same price as Opus 5.5). It needs 30-day data
  retention on the account; `claude-opus-5-5` stays supported.
- A verdict without a selection or ids is stored with the named sides' messages, at most 200, so
  not everyone in the channel becomes a party.
- `/tldr` and `/summarize` with a `topic` no longer use the selector.
- A summary the model chose for a question about a past time states the span it covers.
- A summon is stopped after 120 s in total (`outcome=error:summon_timeout`); one arbiter call after
  at most 110 s (was 180 s), or after 50 s without any text when a fallback model is set.
- Summon log `scope=`: `chat` is gone; new `history` and `capped`.

#### Added
- **Automatic history search**: when the window doesn't hold the answer, the bot searches older
  history itself (the `/recall` path, with its permissions) before replying, once, and says so
  when there is nothing either.
- **`period`** option on `/tldr`, `/summarize` and their private variants (last hour … 7 days), and
  phrases such as "tldr of the last 3 days", "summarise yesterday" or "tldr since Monday" in a
  mention. "What did I miss?" and "catch me up" on their own are summary requests. A time that isn't
  understood makes the reply state the span it covers.
- `SUMMARY_MAX_TOKENS` (120000): a period that doesn't fit is covered from its newest part, and the
  reply says from when.
- Prices and refusal fallback for `claude-opus-5-6` / `claude-sonnet-5-6`, and prices for the
  models a refusal can fall back to.
- The current time is part of every request, for "today" and "yesterday".

#### Evals
- 26 new cases (question words, look-back, history search, rulings, injections, tl;dr length).
  `--model A --model B` and `--compare a.json b.json` report accuracy, latency and tokens side by
  side, with cases that changed by design apart; time to the first visible text and calls per
  case are recorded. A live run starts with a one-call preflight; `evals/live.Dockerfile` runs a
  before/after without `uv` on the host.

### Prompt trim: less hidden thinking — 2026-11-30

#### Changed
- **Leaner arbiter prompts.** A live eval after round 13 showed the same verdicts but ~40% more
  hidden thinking. The shared core no longer lists header kinds (each TASK gives its one
  header), duplicated rules are gone (mentions live only in the SECURITY RULES, the alias
  example appears once), and the VERDICT RULES are four flat bullets (header with `losers`,
  one winner, lone claim, substance + fact check) that only auto / verdict / appeal carry.
  Stable system blocks shrink 3–18% (planner and selector untouched; every block stays above
  Anthropic's 512-token cache minimum).
- **Clarifying questions are only the question.** The prompt asks for "🤔" plus one question
  under 60 characters and never a description of the chat; `clarify_question` also drops a
  lead-in sentence ("No dispute here, just greetings; what should I rule on?" → "🤔 What
  should I rule on?").

#### Evals
- Expectation patterns are case-insensitive; an aliases-only trailer is legal (and not body
  text) when the prompt asked for one; clarify replies must be one short question
  (`clarify_short`); two `based_vibes` cases are scored per personality (based: the funnier,
  factually wrong side wins with the wink; others: the factual side).

### Owner decisions on open questions 4–20 — 2026-11-30

Schema **v8** (additive; the usual verified `pre-migrate-v7-to-v8-…` snapshot is written first).

#### Changed
- **Only the losing side may appeal** (Q6). The arbiter's verdict header now names who the
  ruling goes against (`"losers": [...]`, never bystanders); the names are matched to the
  verdict's parties and stored (`verdicts.losers`). Winners, bystanders and the summoner (unless
  they lost) get "⚖️ Only someone the last verdict went against can appeal it." With no clear
  loser every party may appeal; the first appeal ruling stays final for everyone. Verdicts from
  before v8 derive their losers from the stored winner (every party but the winner).
- **Final rulings can't be re-judged** (Q5). Replying "@Arbiter rule again" to an appeal
  ruling — or to a verdict that was appealed — is refused like a second `/appeal`
  ("⚖️ That ruling came from an appeal and is final — reply with a question about it
  instead."), without an AI call. Follow-up questions ("why?") are still answered.
- **Summons in a channel run one at a time** (Q8), from the AI call to the posted reply
  (appeals included). A waiting summon shows "⚖️ Waiting for the summon before this one…"; if a
  verdict was posted meanwhile, a "who's right?" replying to one of its messages gets a link to
  it instead of a second AI call (no more "(already ruled)" flicker); after 60 s: "⏳ I'm still busy with another summon in
  this channel — try again in a minute."
- **Free follow-up scope** (Q9): the one cooldown-free follow-up per verdict is limited to the
  verdict's parties and its summoner (`verdicts.summoner_id`), within 30 minutes of the verdict.
- **Read Message History is no longer required** (Q10) to summon or appeal. Without it, the
  model only sees the member's own messages plus the message they replied to or reacted on, so
  the bot never reveals history they can't read. The "🔒 You need Read Message History…" line is
  gone.
- **Verdict snapshots are refreshed** (Q12) when an appeal or a follow-up uses them: edited
  messages show their current text (marked "(edited)" for the model); deleted messages are kept
  (marked "(deleted)") unless the author re-posted a near-duplicate (similarity ≥ 0.8) within
  2 minutes — a typo fix, dropped. The message store itself still mirrors deletes as before.
- **Threads inherit "verdicts off"** (Q4) from their parent channel unless `/arbiter verdicts`
  was run in the thread itself (`watched_channels.verdicts_explicit`; existing "off" settings
  are marked explicit by the migration).
- **AI provider failures on public slash commands are public** (Q17), shown where the answer
  would have been (`/ask`, `/tldr`, `/summarize`, `/recall`, `/appeal` under the appellant's
  argument). Refusals and permission errors stay private.

#### Added
- **Paused hint for @mentions** (Q18): "⏸️ Arbiter is paused in this server — an admin can run
  /arbiter resume." at most once per member and channel every 10 minutes.
- **Deleted data on disk** (Q13): `PRAGMA secure_delete=ON` on the bot's and the maintenance
  connection; the incremental FTS5 merge now runs daily (was weekly), dropping deleted
  messages' index entries (no full-index `'optimize'` under the write lock). The
  retention of deleted data in backups (`BACKUP_KEEP` days) is documented in the README and the
  runbook.

#### Unchanged (decided as-is)
- Q7 `#N` removal in replies, Q11 owner-only file modes (600), Q14 private threads auto-watched,
  Q15 alias confirmation rule, Q16 same display name as manual alias, Q19 throttled
  not-watched hint, Q20 reply wording.

### Guild allowlist — 2026-11-30

#### Added
- **`ALLOWED_GUILD_IDS`** (empty = every server, unchanged): a comma-separated list of server
  ids. Elsewhere and in DMs, message/reaction/thread/member events are ignored; slash commands,
  autocomplete, verdict buttons and the appeal form get a private "🔒 Arbiter isn't enabled on
  this server."; a newly joined server is left (no welcome); startup gap-fill, history import
  and the verdict-button sweep skip it. Servers the bot is already in are only reported as a
  startup WARNING, never left automatically. Non-numeric entries stop the bot at start.

### Bounded question context and a cost-only `/arbiter status` — 2026-11-30

#### Fixed
- **A simple question no longer sends thousands of messages.** Every mention loaded the whole
  candidate window (24 h, up to `MAX_CONTEXT_TOKENS` = 30k tokens — thousands of short messages
  in a busy or freshly backfilled channel, since imported messages keep their real timestamps).
  Above 100 messages the selector always ran over all of it; for a general question it rightly
  named no messages, and the pipeline then fell back to the newest `SELECTOR_SKIP_TOKENS` (10k)
  tokens — about 1,100 messages — and a selector range such as `"1-3000"` was sent whole. Now a
  cheap local check (`window.question_scope`, no AI) runs first: a standalone question ("what's
  the weather like in Amsterdam today?") gets only the newest `QUESTION_TONE_MSGS` (10)
  messages and no selector call; a question that refers to the chat (pronouns, "above",
  "said", a member's name, a mention, a reply) gets the newest `QUESTION_MAX_MSGS` (100) /
  `QUESTION_MAX_TOKENS` (8000) and is answered in question mode (never a stored verdict). Verdict/comparison wording, catch-up questions ("what did I
  miss?"), recall/re-judge phrasing and vague summons keep the normal path, where a selector
  intent of `question` is capped the same way (tone slice when it named nothing), the
  selector-failure fallback is limited by `SELECTOR_SKIP_MESSAGES` as well as tokens, and every
  arbiter call's chat context is capped at `MAX_CONTEXT_TOKENS` (re-judges included).
  "🔍 Reading N messages…" now counts the messages actually read.

#### Added
- `QUESTION_MAX_MSGS` (100), `QUESTION_MAX_TOKENS` (8000), `QUESTION_TONE_MSGS` (10).
- The summon log line has `scope=` (`general`, `chat`, `window`, `selector-question`,
  `fallback`) and `context_msgs=` (chat messages sent to the arbiter). No content.
- Daily rollups count `unpriced_calls` (LLM calls without a known cost); rollups older than
  400 days are folded into a carry-over row instead of being dropped, so all-time spend is kept.
  Rollups written before this release have no `unpriced_calls`, so unpriced calls from before
  the deploy are not marked `≥`.

#### Changed
- **`/arbiter status` shows only costs** (owner request): provider and model, its price per
  million tokens (input / output / cache read; "price unknown" when not in the price table),
  the selector's price when it is a different model, and this server's spend today, last 7
  and 30 days and all time with summons and the average cost per summon; `≥ $x` marks periods
  with unpriced calls. Same permissions (Manage Server, ephemeral). The health lines (gateway,
  breaker, DB, backups, storage, channel list, import progress) are gone from Discord; the logs
  carry them ([runbook](docs/RUNBOOK.md#reading-status-and-logs)).

### Claude Fable prices — 2026-11-30

#### Added
- `LLM_PROVIDER=anthropic` prices `claude-fable-5-2` ($8 / $40 per M tokens, cache reads
  $0.20, cache writes 1.25x input) and `claude-fable-5-1` ($10 / $50, cache reads $0.25), so
  `/arbiter status` and the daily metrics show a cost with Fable. Both opt in to the
  server-side refusal fallback (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`)
  like Opus/Sonnet 5.5. README has the full price table.

### Anthropic provider and a less cringe personality — 2026-11-30

#### Added
- `LLM_PROVIDER=openrouter|anthropic` (default `openrouter`: nothing changes until it is
  flipped). `anthropic` calls the Anthropic Messages API through the official `anthropic` SDK
  (`AsyncAnthropic`, SDK retries off) with `ANTHROPIC_API_KEY`; `LLM_MODEL` defaults to
  `claude-opus-5-5` there (`claude-sonnet-5-5`, `claude-haiku-5-5` also supported and priced).
  New `LLM_EFFORT` (`low`) and `SELECTOR_EFFORT` (empty = `LLM_EFFORT`) set
  `output_config.effort`; no sampling parameters and no `thinking` field are sent. The stable
  system prompt is a cached block, the personality fragment follows it uncached; `cached_tokens`
  in the summon line counts cache reads. Opus/Sonnet 5.5 opt in to the server-side refusal
  fallback. A refusal is a one-line error (`error:llm_refused`); `max_tokens` takes the existing
  truncation path. Cost is computed from token usage with a price table, so `/arbiter status`
  and the daily metrics keep their cost figures. Retries, deadlines, the circuit breaker and
  `LLM_FALLBACK_MODEL` behave the same for both providers. Runbook: how to switch and roll back.

#### Changed
- `LLM_API_KEY` is required only with `LLM_PROVIDER=openrouter`; `LLM_MODEL` defaults to empty
  (= the provider's default model; compose no longer pins the DeepSeek id). A missing provider
  key or an OpenRouter-style model id with `anthropic` stops the bot at start (exit 2).
- Personalities `spicy`/`roast`/`based`: no more forced gamer slang list. The voice is a sharp,
  dry-witted friend in the group chat — humour from what people actually said, deadpan
  understatement and precise burns, slang only when mirroring the chat, no emoji spam, never
  explaining the joke. Confidence, swearing, the roast and the based wink are unchanged;
  `neutral` is byte-identical.

### Personality — 2026-11-30

#### Added
- `/arbiter personality [neutral|spicy|roast|based]` (Manage Server; no option shows the
  current one) sets the tone of every reply in the server, stored in `meta` (no schema change).
  `PERSONALITY_DEFAULT` (`neutral`) applies to servers that never chose. `neutral` keeps the
  prompts byte-identical; `spicy` is blunt banter; `roast` adds a roast of the loser;
  both still pick the evidence-backed winner. `based` may rule on vibes over facts and must say
  so in the verdict ("factually wrong, spiritually correct"). All keep the functional rules (no
  pings, header/trailer format, length caps) and the output filter; content safety is left to
  the model provider and Discord's moderation (owner decision). `/help` and
  `/arbiter status` show the current personality.

### Optional features — 2026-11-30 (#13, #14, #15, #18, #17)

Owner decision 2026-11-30 (see `docs/OPEN_QUESTIONS.md` #28). No schema change.

#### Added
- Ledger (#13): `/record`, `/leaderboard` and `/arbiter ledger on|off`, computed from stored
  verdicts. Off by default (`LEDGER_DEFAULT_ENABLED=false`).
- Reaction summon (#14): ⚖️ (`REACTION_SUMMON_EMOJI`) on a message in a watched channel
  summons a judgement anchored there. Off by default (`REACTION_SUMMON=false`); when on, the
  bot also subscribes to the non-privileged Guild Message Reactions intent.
- Welcome (#15): one short, ping-free message per server on join or first `/watch`. Off by
  default (`WELCOME_MESSAGE=false`).
- Evidence links (#18): a code-built jump link to the deciding message under new verdicts.
  Off by default (`EVIDENCE_LINKS=false`).
- Verdict buttons (#17): **Appeal** and **Why?** under new verdict replies, removed after
  `VERDICT_BUTTONS_HOURS` (24). **On by default** (`VERDICT_BUTTONS=true`); no button can
  delete, hide or dismiss a verdict — the proposed 🗑 button was dropped, and its custom id
  only answers "no longer available" privately.

#### Changed
- Appeals are public: whether from the **Appeal** button or `/appeal`, the appeal's message
  now shows who appealed and their argument (`⚖️ **<name>** appeals:` + a quote) above the
  progress and the final ruling, instead of only the appellant seeing what they argued. The
  argument goes through the output filter (no pings, links, invisible characters or trailer
  JSON; markdown escaped; one line, ≤ 500 characters) and is sent with no allowed mentions.
  Refusals and errors stay private one-liners and never show the argument.
- Because verdict buttons are on by default, the arbiter prompt for verdicts and appeals now
  asks for a short hidden `"why"` field in the line-1 header (stored for the **Why?** button;
  a few more output tokens per verdict). `VERDICT_BUTTONS=false` restores the previous prompt.
- `python -m arbiter.admin purge-channel` also deletes the verdicts' stored reasons and button
  state.

### Round 17 — documentation sweep

#### Added
- `docs/RUNBOOK.md`: deploy/redeploy via Dockhand, rollback, restore, status and logs, a
  failure playbook (exit codes 2–6, provider outage, disk full, crash-loop guard) and secret
  rotation.
- `docs/OPEN_QUESTIONS.md`: every owner question from the round 9–13 PRs in one list, with
  what the code does today and which ones later rounds resolved.
- `CONTRIBUTING.md`, `SECURITY.md`, this changelog.
- `tests/test_docs.py`: the README's settings, commands, options, exit codes, admin CLI and
  permission integers are checked against the code; relative links and anchors must resolve.

#### Changed
- README restructured (what it does → quick start → Discord setup → configuration →
  commands → how it works → privacy → operations → development); every setting is listed with
  its default.
- `docs/SPEC.md` updated to the implemented behaviour (v1.0) with a round-by-round history.
- `.claude/` is git-ignored.

#### Fixed
- `deploy/compose.yaml` did not pass `SELECTOR_TIMEOUT_SECONDS` through, so setting it in
  Dockhand's env editor had no effect.

## Round 16 — code health — 2026-11-30 (#27)

### Changed
- pyright strict for `src/` (0 errors) and basic for `tests/`, run in CI; much broader ruff
  rule set.
- `pipeline`, `db` and `bot` split into smaller modules (`window`, `selector`, `trailer`,
  `clarify`, `recall`, `records`, `schema`, `progress`, `supervisor`); old import paths still
  work. Dead code removed. No behaviour change.

## Round 15 — observability — 2026-11-30 (#25)

### Added
- One structured `summon` log line per summon/command (kind, path, timings, tokens, cost,
  model, outcome); no content or names.
- Rolling 24 h metrics and persisted daily rollups (`metrics_daily`, schema v7).
- `LOG_FORMAT=json`; collapsing of repeated WARNING/ERROR lines.

### Changed
- Compact `/arbiter status` with summons, latency percentiles, tokens and cost; names of
  channels the admin can't view are hidden.

## Round 14 — test quality — 2026-11-30 (#26)

### Added
- Hypothesis property tests, error-path tests, a mutation-testing spot check, a no-network
  guard for unit tests, parallel CI with a coverage floor (coverage 92 → 96 %).

### Fixed
- Output filter: removing an internal id could join fragments into a live link; repeated `@`
  could leave `@everyone`; repeated heading/status prefixes survived.
- Invisible-character stripping could split an ASCII word and let a forged delimiter through.
- A trailer object could be re-formed from the text around a removed one and get posted.
- Limiter pruning rescanned its maps on every claim during bursts.

## Round 13 — prompt & token efficiency + offline evals — (#24)

Rebased onto the Anthropic provider, personalities and bounded question context (#29–#33).
Live eval still outstanding: see [docs/OPEN_QUESTIONS.md](docs/OPEN_QUESTIONS.md) item 27.

### Added
- `evals/`: 27 labelled cases on the real pipeline and the real provider clients
  (`--provider openrouter|anthropic`, `--personality`), offline by default (scripted model on
  an in-process SDK stand-in, simulated prompt caching) and `--live` opt-in; format checks,
  token inventory, cache-stability check, latency, cost. Runs in CI for both providers
  (`tests/test_evals.py`).

### Changed
- System prompts are prefix-stable: every one starts with the same security block, all
  arbiter modes share one core, judging modes also share the verdict rules; only the task,
  limit and trailer request differ at the end (the personality fragment stays last, after the
  Anthropic cache breakpoint).
- Arbiter fact-check rule: a side's factually wrong key claim counts against them and the
  verdict says so briefly with the correct fact. `based` names it as relaxed along with the
  "judge substance" rule (vibes rulings still need the wink).
- Shorter selector / planner / arbiter / alias wording (system prompts −8.6 % tokens over
  the eval run); trailer ids may be ranges (`3-9`); tl;dr/summary on the selector-skip path
  no longer ask for trailer ids (alias-only trailer instead).
- Output budgets sized from the caps (arbiter 600, summary 800, selector 2000, planner 500)
  plus 1000 tokens when an OpenRouter client's reasoning is on (primary or fallback model);
  Anthropic keeps its own 2048-token thinking headroom on top.

## Round 12 — resilience — 2026-11-30 (#23)

### Added
- Hard per-call LLM deadline (`LLM_DEADLINE_SECONDS`), own retry policy (transient errors
  only, before output, `Retry-After` ≤ 20 s), optional fallback model (`LLM_FALLBACK_*`),
  circuit breaker (`LLM_BREAKER_*`).
- Startup database check (`DB_STARTUP_CHECK`, exit 6 when damaged), crash-loop guard before
  Discord login, `FORCE_COMMAND_SYNC`, `on_resumed` with single-flight gap-fill, supervised
  background loops, bounded in-memory maps.

### Fixed
- A failed or cancelled multi-statement write could be committed by the next write; writes
  are now rolled back on failure and retried on `database is locked`.
- Disk-full/read-only errors logged a traceback per message; now logged once and shown in
  status.
- A failing command sync crashed start-up into a restart loop.

## Round 11 — interaction/UX consistency — 2026-11-30 (#22)

### Added
- `/help`; `/alias remove` autocomplete; a catalogue of every user-facing string
  (`src/arbiter/messages.py`, snapshot-tested).

### Changed
- Consistent one-line refusals and errors ("what happened — what to do"), ephemeral on slash
  commands; admin commands hidden from members without the permission; throttled
  not-watched hint for mentions.

## Round 10 — security & privacy — 2026-11-30 (#21)

### Security
- Invisible-Unicode prompt injection neutralised (tag characters, zero-width, bidi); forged
  message lines defanged; display names go through the output filter.
- Members need Read Message History to summon; follow-ups skip cooldowns only once per
  member and verdict; members can't claim another member's name as an alias.
- Database, WAL and backups are owner-only (mode 600, umask 077).
- Only the last trailer may carry alias feedback; `/aliases list` bounded.
- HTTP/SQL libraries stay at INFO under `LOG_LEVEL=DEBUG`; CI actions and base images pinned
  by digest; `cap_drop: ALL` in compose.

## Round 9 — correctness — 2026-11-29 (#19, #20)

### Fixed
- Twelve correctness bugs found by a code sweep, each with a regression test (schema v6:
  threads deactivated with their parent are revived by re-watching it).
- A re-judge or follow-up on a verdict now reuses that verdict's messages instead of letting
  the selector pick another dispute (#20).

## Round 8 — performance — 2026-11-29 (#16)

### Changed
- FTS and recall query plans fixed (seconds → milliseconds on million-message channels;
  schema v5), non-blocking progress edits, selector id ranges, cache-stable prompt prefixes.

## Round 7 — operations — 2026-11-29 (#12)

### Added
- `arbiter.admin restore` with instance lock and pre-restore snapshot, `BACKUP_COPY_DIR` and
  `ARBITER_INSTANCE`, storage line in status, nightly SQLite maintenance, `/arbiter cap` and
  `GUILD_DAILY_CAP_MAX`, graceful SIGTERM handling.

## Round 6 — verified backups — 2026-11-29 (#11)

### Added
- Verified, atomic backups; pre-migration snapshot (start-up refuses if it fails, exit 5);
  missed-night catch-up; last backup in status (schema v4 `meta`); `verify-backup`.

## Round 5 — selector threshold, README, image publishing — 2026-11-29 (#9, #10)

### Changed
- The selector runs when **either** the message or the token threshold is exceeded.

### Added
- Multi-arch images, cosign keyless signing, SBOM and SLSA provenance; README hero.

## Round 4 — live re-test fixes — 2026-11-29 (#7, #8)

### Fixed
- Follow-ups never return a cached verdict; deleted/inaccessible threads are no longer
  gap-filled (schema v3); recall answers include times; tldr/summary cover the latest
  conversation (`SUMMARY_GAP_MINUTES`).

## Rounds 1–3 — initial build and live testing — 2026-11-29 (#1–#6)

### Added
- Core bot (#1): passive logging with full history import and gap-fill, two-step
  selector/arbiter pipeline, verdict cache, appeals, clarify flow, `/recall` over FTS5,
  nickname learning, usage limits, output filter, admin CLI, Docker image and compose stack.
- Live Discord integration harness with a tester bot (#2) and long-conversation scenarios
  (#4).

### Fixed
- Findings from the live runs (#3, #5, #6): tldr caps, exempt cooldowns, alias learning,
  reasoning budget, selector robustness, multi-topic summaries, recall routing, one-line
  clarifying questions.
