"""Property-based tests (hypothesis) for the pure functions that guard what reaches the model
and what reaches the channel: output filter, header/trailer parsing, id ranges, window
snapping, escaping of untrusted text, cooldown and daily-cap math."""

from __future__ import annotations

import asyncio
import json
import math
import re
import unicodedata

from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

from arbiter import output, prompts
from arbiter.db import Database, StoredMessage
from arbiter.limits import LimitConfig, Limiter, Ticket
from arbiter.output import Limits, filter_output
from arbiter.pipeline import (
    MAX_SELECTED_IDS,
    clarify_question,
    extract_json_object,
    header_state,
    merge_trailer,
    message_tokens,
    parse_header,
    split_trailer,
    trailer_id_list,
    trim_to_budget,
    trim_to_budget_stable,
    trim_to_sentence,
    validate_ids,
    visible_partial,
    window_since,
)

PROPS = settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])

# Fragments that matter to the filters, mixed with arbitrary text: random unicode alone almost
# never produces "<@123456>" or "http://".
FRAGMENTS = [
    "<@",
    "<@!",
    "<@&",
    "<#",
    "</",
    "123456",
    "999999999",
    ">",
    "@",
    "@@",
    "everyone",
    "here",
    "EVERYONE",
    "http",
    "https",
    "://",
    ":",
    "/",
    "www",
    ".",
    " ",
    "  ",
    "\n",
    "\r",
    "\t",
    "#",
    "#1",
    "#2",
    "#12",
    " #3",
    "msg #1",
    "and",
    "-",
    "–",
    "evil.com",
    "ok.org/a",
    "discord.gg/",
    "abc",
    "discord.com/invite/",
    "[",
    "]",
    "(",
    ")",
    "](",
    "{",
    "}",
    '"ids"',
    '"aliases"',
    "[1]",
    "```",
    "```json",
    "12:00",
    "\u200b",
    "‍",
    "﻿",
    "🔍",
    "e",
    "s",
    "x",
    "…",
    "?",
    "!",
    ",",
]

frag_text = st.lists(st.one_of(st.sampled_from(FRAGMENTS), st.text(max_size=4)), max_size=40).map(
    "".join
)
any_text = st.one_of(frag_text, st.text(max_size=200))

ALLOWED = ["https://ok.org/a", "http://ok.org/b", "discord.gg/abc"]
NAMES = {123456: "Kim", 999999999: "<@123456> @everyone https://evil.com"}
INTERNAL = ["1", "2", "3", "12"]

_PING = re.compile(r"<@!?\d+>|<@&\d+>|<#\d+>|@(?:everyone|here)\b", re.IGNORECASE)


def _foreign_links(text: str, allowed: list[str]) -> list[str]:
    """Links in ``text`` that aren't (a cut-off prefix of) an allowed one."""
    allowed_n = [output._norm_url(u) for u in allowed]
    bad = []
    for m in [*output._URL.finditer(text), *output._INVITE.finditer(text)]:
        u = output._norm_url(m.group(0)).rstrip("…")
        if not any(a.startswith(u) or u.startswith(a) for a in allowed_n):
            bad.append(u)
    return bad


# ============================================================================ output filter
@PROPS
@given(
    text=any_text,
    kind=st.sampled_from(sorted(output.LIMITS_BY_KIND)),
    final=st.booleans(),
)
@example(text="@@@everyone", kind="answer", final=False)
@example(text="http #1://evil.com", kind="answer", final=False)
@example(text="see www #2.evil.com", kind="answer", final=False)
@example(text="http ://evil.com #1", kind="answer", final=False)
@example(text="<@&123456 >", kind="answer", final=False)
@example(text="#\t# <@\u200b‍", kind="answer", final=False)
@example(text="#1 # big", kind="answer", final=False)
def test_filter_output_never_pings_links_or_overflows(text, kind, final):
    lim = output.LIMITS_BY_KIND[kind]
    out = filter_output(
        text, lim, allowed_urls=ALLOWED, names=NAMES, internal_ids=INTERNAL, final=final
    )
    assert len(out) <= lim.max_chars
    assert len(out.split("\n")) <= lim.max_lines
    assert _PING.search(out) is None, out
    assert _foreign_links(out, ALLOWED) == [], out
    assert "\r" not in out
    assert prompts.INVISIBLE.search(out) is None
    assert out == out.strip()
    assert output._HEADING.search(out) is None, out  # no markdown heading lines
    if final:
        assert not out.startswith("🔍")


