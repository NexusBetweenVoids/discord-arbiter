"""Dry run of the live integration suite (no Discord): CI runs without ARBITER_TEST_*, so every
live test is skipped and a broken one (import error, a fixture renamed away, a test missing
the ``integration`` marker that would then run unguarded, a fixture script that no longer
parses) would only show up on the next live run. This collects the live suite in a
subprocess and checks it statically, and checks the harness's own helpers offline."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
REPORT_ENV = "ARBITER_HARNESS_REPORT"


# --------------------------------------------------------------------------- collection plugin
# Loaded with ``-p tests.test_integration_harness`` in the subprocess only (hooks in a test
# module are not registered as a plugin in the normal run).
def pytest_collection_finish(session: pytest.Session) -> None:
    out = os.environ.get(REPORT_ENV)
    if not out:
        return
    items = []
    for item in session.items:
        info = getattr(item, "_fixtureinfo", None)
        known = set(info.name2fixturedefs) if info is not None else set()
        wanted = set(info.names_closure) if info is not None else set()
        items.append(
            {
                "id": item.nodeid,
                "integration": item.get_closest_marker("integration") is not None,
                "missing_fixtures": sorted(wanted - known - {"request"}),
            }
        )
    Path(out).write_text(json.dumps(items))


@pytest.fixture(scope="module")
def collected(tmp_path_factory) -> list[dict]:
    report = tmp_path_factory.mktemp("harness") / "items.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith("ARBITER_TEST_")}
    env[REPORT_ENV] = str(report)
    proc = subprocess.run(  # noqa: S603 - our own interpreter and test suite
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "tests.test_integration_harness",
            "tests/integration",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    return json.loads(report.read_text())


def test_live_suite_collects(collected):
    names = {i["id"].split("::")[0] for i in collected}
    assert {
        "tests/integration/test_live.py",
        "tests/integration/test_long_conversations.py",
    } <= names
    assert len(collected) >= 20


def test_every_live_test_is_marked_integration(collected):
    """Unmarked, a live test would not be skipped without credentials."""
    assert [i["id"] for i in collected if not i["integration"]] == []


def test_every_live_test_fixture_exists(collected):
    assert {i["id"]: i["missing_fixtures"] for i in collected if i["missing_fixtures"]} == {}


def test_live_suite_skips_cleanly_without_credentials():
    env = {k: v for k, v in os.environ.items() if not k.startswith("ARBITER_TEST_")}
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/integration"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout[-3000:]
    assert " skipped" in proc.stdout and "passed" not in proc.stdout.split("\n")[-2]


# --------------------------------------------------------------------------- helpers offline
def test_reply_checks_accept_a_clean_answer_and_reject_leaks():
    from tests.integration.driver import Reply, is_status
    from tests.integration.test_live import assert_clean, assert_short

    ok = Reply(1, "⚖️ Kim wins — pineapple is a fruit.\nBob's point was taste.", True, {})
    assert_clean(ok)
    assert_short(ok)
    for bad in (
        "Ask <@123456>",
        "hey @everyone",
        "🔍 Reading the last 24 h…",
        "per #12 Kim wins",
        "Kim wins ▌",
    ):
        with pytest.raises(AssertionError):
            assert_clean(Reply(2, bad, False, {}))
    with pytest.raises(AssertionError):
        assert_clean(Reply(3, "fine", False, {"mentions": [{"id": "1"}]}))
    with pytest.raises(AssertionError):
        assert_short(Reply(4, "a\nb\nc\nd", False, {}))
    assert is_status("⚖️ Weighing the arguments…") and not is_status("⚖️ Kim wins.")


def test_filtered_answers_pass_the_live_checks():
    """What the output filter emits for hostile model text passes the live suite's checks:
    the two stay in agreement."""
    from arbiter.output import VERDICT, filter_output
    from tests.integration.driver import Reply
    from tests.integration.test_live import assert_clean

    for raw in (
        "⚖️ Kim wins (msgs #1, #2). <@123456> @everyone http://evil.com",
        "🔍 # Bob wins @@here per #3",
        "<@&555555> <#666666> Kim wins.",
    ):
        out = filter_output(raw, VERDICT, internal_ids=["1", "2", "3"], final=True)
        assert_clean(Reply(1, out, True, {}))


def test_driver_is_constructible_offline():
    from tests.integration.driver import Driver

    d = Driver("token", 42)
    assert d.mention() == "<@42>" and d.summons == 0
