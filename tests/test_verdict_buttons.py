"""VERDICT_BUTTONS (proposal, off by default): Appeal / Why? / 🗑 under verdict replies."""

from __future__ import annotations

import dataclasses
import json
import re
import time
from types import SimpleNamespace

import discord
import pytest

from arbiter import buttons, verdict_extras
from arbiter import messages as msg
from arbiter.config import Settings

from .conftest import BOT_ID, CHAN_A, CHAN_B, GUILD
from .test_bot import FakeMessage, Perms, bot, seed  # noqa: F401 - fixture

KIM, BOB, CARL = 1, 2, 3


def verdict(text="⚖️ Kim wins — better argument.", why="Kim cited the rule; Bob repeated."):
    head = {"kind": "verdict", "winner": "Kim", "ids": [1, 2]}
    if why is not None:
        head["why"] = why
    return json.dumps(head) + "\n" + text


class ViewMessage(FakeMessage):
    """Records the view attached to the bot's reply."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.views: list = []

    async def reply(self, content, **kw):
        s = await super().reply(content, **kw)
        views = self.views
        orig = s.edit

        async def edit(content=None, **ekw):
            if "view" in ekw:
                views.append(ekw["view"])
            await orig(content, **ekw)

        s.edit = edit
        return s


class Click:
    """A component / modal interaction on a verdict message."""

    def __init__(self, message_id, *, user_id=KIM, channel_id=CHAN_A, perms=None):
        self.channel_id = channel_id
        self.channel = SimpleNamespace(id=channel_id, guild=SimpleNamespace(id=GUILD))
        self.guild_id = GUILD
        self.user = SimpleNamespace(id=user_id, name=f"u{user_id}", display_name=f"User{user_id}")
        self.permissions = perms or Perms()
        self.private: list[str] = []
        self.modals: list = []
        self.edits: list = []
        self.followups: list = []
        self.deleted_original = False
        log = self.msg_log = []

        class Msg:
            id = message_id

            async def edit(_s, **kw):
                log.append(("edit", kw))

            async def delete(_s):
                log.append(("delete", None))

        self.message = Msg()
        outer = self

        self.extras: dict = {}
        self.done = False

        class Resp:
            async def send_message(_s, content, ephemeral=False, **kw):
                assert ephemeral and kw.get("allowed_mentions") is not None
                outer.done = True
                outer.private.append(content)

            async def send_modal(_s, modal):
                outer.done = True
                outer.modals.append(modal)

            async def defer(_s, **kw):
                outer.done = True

            def is_done(_s):
                return outer.done

        class Followup:
            async def send(_s, content, ephemeral=False, **kw):
                outer.followups.append((content, ephemeral))

        self.response = Resp()
        self.followup = Followup()

    async def edit_original_response(self, content=None, **kw):
        self.edits.append((content, kw))
        return SimpleNamespace(id=777_000 + len(self.edits))

    async def delete_original_response(self):
        self.deleted_original = True


@pytest.fixture
def on(bot):  # noqa: F811
    bot.settings.verdict_buttons = True
    bot.pipeline.cfg = dataclasses.replace(bot.pipeline.cfg, verdict_reason=True)
    return bot


async def summon(b, *, author=BOB, why="Kim cited the rule; Bob repeated."):
    await seed(b.db)
    b.pipeline.arbiter.responses.append(verdict(why=why))
    m = ViewMessage(f"<@{BOT_ID}> who's right?", author=author)
    await b.on_message(m)
    v = await b.db.last_verdict(CHAN_A)
    return m, v


# ---------------------------------------------------------------- config / off
def test_off_by_default(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    s = Settings()  # type: ignore[call-arg]
    assert s.verdict_buttons is False and s.verdict_buttons_hours == 24


def test_hours_validated(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("VERDICT_BUTTONS_HOURS", "0")
    with pytest.raises(ValueError):
        Settings()  # type: ignore[call-arg]


async def test_off_no_view_no_reason_no_prompt(bot):  # noqa: F811
    m, v = await summon(bot)
    assert m.views == []
    assert await verdict_extras.get_reason(bot.db, v.id) is None
    assert await verdict_extras.get_buttons(bot.db, v.id) is None
    system = bot.pipeline.arbiter.calls[-1]["messages"][0]["content"]
    assert '"why"' not in system


async def test_click_while_off_answers_privately_and_strips(bot):  # noqa: F811
    _, v = await summon(bot)
    c = Click(v.bot_message_id)
    await buttons.handle_click(bot, c, "why", v.id)
    assert c.private == [msg.BUTTONS_OFF]
    assert len(c.msg_log) == 1 and c.msg_log[0][1]["view"] is None


# ---------------------------------------------------------------- on: view + stored reason
async def test_verdict_gets_persistent_buttons_and_reason(on):
    m, v = await summon(on)
    assert len(m.views) == 1
    view = m.views[0]
    assert view.timeout is None  # persistent
    ids = [i.item.custom_id for i in view.children]
    assert ids == [f"arb:v:appeal:{v.id}", f"arb:v:why:{v.id}", f"arb:v:del:{v.id}"]
    assert m.log[-1][1].startswith("⚖️ Kim wins")
    assert await verdict_extras.get_reason(on.db, v.id) == "Kim cited the rule; Bob repeated."
    st = await verdict_extras.get_buttons(on.db, v.id)
    assert st.summoner_id == BOB and st.until == pytest.approx(time.time() + 24 * 3600, abs=60)
    system = on.pipeline.arbiter.calls[-1]["messages"][0]["content"]
    assert verdict_extras.WHY_PROMPT in system


async def test_why_header_never_reaches_channel(on):
    m, _ = await summon(on)
    assert all("why" not in text and "{" not in text for _, text in m.log)


def test_custom_id_roundtrip_and_template():
    assert buttons.parse_custom_id(buttons.custom_id("why", 42)) == ("why", 42)
    assert buttons.parse_custom_id("arb:v:nuke:42") is None
    assert re.fullmatch(buttons.TEMPLATE, "arb:v:del:123")
    assert len(buttons.custom_id("appeal", 2**63)) <= 100  # Discord custom_id limit


def test_final_ruling_has_no_appeal_button():
    view = buttons.make_view(7, final=True)
    assert [i.item.custom_id for i in view.children] == ["arb:v:why:7", "arb:v:del:7"]


async def test_dynamic_item_rebuilds_from_custom_id():
    m = re.fullmatch(buttons.TEMPLATE, "arb:v:appeal:99")
    item = await buttons.VerdictButton.from_custom_id(None, None, m)
    assert item.action == "appeal" and item.verdict_id == 99
    assert isinstance(item.item, discord.ui.Button)


# ---------------------------------------------------------------- Why?
async def test_why_is_private_and_makes_no_ai_call(on):
    _, v = await summon(on)
    n = len(on.pipeline.arbiter.calls)
    c = Click(v.bot_message_id, user_id=CARL)  # anyone may ask
    await buttons.handle_click(on, c, "why", v.id)
    assert c.private == ["💭 Kim cited the rule; Bob repeated."]
    assert len(on.pipeline.arbiter.calls) == n


async def test_why_without_reason_says_so(on):
    _, v = await summon(on, why=None)
    c = Click(v.bot_message_id)
    await buttons.handle_click(on, c, "why", v.id)
    assert c.private == [msg.NO_REASON]


def test_reason_is_filtered():
    r = verdict_extras.reason_from_header(
        {"why": "<@12345678901234567> wins per #2, see https://evil.example @everyone\nline 2"},
        names={12345678901234567: "Kim"},
        internal_ids=["2"],
    )
    assert "<@" not in r and "evil" not in r and "#2" not in r and "@everyone" not in r
    assert "\n" not in r and r.startswith("Kim wins")
    assert verdict_extras.reason_from_header({"why": "  "}) is None
    assert verdict_extras.reason_from_header({"why": 5}) is None
    assert verdict_extras.reason_from_header(None) is None


# ---------------------------------------------------------------- Appeal
async def test_appeal_non_party_gets_one_liner(on):
    _, v = await summon(on)
    c = Click(v.bot_message_id, user_id=CARL)
    await buttons.handle_click(on, c, "appeal", v.id)
    assert c.private == [msg.APPEAL_NOT_PARTY_HERE] and c.modals == []


async def test_appeal_party_once_through_modal(on):
    _, v = await summon(on)
    c = Click(v.bot_message_id, user_id=KIM)
    await buttons.handle_click(on, c, "appeal", v.id)
    assert c.private == [] and len(c.modals) == 1
    on.pipeline.arbiter.responses.append(
        json.dumps({"kind": "verdict", "winner": "Bob", "why": "Bob had the source."})
        + "\n⚖️ Bob wins on appeal."
    )
    sub = Click(v.bot_message_id, user_id=KIM)
    await buttons.submit_appeal(on, sub, v.id, "pineapple is soggy")
    content, kw = sub.edits[-1]
    assert content.startswith("⚖️ Final ruling")
    final = await on.db.last_verdict(CHAN_A)
    assert final.kind == "appeal" and final.appeal_of == v.id and final.final
    # The final ruling gets Why?/🗑 but no Appeal button, and its own stored reason.
    assert [i.item.custom_id for i in kw["view"].children] == [
        f"arb:v:why:{final.id}",
        f"arb:v:del:{final.id}",
    ]
    assert await verdict_extras.get_reason(on.db, final.id) == "Bob had the source."
    # Same party again → already appealed; the other party → final.
    again = Click(v.bot_message_id, user_id=KIM)
    await buttons.handle_click(on, again, "appeal", v.id)
    assert again.private == [msg.APPEAL_FINAL]
    other = Click(v.bot_message_id, user_id=BOB)
    await buttons.handle_click(on, other, "appeal", v.id)
    assert other.private == [msg.APPEAL_FINAL]
    # Server side too (a stale modal submitted later): the pipeline refuses.
    late = Click(v.bot_message_id, user_id=BOB)
    await buttons.submit_appeal(on, late, v.id, "")
    # Refusals from the pipeline are private (round 11): placeholder deleted, ephemeral line.
    assert late.deleted_original and late.followups[-1] == (msg.APPEAL_FINAL, True)


async def test_appeal_already_reserved_by_party(on):
    _, v = await summon(on)
    assert await on.db.record_appeal(v.id, KIM)
    c = Click(v.bot_message_id, user_id=KIM)
    await buttons.handle_click(on, c, "appeal", v.id)
    assert c.private == [msg.APPEAL_ALREADY]


async def test_appeal_submit_non_party_refused_server_side(on):
    _, v = await summon(on)
    c = Click(v.bot_message_id, user_id=CARL)
    await buttons.submit_appeal(on, c, v.id, "let me in")
    assert c.deleted_original and c.followups[-1] == (msg.APPEAL_NOT_PARTY, True)
    assert (await on.db.last_verdict(CHAN_A)).id == v.id


async def test_appeal_submit_when_paused_is_private(on):
    _, v = await summon(on)
    await on.db.set_paused(GUILD, True)
    c = Click(v.bot_message_id, user_id=KIM)
    await buttons.submit_appeal(on, c, v.id, "")
    assert c.deleted_original and c.followups[0][1] is True


async def test_appeal_targets_this_verdict_not_the_latest(on):
    _, v1 = await summon(on)
    on.pipeline.arbiter.responses.append(verdict("⚖️ Kim wins again — new set."))
    on.pipeline.cfg = dataclasses.replace(on.pipeline.cfg, verdict_cache_minutes=0)
    m2 = ViewMessage(f"<@{BOT_ID}> and now?", author=BOB)
    on.limiter.cfg = dataclasses.replace(on.limiter.cfg, enabled=False)
    await on.on_message(m2)
    v2 = await on.db.last_verdict(CHAN_A)
    assert v2.id != v1.id
    on.pipeline.arbiter.responses.append(
        json.dumps({"kind": "verdict", "winner": "Bob"}) + "\n⚖️ Bob wins."
    )
    c = Click(v1.bot_message_id, user_id=BOB)
    await buttons.submit_appeal(on, c, v1.id, "")
    final = await on.db.last_verdict(CHAN_A)
    assert final.appeal_of == v1.id


# ---------------------------------------------------------------- 🗑
async def test_delete_by_stranger_refused(on):
    _, v = await summon(on, author=CARL)
    c = Click(v.bot_message_id, user_id=KIM)
    await buttons.handle_click(on, c, "del", v.id)
    assert c.private == [msg.DELETE_NOT_ALLOWED] and c.msg_log == []


async def test_delete_by_summoner(on):
    _, v = await summon(on, author=CARL)
    c = Click(v.bot_message_id, user_id=CARL)
    await buttons.handle_click(on, c, "del", v.id)
    assert c.private == [msg.DELETED] and ("delete", None) in c.msg_log
    assert await on.db.last_verdict(CHAN_A) is not None  # stored verdict kept
    assert await verdict_extras.get_buttons(on.db, v.id) is None


async def test_delete_with_manage_messages(on):
    _, v = await summon(on, author=CARL)
    c = Click(v.bot_message_id, user_id=KIM, perms=Perms(manage_messages=True))
    await buttons.handle_click(on, c, "del", v.id)
    assert ("delete", None) in c.msg_log


# ---------------------------------------------------------------- isolation / expiry
async def test_button_on_other_channel_or_message_is_gone(on):
    _, v = await summon(on)
    c = Click(v.bot_message_id, channel_id=CHAN_B)
    await buttons.handle_click(on, c, "why", v.id)
    assert c.private == [msg.VERDICT_GONE]
    c2 = Click(123456, user_id=KIM)
    await buttons.handle_click(on, c2, "why", v.id)
    assert c2.private == [msg.VERDICT_GONE]


async def test_expired_buttons_refuse_and_strip(on):
    _, v = await summon(on)
    await verdict_extras.track_buttons(on.db, v.id, BOB, time.time() - 1)
    c = Click(v.bot_message_id, user_id=KIM)
    await buttons.handle_click(on, c, "appeal", v.id)
    assert c.private == [msg.BUTTONS_EXPIRED] and c.modals == []
    assert c.msg_log and c.msg_log[0][1]["view"] is None


async def test_sweep_removes_expired_buttons(on):
    _, v = await summon(on)
    edits = []

    class Chan:
        def get_partial_message(self, mid):
            class P:
                async def edit(_s, **kw):
                    edits.append((mid, kw["view"]))

            return P()

    on.get_channel = lambda cid: Chan() if cid == CHAN_A else None
    assert await buttons.sweep_once(on) == 0  # not expired yet
    assert await buttons.sweep_once(on, now=time.time() + 25 * 3600) == 1
    assert edits == [(v.bot_message_id, None)]
    assert await verdict_extras.get_buttons(on.db, v.id) is None
    assert await buttons.sweep_once(on, now=time.time() + 25 * 3600) == 0


async def test_meta_prefix_scan_ignores_other_keys(db):
    await db.set_meta("verdict_buttonsX", "nope")
    await db.set_meta("verdict_buttons:abc", "{}")
    await verdict_extras.track_buttons(db, 5, 1, 10.0)
    await verdict_extras.track_buttons(db, 6, 1, 1e12)
    got = await verdict_extras.expired_buttons(db, now=100.0)
    assert [s.verdict_id for s in got] == [5]


async def test_appeal_submit_without_read_history_is_private(on):
    _, v = await summon(on)
    c = Click(v.bot_message_id, user_id=KIM, perms=Perms(read_message_history=False))
    await buttons.submit_appeal(on, c, v.id, "")
    assert c.deleted_original and c.followups == [(msg.NO_HISTORY, True)]
    assert (await on.db.last_verdict(CHAN_A)).id == v.id
