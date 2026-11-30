# Open questions for the owner

Owner-facing questions raised in the PR bodies of rounds 9–13 (PRs #19, #21, #22, #23, #24),
in the spec, and during the round 17 documentation sweep — collected in one place,
de-duplicated, and checked against the code on `main` (round 16, `a571193`).

Each entry says what the code does **today**, so "no answer" simply keeps that behaviour.
Status: **Open** (needs a decision) · **Resolved** (a later round settled it) · **Default kept**
(implemented with a sensible default; confirm or change via configuration).

## Summary

| # | Topic | Source | Status |
|---|---|---|---|
| 1 | Hard per-call LLM deadline | #19 Q1 | Resolved (round 12) |
| 2 | Hide private channel names in `/arbiter status` | #21 Q6 | Resolved (round 15) |
| 3 | Intents enabled on the production app | SPEC §13 | Resolved (bot runs live) |
| 4 | Verdicts-off inheritance for threads | #19 Q2 | Open |
| 5 | Re-judging an appeal ruling via a reply | #19 Q3 | Open |
| 6 | One appeal per verdict vs one per party | #19 Q4 | Open |
| 7 | `#N` removal in replies | #19 Q5 | Open |
| 8 | Serialising concurrent summons in a channel | #19 Q6 | Open |
| 9 | Scope of the free follow-up | #21 Q1 | Open |
| 10 | Read Message History requirement | #21 Q2 | Open |
| 11 | Owner-only file modes | #21 Q3 | Open |
| 12 | Edited messages in verdict snapshots | #21 Q4 | Open |
| 13 | Deleted data on disk (`secure_delete`, retention) | #21 Q5 | Open |
| 14 | Private threads auto-watched | #21 Q7 | Open |
| 15 | Stricter alias-confirmation rule | #21 Q8 | Open |
| 16 | Same display name as manual alias | #21 Q9 | Open |
| 17 | Private errors on public slash commands | #22 Q1 | Open |
| 18 | Hint for @mentions while paused | #22 Q2 | Open |
| 19 | Throttled not-watched hint | #22 Q3 | Open |
| 20 | Reply wording | #22 Q4 | Open |
| 21 | LLM deadline defaults | #23 Q1 | Default kept |
| 22 | Fallback model in production | #23 Q2 | Default kept (off) |
| 23 | Breaker thresholds | #23 Q3 | Default kept |
| 24 | Startup `quick_check` cost | #23 Q4 | Default kept |
| 25 | Crash-loop guard timings | #23 Q5 | Default kept |
| 26 | Timeouts no longer retried | #23 Q6 | Default kept |
| 27 | Round 13 live eval run and merge | #24 | Open |
| 28 | Opt-in feature PRs | #13–#15, #17, #18 | Resolved (owner decision 2026-11-30) |
| 29 | Rolling back across a schema migration | round 17 | Open |
| 30 | Private vulnerability reporting | round 17 | Open |

## Resolved by later rounds

1. **Hard per-call LLM deadline** (#19 Q1). `LLM_TIMEOUT_SECONDS` was only an idle timeout,
   so SSE keep-alives could hold a summon open indefinitely. *Resolved in round 12:*
   `LLM_DEADLINE_SECONDS` (auto 60 s / 180 s with reasoning) bounds every call.
2. **Private channel names in `/arbiter status`** (#21 Q6). *Resolved in round 15:* channels
   the invoking admin can't view are listed as `🔒 (a channel you can't view)`.
3. **Privileged intents** (SPEC §13 "owner unsure these are on"). *Resolved:* the bot has run
   live and the integration harness passed; without them it exits with code 4 and says so.

## Open — behaviour

4. **Verdicts-off and threads** (#19 Q2). `/arbiter verdicts off` is stored per channel id;
   threads under that channel still default to verdicts on. Should threads inherit the
   parent's setting?
5. **Re-judging a final ruling** (#19 Q3). Replying `@Arbiter rule again` to an *appeal* ruling
   produces a fresh verdict, which sidesteps "the appeal is final". `/appeal` itself is
   refused after an appeal ruling. Intended?
6. **One appeal per verdict** (#19 Q4). The first appeal ruling settles it for everyone: the
   other party then gets "⚖️ That ruling came from an appeal and is final." The spec says "max
   one appeal per party per verdict". Keep "first appeal settles it"?
7. **`#N` removal in replies** (#19 Q5). The output filter removes `#N` when N is a short id in
   the window, which also hits legitimate text such as "ranked #1". (Input-side defanging was
   narrowed in round 10; the output side is unchanged.) Accept?
8. **Concurrent summons in one channel** (#19 Q6). Only the verdict store and appeals are
   serialised per channel; two simultaneous summons both run, and the loser's reply ends as
   "(already ruled)" after briefly streaming. Fully serialise (more latency for the second)?
9. **Free follow-up scope** (#21 Q1). Any member gets one cooldown-free follow-up per verdict,
   with no age limit. Limit it to the parties / summoner, or to e.g. 10 minutes?
10. **Read Message History** (#21 Q2) is required for every summon, including `/appeal`.
    Right for "suggestion box" channels where members can post but not read?
11. **File mode 600** (#21 Q3). Host-side tools reading `/opt/discord-arbiter/data` or the NAS
    copy as another non-root user get "permission denied". Is root / uid 10001 enough?
12. **Edited messages in verdict snapshots** (#21 Q4). A snapshot keeps the text as judged;
    appeals and follow-ups show the pre-edit text (deletes are honoured). Keep, drop or refresh
    edited messages?
13. **Deleted data on disk** (#21 Q5). Deleted rows remain in SQLite free pages and FTS segments
    until a merge/VACUUM, and in backups for `BACKUP_KEEP` days. Enable
    `PRAGMA secure_delete=ON` (small write cost) and/or document a retention window?
14. **Private threads** (#21 Q7) under a watched channel are auto-watched; the consent notice
    is posted only in the parent ("this channel and its threads"). OK?
15. **Alias poisoning via the model** (#21 Q8). A prompt-injected reply could still propose
    and confirm a mocking alias (round 10 narrowed alias feedback to the final trailer). Require
    confirmation from a different summon than the proposal?
16. **Same display names** (#21 Q9). Two members with the same display name can't use each
    other's name as a manual alias, even when an admin sets it. OK?
17. **Errors on public slash commands are private** (#22 Q1). Members don't see someone else's
    "⚠️ The AI provider timed out" from `/ask` or `/appeal`. Keep, or make LLM failures public?
18. **@mentions while paused** stay silent; slash commands say "paused — an admin can run
    /arbiter resume" (#22 Q2). Add a throttled one-line hint for mentions too?
19. **Not-watched hint on @mention** is throttled to once per member and channel per 10 min
    (#22 Q3). OK?
20. **Wording** (#22 Q4). The daily-cap line includes "(in 3h 12m)", the cooldown line dropped
    "Slow down". Any tone preferences? All strings live in `src/arbiter/messages.py`.

## Default kept — confirm or tune via configuration

21. **Deadline defaults** (#23 Q1): 60 s with reasoning off, 180 s on. Enough for the slowest
    real summaries, or set a fixed `LLM_DEADLINE_SECONDS`?
22. **Fallback model** (#23 Q2): `LLM_FALLBACK_MODEL` is off. Enable it in production, and with
    which model? It shares the key and data-collection prefs unless `LLM_FALLBACK_*` are set.
23. **Breaker thresholds** (#23 Q3): 5 failures / 120 s / 60 s cool-off; the selector shares the
    breaker when it uses the same model and endpoint, so a dead provider trips it after about
    2 summons. OK?
24. **Startup check cost** (#23 Q4): `DB_STARTUP_CHECK=quick` reads the whole file (≈ 1 s/GB).
    Keep `quick`, or `off` for very large databases?
25. **Crash-loop guard** (#23 Q5): 3 unclean exits in 15 min → 30 s … 5 min wait before login.
    OK? (Fixed in code, not configurable.)
26. **Timeouts are not retried** (#23 Q6): an idle timeout goes to the fallback (if set) or the
    user, instead of the SDK's former retry (≈ 2× the timeout). OK?

## Open — pending work

27. **Round 13 (PR #24, open): prompt & token efficiency + offline eval harness.** Rebased
    onto #29–#33; the offline eval passes for both providers in CI. Owner action: run the
    live eval on `main` and on the branch with the production provider (e.g.
    `ANTHROPIC_API_KEY=… uv run python -m evals.run --provider anthropic --live --json
    evals-live.json`, plus `--personality based` if that is the server default) and compare
    the `planted_error` category and `format_ok` counts before merging.
28. **Opt-in feature PRs** (no schema change). *Resolved — owner decision 2026-11-30:* all
    five merged.
    - #13 Ledger: approved as-is — off by default (`LEDGER_DEFAULT_ENABLED=false`,
      `/arbiter ledger on|off` per server).
    - #14 Reaction summon: approved as-is — off by default (`REACTION_SUMMON=false`; adds the
      non-privileged reactions intent when on).
    - #15 Welcome: approved as-is — off by default (`WELCOME_MESSAGE=false`).
    - #18 Evidence links: approved as an optional feature, off by default
      (`EVIDENCE_LINKS=false`).
    - #17 Verdict buttons: approved with changes — the 🗑 delete button was removed (no button
      may delete, hide or dismiss a verdict; stale 🗑 buttons answer "no longer available")
      and the feature is **on by default** (`VERDICT_BUTTONS=true`).

## Open — found in round 17

29. **Rolling back across a schema migration.** An older image does not refuse a database
    with a newer schema version; it starts and ignores the tables/columns it doesn't know
    (`Database.migrate` returns when current ≥ target). Today all migrations are additive, so
    this works, but a future non-additive migration could silently misbehave. Should start-up
    refuse a newer schema (exit 5) and point at the `pre-migrate-…` snapshot? The runbook
    documents the current behaviour.
30. **Private vulnerability reporting** is disabled on the GitHub repository. `SECURITY.md`
    asks reporters to use it; enable it under Settings → Code security, or name another
    private contact.
