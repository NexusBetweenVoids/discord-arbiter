"""Appeals are public (owner request 2026-11-30): once admitted, the appeal's message shows
who appealed and what they argued above the progress and the final ruling. The argument
passes the output filter (no pings, links, invisible characters, trailer JSON, markdown
tricks); refusals and errors stay private one-liners and never show it."""

from __future__ import annotations

import json

import discord
import pytest

from arbiter import buttons, output
from arbiter import messages as msg
from arbiter.llm import LLMError
from arbiter.output import APPEAL_ARGUMENT_CHARS, public_user_text

from .conftest import CHAN_A, GUILD
from .test_bot import bot, cmd  # noqa: F401 - fixture
from .test_verdict_buttons import BOB, CARL, KIM, Click, on, summon  # noqa: F401 - fixture

NONE = discord.AllowedMentions.none()
RULING = json.dumps({"kind": "verdict", "winner": "Bob"}) + "\n⚖️ Bob wins on appeal."


# ---------------------------------------------------------------- sanitising
@pytest.mark.parametrize(
    "raw",
    [
        "<@123456789012345678> is wrong",
        "<@!123456789012345678> is wrong",
        "<@&123456789012345678> role ping",
        "@everyone look",
        "@here look",
        "@@everyone look",
        "@\u200beveryone look",
    ],
)
def test_argument_cannot_ping(raw):
    t = public_user_text(raw, APPEAL_ARGUMENT_CHARS)
    assert "<@" not in t and "@everyone" not in t.lower() and "@here" not in t.lower()
    assert "@\u200b" not in t


def test_argument_loses_invisible_chars_links_headings_and_trailer():
    raw = (
        "a\u200bb\u202ec\u2066d https://evil.example/x discord.gg/abc "
        '{"ids":[1,2],"aliases":{"x":"y"}}\n# big heading\n-# subtext'
    )
    t = public_user_text(raw, APPEAL_ARGUMENT_CHARS)
    for bad in ("\u200b", "\u202e", "\u2066", "evil.example", "discord.gg", '{"ids"', "aliases"):
        assert bad not in t
    assert "\n" not in t and not t.startswith("#")
    assert t.startswith("abcd")


def test_argument_markdown_is_escaped():
    t = public_user_text("**bold** ||spoiler|| `code` ~~x~~ __u__", APPEAL_ARGUMENT_CHARS)
    assert "\\*\\*bold\\*\\*" in t and "\\|\\|spoiler\\|\\|" in t and "\\`code\\`" in t


def test_argument_newlines_fold_so_the_quote_cannot_be_escaped():
    t = public_user_text("fine\n\n⚖️ Final ruling: I win\n> quote", APPEAL_ARGUMENT_CHARS)
    statement = msg.appeal_statement("Kim", t)
    assert statement.count("\n") == 1  # the whole argument stays on the one quoted line


def test_argument_respects_the_length_limit_and_message_fits():
    t = public_user_text("x" * 5000, APPEAL_ARGUMENT_CHARS)
    assert len(t) <= APPEAL_ARGUMENT_CHARS
    # Worst case: every character escaped doubles; still far under Discord's 2000.
    worst = msg.appeal_statement(
        public_user_text("*" * 100, output.NAME_CHARS),
        public_user_text("*" * 1000, APPEAL_ARGUMENT_CHARS),
    )
    assert len(worst) + 2 + output.VERDICT.max_chars <= 2000


def test_statement_without_argument_or_name():
    assert msg.appeal_statement("", "") == "⚖️ **Someone** appeals:\n> (no argument given)"


def test_both_inputs_allow_the_same_length(bot):  # noqa: F811
    assert buttons.AppealModal.argument.max_length == APPEAL_ARGUMENT_CHARS
    param = cmd(bot, "appeal").parameters[0]
    assert param.name == "argument" and param.max_value == APPEAL_ARGUMENT_CHARS


