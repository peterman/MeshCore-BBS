"""Tests for !info, !test (built-in) and !time (plugin) — DM and channel."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from bbs import extras
from bbs.channelcmd import ChannelCommands
from bbs.commands import CommandRouter
from bbs.messages import Messages
from bbs.plugins import time as time_plugin
from bbs.store import BBSStore


@pytest.fixture
def store(tmp_path):
    s = BBSStore(tmp_path / "t.db")
    s.connect()
    s.create_room("lobby", "config")
    yield s
    s.close()


class TestFormatting:
    def test_duration(self):
        assert extras.fmt_duration(59) == "0m"
        assert extras.fmt_duration(3 * 3600 + 5 * 60) == "3h 5m"
        assert extras.fmt_duration(2 * 86400 + 4 * 3600) == "2d 4h"

    def test_info_lines_german(self):
        lines = extras.info_lines(Messages("de").t, "FTL M1-BBS", {"users": 3, "posts": 7}, ["lobby", "test"], 7200, "0.3.2")
        assert lines == ["FTL M1-BBS v0.3.2 · läuft seit 2h 0m", "3 Nutzer, 7 Posts · Räume: lobby, test"]

    def test_info_without_version(self):
        assert extras.info_lines(Messages().t, "BBS", {}, [], 0)[0] == "BBS · up 0m"

    def test_test_line(self):
        t = Messages().t
        assert extras.test_line(t, "hello", {"snr": 6.5, "rssi": -90, "hops": 2}) == \
            "Test OK: 'hello' · SNR 6.5 dB · RSSI -90 dBm · 2 hops"
        assert extras.test_line(t, "", None) == "Test OK"
        assert extras.test_line(t, "", {"snr": 1, "hops": 255}) == "Test OK · SNR 1 dB"
        assert extras.test_line(t, "x" * 100, None).endswith("…'")


class TestDm:
    def _router(self, store, cmds):
        return CommandRouter(store, additional_commands=cmds, bbs_name=lambda: "My BBS", rooms=["lobby"])

    async def test_info(self, store):
        res = await self._router(store, ["info"]).handle("aa" * 32, "Alice", "!info")
        assert res.messages[0].startswith("My BBS")
        assert "rooms: lobby" in " ".join(res.messages)

    async def test_test_with_signal(self, store):
        res = await self._router(store, ["test"]).handle("aa" * 32, "Alice", "!test 123", signal_info={"snr": 5, "rssi": -100, "hops": 1})
        assert res.messages == ["Test OK: '123' · SNR 5 dB · RSSI -100 dBm · 1 hops"]

    async def test_disabled_is_unknown(self, store):
        res = await self._router(store, []).handle("aa" * 32, "Alice", "!info")
        assert "Unknown command" in res.messages[0]


class TestTimePlugin:
    def test_format_with_zone(self):
        now = datetime(2026, 12, 9, 12, 45, tzinfo=UTC)
        assert time_plugin.format_now(now, ZoneInfo("Europe/Berlin")) == "2026-12-09 13:45 CET (12:45 UTC)"

    def test_format_utc_only(self):
        now = datetime(2026, 12, 9, 12, 45, tzinfo=UTC)
        assert time_plugin.format_now(now, UTC) == "2026-12-09 12:45 UTC"

    async def test_create_and_bad_zone(self, caplog):
        p = time_plugin.create({"timezone": "Mars/Olympus"}, Messages())
        assert "unknown zone" in caplog.text
        assert "UTC" in (await p.handler("", "", ""))[0]


class TestChannel:
    def _cc(self, store, commands):
        plugins = {"time": time_plugin.create({"timezone": "Europe/Berlin"}, Messages())}
        return ChannelCommands(commands, store, plugins, Messages(), lambda: "FTL M1-BBS", 150, 0, rooms=["lobby"])

    async def test_info_test_time(self, store):
        cc = self._cc(store, ["info", "test", "time"])
        info = await cc.handle("#bbs", "Alice: !info", now=0)
        assert info[0].startswith("@[Alice] FTL M1-BBS")
        test = await cc.handle("#bbs", "Alice: !test hi", {"snr": 7.0, "hops": 3}, now=1)
        assert test == ["@[Alice] Test OK: 'hi' · SNR 7.0 dB · 3 hops"]
        tm = await cc.handle("#bbs", "Alice: !time", now=2)
        assert tm[0].startswith("@[Alice] 20") and "UTC" in tm[0]

    def test_time_dropped_without_plugin(self, store):
        cc = ChannelCommands(["time", "test"], store, {}, Messages(), lambda: "x", 150, 0)
        assert cc.commands == ["test"]
