from __future__ import annotations

from arbiter import healthcheck


def test_missing_file_is_unhealthy(tmp_path):
    ok, msg = healthcheck.check(tmp_path / "nope")
    assert not ok and "no heartbeat" in msg


def test_fresh_and_stale(tmp_path):
    p = tmp_path / "heartbeat"
    p.write_text("1000\n")
    assert healthcheck.check(p, now=1100)[0]
    assert not healthcheck.check(p, now=1000 + healthcheck.MAX_AGE_SECONDS + 1)[0]
    p.write_text("garbage")
    assert not healthcheck.check(p, now=1000)[0]


def test_path_from_env(monkeypatch, tmp_path):
    monkeypatch.delenv("HEARTBEAT_PATH", raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "x.sqlite3"))
    assert healthcheck.heartbeat_path() == tmp_path / "heartbeat"
    monkeypatch.setenv("HEARTBEAT_PATH", str(tmp_path / "hb"))
    assert healthcheck.heartbeat_path() == tmp_path / "hb"


def test_main_exit_codes(monkeypatch, tmp_path):
    import time

    hb = tmp_path / "hb"
    monkeypatch.setenv("HEARTBEAT_PATH", str(hb))
    assert healthcheck.main() == 1
    hb.write_text(str(time.time()))
    assert healthcheck.main() == 0


def test_bot_writes_heartbeat_file(tmp_path):
    """The heartbeat written by the bot is accepted by the healthcheck."""
    from types import SimpleNamespace

    from arbiter.bot import ArbiterBot

    fake = SimpleNamespace(settings=SimpleNamespace(effective_heartbeat_path=tmp_path / "d" / "hb"))
    ArbiterBot.write_heartbeat(fake)  # type: ignore[arg-type]
    assert healthcheck.check(tmp_path / "d" / "hb")[0]
