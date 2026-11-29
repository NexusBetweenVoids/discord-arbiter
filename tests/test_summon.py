"""Reply-summon rules (SPEC §3.2) and the clarify exception (§4.5)."""

from __future__ import annotations

from arbiter.pipeline import ClarifyRegistry
from arbiter.summon import decide_summon

from .conftest import BOT_ID, CHAN_A, CHAN_B, Clock

BOT_MSG = 5555


def d(
    content,
    *,
    author=1,
    reply_to=None,
    reply_author=None,
    clarify=None,
    bot=False,
    chan=CHAN_A,
    roles=(),
):
    return decide_summon(
        content=content,
        author_id=author,
        author_is_bot=bot,
        channel_id=chan,
        bot_user_id=BOT_ID,
        bot_role_ids=roles,
        reply_to_id=reply_to,
        reply_to_author_id=reply_author,
        clarify=clarify,
    )


def test_explicit_mention_summons():
    r = d(f"<@{BOT_ID}> who won?")
    assert r.summon and r.text == "who won?"
    assert d("<@&77> who won?", roles=[77]).summon


def test_bare_mention_has_empty_text():
    r = d(f"<@{BOT_ID}>")
    assert r.summon and r.text == ""


def test_plain_reply_to_bot_is_not_a_summon():
    # Discord's automatic reply-mention puts the bot in message.mentions, but the text has none.
    assert not d("lol no", reply_to=BOT_MSG, reply_author=BOT_ID).summon


def test_reply_to_bot_with_explicit_mention_summons():
    r = d(f"<@{BOT_ID}> explain", reply_to=BOT_MSG, reply_author=BOT_ID)
    assert r.summon and r.reply_to_bot


def test_bots_never_summon():
    assert not d(f"<@{BOT_ID}> hi", bot=True).summon
    assert not d(f"<@{BOT_ID}> hi", author=BOT_ID).summon


def test_name_without_mention_is_not_summon():
    assert not d("@Arbiter who won").summon
    assert not d("Arbiter who won").summon


def test_clarify_reply_without_mention_within_5_minutes():
    clock = Clock()
    reg = ClarifyRegistry(clock)
    reg.register(CHAN_A, 1, BOT_MSG, "who's right")
    # someone else replying doesn't count
    assert not d(
        "the pizza thing", author=2, reply_to=BOT_MSG, reply_author=BOT_ID, clarify=reg
    ).summon
    # other channel doesn't count
    assert not d("x", chan=CHAN_B, reply_to=BOT_MSG, reply_author=BOT_ID, clarify=reg).summon
    r = d("the pizza thing", reply_to=BOT_MSG, reply_author=BOT_ID, clarify=reg)
    assert r.summon and r.clarify is not None
    assert r.text == "who's right — clarification: the pizza thing"
    # detection only peeks; the bot consumes after the gates pass
    assert reg.peek(CHAN_A, 1, BOT_MSG) is not None
    reg.consume(CHAN_A, 1, BOT_MSG)
    assert not d("again", reply_to=BOT_MSG, reply_author=BOT_ID, clarify=reg).summon


def test_clarify_reply_expires():
    clock = Clock()
    reg = ClarifyRegistry(clock)
    reg.register(CHAN_A, 1, BOT_MSG, "")
    clock.advance(301)
    assert not d("pizza", reply_to=BOT_MSG, reply_author=BOT_ID, clarify=reg).summon


def test_clarify_reply_when_reference_unresolved():
    reg = ClarifyRegistry(Clock())
    reg.register(CHAN_A, 1, BOT_MSG, "")
    r = d("pizza", reply_to=BOT_MSG, reply_author=None, clarify=reg)
    assert r.summon and r.text == "pizza"
