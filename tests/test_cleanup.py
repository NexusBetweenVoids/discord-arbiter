"""Integration-harness cleanup: allowlist guard, selection logic, permissions (no Discord)."""

from __future__ import annotations

import time

import pytest

from tests.integration import cleanup as cu
from tests.integration.driver import DiscordError

CH_A, CH_B = sorted(cu.ALLOWED_CHANNELS)
ME = 4242424242424242
OTHER = 5151515151515151
GUILD = 9090909090909090


def snowflake(ts: float, seq: int = 0) -> int:
    return (int(ts * 1000) - cu.DISCORD_EPOCH_MS) << 22 | seq


def m(mid, author, content="x"):
    return {"id": str(mid), "author": {"id": str(author)}, "content": content}


# ---------------------------------------------------------------- guard
def test_guard_allows_only_the_test_channels_and_their_threads():
    assert cu.guard(CH_A) == CH_A and cu.guard(str(CH_B)) == CH_B
    assert cu.guard(123456789, parent_id=CH_A) == 123456789
    for bad, parent in ((123456789, None), (123456789, 987654321), (GUILD, GUILD)):
        with pytest.raises(cu.NotAllowedError):
            cu.guard(bad, parent_id=parent)


def test_allowlist_is_exactly_the_two_test_channels():
    assert {1576609962581299230, 1576610059553734796} == cu.ALLOWED_CHANNELS


# ---------------------------------------------------------------- selection
def test_default_selects_tester_and_arbiter_messages_but_keeps_watch_notice():
    msgs = [
        m(1, ME),
        m(2, cu.ARBITER_ID),
        m(3, OTHER),
        m(4, cu.ARBITER_ID, cu.WATCH_NOTICE_PREFIX + " and its threads. …"),
        m(5, ME, "👁️ not quite the notice"),
    ]
    assert cu.select_messages(msgs, me_id=ME, delete_all=False) == [1, 2, 5]


def test_all_selects_everything_except_watch_notice():
    msgs = [m(1, ME), m(2, OTHER), m(3, cu.ARBITER_ID, cu.WATCH_NOTICE_PREFIX + "…"), m(4, 7)]
    assert cu.select_messages(msgs, me_id=ME, delete_all=True) == [1, 2, 4]


def test_watch_notice_prefix_matches_arbiter():
    from arbiter.commands import WATCH_NOTICE

    assert WATCH_NOTICE.startswith(cu.WATCH_NOTICE_PREFIX)


def test_thread_selection():
    def t(tid, *, parent=CH_A, owner=ME, name="arbiter-it r1 alias"):
        return {"id": str(tid), "parent_id": str(parent), "owner_id": str(owner), "name": name}

    threads = [
        t(1),
        t(2, parent=CH_B, name="arbiter-it r2 clarify"),
        t(3, owner=OTHER),  # someone else's thread
        t(4, name="real discussion"),  # not ours by name
        t(5, parent=111111111),  # outside the allowlist
        t(1),  # duplicate (active + archived listing)
        {"id": "6", "parent_id": None, "owner_id": str(ME), "name": "arbiter-it x"},
    ]
    assert cu.select_threads(threads, me_id=ME) == [1, 2]


def test_split_by_age_and_chunks():
    now = time.time()
    young = [snowflake(now - 3600, i) for i in range(3)]
    old = [snowflake(now - 20 * 86400, i) for i in range(2)]
    bulk, single = cu.split_by_age(young + old, now)
    assert bulk == young and single == old
    assert [len(c) for c in cu.chunks(list(range(250)))] == [100, 100, 50]


# ---------------------------------------------------------------- permissions
def perms(roles, overwrites, member_roles=("1",), owner=1):
    return cu.compute_permissions(
        guild_id=GUILD,
        owner_id=owner,
        member_id=ME,
        member_roles=member_roles,
        roles=roles,
        overwrites=overwrites,
    )


def test_permissions_via_channel_overwrites():
    roles = [{"id": str(GUILD), "permissions": "1024"}, {"id": "1", "permissions": "0"}]
    assert cu.missing_permissions(perms(roles, [])) == ["Manage Messages", "Manage Threads"]
    ow = [{"id": "1", "type": 0, "allow": str(cu.MANAGE_MESSAGES | cu.MANAGE_THREADS)}]
    assert cu.missing_permissions(perms(roles, ow)) == []
    deny_me = ow + [{"id": str(ME), "type": 1, "deny": str(cu.MANAGE_THREADS), "allow": "0"}]
    assert cu.missing_permissions(perms(roles, deny_me)) == ["Manage Threads"]


