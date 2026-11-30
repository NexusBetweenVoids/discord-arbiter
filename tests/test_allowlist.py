"""ALLOWED_GUILD_IDS: parsing, the message / reaction / interaction gates, leaving a newly
joined guild, the startup log and background jobs skipping other guilds."""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from pydantic import ValidationError

from arbiter import allowlist, buttons, verdict_extras
from arbiter import messages as msg
from arbiter.bot import ArbiterBot
from arbiter.config import Settings
from arbiter.ingest import HistoryImporter, Ingestor

from .conftest import BOT_ID, CHAN_A, CHAN_B, GUILD, THREAD_A
from .test_bot import FakeChannel, FakeInteraction, FakeMessage, bot, seed, verdict  # noqa: F401
from .test_reaction_summon import ReactChannel, payload, rbot  # noqa: F401

OTHER = 4242


def make(**kw: Any) -> Settings:
    return Settings(_env_file=None, discord_token="x", llm_api_key="x", **kw)  # type: ignore[call-arg]


def restrict(b: Any, ids: str) -> None:
    """Give the bot validated settings with ALLOWED_GUILD_IDS=ids (everything else kept), as
    if it had started with them: the parsed set is only computed by the validator."""
    b.settings = Settings.model_validate({**b.settings.model_dump(), "allowed_guild_ids": ids})


# ---------------------------------------------------------------- parsing
def test_empty_means_every_guild():
    s = make()
    assert s.allowed_guild_ids == "" and s.allowed_guild_id_set == frozenset()
    assert s.guild_allowed(GUILD) and s.guild_allowed(OTHER) and s.guild_allowed(None)
    assert make(allowed_guild_ids="  , ").allowed_guild_id_set == frozenset()
    assert make(allowed_guild_ids=None).allowed_guild_id_set == frozenset()
    assert allowlist.describe(s) == "(none: every guild)"


def test_parses_ids_tolerating_whitespace():
    s = make(allowed_guild_ids=f" {GUILD} ,  123456789012345678 ,, ")
    assert s.allowed_guild_id_set == frozenset({GUILD, 123456789012345678})
    assert s.allowed_guild_ids == f"{GUILD},123456789012345678"
    assert s.guild_allowed(GUILD) and not s.guild_allowed(OTHER)
    assert not s.guild_allowed(None)  # DMs: only these servers
    assert allowlist.describe(s) == f"{GUILD}, 123456789012345678"


