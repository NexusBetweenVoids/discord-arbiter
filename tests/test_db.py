"""Storage: schema, WAL, FTS sync, edits/deletes, usage, verdicts, import jobs, backup."""

from __future__ import annotations

import sqlite3

from arbiter.db import MIGRATIONS, Database, VerdictRecord

from .conftest import CHAN_A, GUILD, NOW, msg


async def test_schema_and_wal(db):
    assert await db.schema_version() == len(MIGRATIONS)
    async with db.conn.execute("PRAGMA journal_mode") as cur:
        assert (await cur.fetchone())[0].lower() == "wal"
    async with db.conn.execute("PRAGMA index_list(messages)") as cur:
        names = {r[1] for r in await cur.fetchall()}
    assert {"ix_messages_channel_created", "ix_messages_guild_author"} <= names


async def test_migrate_is_idempotent(tmp_path):
    path = str(tmp_path / "x.sqlite3")
    d1 = await Database.open(path)
    await d1.insert_message(msg("hello"))
    await d1.close()
    d2 = await Database.open(path)  # re-open: no re-applied migrations, data intact
    assert await d2.schema_version() == len(MIGRATIONS)
    assert await d2.count_messages(CHAN_A) == 1
    await d2.close()


async def test_insert_is_idempotent_and_counts(db):
    m = msg("hello")
    assert await db.insert_messages([m, msg("second")]) == 2
    assert await db.insert_messages([m]) == 0
    assert await db.count_messages(CHAN_A) == 2


async def test_fts_follows_insert_edit_delete(db):
    m = msg("pineapple pizza is great")
    await db.insert_message(m)
    assert [x.id for x in await db.search_fts(CHAN_A, '"pineapple"')] == [m.id]
    assert await db.update_message_content(m.id, "anchovies only")
    assert await db.search_fts(CHAN_A, '"pineapple"') == []
    assert [x.id for x in await db.search_fts(CHAN_A, '"anchovies"')] == [m.id]
    await db.delete_messages([m.id])
    assert await db.search_fts(CHAN_A, '"anchovies"') == []
    assert await db.get_message(CHAN_A, m.id) is None


async def test_window_excludes_summons_and_old(db):
    old = msg("old", t=NOW - 3 * 86400)
    s = msg("<@1> who wins", is_summon=True, t=NOW - 10)
    a = msg("a", t=NOW - 100)
    b = msg("b", t=NOW - 50)
    await db.insert_messages([old, s, a, b])
    w = await db.get_window(CHAN_A, NOW - 86400)
    assert [m.id for m in w] == [b.id, a.id]  # newest first, no summon, no old
    await db.mark_summon(b.id)
    assert [m.id for m in await db.get_window(CHAN_A, NOW - 86400)] == [a.id]


async def test_usage_counter(db):
    assert await db.usage_today(GUILD, NOW) == 0
    assert await db.increment_usage(GUILD, NOW) == 1
    assert await db.increment_usage(GUILD, NOW) == 2
    assert await db.usage_today(GUILD, NOW + 86400) == 0  # next day


async def test_verdict_roundtrip_and_appeals(db):
    vid = await db.insert_verdict(
        VerdictRecord(
            id=0,
            guild_id=GUILD,
            channel_id=CHAN_A,
            kind="verdict",
            message_ids=[3, 1],
            question="who",
            answer="⚖️ Kim wins",
            winner="Kim",
            parties=[1, 2],
            snapshot=[{"id": 1, "author_id": 1, "author": "Kim", "t": NOW, "text": "x"}],
            created_at=NOW,
        )
    )
    v = await db.last_verdict(CHAN_A)
    assert v is not None and v.id == vid and v.message_ids == [1, 3] and v.parties == [1, 2]
    await db.set_verdict_message(vid, 555)
    assert (await db.verdict_by_bot_message(CHAN_A, 555)).id == vid
    assert await db.verdict_by_bot_message(CHAN_A + 1, 555) is None
    assert await db.record_appeal(vid, 1)
    assert not await db.record_appeal(vid, 1)
    await db.release_appeal(vid, 1)
    assert await db.record_appeal(vid, 1)


async def test_watch_unwatch_keeps_data(db):
    assert await db.watch_channel(CHAN_A, GUILD)
    assert not await db.watch_channel(CHAN_A, GUILD)
    await db.watch_channel(5, GUILD, kind="thread", parent_id=CHAN_A)
    await db.insert_message(msg("keep me"))
    assert await db.unwatch_channel(CHAN_A)
    assert not await db.is_watched(CHAN_A)
    assert not await db.is_watched(5)  # threads follow their parent
    assert await db.count_messages(CHAN_A) == 1
    assert await db.watch_channel(CHAN_A, GUILD)  # re-watch reactivates


async def test_import_job_checkpoints(db):
    job = await db.upsert_import_job(
        CHAN_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=None
    )
    assert job.status == "pending" and job.before_id is None
    await db.checkpoint_import(CHAN_A, 500, 100, NOW - 1000)
    await db.checkpoint_import(CHAN_A, 400, 100, NOW - 2000)
    job = await db.get_import_job(CHAN_A)
    assert (job.status, job.before_id, job.imported, job.oldest_at) == (
        "running",
        400,
        200,
        NOW - 2000,
    )
    await db.finish_import(CHAN_A)
    assert await db.list_import_jobs(unfinished=True) == []


async def test_partial_import_upgraded_to_full(db):
    await db.upsert_import_job(CHAN_A, GUILD, CHAN_A, stop_before=NOW, notice_channel_id=None)
    await db.finish_import(CHAN_A)
    job = await db.upsert_import_job(CHAN_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=7)
    assert job.status == "pending" and job.stop_before is None


async def test_backup_and_prune(db, tmp_path):
    from arbiter.bot import run_backup

    await db.insert_message(msg("backed up"))
    bdir = tmp_path / "backups"
    for i in range(9):
        (bdir).mkdir(exist_ok=True)
        (bdir / f"arbiter-2020010{i}-000000.sqlite3").write_bytes(b"")
    dest = await run_backup(db, bdir, keep=7)
    files = sorted(bdir.glob("arbiter-*.sqlite3"))
    assert len(files) == 7 and dest in files
    con = sqlite3.connect(dest)
    assert con.execute("SELECT content FROM messages").fetchone()[0] == "backed up"
    con.close()


async def test_purge_channel(db):
    await db.watch_channel(CHAN_A, GUILD)
    await db.watch_channel(5, GUILD, kind="thread", parent_id=CHAN_A)
    await db.insert_messages([msg("a"), msg("t", channel=5)])
    assert await db.purge_channel(CHAN_A) == 2
    assert await db.count_messages(5) == 0
