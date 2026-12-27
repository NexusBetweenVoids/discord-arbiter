"""Discord layer with light fakes: on_message gating, clarify + cooldown, follow-ups, defer
timing, /watch permissions + notice placement, gap-fill wiring, re-watch catch-up, threads,
heartbeat, admin CLI."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from arbiter import backup
from arbiter import messages as amsg
from arbiter.bot import ArbiterBot
from arbiter.config import Settings

from .conftest import BOT_ID, CHAN_A, CHAN_B, GUILD, NOW, THREAD_A, msg
from .fakes.llm import FakeLLM

_ids = iter(range(900_000, 999_999))


class Sent:
    def __init__(self, content, log):
        self.id = next(_ids)
        self.content = content
        self.log = log

    async def edit(self, content=None, **kw):
        self.content = content
        self.log.append(("edit", content))


class Typing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class Perms(SimpleNamespace):
    administrator: bool = False
    manage_channels: bool = False
    manage_guild: bool = False
    view_channel: bool = True
    read_message_history: bool = True


class FakeChannel:
    def __init__(self, cid=CHAN_A, *, perms=None, can_send=True):
        self.id = cid
        self.name = f"chan{cid}"
        self.guild = SimpleNamespace(id=GUILD)
        self.sent: list[str] = []
        self._perms = perms or Perms(manage_channels=True)
        self.can_send = can_send

    def typing(self):
        return Typing()

    def permissions_for(self, member):
        return self._perms

    async def send(self, content, **kw):
        import discord

        if not self.can_send:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
        self.sent.append(content)
        return Sent(content, [])


class FakeMessage:
    def __init__(self, content, *, author=2, channel=None, reply_to=None, bot=False):
        self.id = next(_ids)
        self.content = content
        self.channel = channel or FakeChannel()
        self.guild = self.channel.guild
        self.author = SimpleNamespace(
            id=author, bot=bot, name=f"u{author}", display_name=f"User{author}"
        )
        self.reference = SimpleNamespace(message_id=reply_to, resolved=None) if reply_to else None
        self.created_at = datetime.fromtimestamp(NOW, UTC)
        self.edited_at = None
        self.attachments = self.stickers = self.embeds = []
        self.type = SimpleNamespace(value=19 if reply_to else 0)
        self.log: list = []
        self.replies: list[Sent] = []

    async def reply(self, content, **kw):
        assert kw.get("allowed_mentions") is not None
        s = Sent(content, self.log)
        self.log.append(("reply", content))
        self.replies.append(s)
        return s


class FakeInteraction:
    def __init__(self, *, channel=None, perms=None, user_id=2):
        self.timeline: list[str] = []
        self.channel = channel or FakeChannel()
        self.channel_id = self.channel.id
        self.guild = SimpleNamespace(id=GUILD, members=[], get_channel_or_thread=lambda i: None)
        self.guild_id = GUILD
        self.user = SimpleNamespace(id=user_id, name=f"u{user_id}", display_name=f"User{user_id}")
        self.permissions = perms or Perms()
        self.extras: dict = {}
        self.edits: list[str] = []
        self.followups: list[tuple[str, bool]] = []
        tl = self.timeline

        class Resp:
            done = False

            async def defer(_s, ephemeral=False, thinking=False):
                tl.append(f"defer(ephemeral={ephemeral})")
                Resp.done = True

            async def send_message(_s, content, ephemeral=False, **kw):
                tl.append(f"send_message({content!r}, ephemeral={ephemeral})")

            def is_done(_s):
                return Resp.done

        class Followup:
            async def send(_s, content, ephemeral=False, **kw):
                tl.append("followup")
                self.followups.append((content, ephemeral))

        self.response = Resp()
        self.followup = Followup()

    async def edit_original_response(self, content=None, **kw):
        self.timeline.append("edit")
        self.edits.append(content)
        return SimpleNamespace(id=next(_ids))

    async def delete_original_response(self):
        self.timeline.append("delete")


@pytest.fixture
async def bot(db, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "arbiter.sqlite3"))
    b = ArbiterBot(Settings(), db)  # type: ignore[call-arg]
    monkeypatch.setattr(ArbiterBot, "user", property(lambda s: SimpleNamespace(id=BOT_ID)))
    b.ingestor.bot_user_id = BOT_ID
    b.pipeline.arbiter = FakeLLM()
    b.pipeline.selector = FakeLLM()
    await db.watch_channel(CHAN_A, GUILD)
    b.ingestor.synced.add(CHAN_A)
    yield b
    for t in list(b._tasks):
        t.cancel()
    await b.selector_llm.aclose()
    await b.arbiter_llm.aclose()


def verdict(text="⚖️ Kim wins — better argument.", kind="verdict"):
    return json.dumps({"kind": kind, "winner": "Kim", "ids": [1, 2]}) + "\n" + text


async def seed(db):
    now = time.time()  # the bot's pipeline uses the real clock
    await db.insert_messages(
        [
            msg("pineapple is great", author=1, name="Kim", t=now - 60),
            msg("pineapple is a crime", author=2, name="Bob", t=now - 30),
        ]
    )


# ---------------------------------------------------------------- on_message gating
async def test_mention_in_unwatched_channel_gets_hint(bot):
    m = FakeMessage(f"<@{BOT_ID}> who's right?", channel=FakeChannel(CHAN_B))
    await bot.on_message(m)
    assert m.log and "not watching" in m.log[0][1]
    assert bot.pipeline.arbiter.calls == []


async def test_plain_reply_to_bot_does_nothing(bot):
    m = FakeMessage("lol no", reply_to=12345)
    await bot.on_message(m)
    assert m.log == [] and await bot.db.count_messages(CHAN_A) == 1  # stored, not a summon


async def test_summon_status_then_answer_and_verdict_link(bot):
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict())
    m = FakeMessage(f"<@{BOT_ID}> who's right?")
    await bot.on_message(m)
    kinds = [k for k, _ in m.log]
    assert kinds[0] == "reply" and m.log[0][1].startswith("🔍 Reading")
    assert m.log[-1][1].startswith("⚖️ Kim wins")
    v = await bot.db.last_verdict(CHAN_A)
    assert v.bot_message_id == m.replies[0].id
    assert await bot.db.usage_today(GUILD) == 1
    stored = await bot.db.get_message(CHAN_A, m.id)
    assert stored.is_summon  # summon text kept out of future windows


async def test_paused_guild_gives_a_throttled_hint(bot):
    """Open question 18: a mention while paused gets one line (once per member and channel
    per 10 min, like the not-watched hint) and never reaches the AI."""
    await bot.db.set_paused(GUILD, True)
    m = FakeMessage(f"<@{BOT_ID}> hi")
    await bot.on_message(m)
    assert m.log == [("reply", amsg.PAUSED)]
    again = FakeMessage(f"<@{BOT_ID}> hello?")
    await bot.on_message(again)
    assert again.log == []  # throttled
    other = FakeMessage(f"<@{BOT_ID}> hi", author=5)
    await bot.on_message(other)
    assert len(other.log) == 1  # per member
    assert bot.pipeline.arbiter.calls == []


async def test_clarify_reply_is_not_blocked_by_cooldown(bot):
    await seed(bot.db)
    bot.pipeline.arbiter.responses += [
        verdict("🤔 What do you want to know?", kind="clarify"),
        verdict(),
    ]
    first = FakeMessage(f"<@{BOT_ID}>")
    await bot.on_message(first)
    assert first.log[-1][1] == "🤔 What do you want to know?"
    reply = FakeMessage("who's right about pineapple?", reply_to=first.replies[0].id)
    await bot.on_message(reply)  # 0 s later: user cooldown is 20 s
    assert reply.log[-1][1].startswith("⚖️ Kim wins")
    user_payload = bot.pipeline.arbiter.calls[1]["messages"][1]["content"]
    assert '"request": "who\'s right about pineapple?"' in user_payload


async def test_clarify_survives_a_refused_reply(bot):
    await seed(bot.db)
    bot.pipeline.arbiter.responses += [verdict("🤔 Rule on what?", kind="clarify"), verdict()]
    first = FakeMessage(f"<@{BOT_ID}>")
    await bot.on_message(first)
    await bot.db.set_daily_cap(GUILD, 1)  # cap reached: next request refused
    reply = FakeMessage("settle the pizza thing", reply_to=first.replies[0].id)
    await bot.on_message(reply)
    assert "Daily limit" in reply.log[-1][1]
    assert bot.pipeline.clarify.peek(CHAN_A, 2, first.replies[0].id) is not None  # not consumed
    await bot.db.set_daily_cap(GUILD, 5)
    again = FakeMessage("settle the pizza thing", reply_to=first.replies[0].id)
    await bot.on_message(again)
    assert again.log[-1][1].startswith("⚖️ Kim wins")


async def test_follow_up_on_verdict_is_not_blocked_by_cooldown(bot):
    await seed(bot.db)
    bot.pipeline.arbiter.responses += [verdict(), verdict("Because Kim cited sources.", "answer")]
    first = FakeMessage(f"<@{BOT_ID}> who's right?")
    await bot.on_message(first)
    why = FakeMessage(f"<@{BOT_ID}> why?", reply_to=first.replies[0].id)
    await bot.on_message(why)
    assert why.log[-1][1] == "Because Kim cited sources."
    # an unrelated new summon by the same user is still on cooldown
    other = FakeMessage(f"<@{BOT_ID}> and now?")
    await bot.on_message(other)
    assert other.log[-1][1].startswith("⏳ Cooldown:")


async def test_failed_summon_costs_no_quota_and_no_cooldown(bot):
    from arbiter.llm import LLMError

    await seed(bot.db)
    bot.pipeline.arbiter.responses += [LLMError("⚠️ AI provider timed out, try again"), verdict()]
    m = FakeMessage(f"<@{BOT_ID}> who wins?")
    await bot.on_message(m)
    assert m.log[-1][1] == "⚠️ AI provider timed out, try again"
    assert await bot.db.usage_today(GUILD) == 0
    retry = FakeMessage(f"<@{BOT_ID}> who wins?")
    await bot.on_message(retry)
    assert retry.log[-1][1].startswith("⚖️ Kim wins")


# ---------------------------------------------------------------- slash commands
def cmd(bot, *path):
    c = bot.tree.get_command(path[0])
    for p in path[1:]:
        c = c.get_command(p)
    return c


async def test_ai_commands_defer_before_anything_else(bot):
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict("📝 gist", "answer"))
    seen = []
    orig = bot.ingestor.channel_is_recorded

    async def spy(ch):
        seen.append(list(it.timeline))
        return await orig(ch)

    bot.ingestor.channel_is_recorded = spy
    it = FakeInteraction()
    await cmd(bot, "tldr").callback(it, topic=None)
    assert it.timeline[0] == "defer(ephemeral=False)"
    assert seen[0] == ["defer(ephemeral=False)"]  # deferred before the first DB lookup
    assert it.edits[-1] == "📝 gist"


async def test_refusal_after_public_defer_is_private(bot):
    it = FakeInteraction(channel=FakeChannel(CHAN_B))  # not watched
    await cmd(bot, "ask").callback(it, question="who?")
    assert it.timeline[:3] == ["defer(ephemeral=False)", "delete", "followup"]
    assert it.followups[0][1] is True and "not watching" in it.followups[0][0]


async def test_appeal_right_after_verdict_is_not_on_cooldown(bot):
    await seed(bot.db)
    bot.pipeline.arbiter.responses += [verdict(), verdict("⚖️ Kim wins again")]
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> who's right?", author=2))
    it = FakeInteraction(user_id=2)
    await cmd(bot, "appeal").callback(it, argument="pineapple is soggy")
    assert (
        it.edits[-1]
        == "⚖️ **User2** appeals:\n> pineapple is soggy\n\n⚖️ Final ruling: Kim wins again"
    )


async def test_status_defers_first(bot):
    it = FakeInteraction(perms=Perms(manage_guild=True))
    await cmd(bot, "arbiter", "status").callback(it)
    assert it.timeline[0] == "defer(ephemeral=True)" and "Arbiter costs" in it.edits[-1]


async def test_watch_checks_permissions_in_target_channel(bot):
    target = FakeChannel(CHAN_B, perms=Perms())  # no Manage Channels *there*
    it = FakeInteraction(perms=Perms(manage_channels=True))  # ...but has it where invoked
    await cmd(bot, "watch").callback(it, channel=target)
    assert "need Manage Channels" in it.edits[-1]
    assert not await bot.db.is_watched(CHAN_B) and target.sent == []


async def test_watch_posts_notice_in_target_channel(bot):
    target = FakeChannel(CHAN_B)
    here = FakeChannel(CHAN_A)
    it = FakeInteraction(channel=here)
    await cmd(bot, "watch").callback(it, channel=target)
    assert target.sent and "logging this channel" in target.sent[0]
    assert here.sent == []
    assert await bot.db.is_watched(CHAN_B)
    await asyncio.gather(*list(bot._tasks), return_exceptions=True)
    job = await bot.db.get_import_job(CHAN_B)
    assert job is not None and job.notice_channel_id == CHAN_B


async def test_watch_refused_when_notice_cannot_be_posted(bot):
    target = FakeChannel(CHAN_B, can_send=False)
    it = FakeInteraction()
    await cmd(bot, "watch").callback(it, channel=target)
    assert "can't post" in it.edits[-1] and not await bot.db.is_watched(CHAN_B)


async def test_unwatch_checks_target_permissions(bot):
    it = FakeInteraction()
    await cmd(bot, "unwatch").callback(it, channel=FakeChannel(CHAN_A, perms=Perms()))
    assert await bot.db.is_watched(CHAN_A)
    await cmd(bot, "unwatch").callback(it, channel=FakeChannel(CHAN_A))
    assert not await bot.db.is_watched(CHAN_A) and CHAN_A not in bot.ingestor.synced


# ---------------------------------------------------------------- gap-fill wiring
def _msg(i, cid):
    m = FakeMessage(f"missed {i}", author=3, channel=FakeChannel(cid))
    m.id = i
    return m


async def test_startup_sync_gap_fills_from_high_water(bot):
    await bot.db.insert_message(msg("old", id=100, author=1))
    await bot.db.advance_high_water(CHAN_A, 100)
    bot.ingestor.synced.clear()
    await bot.ingestor.on_message(_msg(500, CHAN_A))  # live message before gap-fill
    calls: list = []

    async def fetch_after(cid, after):
        calls.append((cid, after))
        for i in (200, 300, 500):
            yield _msg(i, cid)

    bot._fetch_after = fetch_after
    await bot.startup_sync()
    assert calls == [(CHAN_A, 100)]
    assert await bot.db.count_messages(CHAN_A) == 4
    assert CHAN_A in bot.ingestor.synced and await bot.db.get_high_water(CHAN_A) == 500


async def test_rewatch_catches_up_from_newest_stored(bot):
    await bot.db.insert_message(msg("before unwatch", id=100, author=1))
    await bot.db.advance_high_water(CHAN_A, 100)
    await bot.db.unwatch_channel(CHAN_A)
    calls: list = []

    async def fetch_after(cid, after):
        calls.append((cid, after))
        yield _msg(250, cid)

    bot._fetch_after = fetch_after
    assert await bot.watch(FakeChannel(CHAN_A), 1, notice_channel_id=CHAN_A)
    await asyncio.gather(*list(bot._tasks), return_exceptions=True)
    assert calls == [(CHAN_A, 100)]
    assert await bot.db.get_message(CHAN_A, 250) is not None


async def test_raw_thread_update_unarchives(bot):
    await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A, archived=True)
    bot._fetch_after = lambda cid, after: _empty()
    payload = SimpleNamespace(
        thread_id=THREAD_A, data={"thread_metadata": {"archived": False}}, thread=None
    )
    await bot.on_raw_thread_update(payload)
    assert not (await bot.db.get_watched(THREAD_A)).archived


async def _empty():
    return
    yield


async def test_discover_threads_created_while_offline(bot):
    new_thread = SimpleNamespace(
        id=THREAD_A, parent_id=CHAN_A, archived=False, name="t", guild=SimpleNamespace(id=GUILD)
    )
    parent = SimpleNamespace(id=CHAN_A, threads=[new_thread])
    assert await bot.discover_threads(parent) == 1
    assert await bot.db.is_watched(THREAD_A)
    assert (await bot.db.get_import_job(THREAD_A)).root_id == CHAN_A
    assert await bot.discover_threads(parent) == 0


# ---------------------------------------------------------------- misc
def test_heartbeat_requires_open_websocket(bot):
    assert not bot.gateway_healthy()  # not connected


async def test_background_task_errors_are_logged(bot, caplog):
    async def boom():
        raise RuntimeError("kaput")

    t = bot.spawn(boom(), "boom")
    await asyncio.gather(t, return_exceptions=True)
    await asyncio.sleep(0)
    assert "background task boom failed" in caplog.text and t not in bot._tasks


def test_admin_purge_channel(tmp_path):
    from arbiter import admin
    from arbiter.db import Database

    path = str(tmp_path / "a.sqlite3")

    async def prep():
        d = await Database.open(path)
        await d.watch_channel(CHAN_A, GUILD)
        await d.insert_messages([msg("x", id=1), msg("y", id=2, channel=CHAN_B)])
        await d.close()

    asyncio.run(prep())
    assert admin.main(["--db", path, "purge-channel", str(CHAN_A)]) == 2  # needs --yes
    assert admin.main(["--db", path, "purge-channel", str(CHAN_A), "--yes"]) == 0
    assert admin.main(["--db", path, "set-cap", str(GUILD), "500"]) == 0

    async def check():
        d = await Database.open(path)
        out = (
            await d.count_messages(CHAN_A),
            await d.count_messages(CHAN_B),
            await d.get_guild_settings(GUILD),
        )
        await d.close()
        return out

    assert asyncio.run(check()) == (0, 1, (False, 500))


# ---------------------------------------------------------------- deleted / inaccessible threads
async def test_raw_thread_delete_unwatches_but_keeps_messages(bot):
    await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    await bot.db.insert_message(msg("in thread", id=77, channel=THREAD_A))
    await bot.on_raw_thread_delete(SimpleNamespace(thread_id=THREAD_A, parent_id=CHAN_A))
    w = await bot.db.get_watched(THREAD_A)
    assert w.gone == "deleted" and not w.active
    assert THREAD_A not in [x.channel_id for x in await bot.db.list_watched()]
    assert await bot.db.get_message(THREAD_A, 77) is not None  # retention: kept
    await bot.on_raw_thread_delete(SimpleNamespace(thread_id=12345, parent_id=CHAN_A))  # unknown


def _raising(exc):
    async def fetch_after(cid, after):
        raise exc
        yield  # pragma: no cover

    return fetch_after


async def test_gap_fill_404_marks_thread_deleted(bot, caplog):
    from arbiter.ingest import ChannelGoneError

    await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    await bot.db.advance_high_water(THREAD_A, 1)
    bot._fetch_after = _raising(ChannelGoneError(str(THREAD_A)))
    await bot.startup_sync()
    assert (await bot.db.get_watched(THREAD_A)).gone == "deleted"
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    caplog.clear()
    await bot.startup_sync()  # next restart: not even tried
    assert not caplog.records or all("No access" not in r.getMessage() for r in caplog.records)


async def test_gap_fill_403_warns_once_then_retried_on_watch(bot, caplog):
    await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    await bot.db.advance_high_water(THREAD_A, 1)
    calls: list = []

    async def forbidden(cid, after):
        calls.append(cid)
        if cid == THREAD_A:
            raise PermissionError(str(cid))
        return
        yield  # pragma: no cover

    bot._fetch_after = forbidden
    await bot.startup_sync()
    await bot.startup_sync()  # second restart: skipped silently
    warns = [r for r in caplog.records if "No access" in r.getMessage()]
    assert len(warns) == 1 and calls.count(THREAD_A) == 1
    w = await bot.db.get_watched(THREAD_A)
    assert w.gone == "inaccessible" and w.active
    # /watch on the parent (already watched) retries the thread
    assert not await bot.watch(FakeChannel(CHAN_A), 1, notice_channel_id=CHAN_A)
    await asyncio.gather(*list(bot._tasks), return_exceptions=True)
    assert calls.count(THREAD_A) == 2


async def test_rewatching_a_thread_clears_gone(bot):
    await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    await bot.db.mark_gone(THREAD_A, "inaccessible")
    await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    assert (await bot.db.get_watched(THREAD_A)).gone is None


async def test_resolve_channel_maps_404_and_403(bot, monkeypatch):
    import discord

    from arbiter.ingest import ChannelGoneError

    def raiser(cls, status):
        async def fetch(cid):
            raise cls(SimpleNamespace(status=status, reason="x"), {"code": 0, "message": "x"})

        return fetch

    monkeypatch.setattr(bot, "get_channel", lambda cid: None)
    monkeypatch.setattr(bot, "fetch_channel", raiser(discord.NotFound, 404))
    with pytest.raises(ChannelGoneError):
        await bot._resolve_channel(THREAD_A)
    monkeypatch.setattr(bot, "fetch_channel", raiser(discord.Forbidden, 403))
    with pytest.raises(PermissionError) as e:
        await bot._resolve_channel(THREAD_A)
    assert not isinstance(e.value, ChannelGoneError)


# ---------------------------------------------------------------- backups
async def test_backup_now_warns_when_stale(bot, monkeypatch, caplog):
    monkeypatch.setattr(backup, "integrity_check", lambda p: "broken")
    r = await bot.backup_now()
    assert not r.ok
    assert "No successful backup in the last 36 h" in caplog.text