def test_admin_and_owner_have_everything():
    admin = [{"id": str(GUILD), "permissions": "0"}, {"id": "1", "permissions": "8"}]
    assert cu.missing_permissions(perms(admin, [])) == []
    assert cu.missing_permissions(perms([], [], member_roles=(), owner=ME)) == []


# ---------------------------------------------------------------- Cleaner with a fake driver
class FakeDriver:
    def __init__(self, *, perms_bits: int, messages, threads):
        self.me = {"id": str(ME)}
        self.perms_bits = perms_bits
        self.messages = messages
        self.threads = threads
        self.calls: list[tuple[str, str]] = []

    def whoami(self):
        return self.me

    def request(self, method, path, body=None):
        self.calls.append((method, path))
        if method == "GET" and path.startswith("/channels/") and path.count("/") == 2:
            cid = path.split("/")[2]
            return {"id": cid, "guild_id": str(GUILD), "permission_overwrites": []}
        if path == f"/guilds/{GUILD}":
            return {
                "owner_id": "1",
                "roles": [{"id": str(GUILD), "permissions": str(self.perms_bits)}],
            }
        if path.startswith(f"/guilds/{GUILD}/members/"):
            return {"roles": []}
        if path == f"/guilds/{GUILD}/threads/active":
            return {"threads": self.threads}
        if "/threads/archived/public" in path:
            return {"threads": [], "has_more": False}
        if method == "GET" and "/messages" in path:
            cid = int(path.split("/")[2])
            return self.messages.get(cid, [])
        if method in ("DELETE", "POST"):
            if "bulk-delete" in path and len(body["messages"]) > 100:
                raise DiscordError(400, "too many")
            return None
        raise AssertionError(path)


def test_cleaner_deletes_selected_only_within_allowlist(monkeypatch):
    monkeypatch.setattr(cu.time, "sleep", lambda _s: None)
    now = time.time()
    a_msgs = [
        m(snowflake(now - 60, 1), ME),
        m(snowflake(now - 50, 2), cu.ARBITER_ID),
        m(snowflake(now - 40, 3), OTHER),
        m(snowflake(now - 30 * 86400, 4), ME),  # too old for bulk delete
    ]
    threads = [
        {"id": "77", "parent_id": str(CH_A), "owner_id": str(ME), "name": "arbiter-it r x"},
        {"id": "78", "parent_id": "1", "owner_id": str(ME), "name": "arbiter-it r y"},
    ]
    drv = FakeDriver(
        perms_bits=cu.MANAGE_MESSAGES | cu.MANAGE_THREADS, messages={CH_A: a_msgs}, threads=threads
    )
    stats = cu.Cleaner(drv).run()
    assert stats.threads == 1 and stats.messages == 3 and stats.failed == 0
    deletes = [c for c in drv.calls if c[0] in ("DELETE", "POST")]
    assert ("DELETE", "/channels/77") in deletes
    assert ("POST", f"/channels/{CH_A}/messages/bulk-delete") in deletes
    assert ("DELETE", f"/channels/{CH_A}/messages/{a_msgs[3]['id']}") in deletes
    assert all(str(CH_A) in p or p == "/channels/77" for _, p in deletes)


def test_cleaner_skips_without_permissions(capsys):
    drv = FakeDriver(perms_bits=cu.MANAGE_MESSAGES, messages={CH_A: [m(1, ME)]}, threads=[])
    stats = cu.Cleaner(drv).run()
    assert stats.messages == 0 and sorted(stats.skipped_channels) == [CH_A, CH_B]
    out = capsys.readouterr().out
    assert "lacks Manage Threads" in out and "Manage Messages" not in out
    assert not [c for c in drv.calls if c[0] in ("DELETE", "POST")]


def test_cleaner_dry_run_deletes_nothing():
    drv = FakeDriver(
        perms_bits=cu.MANAGE_MESSAGES | cu.MANAGE_THREADS,
        messages={CH_B: [m(snowflake(time.time()), ME)]},
        threads=[],
    )
    stats = cu.Cleaner(drv, dry_run=True).run()
    assert stats.messages == 1
    assert not [c for c in drv.calls if c[0] in ("DELETE", "POST")]


def test_cleaner_refuses_foreign_channels():
    drv = FakeDriver(perms_bits=0, messages={}, threads=[])
    with pytest.raises(cu.NotAllowedError):
        cu.Cleaner(drv).run([123456789])
    with pytest.raises(cu.NotAllowedError):
        cu.Cleaner(drv).delete_messages(123456789, [1])
    assert drv.calls == []
