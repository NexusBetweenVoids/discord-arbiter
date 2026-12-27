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
| 4 | Verdicts-off inheritance for threads | #19 Q2 | Resolved (owner decision 2026-11-30) |
| 5 | Re-judging an appeal ruling via a reply | #19 Q3 | Resolved (owner decision 2026-11-30) |
| 6 | One appeal per verdict vs one per party | #19 Q4 | Resolved (owner decision 2026-11-30) |
| 7 | `#N` removal in replies | #19 Q5 | Resolved (owner decision 2026-11-30) |
| 8 | Serialising concurrent summons in a channel | #19 Q6 | Resolved (owner decision 2026-11-30) |
| 9 | Scope of the free follow-up | #21 Q1 | Resolved (owner decision 2026-11-30) |
| 10 | Read Message History requirement | #21 Q2 | Resolved (owner decision 2026-11-30) |
| 11 | Owner-only file modes | #21 Q3 | Resolved (owner decision 2026-11-30) |
| 12 | Edited messages in verdict snapshots | #21 Q4 | Resolved (owner decision 2026-11-30) |
| 13 | Deleted data on disk (`secure_delete`, retention) | #21 Q5 | Resolved (owner decision 2026-11-30) |
| 14 | Private threads auto-watched | #21 Q7 | Resolved (owner decision 2026-11-30) |
| 15 | Stricter alias-confirmation rule | #21 Q8 | Resolved (owner decision 2026-11-30) |
| 16 | Same display name as manual alias | #21 Q9 | Resolved (owner decision 2026-11-30) |
| 17 | Private errors on public slash commands | #22 Q1 | Resolved (owner decision 2026-11-30) |
| 18 | Hint for @mentions while paused | #22 Q2 | Resolved (owner decision 2026-11-30) |
| 19 | Throttled not-watched hint | #22 Q3 | Resolved (owner decision 2026-11-30) |
| 20 | Reply wording | #22 Q4 | Resolved (owner decision 2026-11-30) |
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
| 31 | Answer by default, rule on request | user feedback | Resolved (owner decision 2026-12-27) |
| 32 | Context of a question | user feedback | Resolved (owner decision 2026-12-27) |
| 33 | Bare `@Arbiter` | question-first PR | Default kept |
| 34 | Longest summary period and its token cap | question-first PR | Default kept |

## Resolved by later rounds

