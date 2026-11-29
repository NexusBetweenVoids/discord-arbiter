"""Slash commands (SPEC §3.3). Formatting and permission logic are plain functions."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import discord
from discord import app_commands

from arbiter.aliases import format_alias_list
from arbiter.db import ImportJob, WatchedChannel
from arbiter.output import NO_MENTIONS, one_line
from arbiter.pipeline import SummonRequest, format_import_count

if TYPE_CHECKING:
    from arbiter.bot import ArbiterBot

log = logging.getLogger(__name__)

WATCH_NOTICE = (
    "👁️ Arbiter is now logging this channel and its threads. Being here means consent to being "
    "logged and judged — summon me with @Arbiter or /ask."
)
UNWATCH_NOTICE = "🙈 Arbiter stopped logging this channel (stored history is kept)."
NOT_WATCHED_HINT = "👁️ I'm not watching this channel — someone with Manage Channels can run /watch."


# ---------------------------------------------------------------------------
# Permission helpers
# ---------------------------------------------------------------------------
def can_manage_channels(perms: Any) -> bool:
    return bool(getattr(perms, "administrator", False) or getattr(perms, "manage_channels", False))


def can_manage_server(perms: Any) -> bool:
    return bool(getattr(perms, "administrator", False) or getattr(perms, "manage_guild", False))


def can_edit_alias_of(actor_id: int, target_id: int, perms: Any) -> bool:
    """Anyone may edit aliases pointing at themselves; Manage Server for others (SPEC §3.3)."""
    return actor_id == target_id or can_manage_server(perms)


# ---------------------------------------------------------------------------
# Text builders
# ---------------------------------------------------------------------------
def version_text(version: str, commit: str, arbiter_model: str, selector_model: str) -> str:
    short = commit[:12] if commit and commit != "unknown" else "unknown"
    sel = "same" if selector_model == arbiter_model else f"`{selector_model}`"
    return f"Arbiter {version} · commit {short} · model `{arbiter_model}` · selector {sel}"


def import_progress(job: ImportJob | None, tz: ZoneInfo) -> str:
    if job is None:
        return ""
    if job.status == "done":
        return ""
    back = ""
    if job.oldest_at is not None:
        back = f", back to {datetime.fromtimestamp(job.oldest_at, tz).strftime('%b %Y')}"
    return f" · importing ({format_import_count(job.imported)} so far{back})"


def status_text(
    *,
    paused: bool,
    limits_enabled: bool,
    usage: int,
    cap: int,
    model: str,
    selector_model: str,
    channels: Sequence[tuple[WatchedChannel, str, int, ImportJob | None]],
    tz: ZoneInfo,
    max_channels: int = 15,
) -> str:
    lines = [
        f"**Arbiter status** · {'⏸️ paused' if paused else '▶️ active'} · "
        f"limits {'on' if limits_enabled else 'off'}",
        f"Usage today: {usage}/{cap} · model `{model}`"
        + ("" if selector_model == model else f" · selector `{selector_model}`"),
    ]
    tops = [c for c in channels if c[0].parent_id is None]
    threads = [c for c in channels if c[0].parent_id is not None]
    if not channels:
        lines.append("No watched channels. Use /watch in a channel.")
    for w, name, count, job in tops[:max_channels]:
        flags = "" if w.verdicts_enabled else " · verdicts off"
        lines.append(f"• {name}: {count:,} msgs{flags}{import_progress(job, tz)}")
    if len(tops) > max_channels:
        lines.append(f"…and {len(tops) - max_channels} more channels")
    if threads:
        t_msgs = sum(c[2] for c in threads)
        importing = sum(1 for c in threads if c[3] is not None and c[3].status != "done")
        extra = f", {importing} importing" if importing else ""
        lines.append(f"• {len(threads)} threads/posts: {t_msgs:,} msgs{extra}")
    return "\n".join(lines)[:1900]


def mention_names(guild: Any) -> Mapping[int, str]:
    return {m.id: m.display_name for m in getattr(guild, "members", [])}


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------
def register(bot: ArbiterBot) -> None:  # noqa: C901 - one place for all commands
    tree = bot.tree

    async def ensure_watched(interaction: discord.Interaction) -> bool:
        ch = interaction.channel
        if ch is not None and await bot.ingestor.channel_is_recorded(ch):
            return True
        await interaction.response.send_message(
            NOT_WATCHED_HINT, ephemeral=True, allowed_mentions=NO_MENTIONS
        )
        return False

    async def run_ai_command(
        interaction: discord.Interaction, req: SummonRequest, *, ephemeral: bool
    ) -> None:
        if not await ensure_watched(interaction):
            return
        block = await bot.gate(req.guild_id, req.channel_id, req.user_id)
        if block:
            await interaction.response.send_message(
                block, ephemeral=True, allowed_mentions=NO_MENTIONS
            )
            return
        await interaction.response.defer(ephemeral=ephemeral, thinking=True)
        await bot.run_interaction_summon(interaction, req)

    def base_req(interaction: discord.Interaction, text: str, mode: Any, topic: str | None):
        assert interaction.guild_id is not None and interaction.channel_id is not None  # noqa: S101
        return SummonRequest(
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id,
            user_id=interaction.user.id,
            user_name=getattr(interaction.user, "display_name", interaction.user.name),
            text=text,
            mode=mode,
            topic=topic,
        )

    @tree.command(name="ask", description="Ask Arbiter a question or for a verdict")
    @app_commands.guild_only()
    @app_commands.describe(question="What should Arbiter answer or rule on?")
    async def ask(interaction: discord.Interaction, question: app_commands.Range[str, 1, 500]):
        await run_ai_command(
            interaction, base_req(interaction, question, "ask", None), ephemeral=False
        )

    @tree.command(name="appeal", description="Appeal the last verdict in this channel (once)")
    @app_commands.guild_only()
    @app_commands.describe(argument="Why the verdict is wrong")
    async def appeal(
        interaction: discord.Interaction, argument: app_commands.Range[str, 0, 500] | None = None
    ):
        if not await ensure_watched(interaction):
            return
        assert interaction.guild_id is not None and interaction.channel_id is not None  # noqa: S101
        block = await bot.gate(interaction.guild_id, interaction.channel_id, interaction.user.id)
        if block:
            await interaction.response.send_message(block, ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        await bot.run_interaction_appeal(interaction, argument or "")

    for name, mode, eph, desc in (
        ("tldr", "tldr", False, "One-line gist of the current discussion"),
        ("tldr-private", "tldr", True, "One-line gist, only visible to you"),
        ("summarize", "summary", False, "Short summary of the current discussion"),
        ("summarize-private", "summary", True, "Short summary, only visible to you"),
    ):

        def make(mode: str = mode, eph: bool = eph):
            @app_commands.guild_only()
            @app_commands.describe(topic="Optional topic to focus on")
            async def cmd(
                interaction: discord.Interaction,
                topic: app_commands.Range[str, 0, 200] | None = None,
            ):
                req = base_req(interaction, topic or "", mode, topic)
                await run_ai_command(interaction, req, ephemeral=eph)

            return cmd

        tree.command(name=name, description=desc)(make())

    @tree.command(name="recall", description="Ask about old history in this channel")
    @app_commands.guild_only()
    @app_commands.describe(query="e.g. 'what did we argue about in 2019?'")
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
        rows = await bot.db.list_aliases(interaction.guild.id, ["confirmed", "manual"])
        ignored = await bot.db.ignored_words(interaction.guild.id)
        rows = [r for r in rows if r["alias_norm"] not in ignored]
        names = dict(mention_names(interaction.guild))
        members = await bot.db.get_members(interaction.guild.id, [r["user_id"] for r in rows])
        for uid, (u, d) in members.items():
            names.setdefault(uid, d or u)
        await interaction.response.send_message(
            format_alias_list(rows, names), ephemeral=True, allowed_mentions=NO_MENTIONS
        )

    alias_group = app_commands.Group(name="alias", description="Correct nicknames", guild_only=True)

    @alias_group.command(name="set", description="Set a nickname for a member")
    async def alias_set(
        interaction: discord.Interaction,
        member: discord.Member,
        alias: app_commands.Range[str, 1, 32],
    ):
        assert interaction.guild is not None  # noqa: S101
        if not can_edit_alias_of(interaction.user.id, member.id, interaction.permissions):
            await interaction.response.send_message(
                "You can only set your own aliases (Manage Server needed for others).",
                ephemeral=True,
            )
            return
        await bot.db.upsert_member(
            interaction.guild.id, member.id, member.name, member.display_name
        )
        err = await bot.aliases.set_manual(interaction.guild.id, member.id, alias)
        msg = err or f"✅ “{one_line(alias, 40)}” now refers to {member.display_name}."
        await interaction.response.send_message(msg, ephemeral=True, allowed_mentions=NO_MENTIONS)

    @alias_group.command(name="remove", description="Remove a nickname from a member")
    async def alias_remove(
        interaction: discord.Interaction,
        member: discord.Member,
        alias: app_commands.Range[str, 1, 32],
    ):
        assert interaction.guild is not None  # noqa: S101
        if not can_edit_alias_of(interaction.user.id, member.id, interaction.permissions):
            await interaction.response.send_message(
                "You can only remove your own aliases (Manage Server needed for others).",
                ephemeral=True,
            )
            return
        ok = await bot.aliases.remove(interaction.guild.id, member.id, alias)
        msg = "✅ Removed." if ok else "That alias isn't recorded for that member."
        await interaction.response.send_message(msg, ephemeral=True)

    @alias_group.command(name="ignore", description="Never treat a word as a nickname")
    async def alias_ignore(interaction: discord.Interaction, word: app_commands.Range[str, 1, 32]):
        assert interaction.guild is not None  # noqa: S101
        if not can_manage_server(interaction.permissions):
            await interaction.response.send_message("Manage Server is required.", ephemeral=True)
            return
        err = await bot.aliases.ignore(interaction.guild.id, word)
        msg = err or f"✅ “{one_line(word, 40)}” will never be treated as a nickname."
        await interaction.response.send_message(msg, ephemeral=True, allowed_mentions=NO_MENTIONS)

    tree.add_command(aliases_group)
    tree.add_command(alias_group)

    # ---------------------------------------------------------------- watch
    @tree.command(name="watch", description="Start logging this channel (and its threads)")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.describe(channel="Channel or forum to watch (default: this one)")
    async def watch(
        interaction: discord.Interaction,
        channel: discord.TextChannel | discord.ForumChannel | discord.Thread | None = None,
    ):
        if not can_manage_channels(interaction.permissions):
            await interaction.response.send_message("Manage Channels is required.", ephemeral=True)
            return
        target = channel or interaction.channel
        if target is None or interaction.guild is None:
            await interaction.response.send_message("Can't watch this channel.", ephemeral=True)
            return
        newly = await bot.watch(
            target, interaction.user.id, notice_channel_id=interaction.channel_id
        )
        if not newly:
            await interaction.response.send_message(
                "Already watching that channel.", ephemeral=True
            )
            return
        await interaction.response.send_message(WATCH_NOTICE, allowed_mentions=NO_MENTIONS)

    @tree.command(name="unwatch", description="Stop logging this channel (data is kept)")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def unwatch(
        interaction: discord.Interaction,
        channel: discord.TextChannel | discord.ForumChannel | discord.Thread | None = None,
    ):
        if not can_manage_channels(interaction.permissions):
            await interaction.response.send_message("Manage Channels is required.", ephemeral=True)
            return
        target = channel or interaction.channel
        if target is None:
            return
        ok = await bot.db.unwatch_channel(target.id)
        if not ok:
            await interaction.response.send_message("That channel isn't watched.", ephemeral=True)
            return
        await interaction.response.send_message(UNWATCH_NOTICE, allowed_mentions=NO_MENTIONS)

    # ---------------------------------------------------------------- admin
    admin = app_commands.Group(
        name="arbiter",
        description="Arbiter admin controls",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    async def require_admin(interaction: discord.Interaction) -> bool:
        if can_manage_server(interaction.permissions):
            return True
        await interaction.response.send_message("Manage Server is required.", ephemeral=True)
        return False

    @admin.command(name="status", description="Watched channels, usage, model, paused state")
    async def status(interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        assert interaction.guild is not None  # noqa: S101
        await interaction.response.send_message(
            await bot.status_text(interaction.guild), ephemeral=True, allowed_mentions=NO_MENTIONS
        )

    @admin.command(name="pause", description="Stop answering in this server (still records)")
    async def pause(interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        assert interaction.guild_id is not None  # noqa: S101
        await bot.db.set_paused(interaction.guild_id, True)
        await interaction.response.send_message(
            "⏸️ Arbiter paused in this server (still recording)."
        )

    @admin.command(name="resume", description="Resume answering in this server")
    async def resume(interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        assert interaction.guild_id is not None  # noqa: S101
        await bot.db.set_paused(interaction.guild_id, False)
        await interaction.response.send_message("▶️ Arbiter resumed.")

    @admin.command(name="verdicts", description="Turn verdicts on/off for this channel")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="on", value="on"),
            app_commands.Choice(name="off", value="off"),
        ]
    )
    async def verdicts(interaction: discord.Interaction, mode: app_commands.Choice[str]):
        if not await require_admin(interaction):
            return
        assert interaction.channel_id is not None  # noqa: S101
        if not await bot.db.is_watched(interaction.channel_id):
            await interaction.response.send_message(NOT_WATCHED_HINT, ephemeral=True)
            return
        on = mode.value == "on"
        await bot.db.set_verdicts_enabled(interaction.channel_id, on)
        await interaction.response.send_message(
            "⚖️ Verdicts are on in this channel."
            if on
            else "⚖️ Verdicts are off in this channel (answers and tl;dr still work)."
        )

    tree.add_command(admin)

    @tree.command(name="version", description="Bot version, git commit and model ids")
    async def version(interaction: discord.Interaction):
        await interaction.response.send_message(bot.version_text(), ephemeral=True)

    @tree.error
    async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        log.error(
            "command %s failed: %s",
            getattr(interaction.command, "name", "?"),
            type(error).__name__,
            exc_info=error,
        )
        text = "⚠️ Something went wrong."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass
