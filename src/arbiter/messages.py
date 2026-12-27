"""Every fixed user-visible string Arbiter sends, in one place (round 11).

Voice: one line, an emoji that says what kind of line it is, then *what happened* and — for
refusals and errors — *what to do next / when*, joined by " — " and ending with a period.
Never a stack trace, exception text or internal id. Model output is not in here (it is shaped
by the prompts and the output filter); neither is the admin cost view (``/arbiter status``,
built in ``commands.status_text``).

Emoji legend: ⚠️ error (retry) · ⏳ cooldown · 🛑 daily cap · 🔒 missing permission ·
⏸️/▶️ paused/resumed · 👁️/🙈 watching · ⚖️ verdicts/appeals · 📭 nothing found ·
📥 import · 🤔 clarifying question · ✅ admin/alias change done · 📒 ledger ·
🔗 evidence link · ⌛/💭 verdict buttons · 🎭 personality.

Progress status lines (🔍 ⚖️ 🔎 📜 … ending in "…") are reserved for in-flight edits; the
live tests recognise them by that shape.
"""

from __future__ import annotations

# ---------------------------------------------------------------- progress (in-flight)
DELIBERATING = "⚖️ Deliberating…"
# Another summon in this channel is still running (summons are serialised per channel).
QUEUED = "⚖️ Waiting for the summon before this one…"
RECONSIDERING = "⚖️ Reconsidering…"
SEARCHING_HISTORY = "🔎 Searching this channel's history…"


def reading(n: int) -> str:
    return f"🔍 Reading {n} messages…"


def re_reading(n: int) -> str:
    return f"🔍 Re-reading {n} messages…"


def reading_old(n: int) -> str:
    return f"📜 Reading {n} old messages…"


# ---------------------------------------------------------------- gates / refusals
NOT_WATCHED = "👁️ I'm not watching this channel — someone with Manage Channels can run /watch."
# ALLOWED_GUILD_IDS is set and this server (or DM) is not on it (arbiter.allowlist).
NOT_ENABLED = "🔒 Arbiter isn't enabled on this server."
PAUSED = "⏸️ Arbiter is paused in this server — an admin can run /arbiter resume."
NEED_MANAGE_SERVER = "🔒 You need Manage Server to do that."
ALIAS_SELF_ONLY = "🔒 You can only change your own aliases — Manage Server is needed for others."


def need_manage_channels(label: str) -> str:
    return f"🔒 You need Manage Channels in {label} to do that."


def cooldown_user(seconds: int) -> str:
    return f"⏳ Cooldown: try again in {seconds}s."


def cooldown_channel(seconds: int) -> str:
    return f"⏳ Channel cooldown: try again in {seconds}s."