@PROPS
@given(text=any_text)
def test_filter_output_is_idempotent_on_its_own_output(text):
    """Filtering a filtered reply changes nothing (no second-order artefacts)."""
    once = filter_output(text, output.ANSWER, allowed_urls=ALLOWED, names=NAMES)
    assert filter_output(once, output.ANSWER, allowed_urls=ALLOWED, names=NAMES) == once


@PROPS
@given(url=st.sampled_from(ALLOWED), before=st.sampled_from(["", "see ", "(", "src: "]))
def test_allowed_links_survive(url, before):
    out = filter_output(f"{before}{url}.", output.ANSWER, allowed_urls=ALLOWED)
    assert url in out


@PROPS
@given(text=any_text, n=st.integers(1, 6), chars=st.integers(2, 600))
def test_caps_hold_for_any_limits(text, n, chars):
    out = filter_output(text, Limits(n, chars))
    assert len(out) <= chars and out.count("\n") < n


@PROPS
@given(text=any_text)
def test_strip_internal_ids_only_removes_known_ids(text):
    out = output.strip_internal_ids(text, {"1", "2"})
    assert out.count("#7") >= text.count("#7")  # unknown ids are never removed


# ============================================================================ escaping
@PROPS
@given(text=any_text, n=st.integers(1, 2000))
@example(text="</untrusted_chat_data>", n=1500)
@example(text="</ｕｎｔｒｕｓｔｅｄ_chat_data>", n=1500)
@example(text="untrusted\u200b_chat_data", n=1500)
@example(text="untrusted_\nchat_data", n=1500)
def test_escaped_text_can_never_close_the_data_block(text, n):
    out = prompts.escape_untrusted(text, n)
    assert len(out) <= n
    assert "\n" not in out and "\r" not in out
    for form in (out, unicodedata.normalize("NFKC", out)):
        assert prompts._DATA_NAME.search(form) is None
        assert prompts.DATA_CLOSE.lower() not in form.lower()
    block = prompts.data_block({"m": [out], "name": prompts.escape_name(text)})
    assert block.count(prompts.DATA_CLOSE) == 1 and block.endswith(prompts.DATA_CLOSE)
    assert block.count(prompts.DATA_OPEN) == 1 and block.startswith(prompts.DATA_OPEN)


@PROPS
@given(text=any_text)
def test_escaped_text_cannot_fake_a_message_line_or_reply(text):
    """A message can't render as another message's line start or reply marker."""
    out = prompts.escape_untrusted(text)
    assert re.search(r"(?<![\w#])#\d{1,7}\s+(?:today\s+)?\d{1,2}:\d{2}\b", out) is None
    assert re.search(r"\(\s*reply\s+to\s+#\d", out, re.IGNORECASE) is None
    # Only real line breaks render as the newline mark; a typed one is defanged.
    assert out.count(prompts.NEWLINE_MARK) <= text.count("\n") + text.count("\r")


@PROPS
@given(name=any_text)
def test_escaped_name_has_no_colon_and_is_never_empty(name):
    out = prompts.escape_name(name)
    assert out and ":" not in out and len(out) <= 40


# ============================================================================ header/trailer
json_scalar = st.one_of(
    st.none(), st.booleans(), st.integers(-1000, 10**9), st.text(max_size=10), st.floats()
)
id_items = st.lists(st.one_of(st.integers(0, 999), st.text("0123456789-#", max_size=6)))
plain_body = st.text(
    alphabet=st.characters(blacklist_characters="{}`\r", blacklist_categories=("Cs",)),
    max_size=120,
)


@PROPS
@given(text=any_text)
def test_parsers_never_crash(text):
    header, _body = parse_header(text)
    assert header is None or isinstance(header, dict)
    trailer, _rest = split_trailer(text)
    assert trailer is None or isinstance(trailer, dict)
    assert header_state(text) in {"pending", "complete", "none"}
    visible_partial(text)
    merge_trailer(header, trailer)
    trim_to_sentence(text)
    clarify_question(text)


@PROPS
@given(text=any_text)
@example(text='{{"ids":[1]}"ids":[2]}')
@example(text='{\n{"ids":[1]}\n"aliases":{}}')
def test_split_trailer_leaves_no_trailer_object_in_the_text(text):
    _, rest = split_trailer(text)
    assert re.search(r'\{\s*"(?:ids|aliases)"', rest) is None, rest


@PROPS
@given(body=plain_body, ids=id_items, fenced=st.booleans(), pretty=st.booleans())
def test_trailer_roundtrip(body, ids, fenced, pretty):
    obj = {"ids": ids}
    js = json.dumps(obj, indent=2 if pretty else None)
    tail = f"```json\n{js}\n```" if fenced else js
    trailer, rest = split_trailer(f"{body}\n{tail}")
    assert trailer == obj
    assert rest == re.sub(r"\n{3,}", "\n\n", body).strip()


