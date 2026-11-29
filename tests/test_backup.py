"""Backups: pre-migration snapshot, shared verified backup routine, startup catch-up,
integrity failures, status rendering, retention, admin CLI."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from arbiter import backup
from arbiter import db as dbmod
from arbiter.backup import BackupError, BackupResult
from arbiter.db import MIGRATIONS, Database

from .conftest import CHAN_A, msg


def raw_version(path) -> int:
    con = sqlite3.connect(path)
    try:
        return int(con.execute("SELECT MAX(version) FROM schema_version").fetchone()[0])
    finally:
        con.close()


async def make_old_db(path, monkeypatch, version: int = len(MIGRATIONS) - 1) -> None:
    """A database left at an older schema version with one message in it."""
    monkeypatch.setattr(dbmod, "MIGRATIONS", MIGRATIONS[:version])
    d = await Database.open(str(path))
    await d.insert_message(msg("before the upgrade"))
    await d.close()
    monkeypatch.setattr(dbmod, "MIGRATIONS", MIGRATIONS)
    assert raw_version(path) == version


# ---------------------------------------------------------------- pre-migration backup
async def test_pending_migrations_take_verified_backup_first(tmp_path, monkeypatch):
    path = tmp_path / "arbiter.sqlite3"
    old = len(MIGRATIONS) - 1
    await make_old_db(path, monkeypatch, old)
    bdir = tmp_path / "bk"  # does not exist yet: created on demand
    seen_versions: list[int] = []
    real_check = backup.integrity_check

    def spy_check(p):
        # The copy is verified while the live DB is still at the old version.
        seen_versions.append(raw_version(path))
        return real_check(p)

    monkeypatch.setattr(backup, "integrity_check", spy_check)
    d = await Database.open(str(path), backup_dir=bdir)
    try:
        assert await d.schema_version() == len(MIGRATIONS)
    finally:
        await d.close()
    assert seen_versions == [old]
    files = list(bdir.glob("pre-migrate-*.sqlite3"))
    assert len(files) == 1
    assert files[0].name.startswith(f"pre-migrate-v{old}-to-v{len(MIGRATIONS)}-")
    assert not list(bdir.glob(".*tmp*"))
    v = backup.verify_backup(files[0])
    assert v.ok and v.schema_version == old and v.messages == 1


async def test_backup_failure_aborts_migration(tmp_path, monkeypatch, caplog):
    path = tmp_path / "arbiter.sqlite3"
    old = len(MIGRATIONS) - 1
    await make_old_db(path, monkeypatch, old)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")  # backup dir path is a file: mkdir fails
    with pytest.raises(BackupError, match="pre-migration backup failed"):
        await Database.open(str(path), backup_dir=blocker)
    assert raw_version(path) == old
    assert "refusing to migrate" in caplog.text


async def test_corrupt_copy_aborts_migration(tmp_path, monkeypatch):
    path = tmp_path / "arbiter.sqlite3"
    old = len(MIGRATIONS) - 1
    await make_old_db(path, monkeypatch, old)
    monkeypatch.setattr(backup, "integrity_check", lambda p: "*** in database main *** bad")
    bdir = tmp_path / "bk"
    with pytest.raises(BackupError, match="integrity_check failed"):
        await Database.open(str(path), backup_dir=bdir)
    assert raw_version(path) == old
    assert list(bdir.iterdir()) == []  # temp copy removed, nothing renamed into place


async def test_fresh_db_skips_backup(tmp_path):
    bdir = tmp_path / "bk"
    d = await Database.open(str(tmp_path / "new.sqlite3"), backup_dir=bdir)
    await d.close()
    d = await Database.open(str(tmp_path / "new.sqlite3"), backup_dir=bdir)  # up to date
    await d.close()
    assert not bdir.exists()


async def test_default_backup_dir_is_next_to_db(tmp_path, monkeypatch):
    path = tmp_path / "arbiter.sqlite3"
    await make_old_db(path, monkeypatch)
    d = await Database.open(str(path))
    await d.close()
    assert len(list((tmp_path / "backups").glob("pre-migrate-*.sqlite3"))) == 1


# ---------------------------------------------------------------- shared routine
async def test_run_backup_writes_verified_copy_records_and_prunes(db, tmp_path):
    await db.insert_message(msg("backed up"))
    bdir = tmp_path / "backups"
    bdir.mkdir()
    for i in range(9):
        (bdir / f"arbiter-2020010{i}-000000.sqlite3").write_bytes(b"")
    pre = bdir / "pre-migrate-v2-to-v3-20200101-000000Z.sqlite3"
    pre.write_bytes(b"keep me")
    r = await backup.run_backup(db, bdir, keep=7)
    assert r.ok and r.size > 0
    files = sorted(bdir.glob("arbiter-*.sqlite3"))
    assert len(files) == 7 and str(files[-1]) == r.path
    assert pre.exists()  # pre-migrate snapshots are never pruned
    con = sqlite3.connect(r.path)
    assert con.execute("SELECT content FROM messages").fetchone()[0] == "backed up"
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"  # self-contained
    con.close()
    last, last_ok = await backup.backup_state(db)
    assert last == r and last_ok == r


def test_prune_never_touches_pre_migrate(tmp_path):
    for i in range(5):
        (tmp_path / f"arbiter-2020010{i}-000000.sqlite3").write_bytes(b"")
        (tmp_path / f"pre-migrate-v{i}-to-v{i + 1}-2020010{i}-000000Z.sqlite3").write_bytes(b"")
    removed = backup.prune_backups(tmp_path, 1)
    assert len(removed) == 4
    assert len(list(tmp_path.glob("pre-migrate-*"))) == 5
    assert len(list(tmp_path.glob("arbiter-*"))) == 1


async def test_failed_backup_recorded_and_last_ok_kept(db, tmp_path, monkeypatch):
    bdir = tmp_path / "backups"
    good = await backup.run_backup(db, bdir)
    monkeypatch.setattr(backup, "integrity_check", lambda p: "row 3 missing from index")
    bad = await backup.run_backup(db, bdir)
    assert not bad.ok and "integrity_check failed" in bad.reason
    assert not (bdir / bad.path).exists() or bad.path == good.path
    last, last_ok = await backup.backup_state(db)
    assert last == bad and last_ok == good
    assert not list(bdir.glob(".*tmp*"))


def test_verify_backup_detects_real_corruption(tmp_path):
    src = tmp_path / "src.sqlite3"
    con = sqlite3.connect(src)
    con.execute("CREATE TABLE t (x TEXT)")
    con.executemany("INSERT INTO t VALUES (?)", [("x" * 500,) for _ in range(500)])
    con.commit()
    con.close()
    good = tmp_path / "good.sqlite3"
    backup.snapshot(str(src), good)
    assert backup.integrity_check(good) == "ok"
    data = bytearray(good.read_bytes())
    data[4096 * 2 : 4096 * 2 + 200] = b"\xff" * 200  # trash a b-tree page
    bad = tmp_path / "bad.sqlite3"
    bad.write_bytes(bytes(data))
    assert backup.integrity_check(bad) != "ok"
    v = backup.verify_backup(bad)
    assert not v.ok
    assert not backup.verify_backup(tmp_path / "missing.sqlite3").ok


# ---------------------------------------------------------------- startup catch-up
def test_needs_catchup(tmp_path):
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC).timestamp()
    assert backup.needs_catchup(tmp_path / "nope", now)  # no dir / no backups
    (tmp_path / "pre-migrate-v3-to-v4-20261129-110000Z.sqlite3").write_bytes(b"")
    assert backup.needs_catchup(tmp_path, now)  # pre-migrate copies don't count
    (tmp_path / "arbiter-20261128-030000.sqlite3").write_bytes(b"")
    assert backup.needs_catchup(tmp_path, now)  # 33 h old
    (tmp_path / "arbiter-20261129-030000.sqlite3").write_bytes(b"")
    assert not backup.needs_catchup(tmp_path, now)  # 9 h old


async def test_bot_backup_loop_catches_up_on_start(tmp_path, monkeypatch, db):
    from arbiter.bot import ArbiterBot

    calls = []

    async def fake_backup_now(self):
        calls.append(True)
        return BackupResult(time.time(), "x", 1, True)

    monkeypatch.setattr(ArbiterBot, "backup_now", fake_backup_now)
    bdir = tmp_path / "backups"
    fake = SimpleNamespace(settings=SimpleNamespace(backup_dir=bdir), db=db)

    async def run_once():
        task = asyncio.create_task(ArbiterBot._backup_loop(fake))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    fake.backup_now = lambda: fake_backup_now(fake)
    await run_once()
    assert calls == [True]  # nothing there: caught up immediately
    bdir.mkdir()
    (bdir / backup.regular_backup_name()).write_bytes(b"")
    await run_once()
    assert calls == [True, True]  # fresh file, but no result recorded yet (first upgrade)
    await backup.run_backup(db, bdir)
    await run_once()
    assert calls == [True, True]  # fresh, recorded backup: wait for 03:00


# ---------------------------------------------------------------- status rendering
NOW_TS = datetime(2026, 11, 29, 12, 0, tzinfo=UTC).timestamp()
AT_3 = datetime(2026, 11, 29, 3, 0, tzinfo=UTC).timestamp()


def test_status_line_ok():
    ok = BackupResult(AT_3, "/data/backups/a.sqlite3", int(12.3 * 1024 * 1024), True)
    assert backup.status_line(ok, ok, NOW_TS) == "Last backup: 2026-11-29 03:00 UTC ✓ 12.3 MB"


def test_status_line_failed_and_stale():
    old_ok = BackupResult(AT_3 - 3 * 86400, "a", 1024, True)
    failed = BackupResult(AT_3, "b", 0, False, "disk full")
    line = backup.status_line(failed, old_ok, NOW_TS)
    assert line.startswith("Last backup: 2026-11-29 03:00 UTC ⚠ failed: disk full")
    assert "last good 2026-11-26 03:00 UTC" in line
    assert "⚠ last successful backup is 3.4 days old" in line


def test_status_line_none_and_never_ok():
    assert "none recorded yet" in backup.status_line(None, None, NOW_TS)
    failed = BackupResult(AT_3, "b", 0, False, "denied")
    assert "no successful backup yet" in backup.status_line(failed, None, NOW_TS)


def test_status_line_ok_but_stale():
    ok = BackupResult(NOW_TS - 40 * 3600, "a", 2048, True)
    line = backup.status_line(ok, ok, NOW_TS)
    assert "✓ 2.0 KB" in line and "⚠ last successful backup is 40 h old" in line


# ---------------------------------------------------------------- admin CLI
def test_admin_backup_and_verify(tmp_path, capsys):
    from arbiter import admin

    path = str(tmp_path / "arbiter.sqlite3")

    async def seed():
        d = await Database.open(path)
        await d.insert_message(msg("hi", channel=CHAN_A))
        await d.close()

    asyncio.run(seed())
    assert admin.main(["--db", path, "backup", "--keep", "3"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("OK: ") and "integrity ok" in out
    files = list((tmp_path / "backups").glob("arbiter-*.sqlite3"))
    assert len(files) == 1
    assert admin.main(["--db", path, "verify-backup", str(files[0])]) == 0
    out = capsys.readouterr().out
    assert f"schema v{len(MIGRATIONS)}" in out and "1 messages" in out
    garbage = tmp_path / "garbage.sqlite3"
    garbage.write_bytes(b"not a database at all" * 100)
    assert admin.main(["verify-backup", str(garbage)]) == 1
    assert capsys.readouterr().out.startswith("FAILED")
    # verify-backup must not migrate or otherwise modify the file it checks
    assert not list(tmp_path.glob("backups/pre-migrate-*"))


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_verify_legacy_wal_backup_in_readonly_dir(tmp_path):
    live = sqlite3.connect(tmp_path / "live.sqlite3")
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("CREATE TABLE schema_version (version INTEGER)")
    live.execute("INSERT INTO schema_version VALUES (3)")
    live.execute("CREATE TABLE messages (id INTEGER)")
    live.commit()
    ro_dir = tmp_path / "ro"
    ro_dir.mkdir()
    old = sqlite3.connect(ro_dir / "arbiter-20260101-030000.sqlite3")
    live.backup(old)  # old-style copy: stays in WAL mode
    old.close()
    live.close()
    ro_dir.chmod(0o555)
    try:
        v = backup.verify_backup(ro_dir / "arbiter-20260101-030000.sqlite3")
    finally:
        ro_dir.chmod(0o755)
    assert v.ok and v.schema_version == 3 and v.messages == 0


# ---------------------------------------------------------------- review fixes
def test_snapshot_completes_under_concurrent_writes(tmp_path):
    import threading

    src = tmp_path / "live.sqlite3"
    con = sqlite3.connect(src)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE t (x BLOB)")
    con.executemany("INSERT INTO t VALUES (?)", [(os.urandom(2000),) for _ in range(5000)])
    con.commit()
    con.close()
    stop = threading.Event()
    writes = 0

    def writer():
        nonlocal writes
        w = sqlite3.connect(src, timeout=5)
        while not stop.is_set():
            w.execute("INSERT INTO t VALUES (?)", (os.urandom(100),))
            w.commit()
            writes += 1
            time.sleep(0.002)
        w.close()

    th = threading.Thread(target=writer)
    th.start()
    try:
        time.sleep(0.02)
        started = time.monotonic()
        size = backup.snapshot(str(src), tmp_path / "bk" / "copy.sqlite3")
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        th.join()
    assert writes > 0 and size > 10_000_000
    assert elapsed < 10
    assert backup.integrity_check(tmp_path / "bk" / "copy.sqlite3") == "ok"


async def test_repeated_failed_migrations_keep_one_pre_migrate_copy(tmp_path, monkeypatch, caplog):
    path = tmp_path / "arbiter.sqlite3"
    caplog.set_level(logging.INFO, logger="arbiter.db")
    old = len(MIGRATIONS) - 1
    await make_old_db(path, monkeypatch, old)
    bdir = tmp_path / "bk"
    # Two stale copies for the same pair from earlier, broken releases: an empty one is not
    # reusable; a fresh snapshot replaces both.
    bdir.mkdir()
    (bdir / f"pre-migrate-v{old}-to-v{len(MIGRATIONS)}-20200101-000000Z.sqlite3").write_bytes(b"")
    other_pair = bdir / "pre-migrate-v1-to-v2-20200101-000000Z.sqlite3"
    other_pair.write_bytes(b"SQLite format 3\x00")
    monkeypatch.setattr(dbmod, "MIGRATIONS", [*MIGRATIONS[:old], "THIS IS NOT SQL;"])
    for _ in range(3):  # restart loop: snapshot ok, migration fails every time
        with pytest.raises(sqlite3.OperationalError):
            await Database.open(str(path), backup_dir=bdir)
        assert raw_version(path) == old
    files = list(bdir.glob(f"pre-migrate-v{old}-to-v{len(MIGRATIONS)}-*.sqlite3"))
    assert len(files) == 1 and files[0].stat().st_size > 0
    assert other_pair.exists()  # other from/to pairs are left alone
    assert caplog.text.count("reusing existing pre-migration backup") == 2
    monkeypatch.setattr(dbmod, "MIGRATIONS", MIGRATIONS)  # fixed release: migrates
    d = await Database.open(str(path), backup_dir=bdir)
    await d.close()
    assert raw_version(path) == len(MIGRATIONS)
    assert len(list(bdir.glob(f"pre-migrate-v{old}-to-v{len(MIGRATIONS)}-*"))) == 1


def test_stale_temp_files_swept_and_cleanup_covers_wal_shm(tmp_path, monkeypatch):
    src = tmp_path / "src.sqlite3"
    sqlite3.connect(src).execute("CREATE TABLE t (x)").connection.close()
    bdir = tmp_path / "bk"
    bdir.mkdir()
    old_t = time.time() - 2 * 3600
    stale = [
        bdir / ".arbiter-20260101-030000.sqlite3.tmp",
        bdir / ".arbiter-20260101-030000.sqlite3.tmp-wal",
        bdir / ".arbiter-20260101-030000.sqlite3.tmp-shm",
        bdir / ".pre-migrate-v3-to-v4-20260101-030000Z.sqlite3.tmp-journal",
    ]
    fresh = bdir / ".arbiter-20990101-030000.sqlite3.tmp"  # maybe a backup in progress
    for p in [*stale, fresh]:
        p.write_bytes(b"x")
    for p in stale:
        os.utime(p, (old_t, old_t))
    keeper = bdir / "arbiter-20260101-030000.sqlite3"
    keeper.write_bytes(b"real backup")
    os.utime(keeper, (old_t, old_t))
    backup.snapshot(str(src), bdir / "arbiter-20260102-030000.sqlite3")
    assert not any(p.exists() for p in stale)
    assert fresh.exists() and keeper.exists()
    # _cleanup removes every sidecar of a failed copy
    tmp = bdir / ".x.sqlite3.tmp"
    for suffix in ("", "-journal", "-wal", "-shm"):
        (bdir / f".x.sqlite3.tmp{suffix}").write_bytes(b"x")
    backup._cleanup(tmp)  # noqa: SLF001
    assert not list(bdir.glob(".x.sqlite3.tmp*"))


def test_admin_backup_empty_backup_keep(tmp_path, monkeypatch, capsys):
    from arbiter import admin

    path = str(tmp_path / "arbiter.sqlite3")
    monkeypatch.setenv("BACKUP_KEEP", "")
    assert admin.backup_keep_from_env() == 7
    assert admin.main(["--db", path, "backup"]) == 0
    assert capsys.readouterr().out.startswith("OK: ")
    monkeypatch.setenv("BACKUP_KEEP", "2")
    assert admin.backup_keep_from_env() == 2
    monkeypatch.setenv("BACKUP_KEEP", "lots")
    assert admin.backup_keep_from_env() == 7


def test_settings_empty_backup_keep(monkeypatch, tmp_path):
    from arbiter.config import Settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("BACKUP_KEEP", "")
    assert Settings().backup_keep == 7  # type: ignore[call-arg]