1. **Hard per-call LLM deadline** (#19 Q1). `LLM_TIMEOUT_SECONDS` was only an idle timeout,
   so SSE keep-alives could hold a summon open indefinitely. *Resolved in round 12:*
   `LLM_DEADLINE_SECONDS` (auto 60 s / 180 s with reasoning) bounds every call.
2. **Private channel names in `/arbiter status`** (#21 Q6). *Resolved in round 15:* channels
   the invoking admin can't view are listed as `🔒 (a channel you can't view)`.
3. **Privileged intents** (SPEC §13 "owner unsure these are on"). *Resolved:* the bot has run
   live and the integration harness passed; without them it exits with code 4 and says so.

## Resolved — owner decisions 2026-11-30

Answered by the owner on 2026-11-30 and implemented in the "open questions 4–20" PR
(schema v8) unless marked *no change*.

4. **Verdicts-off and threads** (#19 Q2). *Decision: inherit.* A thread or forum post follows
   its parent channel's `/arbiter verdicts` setting unless `/arbiter verdicts` was run in the
   thread itself (`watched_channels.verdicts_explicit`, `Database.verdicts_enabled`). Existing
   "off" settings are marked explicit by the v8 migration.
5. **Re-judging a final ruling** (#19 Q3). *Decision: refuse.* A summon replying to an appeal
   ruling, or to a verdict whose appeal has been ruled, that asks for a re-judgement gets
   "⚖️ That ruling came from an appeal and is final — reply with a question about it
   instead." (no AI call), consistent with `/appeal`. Follow-up questions are still answered.
6. **Who may appeal** (#19 Q4). *Decision: only the side the verdict went against.* The arbiter
   names the losers in its verdict header; they are stored (`verdicts.losers`). Winners,
   bystanders and the summoner (unless they lost) are refused ("⚖️ Only someone the last
   verdict went against can appeal it."). With no clear loser every party may appeal. The
   first appeal ruling remains final for everyone. Older verdicts derive their losers from the
   stored winner.
7. **`#N` removal in replies** (#19 Q5). *No change:* accepted as is.
8. **Concurrent summons in one channel** (#19 Q6). *Decision: fully serialise.* Summons and
   appeals in a channel run one at a time (AI call to posted reply). A summon that waited and
   finds a fresh verdict on the same dispute (it replies to one of that verdict's messages)
   links to it instead of calling the AI; after 60 s
   of waiting it gets a short "busy, try again" line.
9. **Free follow-up scope** (#21 Q1). *Decision:* only the verdict's parties and its summoner
   (`verdicts.summoner_id`), within 30 minutes of the verdict; everyone else goes through the
   normal cooldown.
10. **Read Message History** (#21 Q2). *Decision: not required.* Without it a member can still
    summon or appeal, but the model only sees their own messages plus the message they
    replied to or reacted on (documented in README and SPEC §6).
11. **File mode 600** (#21 Q3). *No change:* root / uid 10001 access is enough.
12. **Edited messages in verdict snapshots** (#21 Q4). *Decision: refresh.* Appeals and
    follow-ups use edited messages' current text (marked "(edited)"); deleted messages stay
    in the snapshot (marked "(deleted)") unless the same author re-posted a near-duplicate
    (similarity ≥ 0.8) within 2 minutes — a typo fix, dropped. Deletes still propagate to the
    message store as before.
13. **Deleted data on disk** (#21 Q5). *Decision:* `PRAGMA secure_delete=ON` (bot and
    maintenance connections); the incremental FTS5 merge runs daily (no full-index
    `'optimize'` under the write lock); the
    retention of deleted data in backups (up to `BACKUP_KEEP` days; pre-migrate/pre-restore
    copies until removed by hand) is documented in RUNBOOK "Deleted data and retention" and the
    README privacy notes.
14. **Private threads** (#21 Q7) auto-watched with the notice only in the parent. *No change.*
15. **Alias confirmation from a different summon** (#21 Q8). *No change.*
16. **Same display names as manual aliases** (#21 Q9). *No change.*
17. **Errors on public slash commands** (#22 Q1). *Decision: public.* LLM/provider failures (and
    other failures after admission) on a command whose answer is public are shown publicly
    where the answer would have been; refusals and permission/validation errors stay private.
18. **@mentions while paused** (#22 Q2). *Decision: hint.* One line ("⏸️ Arbiter is paused in
    this server — an admin can run /arbiter resume.") at most once per member and channel
    every 10 minutes, like the not-watched hint.
19. **Not-watched hint throttle** (#22 Q3), once per member and channel per 10 min. *No change.*
20. **Wording** (#22 Q4). *No change.*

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

## Question first (2026-12-27)

31. **Answer or judge?** *Decision: answer by default.* A verdict only when the summoner clearly
    asks for one; "is X right?" and "is X better than Y?" are questions (SPEC §4.1, §4.4).
32. **How much chat does a question get?** *Decision: the whole window, cost is no concern*, and
    older history automatically when that isn't enough. Reverses the 2026-11-30 cap; the
    `QUESTION_*` settings can bring it back.
33. **Bare `@Arbiter`.** Today it answers the replied-to message or the summoner's own last
    question, else asks what they want to know, and never rules. Alternative: treat a bare reply
    to a message in an argument as a request for a ruling, as before (a ⚖️ reaction still does).
34. **Summary range.** At most 7 days and 120k estimated tokens (`SUMMARY_MAX_TOKENS`) in one AI
    call; a longer or busier range is covered from its newest part and says so. Alternative:
    summarise in several calls, slower but complete. Needed?