def _span(seconds: float) -> str:
    m = max(1, int(seconds) // 60)
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def daily_cap(used: int, cap: int, reset_in: float) -> str:
    return f"🛑 Daily limit reached ({used}/{cap}) — resets 00:00 UTC (in {_span(reset_in)})."


# Summons in a channel run one at a time; this one waited too long for its turn.
SUMMON_BUSY = "⏳ I'm still busy with another summon in this channel — try again in a minute."

# ---------------------------------------------------------------- errors (always "try …")
LLM_EMPTY = "⚠️ The AI provider returned nothing — try again."
LLM_TIMEOUT = "⚠️ The AI provider timed out — try again."
LLM_RATE_LIMITED = "⚠️ The AI provider is rate limiting — try again in a minute."
LLM_AUTH = "⚠️ The AI provider rejected the bot's credentials — tell the bot owner."
LLM_UNREACHABLE = "⚠️ Couldn't reach the AI provider — try again."
LLM_ERROR = "⚠️ The AI provider had an error — try again."
LLM_UNEXPECTED = "⚠️ Something went wrong talking to the AI — try again."
LLM_CIRCUIT_OPEN = "⚠️ The AI provider is failing right now — try again in a minute."
# The model (or the provider's safety classifier) declined: stop_reason "refusal" (Anthropic).
LLM_REFUSED = "⚠️ The AI declined to answer that one — try rephrasing."
DISCORD_ERROR = "⚠️ Discord had an error — try again."
INTERNAL_ERROR = "⚠️ Something went wrong — try again."
NO_ANSWER = "⚠️ I couldn't come up with an answer — try rephrasing."
NO_RULING = "⚠️ I couldn't reach a ruling — try again."

# ---------------------------------------------------------------- answers without a ruling
VERDICTS_OFF = "⚖️ Verdicts are off in this channel — questions, /tldr and /summarize still work."
RECALL_NOTHING = (
    "📭 I couldn't find anything about that in this channel's history — try other words."
)

# The recent messages don't hold it and older history was not searched (it doesn't read as a
# question about this chat); RECALL_NOTHING is only for a search that found nothing.
NOT_IN_RECENT = "📭 I can't find that in the recent messages here — try asking with more detail."
SEARCH_TIMEOUT = (
    "⚠️ That isn't in the recent messages here, and searching the older history took too long — "
    "try again."
)


def nothing_to_summarise(hours: int) -> str:
    return f"📭 Nothing to summarise from the last {hours} h here — try again once people talk."


def nothing_in_period(label: str) -> str:
    """``label``: "the last hour", "today" (arbiter.periods)."""
    return f"📭 Nothing to summarise from {label} here — pick a longer period."


def summary_cut(since: str) -> str:
    """Appended (by code) to a tl;dr/summary whose period didn't fit in one AI call."""
    return f"(Covers {since} onwards — the older part was too long to read in one go.)"


def summary_span(start: str, end: str) -> str:
    """Appended when the request named a time that wasn't understood."""
    return f"(Covers {start} to {end}.)"


# Appended when more than the longest period was asked for.
SUMMARY_CLAMPED = "(Covers the last 7 days — the longest I can summarise.)"


def summary_limited(start: str) -> str:
    """Appended when a named period ("last weekend") began before the longest one."""
    return f"(Covers {start} onwards — I can summarise at most the last 7 days.)"


CLARIFY_DEFAULT = "🤔 What do you want to know?"
# A ruling was asked for, but there is nothing to rule on.
CLARIFY_RULING = "🤔 What should I rule on?"
ALREADY_RULED = " (already ruled)"


def just_ruled(url: str | None) -> str:
    """A summon that waited for its turn while a verdict on the same dispute was posted."""
    where = f": <{url}>" if url else " above"
    return f"⚖️ I just ruled on that — see the verdict{where}."


# ---------------------------------------------------------------- evidence link (EVIDENCE_LINKS)
EVIDENCE_PREFIX = "🔗 Deciding message: "


def evidence_line(url: str) -> str:
    """Appended under a verdict; ``<…>`` suppresses Discord's embed."""
    return f"{EVIDENCE_PREFIX}<{url}>"


# ---------------------------------------------------------------- appeal
APPEAL_NO_VERDICT = "⚖️ There's no verdict to appeal in this channel."
APPEAL_FINAL = "⚖️ That ruling came from an appeal and is final."
# A reply asking to re-judge an appeal ruling (or a verdict that was appealed).
REJUDGE_FINAL = (
    "⚖️ That ruling came from an appeal and is final — reply with a question about it instead."
)
APPEAL_NOT_PARTY = "⚖️ Only someone the last verdict went against can appeal it."
APPEAL_ALREADY = "⚖️ You already appealed this verdict — each party gets one appeal."
APPEAL_NO_ARGUMENT = "(no argument given)"


def appeal_statement(name: str, argument: str) -> str:
    """Public header above an appeal's progress and final ruling: who appealed and what they
    argued, so the whole channel sees both. Both values must already be safe to post
    (``output.public_user_text``)."""
    return f"⚖️ **{name or 'Someone'}** appeals:\n> {argument or APPEAL_NO_ARGUMENT}"


# ---------------------------------------------------------------- verdict buttons (VERDICT_BUTTONS)
BUTTONS_EXPIRED = "⌛ These buttons have expired — use /appeal or summon me again."
BUTTONS_OFF = "⚖️ These buttons are turned off."
VERDICT_GONE = "📭 That verdict no longer exists."
APPEAL_NOT_PARTY_HERE = "⚖️ Only someone this verdict went against can appeal it."
NO_REASON = "📭 No reason was recorded for this verdict."
BUTTON_RETIRED = "📭 That button is no longer available."
APPEAL_MODAL_TITLE = "Appeal this verdict"
APPEAL_MODAL_LABEL = "Why is the verdict wrong? (optional)"


def verdict_reason(reason: str) -> str:
    """The "Why?" button's answer: the arbiter's own (filtered) one-line reason."""
    return f"💭 {reason}"


# ---------------------------------------------------------------- watch / import
WATCH_NOTICE = (
    "👁️ Arbiter is now logging this channel and its threads. Being here means consent to being "
    "logged and judged — summon me with @Arbiter or /ask."
)
WATCH_FORUM_POST_TITLE = "Arbiter is logging this forum"
UNWATCH_NOTICE = "🙈 Arbiter stopped logging this channel (stored history is kept)."
CANT_WATCH_HERE = "⚠️ I can't watch this channel — pick a text channel, forum or thread."
IMPORT_NOTHING = "📥 History import finished — nothing older to import."


def watch_started(label: str) -> str:
    return f"👁️ Now logging {label} — history import started."


def already_watching(label: str) -> str:
    return f"👁️ Already watching {label}."


def cant_post(label: str) -> str:
    return (
        f"🔒 I can't post in {label}, so I won't log it — "
        "give me View Channel and Send Messages there."
    )


def unwatched(label: str) -> str:
    return f"🙈 Stopped logging {label} — stored history is kept."


def not_watched_target(label: str) -> str:
    return f"👁️ {label} isn't watched — nothing to stop."


def imported(count_text: str, n: int, year: int) -> str:
    noun = "message" if n == 1 else "messages"
    return f"📥 Imported {count_text} {noun} back to {year}."


# ---------------------------------------------------------------- admin
PAUSED_OK = "⏸️ Arbiter paused in this server (still recording) — /arbiter resume to undo."
RESUMED_OK = "▶️ Arbiter resumed in this server."
VERDICTS_ON_OK = "✅ Verdicts are on in this channel."
VERDICTS_OFF_OK = "✅ Verdicts are off in this channel (answers, /tldr and /summarize still work)."
CAP_VALUE_AND_RESET = "⚠️ Both a value and reset were given — use one or the other."


def cap_out_of_range(cap_max: int) -> str:
    return f"⚠️ That cap is out of range — use 1–{cap_max}."


def cap_view(*, cap: int, src: str, used: int, limits_off: bool) -> str:
    off = " · ⚠ limits are disabled (LIMITS_ENABLED=false)" if limits_off else ""
    return f"Daily summon cap: **{cap}** ({src}) · used today {used}{off}"


def cap_reset_ok(default: int, old: int) -> str:
    return f"✅ Daily summon cap reset to the bot default ({default}; was {old})."


def cap_set_ok(new: int, old: int) -> str:
    return f"✅ Daily summon cap set to {new} (was {old}) — resets 00:00 UTC."


# ---------------------------------------------------------------- aliases
NO_ALIASES = "No known aliases yet."
ALIAS_REMOVED = "✅ Alias removed."
ALIAS_NOT_RECORDED = "⚠️ That alias isn't recorded for that member — see /aliases list."
ALIAS_EMPTY = "⚠️ That alias is empty — type a nickname."
ALIAS_BAD_CHARS = (
    "⚠️ That alias has characters I can't use — use only letters, digits, spaces and . ' - or _."
)
ALIAS_IGNORED_WORD = "⚠️ That word is on this server's alias ignore list — pick another nickname."


def alias_too_long(max_len: int) -> str:
    return f"⚠️ That alias is too long — use at most {max_len} characters."


def alias_is_member_name(alias: str) -> str:
    return (
        f"⚠️ “{alias}” is another member's name, so it can't be an alias — "
        "verdicts and /recall would mix the two people up."
    )


def alias_limit(n: int) -> str:
    return f"⚠️ A member can have at most {n} manual aliases — remove one first."


def ignore_word_length(max_len: int) -> str:
    return f"⚠️ That word is too long — use 1–{max_len} characters."


def alias_set_ok(alias: str, name: str) -> str:
    return f"✅ “{alias}” now refers to {name}."


def alias_ignored_ok(word: str) -> str:
    return f"✅ “{word}” will never be treated as a nickname."


# ---------------------------------------------------------------- ledger (LEDGER_DEFAULT_ENABLED)
LEDGER_OFF = (
    "📒 The ledger is off in this server — an admin can turn it on with /arbiter ledger on."
)
LEDGER_ON_OK = "✅ Ledger on — /record and /leaderboard now work in this server."
LEDGER_OFF_OK = "✅ Ledger off — /record and /leaderboard are disabled in this server."
LEADERBOARD_EMPTY = "No verdicts with a winner yet."


def no_record(name: str) -> str:
    return f"📒 {name} has no recorded verdicts in this server yet."


# ---------------------------------------------------------------- personality (PERSONALITY_DEFAULT)
def personality_view(name: str, description: str) -> str:
    return f"🎭 Personality here: **{name}** ({description}) — change it with /arbiter personality."


def personality_set_ok(new: str, old: str) -> str:
    return f"✅ Personality set to **{new}** (was {old}) — new replies use the new tone."


# ---------------------------------------------------------------- help / version
HELP = "\n".join(
    (
        (
            "**Arbiter** answers questions about this channel's chat (or anything else) and "
            "settles arguments when you ask — short answers, never pings."
        ),
        "• `@Arbiter what time did Kim say we're meeting?` — an answer, or `/ask`",
        "• `@Arbiter who's right about pineapple pizza?` — a verdict, always with a winner",
        "• `/tldr` · `/summarize` — catch up, up to 7 days back (`-private`: only you see it)",
        "• `/recall` — ask about old history, e.g. “when did we first talk about Elden Ring?”",
        "• `/appeal` — whoever the last verdict went against can appeal it once",
        "Works in channels someone with Manage Channels has set up with `/watch`.",
    )
)


def help_text(personality: str | None) -> str:
    """/help: :data:`HELP`, plus this server's personality when asked in a server."""
    if personality is None:
        return HELP
    return (
        f"{HELP}\n🎭 Personality here: **{personality}** — "
        "admins change it with `/arbiter personality`."
    )


# One-time welcome per server (WELCOME_MESSAGE, off by default). Like HELP: several lines.
WELCOME = "\n".join(
    (
        (
            "👋 I'm Arbiter. I store the messages of channels an admin has `/watch`ed "
            "(kept indefinitely) so I can answer questions and settle arguments."
        ),
        (
            "Summon me with @Arbiter (e.g. “@Arbiter what did Kim decide?” or “@Arbiter who's "
            "right?”) or `/ask` · `/tldr` · `/summarize` · `/recall what did we decide in May?` · "
            "`/appeal`."
        ),
        (
            "Admins (Manage Server) can stop me answering with `/arbiter pause`; "
            "`/unwatch` stops logging a channel."
        ),
    )
)


def version(version: str, commit: str, model: str, selector: str) -> str:
    return f"Arbiter {version} · commit {commit} · model `{model}` · selector {selector}"


def catalogue() -> dict[str, str]:
    """Every message with sample arguments — snapshot-tested so wording changes are explicit."""
    out: dict[str, str] = {
        name: value
        for name, value in sorted(globals().items())
        if name.isupper() and isinstance(value, str)
    }
    samples = {
        "reading": reading(143),
        "appeal_statement": appeal_statement("Kim", "pineapple is soggy"),
        "appeal_statement_empty": appeal_statement("Kim", ""),
        "re_reading": re_reading(12),
        "reading_old": reading_old(40),
        "need_manage_channels": need_manage_channels("#general"),
        "cooldown_user": cooldown_user(12),
        "cooldown_channel": cooldown_channel(3),
        "daily_cap": daily_cap(200, 200, 3 * 3600 + 12 * 60),
        "daily_cap_minutes": daily_cap(50, 50, 30),
        "nothing_to_summarise": nothing_to_summarise(24),
        "nothing_in_period": nothing_in_period("the last hour"),
        "summary_cut": summary_cut("Mon 24 Nov 14:02"),
        "summary_limited": summary_limited("Mon 24 Nov 14:02"),
        "summary_span": summary_span("Mon 24 Nov 14:02", "Mon 24 Nov 16:00"),
        "watch_started": watch_started("#general"),
        "already_watching": already_watching("#general"),
        "cant_post": cant_post("#general"),
        "unwatched": unwatched("#general"),
        "not_watched_target": not_watched_target("#general"),
        "imported": imported("12.3k", 12345, 2019),
        "imported_one": imported("1", 1, 2024),
        "cap_out_of_range": cap_out_of_range(1000),
        "cap_view": cap_view(cap=200, src="bot default", used=12, limits_off=False),
        "cap_reset_ok": cap_reset_ok(200, 50),
        "cap_set_ok": cap_set_ok(50, 200),
        "alias_too_long": alias_too_long(32),
        "alias_is_member_name": alias_is_member_name("Bob"),
        "alias_limit": alias_limit(10),
        "ignore_word_length": ignore_word_length(32),
        "alias_set_ok": alias_set_ok("Al", "Alice"),
        "alias_ignored_ok": alias_ignored_ok("lol"),
        "no_record": no_record("Alice"),
        "version": version("1.0.0", "abc123def456", "m", "same"),
        "evidence_line": evidence_line("https://discord.com/channels/1/2/3"),
        "personality_view": personality_view("spicy", "blunt, dry wit"),
        "personality_set_ok": personality_set_ok("based", "neutral"),
        "help_text": help_text("roast"),
        "verdict_reason": verdict_reason("Kim cited the actual rule; Bob only repeated himself."),
        "just_ruled": just_ruled("https://discord.com/channels/1/2/3"),
        "just_ruled_no_link": just_ruled(None),
    }
    out.update({f"{k}()": v for k, v in samples.items()})
    return out