def test_parses_from_environment(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("ALLOWED_GUILD_IDS", "1, 2")
    assert Settings().allowed_guild_id_set == frozenset({1, 2})  # type: ignore[call-arg]


@pytest.mark.parametrize("bad", ["abc", "123,abc", "12 34", "-5", "1.5", "1;2"])
def test_rejects_non_numeric_entries(bad):
    with pytest.raises(ValidationError) as err:
        make(allowed_guild_ids=bad)
    assert "ALLOWED_GUILD_IDS must be comma-separated numeric guild" in str(err.value)


# ---------------------------------------------------------------- message gate
async def test_message_from_other_guild_is_ignored(bot):  # noqa: F811
    await seed(bot.db)
    restrict(bot, str(OTHER))
    before = await bot.db.count_messages(CHAN_A)
    m = FakeMessage(f"<@{BOT_ID}> who's right?")
    await bot.on_message(m)
    assert m.log == [] and bot.pipeline.arbiter.calls == []
    assert await bot.db.count_messages(CHAN_A) == before  # not even recorded


async def test_message_in_allowed_guild_still_summons(bot):  # noqa: F811
    await seed(bot.db)
    restrict(bot, f"{OTHER},{GUILD}")
    bot.pipeline.arbiter.responses.append(verdict())
    m = FakeMessage(f"<@{BOT_ID}> who's right?")
    await bot.on_message(m)
    assert m.log[-1][1].startswith("⚖️ Kim wins")


async def test_empty_allowlist_is_unchanged(bot):  # noqa: F811
    await seed(bot.db)
    assert bot.settings.allowed_guild_ids == ""
    bot.pipeline.arbiter.responses.append(verdict())
    m = FakeMessage(f"<@{BOT_ID}> who's right?")
    await bot.on_message(m)
    assert m.log[-1][1].startswith("⚖️ Kim wins")


async def test_reaction_summon_from_other_guild_is_ignored(rbot):  # noqa: F811
    restrict(rbot, str(OTHER))
    rbot.pipeline.arbiter.responses.append(verdict())
    m = rbot.ch.add()
    await rbot.on_raw_reaction_add(payload(m))
    assert m.log == [] and rbot.ch.fetches == 0 and rbot.pipeline.arbiter.calls == []
    restrict(rbot, str(GUILD))
    assert await rbot.reaction_summoner.handle(payload(m))


async def test_thread_and_member_events_from_other_guild_are_ignored(bot, monkeypatch):  # noqa: F811
    restrict(bot, str(OTHER))

    async def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("must not touch the database")

    monkeypatch.setattr(bot.db, "is_watched", boom)
    monkeypatch.setattr(bot.db, "upsert_member", boom)
    guild = SimpleNamespace(id=GUILD)
    await bot.on_thread_create(SimpleNamespace(id=1, parent_id=CHAN_A, guild=guild))  # type: ignore[arg-type]
    member = SimpleNamespace(guild=guild, id=5, name="a", display_name="A")
    renamed = SimpleNamespace(guild=guild, id=5, name="b", display_name="B")
    await bot.on_member_update(member, renamed)  # type: ignore[arg-type]


# ---------------------------------------------------------------- interaction gate
def gated(interaction: FakeInteraction, *, guild_id: int | None, kind: Any = None) -> Any:
    interaction.guild_id = guild_id  # type: ignore[assignment]
    interaction.type = kind or discord.InteractionType.application_command  # type: ignore[attr-defined]
    return interaction


async def test_tree_is_gated(bot):  # noqa: F811
    assert isinstance(bot.tree, allowlist.GatedCommandTree)
    restrict(bot, str(GUILD))
    ok = gated(FakeInteraction(), guild_id=GUILD)
    assert await bot.tree.interaction_check(ok)  # type: ignore[arg-type]
    assert ok.timeline == []
    for gid in (OTHER, None):  # another server, or a DM
        no = gated(FakeInteraction(), guild_id=gid)
        assert not await bot.tree.interaction_check(no)  # type: ignore[arg-type]
        assert no.timeline == [f"send_message({msg.NOT_ENABLED!r}, ephemeral=True)"]
    assert msg.NOT_ENABLED.endswith("Arbiter isn't enabled on this server.")


async def test_tree_unchanged_without_allowlist(bot):  # noqa: F811
    for gid in (OTHER, None):
        i = gated(FakeInteraction(), guild_id=gid)
        assert await bot.tree.interaction_check(i)  # type: ignore[arg-type]
        assert i.timeline == []


async def test_autocomplete_from_other_guild_gets_no_choices(bot):  # noqa: F811
    restrict(bot, str(GUILD))
    i = gated(FakeInteraction(), guild_id=OTHER, kind=discord.InteractionType.autocomplete)
    got: list[Any] = []

    async def autocomplete(choices: list[Any]) -> None:
        got.append(choices)

    i.response.autocomplete = autocomplete  # type: ignore[attr-defined]
    assert not await allowlist.interaction_allowed(bot.settings, i)  # type: ignore[arg-type]
    assert got == [[]] and i.timeline == []


async def test_already_answered_or_failing_response_is_tolerated(bot):  # noqa: F811
    restrict(bot, str(GUILD))
    i = gated(FakeInteraction(), guild_id=OTHER)
    type(i.response).done = True
    assert not await allowlist.interaction_allowed(bot.settings, i)  # type: ignore[arg-type]
    assert i.timeline == []

    j = gated(FakeInteraction(), guild_id=OTHER)

    async def fail(*a: Any, **k: Any) -> None:
        raise discord.HTTPException(SimpleNamespace(status=404, reason="x"), "gone")

    j.response.send_message = fail  # type: ignore[method-assign]
    assert not await allowlist.interaction_allowed(bot.settings, j)  # type: ignore[arg-type]


async def test_buttons_and_appeal_modal_are_gated(bot):  # noqa: F811
    restrict(bot, str(GUILD))
    button = buttons.VerdictButton("why", 1)
    modal = buttons.AppealModal(bot, 1)
    for check in (button.interaction_check, modal.interaction_check):
        no = gated(FakeInteraction(), guild_id=OTHER)
        no.client = bot  # type: ignore[attr-defined]
        assert not await check(no)  # type: ignore[arg-type]
        assert no.timeline == [f"send_message({msg.NOT_ENABLED!r}, ephemeral=True)"]
        ok = gated(FakeInteraction(), guild_id=GUILD)
        ok.client = bot  # type: ignore[attr-defined]
        assert await check(ok)  # type: ignore[arg-type]


# ---------------------------------------------------------------- guild join / startup
class JoinedGuild:
    def __init__(self, gid: int, *, fail: bool = False) -> None:
        self.id = gid
        self.name = f"g{gid}"
        self.left = False
        self.fail = fail
        self.me = None
        self.system_channel = None
        self.text_channels: list[Any] = []

    async def leave(self) -> None:
        if self.fail:
            raise discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom")
        self.left = True


async def test_join_of_other_guild_leaves_without_welcome(bot, monkeypatch, caplog):  # noqa: F811
    restrict(bot, str(GUILD))
    bot.settings.welcome_message = True
    welcomed: list[Any] = []

    async def post_once(*a: Any, **k: Any) -> bool:
        welcomed.append(a)
        return True

    monkeypatch.setattr("arbiter.welcome.post_once", post_once)
    g = JoinedGuild(OTHER)
    with caplog.at_level(logging.WARNING, logger="arbiter.allowlist"):
        await bot.on_guild_join(g)  # type: ignore[arg-type]
    assert g.left and welcomed == []
    assert f"Joined guild {OTHER}" in caplog.text

    allowed = JoinedGuild(GUILD)
    await bot.on_guild_join(allowed)  # type: ignore[arg-type]
    assert not allowed.left and len(welcomed) == 1


async def test_join_without_allowlist_never_leaves(bot):  # noqa: F811
    g = JoinedGuild(OTHER)
    await bot.on_guild_join(g)  # type: ignore[arg-type]
    assert not g.left


async def test_failed_leave_is_logged(bot, caplog):  # noqa: F811
    restrict(bot, str(GUILD))
    g = JoinedGuild(OTHER, fail=True)
    with caplog.at_level(logging.ERROR, logger="arbiter.allowlist"):
        assert await allowlist.on_guild_join(bot, g)
    assert "could not leave guild" in caplog.text


async def test_startup_warns_about_other_guilds_but_never_leaves(bot, monkeypatch, caplog):  # noqa: F811
    restrict(bot, str(GUILD))
    current = [JoinedGuild(GUILD), JoinedGuild(OTHER), JoinedGuild(7)]
    monkeypatch.setattr(ArbiterBot, "guilds", property(lambda s: current))
    monkeypatch.setattr(bot, "request_sync", lambda why: None)
    with caplog.at_level(logging.INFO, logger="arbiter.allowlist"):
        await bot.on_ready()
        await bot.on_ready()  # a reconnect: logged once
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(infos) == 1 and f"ALLOWED_GUILD_IDS active: {GUILD}" in infos[0].getMessage()
    assert len(warns) == 1 and f"7, {OTHER}" in warns[0].getMessage()
    assert not any(g.left for g in current)


async def test_startup_log_silent_without_allowlist(bot, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(ArbiterBot, "guilds", property(lambda s: [JoinedGuild(OTHER)]))
    with caplog.at_level(logging.INFO, logger="arbiter.allowlist"):
        assert allowlist.log_startup(bot) == []
    assert caplog.records == []
    restrict(bot, str(OTHER))
    assert allowlist.log_startup(bot) == []  # all current guilds allowed: no warning


# ---------------------------------------------------------------- background jobs
async def test_startup_sync_skips_other_guilds(bot, monkeypatch):  # noqa: F811
    await bot.db.watch_channel(CHAN_B, OTHER)  # a watched root in a non-allowed guild
    synced: list[int] = []
    discovered: list[int] = []

    async def sync_channel(cid: int, **kw: Any) -> int:
        synced.append(cid)
        return 0

    async def discover_threads(parent: Any) -> int:
        discovered.append(parent.id)
        return 0

    parents = {CHAN_A: FakeChannel(CHAN_A), CHAN_B: FakeChannel(CHAN_B)}
    monkeypatch.setattr(bot, "sync_channel", sync_channel)
    monkeypatch.setattr(bot, "discover_threads", discover_threads)
    monkeypatch.setattr(bot, "get_channel", parents.get)
    restrict(bot, str(GUILD))
    await bot.startup_sync()
    assert discovered == [CHAN_A] and synced == [CHAN_A]
    restrict(bot, "")  # unchanged without an allowlist: both
    discovered.clear()
    synced.clear()
    await bot.startup_sync()
    assert sorted(discovered) == [CHAN_A, CHAN_B] and sorted(synced) == [CHAN_A, CHAN_B]


async def test_unarchived_thread_of_other_guild_is_not_gap_filled(bot, monkeypatch):  # noqa: F811
    await bot.db.watch_channel(THREAD_A, OTHER, parent_id=CHAN_A, archived=True)
    spawned: list[str] = []

    def spawn(coro: Any, name: str) -> None:
        coro.close()
        spawned.append(name)

    monkeypatch.setattr(bot, "spawn", spawn)
    restrict(bot, str(GUILD))
    await bot.apply_thread_archive_state(THREAD_A, False)
    w = await bot.db.get_watched(THREAD_A)
    assert w is not None and not w.archived  # state still mirrored
    assert spawned == []  # but no REST gap-fill in a non-allowed guild
    restrict(bot, "")
    await bot.apply_thread_archive_state(THREAD_A, True)
    await bot.apply_thread_archive_state(THREAD_A, False)
    assert spawned == [f"unarchive-{THREAD_A}"]


async def test_import_notice_not_posted_in_other_guild(bot, monkeypatch):  # noqa: F811
    ch = FakeChannel(CHAN_B)
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch if cid == CHAN_B else None)
    await bot.db.watch_channel(CHAN_B, OTHER)
    await bot.db.upsert_import_job(
        CHAN_B, OTHER, CHAN_B, stop_before=None, notice_channel_id=CHAN_B
    )
    await bot.db.finish_import(CHAN_B)
    restrict(bot, str(GUILD))
    await bot.announce_pending_imports()
    assert ch.sent == []
    assert CHAN_B in await bot.db.pending_notice_roots()  # kept for later
    restrict(bot, "")
    await bot.announce_pending_imports()
    assert len(ch.sent) == 1


async def test_importer_skips_jobs_of_other_guilds(db):
    await db.watch_channel(CHAN_A, GUILD)
    await db.upsert_import_job(CHAN_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=None)
    fetched: list[int] = []

    async def fetch(cid: int, before: int | None, limit: int) -> list[Any]:
        fetched.append(cid)
        return []

    ing = Ingestor(db, bot_user_id=BOT_ID)
    blocked = HistoryImporter(db, ing, fetch, guild_allowed=lambda gid: gid != GUILD)
    assert await blocked.run_once() == 0 and fetched == []
    assert await db.get_import_job(CHAN_A) is not None  # kept for later
    unchanged = HistoryImporter(db, ing, fetch)
    await unchanged.run_once()
    assert fetched == [CHAN_A]


async def test_button_sweep_skips_other_guilds(bot):  # noqa: F811
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict())
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> who's right?"))
    v = await bot.db.last_verdict(CHAN_A)
    assert v is not None
    await verdict_extras.track_buttons(bot.db, v.id, time.time() - 1)
    restrict(bot, str(OTHER))
    assert await buttons.sweep_once(bot) == 0
    assert await verdict_extras.get_buttons(bot.db, v.id) is not None  # still tracked
