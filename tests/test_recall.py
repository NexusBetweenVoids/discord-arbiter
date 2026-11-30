"""Recall: planner parsing, safe FTS query building, alias expansion, date/author filters,
burst detection, end-to-end answer."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from arbiter.pipeline import (
    Pipeline,
    PipelineConfig,
    RecallPlan,
    SummonRequest,
    build_fts_query,
    expand_aliases,
    fallback_keywords,
    resolve_people,
)

from .conftest import CHAN_A, GUILD, msg
from .fakes.llm import FakeLLM


def ts(y, m, d, h=12):
    return datetime(y, m, d, h, tzinfo=UTC).timestamp()


class Rec:
    def __init__(self):
        self.statuses = []

    async def status(self, t):
        self.statuses.append(t)

    async def partial(self, t):
        pass


@pytest.fixture
async def history(db, clock):
    await db.watch_channel(CHAN_A, GUILD)
    await db.upsert_member(GUILD, 1, "bob", "Bob")
    await db.upsert_member(GUILD, 2, "kim", "Kim")
    rows = [
        msg("pineapple on pizza is a crime", author=1, name="Bob", t=ts(2019, 3, 14), id=1),
        msg("pineapple pizza rules", author=2, name="Kim", t=ts(2019, 3, 14, 13), id=2),
        msg("first time playing Elden Ring", author=1, name="Bob", t=ts(2022, 2, 25), id=3),
        msg("elden ring is hard", author=2, name="Kim", t=ts(2022, 2, 26), id=4),
        msg("unrelated chatter", author=2, name="Kim", t=ts(2020, 6, 1), id=5),
    ]
    rows += [
        msg(f"busy {i}", author=1 + i % 2, t=ts(2019, 3, 20, 20) + i * 30, id=100 + i)
        for i in range(40)
    ]
    await db.insert_messages(rows)
    return rows


def pipeline(db, clock, sel=None, arb=None, **cfg):
    return Pipeline(
        db, PipelineConfig(**cfg), selector=sel or FakeLLM(), arbiter=arb or FakeLLM(), clock=clock
    )


def test_build_fts_query_is_safe():
    q = build_fts_query(['pizza"', "NEAR(", "a", "elden-ring"], ['pineapple " OR 1'])
    assert q == '"pizza"* OR "NEAR"* OR "elden-ring"* OR "pineapple OR 1"'
    assert build_fts_query([], []) is None
    assert build_fts_query(["*", ")"]) is None


def test_planner_schema_tolerates_garbage():
    p = RecallPlan.model_validate(
        {
            "keywords": ["a", 5, None, ""],
            "date_from": "March 2019",
            "date_to": "2019-04-01",
            "authors": None,
        }
    )
    assert p.keywords == ["a", "5"] and p.date_from is None and p.date_to == "2019-04-01"
    assert p.authors == []


def test_fallback_keywords():
    assert fallback_keywords("when did Bob first mention Elden Ring?") == ["bob", "elden", "ring"]


def test_alias_expansion_and_people_resolution():
    members = {1: ("bob", "Bob"), 2: ("kim", "Kim")}
    aliases = {1: ["Bobby"]}
    assert "Bob" in expand_aliases(["bobby"], members, aliases)
    assert resolve_people(["Bobby"], members, aliases) == {1}
    assert resolve_people(["kim"], members, aliases) == {2}


async def test_fts_search_with_dates_and_authors(db, clock, history):
    p = pipeline(db, clock)
    found = await p.recall_search(CHAN_A, GUILD, RecallPlan(keywords=["pineapple"]))
    assert {1, 2} <= {m.id for m in found}
    only_kim = await p.recall_search(
        CHAN_A, GUILD, RecallPlan(keywords=["pineapple"], authors=["Kim"])
    )
    assert 2 in {m.id for m in only_kim}
    dated = await p.recall_search(
        CHAN_A, GUILD, RecallPlan(keywords=["elden"], date_from="2022-02-26", date_to="2022-03-01")
    )
    assert 4 in {m.id for m in dated} and found  # context around hit 4 may include 3


async def test_bursts_when_no_keywords(db, clock, history):
    p = pipeline(db, clock)
    found = await p.recall_search(
        CHAN_A, GUILD, RecallPlan(date_from="2019-03-01", date_to="2019-04-01")
    )
    busy = {m.id for m in found if m.content.startswith("busy")}
    assert len(busy) == 40  # the busiest burst in March 2019 is returned in full
    assert 3 not in {m.id for m in found}  # outside the date range


async def test_recall_respects_token_budget(db, clock, history):
    p = pipeline(db, clock, recall_max_tokens=60)
    found = await p.recall_search(CHAN_A, GUILD, RecallPlan(date_from="2019-03-01"))
    assert 0 < len(found) < 40


async def test_recall_end_to_end(db, clock, history):
    sel = FakeLLM(
        [
            (
                '{"keywords":["pineapple","pizza"],"phrases":[],"date_from":null,'
                '"date_to":null,"authors":["Bob"]}'
            )
        ]
    )
    arb = FakeLLM(
        [
            (
                '{"kind":"answer","winner":null,"ids":[]}\n'
                "14 Mar 2019 — Bob vs Kim over pineapple pizza; Kim won."
            )
        ]
    )
    rec = Rec()
    r = await pipeline(db, clock, sel, arb).run(
        SummonRequest(GUILD, CHAN_A, 1, "Bob", "what did we argue about in 2019?", mode="recall"),
        rec,
    )
    assert r.text.startswith("14 Mar 2019")
    assert len(sel.calls) == 1 and len(arb.calls) == 1  # two AI calls in total
    assert "2019-03-14" in arb.calls[0]["messages"][1]["content"]  # dated excerpts
    assert rec.statuses[0].startswith("🔎")


async def test_recall_nothing_found_makes_no_answer_call(db, clock, history):
    sel = FakeLLM(['{"keywords":["zeppelin"]}'])
    arb = FakeLLM()
    r = await pipeline(db, clock, sel, arb).run(
        SummonRequest(GUILD, CHAN_A, 1, "Bob", "zeppelins?", mode="recall"), Rec()
    )
    assert "couldn't find" in r.text and arb.calls == []


async def test_recall_planner_invalid_json_uses_fallback(db, clock, history):
    sel = FakeLLM(["I think you should search for pizza"])
    arb = FakeLLM(['{"kind":"answer"}\nFound it.'])
    r = await pipeline(db, clock, sel, arb).run(
        SummonRequest(GUILD, CHAN_A, 1, "Bob", "pineapple argument", mode="recall"), Rec()
    )
    assert r.text == "Found it."


async def test_planner_only_sees_people_from_this_channel(db, clock, history):
    await db.upsert_member(GUILD, 99, "outsider", "Outsider")  # in the guild, never posted here
    sel = FakeLLM(['{"keywords":["pizza"]}'])
    arb = FakeLLM(['{"kind":"answer"}\nok'])
    await pipeline(db, clock, sel, arb).run(
        SummonRequest(GUILD, CHAN_A, 1, "Bob", "pizza?", mode="recall"), Rec()
    )
    sent = sel.calls[0]["messages"][1]["content"]
    assert "Bob" in sent and "Kim" in sent and "Outsider" not in sent