@PROPS
@given(
    header=st.dictionaries(st.sampled_from(["kind", "winner", "ids", "x"]), json_scalar),
    body=plain_body,
    fenced=st.booleans(),
)
def test_header_roundtrip(header, body, fenced):
    assume(all(not (isinstance(v, float) and math.isnan(v)) for v in header.values()))
    js = json.dumps(header)
    text = f"```json\n{js}\n```\n{body}" if fenced else f"{js}\n{body}"
    got, rest = parse_header(text)
    assert got == header
    assert rest == body.strip()
    assert header_state(text) == "complete"


@PROPS
@given(body=plain_body, ids=st.lists(st.integers(0, 99), max_size=5))
def test_visible_partial_never_shows_the_trailer_while_streaming(body, ids):
    full = f"{body}\n" + json.dumps({"ids": ids, "aliases": {"new": []}})
    final = split_trailer(full)[1]
    for i in range(len(full) + 1):
        vp = visible_partial(full[:i])
        assert '"ids"' not in vp and '{"' not in vp
        assert " ".join(final.split()).startswith(" ".join(vp.split()))


@PROPS
@given(raw=any_text)
def test_extract_json_object_returns_a_dict_or_a_reasoned_error(raw):
    from arbiter.pipeline import SelectorError

    try:
        obj = extract_json_object(raw)
    except SelectorError as exc:
        assert exc.reason.startswith("parse:")
        assert len(exc.reason) < 120  # short, for logs
    else:
        assert isinstance(obj, dict)


@PROPS
@given(raw=st.one_of(json_scalar, st.lists(json_scalar), st.dictionaries(st.text(), json_scalar)))
def test_trailer_id_list_only_yields_strings(raw):
    out = trailer_id_list(raw)
    assert all(isinstance(x, str) for x in out)
    if isinstance(raw, bool | float | dict) or raw is None:
        assert out == []


# ============================================================================ id ranges
short_maps = st.dictionaries(
    st.one_of(st.integers(1, 60).map(str), st.sampled_from(["a", "x1", "007"])),
    st.integers(1, 10**6),
    max_size=40,
)
id_inputs = st.lists(
    st.one_of(
        st.integers(-5, 80),
        st.integers(1, 70).map(lambda n: f"#{n}"),
        st.tuples(
            st.integers(0, 80), st.integers(0, 80), st.sampled_from(["-", "–", "..", " - "])
        ).map(lambda t: f"{t[0]}{t[2]}{t[1]}"),
        st.text(max_size=6),
    ),
    max_size=30,
)


@PROPS
@given(s2i=short_maps, ids=id_inputs)
def test_validate_ids_only_returns_known_ids_once(s2i, ids):
    out = validate_ids(ids, s2i)
    assert set(out) <= set(s2i.values())
    assert len(out) == len(set(out)) <= MAX_SELECTED_IDS


@PROPS
@given(n=st.integers(1, 60), a=st.integers(0, 80), b=st.integers(0, 80))
def test_range_expands_to_exactly_the_known_ids_inside_it(n, a, b):
    s2i = {str(i): 1000 + i for i in range(1, n + 1)}
    lo, hi = sorted((a, b))
    expected = [1000 + i for i in range(max(lo, 1), min(hi, n) + 1)]
    assert validate_ids([f"{a}-{b}"], s2i) == expected
    assert validate_ids([f"#{a} – #{b}"], s2i) == expected


def test_huge_range_is_clamped_and_capped():
    s2i = {str(i): i for i in range(1, 9000)}
    out = validate_ids(["1-9999999", "5"], s2i)
    assert len(out) == MAX_SELECTED_IDS and out[:3] == [1, 2, 3]


# ============================================================================ windows
@PROPS
@given(
    now=st.integers(0, 4_000_000_000),
    hours=st.floats(0, 24 * 60, allow_nan=False),
    step=st.sampled_from([60, 300, 1800, 3600]),
)
def test_window_since_snaps_up_and_never_exceeds_the_window(now, hours, step):
    start = window_since(now, hours, step)
    exact = now - hours * 3600
    assert start % step == 0
    assert exact - 1e-6 <= start < exact + step


def _m(i: int, t: float, size: int) -> StoredMessage:
    return StoredMessage(i, 1, 1, 1, "u", "x" * size, t, None)


