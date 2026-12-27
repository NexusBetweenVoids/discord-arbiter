"""Slash commands (SPEC §3.3). Formatting and permission logic are plain functions."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Optional, cast

import discord
from discord import app_commands

from arbiter import messages as msg
from arbiter import periods, personality, welcome
from arbiter.aliases import format_alias_list
from arbiter.limits import Ticket, refusal_reason
from arbiter.output import NO_MENTIONS, one_line
from arbiter.pipeline import SummonRequest

if TYPE_CHECKING:
    from arbiter.anthropic_llm import Price
    from arbiter.bot import ArbiterBot

log = logging.getLogger(__name__)

AUTOCOMPLETE_TIMEOUT = 2.0

# Kept for tests that import it from here; the wording lives in arbiter.messages.
WATCH_NOTICE = msg.WATCH_NOTICE


# ---------------------------------------------------------------------------
# Permission helpers
# ---------------------------------------------------------------------------
def can_manage_channels(perms: Any) -> bool:
    return bool(getattr(perms, "administrator", False) or getattr(perms, "manage_channels", False))


def can_manage_server(perms: Any) -> bool:
    return bool(getattr(perms, "administrator", False) or getattr(perms, "manage_guild", False))


def can_read_history(perms: Any) -> bool:
    """Whether the asker can read the channel's history (View Channel + Read Message History).

    Not required to summon (owner decision 2026-11-30, open question 10): without it the
    summon still runs, but the model only sees the asker's own messages plus the message they
    replied to or reacted on — so /tldr-private, /recall or a mention never hand them history
    Discord hides from them (``SummonRequest.history_restricted``)."""
    return bool(
        getattr(perms, "administrator", False)
        or (getattr(perms, "view_channel", False) and getattr(perms, "read_message_history", False))
    )


def can_edit_alias_of(actor_id: int, target_id: int, perms: Any) -> bool:
    """Anyone may edit aliases pointing at themselves; Manage Server for others (SPEC §3.3)."""
    return actor_id == target_id or can_manage_server(perms)


# ---------------------------------------------------------------------------
# Text builders
# ---------------------------------------------------------------------------
def version_text(version: str, commit: str, arbiter_model: str, selector_model: str) -> str:
    short = commit[:12] if commit and commit != "unknown" else "unknown"
    sel = "same" if selector_model == arbiter_model else f"`{selector_model}`"
    return msg.version(version, short, arbiter_model, sel)


def format_usd(usd: float) -> str:
    """$0.0042 below a cent, else $1.23."""
    return f"${usd:.4f}" if 0 < usd < 0.01 else f"${usd:.2f}"


def price_text(price: Price | None) -> str:
    """``$4.00 in · $20.00 out · $0.20 cache read per 1M tokens`` or ``price unknown``."""
    if price is None:
        return "price unknown"
    text = (
        f"{format_usd(price.input)} in · {format_usd(price.output)} out · "
        f"{format_usd(price.cache_read)} cache read per 1M tokens"
    )
    if price.long_above is not None:
        text += (
            f" ({format_usd(price.long_input)} / {format_usd(price.long_output)} above "
            f"{price.long_above // 1000}k prompt tokens)"
        )
    return text


def spend_line(label: str, totals: Mapping[str, float]) -> str:
    """``• 7 days: $3.10 · 80 summons · avg $0.039``; ``≥`` when some calls had no price."""
    cost = totals.get("cost_usd", 0.0)
    n = int(totals.get("summons", 0))
    ge = "≥ " if totals.get("unpriced_calls", 0) else ""
    if not n:
        return f"• {label}: {ge}{format_usd(cost)} · no summons"
    plural = "summon" if n == 1 else "summons"
    return f"• {label}: {ge}{format_usd(cost)} · {n:,} {plural} · avg {ge}{format_usd(cost / n)}"


def status_text(
    *,
    provider: str,
    model: str,
    price: Price | None,
    selector_model: str,
    selector_price: Price | None,
    periods: Sequence[tuple[str, Mapping[str, float]]],
) -> str:
    """/arbiter status: the current model, its price and this server's spend (owner request
    2026-11-30: "just show the costs of the current model and how much we've spent")."""
    lines = [
        f"**Arbiter costs** · {provider} · model `{model}`",
        f"Price: {price_text(price)}",
    ]
    if selector_model != model:
        lines.append(f"Selector `{selector_model}`: {price_text(selector_price)}")
    lines.append("Spend in this server (UTC days):")
    lines.extend(spend_line(label, totals) for label, totals in periods)
    if any(t.get("unpriced_calls", 0) for _, t in periods):
        lines.append("≥: some calls had no known price, so the real spend is higher.")
    return "\n".join(lines)


def cap_text(*, override: int | None, default: int, used: int, limits_enabled: bool) -> str:
    """/arbiter cap (view)."""
    cap = override if override is not None else default
    src = f"server override; default {default}" if override is not None else "bot default"
    return msg.cap_view(cap=cap, src=src, used=used, limits_off=not limits_enabled)


def cap_set_text(*, old: int, new: int | None, default: int) -> str:
    if new is None:
        return msg.cap_reset_ok(default, old)
    return msg.cap_set_ok(new, old)


def channel_label(ch: Any) -> str:
    return f"#{getattr(ch, 'name', None) or getattr(ch, 'id', '?')}"


def mention_names(guild: Any) -> Mapping[int, str]:
    return {m.id: m.display_name for m in getattr(guild, "members", [])}


# ---------------------------------------------------------------------------
# Responding (round 11: one way to answer, never a stuck "thinking…")
# ---------------------------------------------------------------------------
ANSWERED = "arbiter_answered"


def mark_answered(interaction: Any) -> None:
    """Record that the invoker has seen a final text, so a later failure (e.g. the database
    locked while linking a delivered verdict) never deletes it (see ``on_error``)."""
    extras = getattr(interaction, "extras", None)
    if isinstance(extras, dict):
        extras[ANSWERED] = True


def was_answered(interaction: Any) -> bool:
    extras = getattr(interaction, "extras", None)
    return isinstance(extras, dict) and bool(cast("dict[str, Any]", extras).get(ANSWERED))


async def reply_private(interaction: discord.Interaction, text: str, *, ephemeral: bool) -> None:
    """Show ``text`` (a refusal or error) only to the invoker.

    Not responded yet: an ephemeral message. Deferred ephemerally: edited in place. Deferred
    publicly: the public "thinking…" placeholder is deleted and the text sent as an ephemeral
    follow-up (deleting first: the first follow-up after a deferral would otherwise *replace*
    the public placeholder). If the placeholder can't be deleted it is edited instead — the
    one thing that must never happen is a placeholder left thinking forever."""
    if not interaction.response.is_done():
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_MENTIONS)
        mark_answered(interaction)
        return
    if was_answered(interaction):
        # Something was already delivered (maybe a public answer): never replace or delete
        # it, just add a private line.
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)
        return
    if ephemeral:
        await interaction.edit_original_response(content=text, allowed_mentions=NO_MENTIONS)
        mark_answered(interaction)
        return
    try:
        await interaction.delete_original_response()
    except discord.HTTPException:
        await interaction.edit_original_response(content=text, allowed_mentions=NO_MENTIONS)
        mark_answered(interaction)
        return
    mark_answered(interaction)
    await interaction.followup.send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)


async def answer(interaction: discord.Interaction, text: str) -> None:
    """Final text of a deferred command (edited into the placeholder)."""
    await interaction.edit_original_response(content=text, allowed_mentions=NO_MENTIONS)
    mark_answered(interaction)


async def defer_private(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------
def register(bot: ArbiterBot) -> None:  # noqa: C901 - one place for all commands
    """Every command defers at once (ephemeral unless its result is meant for the channel),
    except /help and /version, which answer instantly. Refusals and errors are one line from
    arbiter.messages and only the invoker sees them."""
    tree = bot.tree

    async def admit(
        interaction: discord.Interaction,
        *,
        ephemeral: bool,
        exempt: bool = False,
        kind: str = "question",
    ) -> Ticket | None:
        """Defer first (Discord's 3 s deadline), then watched/paused/limit checks. A refusal
        still gets its summon log line (``kind`` = what was asked for). Read Message History
        is not checked here: it only narrows what the model sees (``history_restricted``)."""
        await interaction.response.defer(ephemeral=ephemeral, thinking=True)
        gid, cid = interaction.guild_id or 0, interaction.channel_id or 0
        ch = interaction.channel
        if ch is None or not await bot.ingestor.channel_is_recorded(ch):
            bot.note_refusal(kind, gid, cid, "not_watched")
            await reply_private(interaction, msg.NOT_WATCHED, ephemeral=ephemeral)
            return None
        assert interaction.guild_id is not None  # noqa: S101
        assert interaction.channel_id is not None  # noqa: S101
        ticket = await bot.gate(
            interaction.guild_id, interaction.channel_id, interaction.user.id, exempt=exempt
        )
        if isinstance(ticket, str):
            bot.note_refusal(kind, gid, cid, refusal_reason(ticket))
            await reply_private(interaction, ticket, ephemeral=ephemeral)
            return None
        return ticket

    async def run_ai_command(
        interaction: discord.Interaction, req: SummonRequest, *, ephemeral: bool
    ) -> None:
        kind = {"tldr": "tldr", "summary": "summary", "recall": "recall"}.get(req.mode, "question")
        req.history_restricted = not can_read_history(interaction.permissions)
        ticket = await admit(interaction, ephemeral=ephemeral, kind=kind)
        if ticket is not None:
            await bot.run_interaction_summon(interaction, req, ticket, ephemeral=ephemeral)

    period_choices = [app_commands.Choice(name=name, value=v) for v, name in periods.CHOICES]

    def base_req(interaction: discord.Interaction, text: str, mode: Any, topic: str | None):
        assert interaction.guild_id is not None  # noqa: S101
        assert interaction.channel_id is not None  # noqa: S101
        return SummonRequest(
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id,
            user_id=interaction.user.id,
            user_name=getattr(interaction.user, "display_name", interaction.user.name),
            text=text,
            mode=mode,
            topic=topic,
        )

    # ---------------------------------------------------------------- AI commands
    @tree.command(name="ask", description="Ask Arbiter a question or for a verdict")
    @app_commands.guild_only()
    @app_commands.describe(question="What should Arbiter answer or rule on?")
    async def ask(interaction: discord.Interaction, question: app_commands.Range[str, 1, 500]):
        await run_ai_command(
            interaction, base_req(interaction, question, "ask", None), ephemeral=False
        )

    @tree.command(name="appeal", description="Appeal the last verdict in this channel (once)")
    @app_commands.guild_only()
    @app_commands.describe(argument="Why the verdict is wrong (optional)")
    async def appeal(
        interaction: discord.Interaction, argument: app_commands.Range[str, 0, 500] | None = None
    ):
        # Appeals continue a verdict: exempt from cooldowns (still count toward the daily cap).
        ticket = await admit(interaction, ephemeral=False, exempt=True, kind="appeal")
        if ticket is not None:
            await bot.run_interaction_appeal(
                interaction,
                argument or "",
                ticket,
                history_restricted=not can_read_history(interaction.permissions),
            )

    for name, mode, eph, desc in (
        ("tldr", "tldr", False, "Gist of the current discussion, or of a period you pick"),
        ("tldr-private", "tldr", True, "Gist, only visible to you"),
        ("summarize", "summary", False, "Summary of the discussion, or of a period you pick"),
        ("summarize-private", "summary", True, "Summary, only visible to you"),
    ):

        def make(mode: str = mode, eph: bool = eph):
            @app_commands.guild_only()
            @app_commands.describe(
                topic="Only cover this topic (optional)",
                period="How far back to go (default: the current discussion)",
            )
            @app_commands.choices(period=period_choices)
            async def cmd(
                interaction: discord.Interaction,
                topic: app_commands.Range[str, 0, 200] | None = None,
                period: app_commands.Choice[str] | None = None,
            ):
                req = base_req(interaction, topic or "", mode, topic)
                req.period = period.value if period is not None else None
                await run_ai_command(interaction, req, ephemeral=eph)

            return cmd

        tree.command(name=name, description=desc)(make())

    @tree.command(name="recall", description="Ask about old history in this channel")
    @app_commands.guild_only()
    @app_commands.describe(query="e.g. “what did we argue about in 2019?”")
    async def recall(interaction: discord.Interaction, query: app_commands.Range[str, 2, 300]):
        await run_ai_command(
            interaction, base_req(interaction, query, "recall", None), ephemeral=False
        )

    # ---------------------------------------------------------------- aliases
    aliases_group = app_commands.Group(
        name="aliases", description="Known nicknames in this server", guild_only=True
    )

    @aliases_group.command(name="list", description="Known nickname → member mappings")
    async def aliases_list(interaction: discord.Interaction):
        assert interaction.guild is not None  # noqa: S101
        await defer_private(interaction)
        rows = await bot.db.list_aliases(interaction.guild.id, ["confirmed", "manual"])
        ignored = await bot.db.ignored_words(interaction.guild.id)
        rows = [r for r in rows if r["alias_norm"] not in ignored]
        names = dict(mention_names(interaction.guild))
        members = await bot.db.get_members(interaction.guild.id, [r["user_id"] for r in rows])
        for uid, (u, d) in members.items():
            names.setdefault(uid, d or u)
        await answer(interaction, format_alias_list(rows, names))

    alias_group = app_commands.Group(name="alias", description="Correct nicknames", guild_only=True)

    @alias_group.command(name="set", description="Set a nickname for a member")
    @app_commands.describe(
        member="Who the nickname refers to (yourself, or anyone with Manage Server)",
        alias="The nickname, e.g. “Al”",
    )
    async def alias_set(
        interaction: discord.Interaction,
        member: discord.Member,
        alias: app_commands.Range[str, 1, 32],
    ):
        assert interaction.guild is not None  # noqa: S101
        if not can_edit_alias_of(interaction.user.id, member.id, interaction.permissions):
            await reply_private(interaction, msg.ALIAS_SELF_ONLY, ephemeral=True)
            return
        await defer_private(interaction)
        await bot.db.upsert_member(
            interaction.guild.id, member.id, member.name, member.display_name
        )
        guild = interaction.guild
        err = await bot.aliases.set_manual(
            guild.id, member.id, alias, is_member=lambda uid: guild.get_member(uid) is not None
        )
        await answer(interaction, err or msg.alias_set_ok(one_line(alias, 40), member.display_name))

    @alias_group.command(name="remove", description="Remove a nickname from a member")
    @app_commands.describe(
        member="Whose nickname to remove (yourself, or anyone with Manage Server)",
        alias="The nickname to remove",
    )
    async def alias_remove(
        interaction: discord.Interaction,
        member: discord.Member,
        alias: app_commands.Range[str, 1, 32],
    ):
        assert interaction.guild is not None  # noqa: S101
        if not can_edit_alias_of(interaction.user.id, member.id, interaction.permissions):
            await reply_private(interaction, msg.ALIAS_SELF_ONLY, ephemeral=True)
            return
        await defer_private(interaction)
        ok = await bot.aliases.remove(interaction.guild.id, member.id, alias)
        await answer(interaction, msg.ALIAS_REMOVED if ok else msg.ALIAS_NOT_RECORDED)

    @alias_remove.autocomplete("alias")
    async def alias_remove_complete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await alias_choices(bot, interaction, current)

    @alias_group.command(name="ignore", description="Never treat a word as a nickname")
    @app_commands.describe(word="A word that is never a nickname here (e.g. an in-joke)")
    async def alias_ignore(interaction: discord.Interaction, word: app_commands.Range[str, 1, 32]):
        assert interaction.guild is not None  # noqa: S101
        if not can_manage_server(interaction.permissions):
            await reply_private(interaction, msg.NEED_MANAGE_SERVER, ephemeral=True)
            return
        await defer_private(interaction)
        err = await bot.aliases.ignore(interaction.guild.id, word)
        await answer(interaction, err or msg.alias_ignored_ok(one_line(word, 40)))

    tree.add_command(aliases_group)
    tree.add_command(alias_group)

    # ---------------------------------------------------------------- watch
    @tree.command(name="watch", description="Start logging this channel (and its threads)")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.describe(channel="Channel, forum or thread to watch (default: this one)")
    async def watch(
        interaction: discord.Interaction,
        channel: discord.TextChannel | discord.ForumChannel | discord.Thread | None = None,
    ):
        await defer_private(interaction)
        target = channel or interaction.channel
        if target is None or interaction.guild is None:
            await answer(interaction, msg.CANT_WATCH_HERE)
            return
        # Permission is checked in the *target* channel, not where the command was run.
        # guild_only: the invoker is a Member
        member = cast("discord.Member", interaction.user)
        if not can_manage_channels(target.permissions_for(member)):
            await answer(interaction, msg.need_manage_channels(channel_label(target)))
            return
        w = await bot.db.get_watched(target.id)
        if w is not None and w.active:
            await answer(interaction, msg.already_watching(channel_label(target)))
            return
        # The consent notice must be visible in the watched channel itself — or no watch.
        notice_id = await bot.post_watch_notice(target)
        if notice_id is None:
            await answer(interaction, msg.cant_post(channel_label(target)))
            return
        first = await welcome.guild_never_watched(bot.db, interaction.guild.id)
        await bot.watch(target, interaction.user.id, notice_channel_id=notice_id)
        await answer(interaction, msg.watch_started(channel_label(target)))
        # Opt-in one-time welcome (WELCOME_MESSAGE), after the admin got their answer.
        await welcome.after_watch(bot, target, notice_id, first=first)

    @tree.command(name="unwatch", description="Stop logging this channel (stored data is kept)")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.describe(channel="Channel, forum or thread to stop watching (default: this one)")
    async def unwatch(
        interaction: discord.Interaction,
        channel: discord.TextChannel | discord.ForumChannel | discord.Thread | None = None,
    ):
        await defer_private(interaction)
        target = channel or interaction.channel
        if target is None:
            await answer(interaction, msg.CANT_WATCH_HERE)
            return
        # guild_only: the invoker is a Member
        member = cast("discord.Member", interaction.user)
        if not can_manage_channels(target.permissions_for(member)):
            await answer(interaction, msg.need_manage_channels(channel_label(target)))
            return
        ok = await bot.db.unwatch_channel(target.id)
        if not ok:
            await answer(interaction, msg.not_watched_target(channel_label(target)))
            return
        bot.unwatch_local(target.id)
        if hasattr(target, "send"):
            with contextlib.suppress(discord.HTTPException):
                messageable = cast("discord.abc.Messageable", target)
                await messageable.send(msg.UNWATCH_NOTICE, allowed_mentions=NO_MENTIONS)
        await answer(interaction, msg.unwatched(channel_label(target)))

    # ---------------------------------------------------------------- admin
    admin = app_commands.Group(
        name="arbiter",
        description="Arbiter admin controls (Manage Server)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    async def admin_deferred(interaction: discord.Interaction, *, public: bool = False) -> bool:
        """Server-side Manage Server check (default_permissions only hides the command;
        server admins can re-grant it per role), then the deferral: ephemeral for admin-only
        output (status, cap), public for state changes members should see (pause, resume,
        verdicts — so they know why Arbiter went quiet)."""
        if not can_manage_server(interaction.permissions):
            await reply_private(interaction, msg.NEED_MANAGE_SERVER, ephemeral=True)
            return False
        await interaction.response.defer(ephemeral=not public, thinking=True)
        return True

    @admin.command(name="status", description="Current model, its price and what we've spent")
    async def status(interaction: discord.Interaction):
        if not await admin_deferred(interaction):
            return
        assert interaction.guild is not None  # noqa: S101
        text = await bot.status_text(interaction.guild)
        await answer(interaction, text)

    @admin.command(name="pause", description="Stop answering in this server (still records)")
    async def pause(interaction: discord.Interaction):
        if not await admin_deferred(interaction, public=True):
            return
        assert interaction.guild_id is not None  # noqa: S101
        await bot.db.set_paused(interaction.guild_id, True)
        await answer(interaction, msg.PAUSED_OK)

    @admin.command(name="resume", description="Resume answering in this server")
    async def resume(interaction: discord.Interaction):
        if not await admin_deferred(interaction, public=True):
            return
        assert interaction.guild_id is not None  # noqa: S101
        await bot.db.set_paused(interaction.guild_id, False)
        await answer(interaction, msg.RESUMED_OK)

    @admin.command(name="verdicts", description="Turn verdicts on or off in this channel")
    @app_commands.describe(mode="on: Arbiter picks winners · off: answers and summaries only")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="on", value="on"),
            app_commands.Choice(name="off", value="off"),
        ]
    )
    async def verdicts(interaction: discord.Interaction, mode: app_commands.Choice[str]):
        if not await admin_deferred(interaction, public=True):
            return
        assert interaction.channel_id is not None  # noqa: S101
        if not await bot.db.is_watched(interaction.channel_id):
            await reply_private(interaction, msg.NOT_WATCHED, ephemeral=False)
            return
        on = mode.value == "on"
        await bot.db.set_verdicts_enabled(interaction.channel_id, on)
        await answer(interaction, msg.VERDICTS_ON_OK if on else msg.VERDICTS_OFF_OK)

    cap_max = bot.settings.guild_daily_cap_max

    async def cap(
        interaction: discord.Interaction,
        value: int | None = None,
        reset: bool = False,
    ):
        if not await admin_deferred(interaction):
            return
        assert interaction.guild_id is not None  # noqa: S101
        gid = interaction.guild_id
        default = bot.settings.guild_daily_request_cap
        _, override = await bot.db.get_guild_settings(gid)
        old = override if override is not None else default
        if value is not None and reset:
            text = msg.CAP_VALUE_AND_RESET
        elif value is not None and not 1 <= value <= cap_max:
            text = msg.cap_out_of_range(cap_max)
        elif value is not None or reset:
            # Same storage as `python -m arbiter.admin set-cap` (guild_settings.daily_cap).
            await bot.db.set_daily_cap(gid, None if reset else value)
            log.info("guild %s daily cap set to %s by %s", gid, value, interaction.user.id)
            text = cap_set_text(old=old, new=None if reset else value, default=default)
        else:
            text = cap_text(
                override=override,
                default=default,
                used=await bot.db.usage_today(gid),
                limits_enabled=bot.settings.limits_enabled,
            )
        await answer(interaction, text)

    # The upper bound is configurable, so the Range annotation is built at runtime (string
    # annotations from `from __future__ import annotations` cannot see a local variable).
    cap.__annotations__["value"] = Optional[app_commands.Range[int, 1, cap_max]]  # noqa: UP045
    admin.command(name="cap", description="View or set this server's daily summon cap")(
        app_commands.describe(
            value=f"New daily cap (1–{cap_max}); leave empty to view the current one",
            reset="Clear the server override and use the bot default",
        )(cap)
    )

    @admin.command(name="personality", description="View or set Arbiter's tone in this server")
    @app_commands.describe(
        mode="neutral · spicy · roast · based (rules on vibes); leave empty to view the current one"
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name=f"{n} — {personality.DESCRIPTIONS[n]}", value=n)
            for n in personality.NAMES
        ]
    )
    async def personality_cmd(
        interaction: discord.Interaction, mode: app_commands.Choice[str] | None = None
    ):
        # Viewing is admin-only output (ephemeral); a change is public, like pause/verdicts,
        # so members know why the tone changed.
        if not await admin_deferred(interaction, public=mode is not None):
            return
        assert interaction.guild_id is not None  # noqa: S101
        gid = interaction.guild_id
        default = bot.pipeline.cfg.personality_default
        old = await personality.get(bot.db, gid, default)
        if mode is None:
            await answer(interaction, msg.personality_view(old, personality.DESCRIPTIONS[old]))
            return
        new = personality.parse(mode.value)
        await personality.set_(bot.db, gid, new)
        log.info("guild %s personality set to %s by %s", gid, new, interaction.user.id)
        await answer(interaction, msg.personality_set_ok(new, old))

    tree.add_command(admin)

    # ---------------------------------------------------------------- instant, anyone
    @tree.command(name="help", description="What Arbiter does and how to summon it")
    async def help_(interaction: discord.Interaction):
        current = None
        if interaction.guild_id is not None:
            current = await personality.get(
                bot.db, interaction.guild_id, bot.pipeline.cfg.personality_default
            )
        await interaction.response.send_message(
            msg.help_text(current), ephemeral=True, allowed_mentions=NO_MENTIONS
        )

    @tree.command(name="version", description="Bot version, git commit and model ids")
    async def version(interaction: discord.Interaction):
        await interaction.response.send_message(
            bot.version_text(), ephemeral=True, allowed_mentions=NO_MENTIONS
        )

    @tree.error
    async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        # Logged with the traceback; the user only ever sees one generic line.
        log.error(
            "command %s failed: %s",
            getattr(interaction.command, "name", "?"),
            type(error).__name__,
            exc_info=error,
        )
        # The deferral's visibility isn't known here: the "public" path also works for an
        # ephemeral one (delete the placeholder, then a private follow-up). If a final text
        # was already delivered, reply_private only adds a private follow-up (no delete).
        with contextlib.suppress(discord.HTTPException):
            await reply_private(interaction, msg.INTERNAL_ERROR, ephemeral=False)


async def alias_choices(
    bot: ArbiterBot, interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """/alias remove autocomplete: known aliases (no AI, one indexed query) of the chosen
    member — or of everyone the invoker may edit (themselves without Manage Server)."""
    if interaction.guild_id is None:
        return []
    member = getattr(interaction.namespace, "member", None)
    uid = getattr(member, "id", None)
    if not can_manage_server(interaction.permissions):
        if uid is not None and uid != interaction.user.id:
            return []
        uid = interaction.user.id
    gid = interaction.guild_id

    async def lookup() -> tuple[list[Any], set[str]]:
        users = None if uid is None else [uid]
        rows = await bot.db.list_aliases(gid, ["confirmed", "manual"], users)
        return list(rows), set(await bot.db.ignored_words(gid))

    try:
        # Autocomplete must answer within Discord's 3 s: a busy database means no suggestions.
        rows, ignored = await asyncio.wait_for(lookup(), AUTOCOMPLETE_TIMEOUT)
    except TimeoutError:
        return []
    cur = current.strip().casefold()
    names = sorted(
        {
            r["alias"]
            for r in rows
            if r["alias_norm"] not in ignored and cur in r["alias"].casefold()
        },
        key=str.casefold,
    )
    return [app_commands.Choice(name=n[:100], value=n[:32]) for n in names[:25]]
