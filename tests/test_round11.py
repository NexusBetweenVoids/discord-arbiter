"""Round 11: interaction/UX consistency — message catalogue, defer/ephemeral rules, no stuck
"thinking…", /help, admin visibility, autocomplete, AllowedMentions on every send path."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest

from arbiter import commands, messages
from arbiter.limits import LimitConfig, Limiter
from arbiter.llm import LLMError

from .conftest import BOT_ID, CHAN_A, CHAN_B, GUILD
from .test_bot import FakeChannel, FakeInteraction, FakeMessage, Perms, bot, cmd, seed, verdict  # noqa: F401

SNAPSHOT = Path(__file__).parent / "fixtures" / "messages_catalogue.json"
SRC = Path(__file__).parent.parent / "src" / "arbiter"


# ---------------------------------------------------------------- catalogue
def test_message_catalogue_snapshot():
    """Changing any user-visible wording must update this snapshot (reviewable diff).
    Regenerate with: UPDATE_SNAPSHOT=1 uv run pytest tests/test_round11.py"""
    if os.environ.get("UPDATE_SNAPSHOT"):
        dumped = json.dumps(messages.catalogue(), ensure_ascii=False, indent=1, sort_keys=True)
        SNAPSHOT.write_text(dumped + "\n")
    assert messages.catalogue() == json.loads(SNAPSHOT.read_text())


REFUSAL_PREFIXES = ("⚠️", "⏳", "🛑", "🔒")


@pytest.mark.parametrize("key", sorted(messages.catalogue()))
def test_every_message_follows_the_voice(key):
    text = messages.catalogue()[key]
    if key in ("HELP", "WELCOME", "help_text()"):  # multi-line by design; own tests
        return
    if key.startswith("appeal_statement"):
        # Two lines by design: who appealed, then their argument as a quote.
        head, quote = text.split("\n")
        assert head.startswith("⚖️ **") and head.endswith("** appeals:")
        assert quote.startswith("> ") and "<@" not in text and "@everyone" not in text
        return
    assert "\n" not in text, "one line"
    assert len(text) <= 200
    assert "<@" not in text and "@everyone" not in text and "@here" not in text
    assert not re.search(r"#\d", text), "no internal ids"
    assert "Traceback" not in text and "Error:" not in text
    if text.startswith(REFUSAL_PREFIXES):
        # what happened — what to do / when, as a sentence
        assert text.endswith("."), text
        assert " — " in text or ": " in text or text.startswith("🔒"), text


def test_help_is_short_and_self_contained():
    lines = messages.HELP.split("\n")
    assert len(lines) <= 8 and len(messages.HELP) < 1000
    assert "@Arbiter" in messages.HELP and "/ask" in messages.HELP
    assert "http" not in messages.HELP and "discord.gg" not in messages.HELP


async def test_daily_cap_says_usage_and_when_it_resets(db):
    t = 1_700_000_000.0  # 22:13:20 UTC
    lim = Limiter(db, LimitConfig(guild_daily_cap=1), lambda: t)
    assert await lim.check_and_record(GUILD, CHAN_A, 1) is None
    refused = await lim.check_and_record(GUILD, CHAN_B, 2)
    assert refused == "🛑 Daily limit reached (1/1) — resets 00:00 UTC (in 1h 46m)."


# ---------------------------------------------------------------- AllowedMentions everywhere
SEND_METHODS = {"send", "reply", "send_message", "edit", "edit_original_response", "create_thread"}


def test_every_send_path_passes_allowed_mentions():
    """Belt and braces on top of the client default (round 10): every Discord send/edit call
    in the package names allowed_mentions explicitly."""
    missing = []
    for path in SRC.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in SEND_METHODS:
                continue
            if not any(k.arg == "allowed_mentions" for k in node.keywords):
                missing.append(f"{path.name}:{node.lineno} {ast.unparse(node.func)}")
    assert missing == []


# ---------------------------------------------------------------- registration
def test_admin_commands_hidden_from_non_admins(bot):  # noqa: F811
    admin = cmd(bot, "arbiter")
    assert admin.default_permissions == discord.Permissions(manage_guild=True)
    for name in ("watch", "unwatch"):
        assert cmd(bot, name).default_permissions == discord.Permissions(manage_channels=True)
    for name in ("ask", "tldr", "help", "version", "recall", "appeal"):
        assert cmd(bot, name).default_permissions is None


def test_every_option_has_a_description(bot):  # noqa: F811
    def walk(c):
        if isinstance(c, discord.app_commands.Group):
            for sub in c.commands:
                yield from walk(sub)
        else:
            yield c

    for top in bot.tree.get_commands():
        for c in walk(top):
            assert c.description and c.description != "…"
            for p in c.parameters:
                assert p.description and p.description != "…", f"{c.qualified_name} {p.name}"


# ---------------------------------------------------------------- instant commands
@pytest.mark.parametrize("name", ["help", "version"])
async def test_cheap_commands_answer_instantly_and_privately(bot, name):  # noqa: F811
    it = FakeInteraction()
    await cmd(bot, name).callback(it)
    assert len(it.timeline) == 1 and it.timeline[0].startswith("send_message(")
    assert it.timeline[0].endswith("ephemeral=True)")
    if name == "help":
        assert "Arbiter" in it.timeline[0]


# ---------------------------------------------------------------- deferred, ephemeral commands
ADMIN = Perms(manage_guild=True, manage_channels=True)


@pytest.mark.parametrize(
    ("path", "kwargs", "expect", "ephemeral"),
    [
        # State changes members should see (why Arbiter went quiet) stay public.
        (("arbiter", "pause"), {}, messages.PAUSED_OK, False),
        (("arbiter", "resume"), {}, messages.RESUMED_OK, False),
        (
            ("arbiter", "verdicts"),
            {"mode": discord.app_commands.Choice(name="off", value="off")},
            messages.VERDICTS_OFF_OK,
            False,
        ),
        (("arbiter", "cap"), {}, None, True),
        (("arbiter", "status"), {}, None, True),
        (("aliases", "list"), {}, messages.NO_ALIASES, True),
    ],
)
async def test_db_commands_defer_then_edit(bot, path, kwargs, expect, ephemeral):  # noqa: F811
    it = FakeInteraction(perms=ADMIN)
    await cmd(bot, *path).callback(it, **kwargs)
    assert it.timeline == [f"defer(ephemeral={ephemeral})", "edit"]
    if expect is not None:
        assert it.edits == [expect]


async def test_verdicts_in_unwatched_channel_refuses_privately(bot):  # noqa: F811
    it = FakeInteraction(perms=ADMIN, channel=FakeChannel(CHAN_B))
    choice = discord.app_commands.Choice(name="off", value="off")
    await cmd(bot, "arbiter", "verdicts").callback(it, mode=choice)
    assert it.timeline == ["defer(ephemeral=False)", "delete", "followup"]
    assert it.followups == [(messages.NOT_WATCHED, True)]


async def test_error_after_public_answer_never_deletes_it(bot, monkeypatch):  # noqa: F811
    """Review of #22: a failure *after* the answer was delivered (e.g. database locked while
    linking the verdict) must not let on_error delete the public answer."""
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict())

    async def locked(*a, **kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(bot.db, "set_verdict_message", locked)
    it = FakeInteraction()
    it.command = SimpleNamespace(name="ask")
    with pytest.raises(RuntimeError):
        await cmd(bot, "ask").callback(it, question="who's right?")
    assert it.edits[-1].startswith("⚖️ Kim wins")
    await bot.tree.on_error(it, discord.app_commands.AppCommandError("x"))
    assert "delete" not in it.timeline
    assert it.edits[-1].startswith("⚖️ Kim wins")
    assert it.followups == [(messages.INTERNAL_ERROR, True)]


async def test_error_after_private_refusal_adds_a_line_only(bot):  # noqa: F811
    it = FakeInteraction()
    await it.response.defer(ephemeral=False, thinking=True)
    await commands.reply_private(it, messages.PAUSED, ephemeral=False)
    it.command = SimpleNamespace(name="tldr")
    await bot.tree.on_error(it, discord.app_commands.AppCommandError("x"))
    assert it.timeline == ["defer(ephemeral=False)", "delete", "followup", "followup"]
    assert it.followups == [(messages.PAUSED, True), (messages.INTERNAL_ERROR, True)]


async def test_admin_refusal_is_instant_and_private(bot):  # noqa: F811
    it = FakeInteraction(perms=Perms())
    await cmd(bot, "arbiter", "pause").callback(it)
    assert it.timeline == [f"send_message({messages.NEED_MANAGE_SERVER!r}, ephemeral=True)"]
    assert (await bot.db.get_guild_settings(GUILD))[0] is False


async def test_alias_commands_defer_then_answer(bot):  # noqa: F811
    member = SimpleNamespace(id=2, name="u2", display_name="User2")
    it = FakeInteraction(user_id=2)
    it.guild.get_member = lambda uid: None
    await cmd(bot, "alias", "set").callback(it, member=member, alias="Bobby")
    assert it.timeline == ["defer(ephemeral=True)", "edit"]
    assert it.edits == [messages.alias_set_ok("Bobby", "User2")]

    it = FakeInteraction(user_id=3)
    await cmd(bot, "alias", "remove").callback(it, member=member, alias="Bobby")
    assert it.timeline == [f"send_message({messages.ALIAS_SELF_ONLY!r}, ephemeral=True)"]

    it = FakeInteraction(user_id=2)
    await cmd(bot, "alias", "remove").callback(it, member=member, alias="Nope")
    assert it.edits == [messages.ALIAS_NOT_RECORDED]


async def test_unwatch_without_channel_is_not_left_thinking(bot):  # noqa: F811
    it = FakeInteraction(perms=ADMIN)
    it.channel = None
    await cmd(bot, "unwatch").callback(it, channel=None)
    assert it.timeline == ["defer(ephemeral=True)", "edit"]
    assert it.edits == [messages.CANT_WATCH_HERE]


async def test_unwatch_unknown_channel_says_so(bot):  # noqa: F811
    it = FakeInteraction(perms=ADMIN, channel=FakeChannel(CHAN_B))
    await cmd(bot, "unwatch").callback(it, channel=None)
    assert it.edits == [messages.not_watched_target(f"#chan{CHAN_B}")]


# ---------------------------------------------------------------- AI command failures
async def test_public_command_llm_error_is_public_not_stuck(bot):  # noqa: F811
    """Open question 17: a provider failure on a public command is shown publicly, in place
    of the answer everyone would have seen (refusals stay private, see below)."""
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(LLMError(messages.LLM_TIMEOUT))
    it = FakeInteraction()
    await cmd(bot, "ask").callback(it, question="who's right?")
    assert it.timeline[0] == "defer(ephemeral=False)"
    assert "delete" not in it.timeline and it.followups == []
    assert it.edits[-1] == messages.LLM_TIMEOUT


async def test_public_command_info_refusal_is_private(bot):  # noqa: F811
    it = FakeInteraction()
    await cmd(bot, "appeal").callback(it, argument=None)
    assert it.followups == [(messages.APPEAL_NO_VERDICT, True)]
    assert it.timeline[-2:] == ["delete", "followup"]


async def test_private_command_error_is_edited_in_place(bot):  # noqa: F811
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(LLMError(messages.LLM_TIMEOUT))
    it = FakeInteraction()
    await cmd(bot, "tldr-private").callback(it, topic=None)
    assert it.timeline[0] == "defer(ephemeral=True)"
    assert it.edits[-1] == messages.LLM_TIMEOUT and it.followups == []


async def test_public_answer_stays_public(bot):  # noqa: F811
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict())
    it = FakeInteraction()
    await cmd(bot, "ask").callback(it, question="who's right?")
    assert it.edits[-1].startswith("⚖️ Kim wins") and it.followups == []
    assert "delete" not in it.timeline


async def test_unexpected_failure_after_defer_is_not_left_thinking(bot, monkeypatch):  # noqa: F811
    async def boom(*a, **kw):
        raise RuntimeError("db exploded: secret path /data/x")

    monkeypatch.setattr(bot, "gate", boom)
    it = FakeInteraction()
    it.command = SimpleNamespace(name="ask")
    with pytest.raises(RuntimeError):
        await cmd(bot, "ask").callback(it, question="hi")
    # discord.py routes the exception to the tree's error handler:
    await bot.tree.on_error(it, discord.app_commands.AppCommandError("x"))
    assert it.timeline[-2:] == ["delete", "followup"]
    assert it.followups == [(messages.INTERNAL_ERROR, True)]


async def test_reply_private_falls_back_to_edit_when_delete_fails():
    it = FakeInteraction()
    await it.response.defer(ephemeral=False, thinking=True)

    async def no_delete():
        raise discord.HTTPException(SimpleNamespace(status=500, reason="x"), "x")

    it.delete_original_response = no_delete
    await commands.reply_private(it, "⚠️ x — try again.", ephemeral=False)
    assert it.edits == ["⚠️ x — try again."] and it.followups == []


# ---------------------------------------------------------------- mention path
def test_hint_kinds_are_throttled_separately(bot):  # noqa: F811
    assert bot._hint_due("not_watched", CHAN_A, 2)
    assert not bot._hint_due("not_watched", CHAN_A, 2)
    assert bot._hint_due("paused", CHAN_A, 2)


async def test_daily_cap_never_shows_more_than_the_cap(db):
    t = 1_700_000_000.0
    lim = Limiter(db, LimitConfig(guild_daily_cap=5), lambda: t)
    for _ in range(3):
        await db.increment_usage(GUILD, t)
    await db.set_daily_cap(GUILD, 2)  # lowered below today's usage
    refused = await lim.check_and_record(GUILD, CHAN_A, 1)
    assert refused.startswith("🛑 Daily limit reached (2/2)")


async def test_not_watched_hint_is_throttled(bot):  # noqa: F811
    ch = FakeChannel(CHAN_B)
    first = FakeMessage(f"<@{BOT_ID}> hi", channel=ch)
    await bot.on_message(first)
    assert first.log == [("reply", messages.NOT_WATCHED)]
    again = FakeMessage(f"<@{BOT_ID}> hi??", channel=ch)
    await bot.on_message(again)
    assert again.log == []


async def test_paused_slash_command_says_how_to_resume(bot):  # noqa: F811
    await bot.db.set_paused(GUILD, True)
    it = FakeInteraction()
    await cmd(bot, "tldr").callback(it, topic=None)
    assert it.followups == [(messages.PAUSED, True)]
    assert "/arbiter resume" in messages.PAUSED


# ---------------------------------------------------------------- autocomplete
async def test_alias_remove_autocomplete_is_scoped_to_what_you_may_edit(bot):  # noqa: F811
    await bot.db.upsert_alias(GUILD, "bobby", "Bobby", 2, "manual", "manual")
    await bot.db.upsert_alias(GUILD, "kimmy", "Kimmy", 1, "confirmed", "manual")
    await bot.db.upsert_alias(GUILD, "nope", "Nope", 1, "rejected", "manual")

    it = FakeInteraction(user_id=2)
    it.namespace = SimpleNamespace(member=None)
    got = await commands.alias_choices(bot, it, "")
    assert [c.value for c in got] == ["Bobby"]  # only your own without Manage Server

    it.namespace = SimpleNamespace(member=SimpleNamespace(id=1))
    assert await commands.alias_choices(bot, it, "") == []

    it = FakeInteraction(user_id=2, perms=Perms(manage_guild=True))
    it.namespace = SimpleNamespace(member=None)
    assert [c.value for c in await commands.alias_choices(bot, it, "")] == ["Bobby", "Kimmy"]
    it.namespace = SimpleNamespace(member=SimpleNamespace(id=1))
    assert [c.value for c in await commands.alias_choices(bot, it, "KIM")] == ["Kimmy"]

    await bot.db.add_ignore(GUILD, "kimmy")  # ignore-list words are hidden, as in /aliases list
    it.namespace = SimpleNamespace(member=None)
    assert [c.value for c in await commands.alias_choices(bot, it, "")] == ["Bobby"]


async def test_alias_autocomplete_gives_up_on_a_busy_database(bot, monkeypatch):  # noqa: F811
    async def slow(*a, **kw):
        await asyncio.sleep(10)

    monkeypatch.setattr(bot.db, "list_aliases", slow)
    monkeypatch.setattr(commands, "AUTOCOMPLETE_TIMEOUT", 0.05)
    it = FakeInteraction(user_id=2)
    it.namespace = SimpleNamespace(member=None)
    assert await commands.alias_choices(bot, it, "") == []