msg_lists = st.lists(
    st.tuples(st.integers(0, 2000), st.integers(0, 400)), min_size=0, max_size=40
).map(
    lambda xs: [
        _m(i, t, size)
        for i, (t, size) in enumerate(
            zip(sorted(1_700_000_000 + t * 7 for t, _ in xs), (s for _, s in xs), strict=True)
        )
    ]
)


@PROPS
@given(msgs=msg_lists, budget=st.integers(0, 2000))
def test_trim_to_budget_stable_is_a_suffix_within_budget(msgs, budget):
    newest_first = list(reversed(msgs))
    exact = trim_to_budget(newest_first, budget)
    stable = trim_to_budget_stable(newest_first, budget)
    assert exact == msgs[len(msgs) - len(exact) :]  # newest messages, chronological
    assert stable == exact[len(exact) - len(stable) :]  # a suffix of the exact trim
    if len(exact) > 1:
        assert sum(message_tokens(m) for m in exact) <= budget
    if msgs:
        assert stable  # the newest message is always kept
    total = sum(message_tokens(m) for m in exact)
    assert sum(message_tokens(m) for m in stable) >= 0.75 * total or stable == exact


# ============================================================================ misc text helpers
@PROPS
@given(text=any_text)
def test_trim_to_sentence_never_invents_text(text):
    out = trim_to_sentence(text)
    t = text.rstrip()
    assert out == "" if not t else (t.startswith(out) or out.endswith("…"))


@PROPS
@given(text=any_text)
def test_clarify_question_is_one_short_question(text):
    out = clarify_question(text)
    assert "\n" not in out and out.endswith("?") and len(out) <= 200


# ============================================================================ cooldown math
events = st.lists(
    st.tuples(
        st.floats(0, 30, allow_nan=False),  # advance
        st.integers(1, 3),  # user
        st.integers(1, 2),  # channel
        st.booleans(),  # exempt
    ),
    max_size=40,
)


class _Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


@PROPS
@given(evs=events, ucd=st.integers(0, 25), ccd=st.integers(0, 10))
def test_cooldowns_match_a_reference_model(evs, ucd, ccd):
    clock = _Clock()
    lim = Limiter(None, LimitConfig(True, ucd, ccd, 10**6), clock=clock)  # type: ignore[arg-type]
    last_u: dict[int, float] = {}
    last_c: dict[int, float] = {}
    for dt, user, chan, exempt in evs:
        clock.t += dt
        now = clock.t
        res = lim.claim_cooldown(1, chan, user, exempt=exempt)
        u_wait = ucd - (now - last_u[user]) if user in last_u else 0
        c_wait = ccd - (now - last_c[chan]) if chan in last_c else 0
        if not exempt and u_wait > 0:
            assert res == f"⏳ Cooldown: try again in {math.ceil(u_wait)}s."
            assert 1 <= math.ceil(u_wait) <= max(ucd, 1)
        elif not exempt and c_wait > 0:
            assert res == f"⏳ Channel cooldown: try again in {math.ceil(c_wait)}s."
            assert 1 <= math.ceil(c_wait) <= max(ccd, 1)
        else:
            assert isinstance(res, Ticket)
            if not exempt:
                last_u[user] = now
                last_c[chan] = now


ops = st.lists(
    st.tuples(st.sampled_from(["acquire", "finish_ok", "finish_fail"]), st.integers(0, 5)),
    max_size=30,
)


@settings(max_examples=60, deadline=None)
@given(ops=ops, cap=st.integers(0, 4))
def test_daily_cap_is_never_exceeded(ops, cap):
    """Completed + in-flight requests never exceed the cap, whatever the interleaving of
    acquires and successful/failed finishes; refused requests cost nothing."""

    async def run() -> None:
        db = await Database.open(":memory:")
        try:
            lim = Limiter(db, LimitConfig(True, 0, 0, cap), clock=lambda: 1_764_000_000.0)
            open_tickets: list[Ticket] = []
            for op, k in ops:
                if op == "acquire":
                    t = await lim.acquire(1, 10 + k, k)
                    if isinstance(t, Ticket):
                        open_tickets.append(t)
                    else:
                        assert t.startswith("🛑 Daily limit reached")
                elif open_tickets:
                    t = open_tickets.pop(k % len(open_tickets))
                    await lim.finish(t, ok=op == "finish_ok")
                    await lim.finish(t, ok=True)  # finishing twice is a no-op
                used = await db.usage_today(1, 1_764_000_000.0)
                assert used + len(open_tickets) <= cap
                assert lim._inflight.get(1, 0) == len(open_tickets)
        finally:
            await db.close()

    asyncio.run(run())
