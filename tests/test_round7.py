"""Round 7 ops: admin restore, BACKUP_COPY_DIR, storage stats in /arbiter status, nightly
SQLite maintenance, /arbiter cap."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from arbiter import admin, backup, maintenance, messages
from arbiter.backup import BackupError, BackupResult, CopyResult
from arbiter.commands import cap_set_text, cap_text, status_text
from arbiter.db import MIGRATIONS, Database
from arbiter.maintenance import StorageStats, storage_line

from .conftest import CHAN_A, GUILD, msg
from .test_bot import FakeInteraction, Perms, bot, cmd  # noqa: F401 - fixture

GB = 1024**3


def ids_in(path: Path) -> list[int]:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [r[0] for r in con.execute("SELECT id FROM messages ORDER BY id")]
    finally:
        con.close()


async def seed(path: Path, *contents: str) -> None:
    d = await Database.open(str(path))
    for c in contents:
        await d.insert_message(msg(c))
    await d.close()


# ---------------------------------------------------------------- admin restore
def test_restore_end_to_end(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("HEARTBEAT_PATH", raising=False)
    db_path = tmp_path / "arbiter.sqlite3"
    asyncio.run(seed(db_path, "one", "two"))
    assert admin.main(["--db", str(db_path), "backup"]) == 0
    (bk,) = (tmp_path / "backups").glob("arbiter-*.sqlite3")
    good_ids = ids_in(db_path)
    capsys.readouterr()

    async def mutate():
        d = await Database.open(str(db_path))
        await d.insert_message(msg("three, after the backup"))
        await d.delete_messages(good_ids[:1])
        # leave WAL frames behind, like a killed bot would
        await d.conn.execute("PRAGMA wal_autocheckpoint=0")
        await d.insert_message(msg("four, only in the WAL"))
        return d

    d = asyncio.run(mutate())
    mutated = ids_in(db_path)
    assert mutated != good_ids
    asyncio.run(d.conn.close())  # no clean close: -wal stays

    assert admin.main(["--db", str(db_path), "restore", str(bk)]) == 0
    out = capsys.readouterr().out
    assert "OK: restored" in out and "2 messages" in out and "Previous database saved" in out
    assert ids_in(db_path) == good_ids
    assert not Path(f"{db_path}-wal").exists() and not Path(f"{db_path}-shm").exists()
    assert not list(tmp_path.glob(".*restore*"))

    (pre,) = (tmp_path / "backups").glob("pre-restore-*.sqlite3")
    assert backup.verify_backup(pre).ok
    assert ids_in(pre) == mutated  # the replaced DB, WAL content included
    # never pruned with the regular backups
    backup.prune_backups(tmp_path / "backups", 0)
    assert pre.exists()

    async def reopen():
        d = await Database.open(str(db_path))
        try:
            assert await d.count_messages(CHAN_A) == 2
            assert await d.search_fts(CHAN_A, "two", limit=5)
        finally:
            await d.close()

    asyncio.run(reopen())


def test_restore_refuses_while_bot_running(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "arbiter.sqlite3"
    asyncio.run(seed(db_path, "one"))
    assert admin.main(["--db", str(db_path), "backup"]) == 0
    (bk,) = (tmp_path / "backups").glob("arbiter-*.sqlite3")
    hb = tmp_path / "hb"
    monkeypatch.setenv("HEARTBEAT_PATH", str(hb))
    hb.write_text(f"{time.time() - 30:.0f}\n")
    capsys.readouterr()
    assert admin.main(["--db", str(db_path), "restore", str(bk)]) == 3
    out = capsys.readouterr().out
    assert "REFUSED" in out and "docker compose run --rm" in out
    assert not list((tmp_path / "backups").glob("pre-restore-*"))
    assert admin.main(["--db", str(db_path), "restore", str(bk), "--force"]) == 0
    hb.write_text(f"{time.time() - 600:.0f}\n")  # stale: bot was killed long ago
    assert admin.main(["--db", str(db_path), "restore", str(bk)]) == 0


def test_restore_refuses_while_instance_lock_held_even_with_force(tmp_path, monkeypatch, capsys):
    """A running but disconnected bot writes no heartbeat; the lock still blocks restore."""
    from arbiter.lockfile import InstanceLock

    monkeypatch.delenv("HEARTBEAT_PATH", raising=False)
    db_path = tmp_path / "arbiter.sqlite3"
    asyncio.run(seed(db_path, "one"))
    assert admin.main(["--db", str(db_path), "backup"]) == 0
    (bk,) = (tmp_path / "backups").glob("arbiter-*.sqlite3")
    capsys.readouterr()
    with InstanceLock(tmp_path / "arbiter.lock"):  # the bot (no heartbeat at all)
        for extra in ([], ["--force"]):
            assert admin.main(["--db", str(db_path), "restore", str(bk), *extra]) == 3
            out = capsys.readouterr().out
            assert "is locked by another process" in out and "--force does not override" in out
    assert not list((tmp_path / "backups").glob("pre-restore-*"))
    assert admin.main(["--db", str(db_path), "restore", str(bk)]) == 0  # lock released
    InstanceLock(tmp_path / "arbiter.lock").acquire().release()  # restore released it too


def test_bot_seems_running(tmp_path):
    hb = tmp_path / "hb"
    assert admin.bot_seems_running(hb) is None
    hb.write_text("garbage")
    assert admin.bot_seems_running(hb) is None
    hb.write_text("1000")
    assert admin.bot_seems_running(hb, now=1030) == 30
    assert admin.bot_seems_running(hb, now=1000 + admin.RUNNING_HEARTBEAT_SECONDS) is None


def test_restore_rejects_bad_backups_and_leaves_db_alone(tmp_path):
    db_path = tmp_path / "arbiter.sqlite3"
    asyncio.run(seed(db_path, "keep me"))
    before = ids_in(db_path)
    bdir = tmp_path / "backups"
    garbage = tmp_path / "garbage.sqlite3"
    garbage.write_bytes(b"nope" * 1000)
    with pytest.raises(BackupError, match="verification"):
        backup.restore(garbage, db_path, bdir, max_schema=len(MIGRATIONS))
    with pytest.raises(BackupError, match="live database itself"):
        backup.restore(db_path, db_path, bdir, max_schema=len(MIGRATIONS))
    newer = tmp_path / "newer.sqlite3"
    con = sqlite3.connect(newer)
    con.execute("CREATE TABLE schema_version (version INTEGER)")
    con.execute("INSERT INTO schema_version VALUES (?)", (len(MIGRATIONS) + 1,))
    con.execute("CREATE TABLE messages (id INTEGER)")
    con.commit()
    con.close()
    with pytest.raises(BackupError, match="newer image"):
        backup.restore(newer, db_path, bdir, max_schema=len(MIGRATIONS))
    assert ids_in(db_path) == before
    assert not list(bdir.glob("pre-restore-*"))


def test_restore_without_existing_db_and_older_schema(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("HEARTBEAT_PATH", raising=False)
    src = tmp_path / "src.sqlite3"
    asyncio.run(seed(src, "a"))
    con = sqlite3.connect(src)
    con.execute(
        "DELETE FROM schema_version WHERE version = (SELECT MAX(version) FROM schema_version)"
    )
    con.commit()
    con.close()
    target = tmp_path / "fresh" / "arbiter.sqlite3"
    assert admin.main(["--db", str(target), "restore", str(src)]) == 0
    out = capsys.readouterr().out
    assert "No existing database" in out and "will be migrated" in out
    assert ids_in(target) == ids_in(src)


def test_restore_damaged_current_db_needs_force(tmp_path, monkeypatch):
    src = tmp_path / "good.sqlite3"
    asyncio.run(seed(src, "good"))
    db_path = tmp_path / "arbiter.sqlite3"
    db_path.write_bytes(b"this database is toast" * 500)
    bdir = tmp_path / "backups"
    with pytest.raises(BackupError, match="--force"):
        backup.restore(src, db_path, bdir, max_schema=len(MIGRATIONS))
    assert db_path.read_bytes().startswith(b"this database is toast")
    r = backup.restore(src, db_path, bdir, max_schema=len(MIGRATIONS), force=True)
    assert r.pre_restore_raw and r.pre_restore is not None
    assert r.pre_restore.read_bytes().startswith(b"this database is toast")
    assert ids_in(db_path) == ids_in(src)


def test_sigterm_shuts_down_cleanly(monkeypatch, tmp_path, caplog):
    """docker stop sends SIGTERM to PID 1: the bot closes, the DB is closed, and only then the
    heartbeat is removed and the instance lock released."""
    import os
    import signal

    import discord

    from arbiter import __main__ as entry
    from arbiter.lockfile import InstanceLock, LockHeld

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    db_path = tmp_path / "data" / "arbiter.sqlite3"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.delenv("HEARTBEAT_PATH", raising=False)
    hb = db_path.parent / "heartbeat"
    seen: dict[str, object] = {}

    async def fake_start(self, token, *, reconnect=True):
        self.write_heartbeat()
        try:
            InstanceLock(db_path.parent / "arbiter.lock").acquire()
            seen["lock_free_while_running"] = True
        except LockHeld:
            seen["lock_free_while_running"] = False
        os.kill(os.getpid(), signal.SIGTERM)
        for _ in range(500):
            if self.is_closed():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("SIGTERM did not close the bot")

    real_close = Database.close

    async def spy_close(self):
        seen["heartbeat_at_db_close"] = hb.exists()
        await real_close(self)

    monkeypatch.setattr(discord.Client, "start", fake_start)
    monkeypatch.setattr(Database, "close", spy_close)
    with caplog.at_level(logging.INFO):
        assert entry.main() == 0
    assert "Received SIGTERM" in caplog.text and "Shut down cleanly" in caplog.text
    assert seen == {"lock_free_while_running": False, "heartbeat_at_db_close": True}
    assert not hb.exists()  # removed after the DB was closed
    InstanceLock(db_path.parent / "arbiter.lock").acquire().release()  # released


def test_second_instance_refuses_to_start(monkeypatch, tmp_path, caplog):
    from arbiter import __main__ as entry
    from arbiter.lockfile import InstanceLock

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "arbiter.sqlite3"))
    with InstanceLock(tmp_path / "arbiter.lock"):
        assert entry.main() == entry.EXIT_STORAGE
    assert "another Arbiter" in caplog.text
    assert not (tmp_path / "arbiter.sqlite3").exists()  # never opened


async def test_optimize_on_close_is_capped(tmp_path, monkeypatch):
    from arbiter import db as dbmod

    d = await Database.open(str(tmp_path / "arbiter.sqlite3"))
    monkeypatch.setattr(dbmod, "OPTIMIZE_ON_CLOSE_SECONDS", 0.05)
    interrupted = []

    async def slow():
        await asyncio.sleep(5)

    async def spy_interrupt():
        interrupted.append(True)

    monkeypatch.setattr(d, "_optimize_on_close", slow)
    monkeypatch.setattr(d.conn, "interrupt", spy_interrupt)
    t0 = time.monotonic()
    await d.close()
    assert time.monotonic() - t0 < 1 and interrupted == [True]


def test_maintenance_stop_request_ends_fts_merge(tmp_path):
    path = tmp_path / "arbiter.sqlite3"
    asyncio.run(seed(path, *[f"m{i}" for i in range(20)]))
    maintenance.request_stop()
    try:
        r = maintenance.run_sync(str(path), do_fts=True, wal_threshold=0)
    finally:
        maintenance._stop.clear()  # noqa: SLF001
    assert r.ok and r.optimized and r.fts_steps == 0 and not r.checkpointed


# ---------------------------------------------------------------- BACKUP_COPY_DIR
async def test_backup_copy_dir_copies_and_prunes_only_own_subfolder(db, tmp_path):
    nas = tmp_path / "nas"
    mine = nas / "arbiter"
    other = nas / "other-bot"
    for d in (mine, other):
        d.mkdir(parents=True)
        for i in range(3):
            (d / f"arbiter-2020010{i + 1}-030000.sqlite3").write_bytes(b"old")
    (nas / "arbiter-20200101-030000.sqlite3").write_bytes(b"loose file in the root")
    r = await backup.run_backup(db, tmp_path / "backups", keep=2, copy_dir=nas)
    assert r.ok
    copied = mine / Path(r.path).name
    assert copied.exists() and backup.verify_backup(copied).ok
    assert len(list(mine.glob("arbiter-*.sqlite3"))) == 2  # same retention
    assert not list(mine.glob(".*tmp*"))
    # other instances' files and anything outside our subfolder are never pruned
    assert len(list(other.glob("arbiter-*.sqlite3"))) == 3
    assert (nas / "arbiter-20200101-030000.sqlite3").exists()
    c = await backup.copy_state(db)
    assert c is not None and c.ok and c.path == str(copied)


async def test_backup_copy_dir_instance_name(db, tmp_path):
    nas = tmp_path / "nas"
    nas.mkdir()
    r = await backup.run_backup(db, tmp_path / "bk", copy_dir=nas, instance="prod")
    assert (nas / "prod" / Path(r.path).name).exists()


def test_instance_name_validation(monkeypatch, tmp_path):
    from arbiter.config import Settings, validate_instance

    assert validate_instance("") == "arbiter" and validate_instance(" prod-2 ") == "prod-2"
    for bad in ("../x", "a/b", ".hidden", "x" * 65):
        with pytest.raises(ValueError):
            validate_instance(bad)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("ARBITER_INSTANCE", "")
    assert Settings().arbiter_instance == "arbiter"  # type: ignore[call-arg]


async def test_backup_copy_failure_is_warning_not_failure(db, tmp_path, caplog):
    missing = tmp_path / "not-mounted"
    with caplog.at_level(logging.WARNING):
        r = await backup.run_backup(db, tmp_path / "backups", copy_dir=missing)
    assert r.ok
    assert not missing.exists()  # never created: a missing mount must stay visible
    assert "Could not copy backup to BACKUP_COPY_DIR" in caplog.text
    last, last_ok = await backup.backup_state(db)
    assert last is not None and last.ok and last_ok is not None
    c = await backup.copy_state(db)
    assert c is not None and not c.ok and "does not exist" in c.reason
    line = backup.status_line(last, last_ok, time.time(), c)
    assert "✓" in line and "⚠ copy failed: copy dir" in line


def test_copy_to_dir_rejects_corrupt_source(tmp_path):
    src = tmp_path / "arbiter-20260101-030000.sqlite3"
    src.write_bytes(b"x" * 4096)
    dest = tmp_path / "nas"
    dest.mkdir()
    with pytest.raises(BackupError):
        backup.copy_to_dir(src, dest, 3)
    assert list((dest / "arbiter").iterdir()) == []


def test_status_line_copy_ok():
    ok = BackupResult(time.time(), "a", 2048, True)
    assert backup.status_line(ok, ok, time.time(), CopyResult(time.time(), "b", True)).endswith(
        " · copy ✓"
    )
    assert "copy" not in backup.status_line(ok, ok, time.time())


def test_admin_backup_uses_copy_dir_env(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "arbiter.sqlite3"
    asyncio.run(seed(db_path, "x"))
    nas = tmp_path / "nas"
    nas.mkdir()
    monkeypatch.setenv("BACKUP_COPY_DIR", str(nas))
    monkeypatch.setenv("ARBITER_INSTANCE", "home")
    assert admin.main(["--db", str(db_path), "backup"]) == 0
    assert len(list((nas / "home").glob("arbiter-*.sqlite3"))) == 1
    monkeypatch.setenv("BACKUP_COPY_DIR", "")
    assert admin.backup_copy_dir_from_env() is None


# ---------------------------------------------------------------- storage in status
def test_storage_line_normal_and_low_disk():
    s = StorageStats(int(1.5 * GB), 3 * 1024 * 1024, 50 * GB, 100 * GB)
    assert storage_line(s, 412_345) == (
        "Storage: DB 1.5 GB (+WAL 3.0 MB) · 412,345 msgs · free 50.0 GB (50%)"
    )
    no_wal = storage_line(StorageStats(2048, 0, 50 * GB, 100 * GB), 3)
    assert "WAL" not in no_wal and "⚠" not in no_wal
    assert "⚠ low disk space" in storage_line(StorageStats(1, 0, GB // 2, 4 * GB), 0)  # < 1 GB
    assert "⚠ low disk space" in storage_line(StorageStats(1, 0, 5 * GB, 100 * GB), 0)  # < 10%
    assert "free" not in storage_line(StorageStats(1, 0, None, None), 0)


def test_storage_stats_reads_files(tmp_path):
    p = tmp_path / "arbiter.sqlite3"
    p.write_bytes(b"x" * 100)
    Path(f"{p}-wal").write_bytes(b"y" * 10)
    s = maintenance.storage_stats(p)
    assert (s.db_size, s.wal_size) == (100, 10) and s.free and s.total


def test_status_text_has_storage_line():
    out = status_text(
        paused=False,
        limits_enabled=True,
        usage=0,
        cap=200,
        model="m",
        selector_model="m",
        channels=[],
        tz=ZoneInfo("UTC"),
        backup_line="Last backup: x",
        storage_line="Storage: DB 1 KB",
    )
    lines = out.splitlines()
    assert lines[2] == "Last backup: x" and lines[3] == "Storage: DB 1 KB"


async def test_bot_status_shows_storage_for_this_guild_only(bot):  # noqa: F811
    await bot.db.insert_messages([msg("a"), msg("b"), msg("other guild", guild=GUILD + 1)])
    out = await bot.status_text(SimpleNamespace(id=GUILD, get_channel_or_thread=lambda _i: None))
    assert "Storage: DB " in out and " · 2 msgs · free " in out


# ---------------------------------------------------------------- maintenance
async def test_maintenance_merges_fts_weekly_and_records(tmp_path):
    path = tmp_path / "arbiter.sqlite3"
    d = await Database.open(str(path))
    try:
        for i in range(40):  # many small FTS segments
            await d.insert_message(msg(f"pineapple opinion {i}"))
        now = time.time()
        r = await maintenance.run_maintenance(d, now=now, wal_threshold=0)
        assert r is not None and r.ok and r.optimized and r.fts_complete and r.fts_steps >= 1
        assert r.checkpointed and r.wal_after == 0
        last = maintenance.MaintenanceResult.from_json(await d.get_meta(maintenance.META_LAST))
        assert last is not None and last.ok
        assert await d.get_meta(maintenance.META_FTS_LAST) == f"{now:.0f}"
        assert len(await d.search_fts(CHAN_A, "pineapple", limit=50)) == 40
        r2 = await maintenance.run_maintenance(d, now=now + 86400)
        assert r2 is not None and r2.ok and r2.fts_steps == 0 and not r2.checkpointed
        r3 = await maintenance.run_maintenance(d, now=now + 8 * 86400)
        assert r3 is not None and r3.fts_steps >= 1
    finally:
        await d.close()


async def test_maintenance_does_not_block_writes(tmp_path):
    path = tmp_path / "arbiter.sqlite3"
    d = await Database.open(str(path))
    try:
        for i in range(30):
            await d.insert_message(msg(f"segment {i}"))

        async def writer():
            for i in range(20):
                await d.insert_message(msg(f"during maintenance {i}"))
                await asyncio.sleep(0)
            return True

        r, w = await asyncio.gather(maintenance.run_maintenance(d, wal_threshold=0), writer())
        assert r is not None and r.ok and w
        assert await d.count_messages(CHAN_A) == 50
    finally:
        await d.close()


def test_fts_merge_respects_budget(tmp_path):
    path = tmp_path / "arbiter.sqlite3"
    asyncio.run(seed(path, *[f"m{i}" for i in range(20)]))
    con = maintenance._connect(str(path))  # noqa: SLF001
    try:
        steps, complete = maintenance.fts_merge(con, budget=0, pages=1, pause=0)
    finally:
        con.close()
    assert steps == 1 and not complete


async def test_maintenance_failure_recorded(tmp_path, monkeypatch, caplog):
    d = await Database.open(str(tmp_path / "arbiter.sqlite3"))
    try:

        def boom(con):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(maintenance, "optimize", boom)
        with caplog.at_level(logging.WARNING):
            r = await maintenance.run_maintenance(d)
        assert r is not None and not r.ok and "locked" in r.error
        assert "Maintenance failed" in caplog.text
        assert await d.get_meta(maintenance.META_FTS_LAST) is None
    finally:
        await d.close()


async def test_in_memory_db_skips_maintenance():
    d = await Database.open(":memory:")
    try:
        assert await maintenance.run_maintenance(d) is None
    finally:
        await d.close()


async def test_nightly_loop_runs_maintenance_after_backup(db, monkeypatch, tmp_path):
    from arbiter import bot as botmod
    from arbiter.bot import ArbiterBot

    order: list[str] = []

    async def fake_backup_now():
        order.append("backup")
        return BackupResult(time.time(), "x", 1, True)

    async def fake_maint(_db, **kw):
        order.append("maintenance")

    sleeps = 0

    async def fake_sleep(_s):
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(botmod.maintenance, "run_maintenance", fake_maint)
    monkeypatch.setattr(botmod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(backup, "needs_catchup", lambda _d: False)
    await backup.run_backup(db, tmp_path / "bk")  # recorded: no startup catch-up
    fake = SimpleNamespace(settings=SimpleNamespace(backup_dir=tmp_path / "bk"), db=db)
    fake.backup_now = fake_backup_now
    with pytest.raises(asyncio.CancelledError):
        await ArbiterBot._backup_loop(fake)  # type: ignore[arg-type]
    assert order == ["backup", "maintenance"]


# ---------------------------------------------------------------- /arbiter cap
def test_cap_texts():
    assert cap_text(override=None, default=200, used=3, limits_enabled=True) == (
        "Daily summon cap: **200** (bot default) · used today 3"
    )
    t = cap_text(override=50, default=200, used=0, limits_enabled=False)
    assert "**50** (server override; default 200)" in t and "limits are disabled" in t
    assert cap_set_text(old=200, new=500, default=200).startswith("✅ Daily summon cap set to 500")
    assert "reset to the bot default (200; was 500)" in cap_set_text(old=500, new=None, default=200)


async def test_cap_command(bot):  # noqa: F811
    c = cmd(bot, "arbiter", "cap")
    it = FakeInteraction(perms=Perms())
    await c.callback(it, value=5)
    assert "You need Manage Server" in it.timeline[-1] and "ephemeral=True" in it.timeline[-1]
    assert (await bot.db.get_guild_settings(GUILD))[1] is None

    admin_perms = Perms(manage_guild=True)
    it = FakeInteraction(perms=admin_perms)
    await c.callback(it)
    assert it.timeline == ["defer(ephemeral=True)", "edit"]
    assert "**200** (bot default)" in it.edits[-1]

    it = FakeInteraction(perms=admin_perms)
    await c.callback(it, value=7)
    assert "set to 7 (was 200)" in it.edits[-1] and it.timeline[0] == "defer(ephemeral=True)"
    assert await bot.limiter.daily_cap(GUILD) == 7
    assert (await bot.db.get_guild_settings(GUILD))[1] == 7  # same column as admin set-cap

    it = FakeInteraction(perms=admin_perms)
    await c.callback(it, value=bot.settings.guild_daily_cap_max + 1)
    assert "use 1–1000" in it.edits[-1]
    it = FakeInteraction(perms=admin_perms)
    await c.callback(it, value=3, reset=True)
    assert it.edits[-1] == messages.CAP_VALUE_AND_RESET
    assert await bot.limiter.daily_cap(GUILD) == 7

    it = FakeInteraction(perms=Perms(administrator=True))
    await c.callback(it, reset=True)
    assert "reset to the bot default (200; was 7)" in it.edits[-1]
    assert (await bot.db.get_guild_settings(GUILD))[1] is None


def test_cap_bounds_configurable(monkeypatch, tmp_path):
    from arbiter.bot import ArbiterBot
    from arbiter.config import Settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("GUILD_DAILY_CAP_MAX", "50")
    b = ArbiterBot(Settings(), db=None)  # type: ignore[call-arg,arg-type]
    (value, reset) = cmd(b, "arbiter", "cap").parameters
    assert (value.min_value, value.max_value, value.required) == (1, 50, False)
    assert not reset.required
    monkeypatch.setenv("GUILD_DAILY_CAP_MAX", "")
    assert Settings().guild_daily_cap_max == 1000  # type: ignore[call-arg]
    monkeypatch.setenv("GUILD_DAILY_CAP_MAX", "0")
    with pytest.raises(ValueError):
        Settings()  # type: ignore[call-arg]
