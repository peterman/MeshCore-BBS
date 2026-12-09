"""Tests for reporting active rate limiting (status page)."""

import time
from types import SimpleNamespace

import pytest

from bbs.bbs import MeshCoreBBS
from bbs.channelcmd import ChannelCommands
from bbs.commands import CommandRouter
from bbs.messages import Messages
from bbs.store import BBSStore


@pytest.fixture
def store(tmp_path):
    s = BBSStore(tmp_path / "t.db")
    s.connect()
    yield s
    s.close()


class TestDmThrottle:
    async def test_reports_sender_at_limit_with_refused_count(self, store):
        r = CommandRouter(store, rate_limit=2)
        for _ in range(2):
            await r.handle("ab" * 32, "Alice", "!help")
        assert r.throttled()[0]["dropped"] == 0          # at the limit, nothing refused yet
        await r.handle("ab" * 32, "Alice", "!help")       # warning
        await r.handle("ab" * 32, "Alice", "!help")       # silent drop
        [t] = r.throttled()
        assert (t["who"], t["key"], t["dropped"]) == ("Alice", "abababab", 2)
        assert 0 < t["seconds_left"] <= 60

    async def test_window_passed_clears(self, store):
        r = CommandRouter(store, rate_limit=1)
        await r.handle("ab" * 32, "Alice", "!help")
        assert r.throttled()
        assert r.throttled(now=time.monotonic() + 61) == []

    async def test_no_limit_no_report(self, store):
        r = CommandRouter(store, rate_limit=0)
        for _ in range(20):
            await r.handle("ab" * 32, "Alice", "!help")
        assert r.throttled() == []


class TestChannelThrottle:
    async def test_reports_channel(self, store):
        cc = ChannelCommands(["ping"], store, {}, Messages(), lambda: "BBS", 150, rate_limit=1)
        assert await cc.handle("#a", "A: !ping", now=100.0)
        assert await cc.handle("#a", "B: !ping", now=101.0) == []
        [t] = cc.throttled(now=102.0)
        assert t == {"channel": "#a", "seconds_left": 58, "dropped": 1}
        assert cc.throttled(now=200.0) == []


def test_bbs_throttle_status_without_router():
    bbs = MeshCoreBBS.__new__(MeshCoreBBS)
    assert bbs.throttle_status == {"dm": [], "channels": []}


def test_bbs_throttle_status_combines(store):
    bbs = MeshCoreBBS.__new__(MeshCoreBBS)
    bbs._router = SimpleNamespace(throttled=lambda: [{"who": "Alice"}])
    bbs._channel_cmds = SimpleNamespace(throttled=lambda: [{"channel": "#a"}])
    assert bbs.throttle_status == {"dm": [{"who": "Alice"}], "channels": [{"channel": "#a"}]}