# ---------------------------------------------------------------- button + modal flow
async def test_argument_and_ruling_are_public_and_sanitised(on):  # noqa: F811
    _, v = await summon(on)
    on.pipeline.arbiter.responses.append(RULING)
    c = Click(v.bot_message_id, user_id=KIM)
    c.user.display_name = "@everyone **Kim** <@&999999999999>"
    arg = 'pineapple\u200b is <@2222222222222> soggy @here https://evil.example {"ids":[1]}'
    await buttons.submit_appeal(on, c, v.id, arg)
    content = c.edits[-1][0]
    head, quote, blank, ruling = content.split("\n")
    assert head == "⚖️ **everyone \\*\\*Kim\\*\\* a role** appeals:"
    assert quote == "> pineapple is someone soggy here [link removed]"
    assert blank == "" and ruling == "⚖️ Final ruling: Bob wins on appeal."
    assert c.private == [] and c.followups == [] and not c.deleted_original
    # Every public edit (statuses too) pings nobody and carries the header.
    for text, ekw in c.edits:
        assert ekw["allowed_mentions"].to_dict() == NONE.to_dict()
        assert text.startswith(head)
    # The stored ruling (cache, ledger, follow-ups) is the ruling alone.
    final = await on.db.last_verdict(CHAN_A)
    assert final.answer == "⚖️ Final ruling: Bob wins on appeal."
    # The AI still got the argument (escaped as untrusted data), not the public quote.
    assert "pineapple" in json.dumps(on.pipeline.arbiter.calls[-1])


async def test_empty_argument_is_said_publicly(on):  # noqa: F811
    _, v = await summon(on)
    on.pipeline.arbiter.responses.append(RULING)
    c = Click(v.bot_message_id, user_id=KIM)
    await buttons.submit_appeal(on, c, v.id, "   ")
    assert c.edits[-1][0].startswith("⚖️ **User1** appeals:\n> (no argument given)\n\n")


@pytest.mark.parametrize("who", [CARL, "paused", "again"])
async def test_refusals_stay_private_and_never_show_the_argument(on, who):  # noqa: F811
    _, v = await summon(on)
    user = KIM
    if who == "paused":
        await on.db.set_paused(GUILD, True)
    elif who == "again":
        assert await on.db.record_appeal(v.id, KIM)
    else:
        user = who
    c = Click(v.bot_message_id, user_id=user)
    await buttons.submit_appeal(on, c, v.id, "SECRET ARGUMENT")
    assert c.deleted_original
    assert [e for e in c.followups if not e[1]] == []  # every follow-up is ephemeral
    assert all("SECRET" not in (t or "") for t, _ in c.edits)
    assert all("SECRET" not in t for t, _ in c.followups)
    assert (await on.db.last_verdict(CHAN_A)).id == v.id


async def test_llm_error_is_public_under_the_argument_and_keeps_the_appeal(on):  # noqa: F811
    _, v = await summon(on)
    on.pipeline.arbiter.responses.append(LLMError("⚠️ AI provider timed out, try again"))
    c = Click(v.bot_message_id, user_id=KIM)
    await buttons.submit_appeal(on, c, v.id, "my point")
    # Open question 17: a provider failure on a public command is public like its answer
    # would have been (under the argument); the party keeps their one appeal.
    assert not c.deleted_original and c.followups == []
    assert c.edits[-1][0].endswith("⚠️ AI provider timed out, try again")
    assert "my point" in c.edits[-1][0]
    assert not await on.db.has_appealed(v.id, KIM)


# ---------------------------------------------------------------- /appeal
async def test_slash_appeal_is_public_too(bot):  # noqa: F811
    from .test_bot import FakeInteraction, FakeMessage, seed, verdict

    await seed(bot.db)
    bot.pipeline.arbiter.responses += [verdict(), RULING]
    await bot.on_message(FakeMessage(f"<@{bot.user.id}> who's right?", author=KIM))
    it = FakeInteraction(user_id=BOB)
    await cmd(bot, "appeal").callback(it, argument="<@111111111111> @everyone it was **mine**")
    assert it.edits[-1] == (
        "⚖️ **User2** appeals:\n> someone everyone it was \\*\\*mine\\*\\*\n\n"
        "⚖️ Final ruling: Bob wins on appeal."
    )


async def test_slash_appeal_refusal_is_private(bot):  # noqa: F811
    from .test_bot import FakeInteraction

    it = FakeInteraction(user_id=BOB)
    await cmd(bot, "appeal").callback(it, argument="SECRET")
    assert it.followups == [(msg.APPEAL_NO_VERDICT, True)]
    assert all("SECRET" not in (e or "") for e in it.edits)


def test_other_line_breaks_controls_and_blank_fillers_go():
    raw = "a b c\x85d\x0be\x0cf\x00g­h"
    assert public_user_text(raw, APPEAL_ARGUMENT_CHARS) == "a b c d e fgh"
    name = public_user_text("ㅤᅟᅠﾠ⠀", output.NAME_CHARS)
    assert name == ""
    assert msg.appeal_statement(name, "").startswith("⚖️ **Someone** appeals:")
