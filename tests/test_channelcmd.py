"""Tests for !commands answered in channels (bbs.channelcmd)."""

import pytest

from bbs.channelcmd import ChannelCommands, chunk_bytes, split_sender
from bbs.messages import Messages
from bbs.plugin import CommandPlugin


class _Store:
    def get_stats(self):
        return {"users": 3, "posts": 7, "rooms": 2}


async def _weather(pubkey, name, arg):
    return [f"Wetter {arg or 'Dresden'}: 3°C"]


def _cc(commands=("help", "ping", "stats", "weather"), rate=4, lang="en", name="FTL M1-BBS", plugins=True):
    plug = {"weather": CommandPlugin("weather", "!weather", _weather)} if plugins else {}
    return ChannelCommands(list(commands), _Store(), plug, Messages(lang), lambda: name, 150, rate)


class TestParsing:
    def test_split_sender(self):
        assert split_sender("Alice: !ping") == ("Alice", "!ping")
        assert split_sender("Bob 📡: hi: there") == ("Bob 📡", "hi: there")
        assert split_sender("!ping") == ("", "!ping")

    def test_chunk_bytes_respects_limit_and_utf8(self):
        out = chunk_bytes(["ä" * 30, "b" * 10], 40)
        assert all(len(m.encode()) <= 40 for m in out)
        assert "".join(out).replace(" | ", "").count("ä") == 30


class TestCommands:
    async def test_ping_mentions_sender(self):
        out = await _cc().handle("#bbs", "Alice: !ping", {"snr": 6.5, "hops": 2}, now=0)
        assert out == ["@[Alice] pong — SNR 6.5 dB, 2 hops"]

    async def test_ping_without_signal(self):
        out = await _cc().handle("#bbs", "Alice: !ping", {"snr": None, "hops": 255}, now=0)
        assert out == ["@[Alice] pong — SNR ? dB, ? hops"]

    async def test_help_lists_enabled_commands_german(self):
        out = await _cc(lang="de").handle("#bbs", "Alice: !help", now=0)
        assert out[0].startswith("@[Alice] Kanal-Befehle: !help !ping !stats !weather")
        assert "FTL M1-BBS" in out[0]

    async def test_stats_and_plugin(self):
        cc = _cc()
        assert (await cc.handle("#bbs", "A: !stats", now=0)) == ["@[A] 3 users, 7 posts, 2 rooms"]
        assert (await cc.handle("#bbs", "A: !weather Leipzig", now=1)) == ["@[A] Wetter Leipzig: 3°C"]

    async def test_plugin_command_dropped_if_plugin_not_loaded(self):
        cc = _cc(plugins=False)
        assert "weather" not in cc.commands
        assert await cc.handle("#bbs", "A: !weather", now=0) == []

    @pytest.mark.parametrize("text", ["A: hello", "A: !read", "A: !inbox", "A: !msg x hi", ""])
    async def test_ignored(self, text):
        assert await _cc().handle("#bbs", text, now=0) == []

    async def test_own_messages_ignored(self):
        assert await _cc().handle("#bbs", "FTL M1-BBS: !ping", now=0) == []

    async def test_rate_limit_per_channel(self):
        cc = _cc(rate=2)
        assert await cc.handle("#a", "A: !ping", now=0)
        assert await cc.handle("#a", "A: !ping", now=1)
        assert await cc.handle("#a", "A: !ping", now=2) == []      # over the limit, silent
        assert await cc.handle("#b", "A: !ping", now=2)            # other channel unaffected
        assert await cc.handle("#a", "A: !ping", now=61)           # window passed

    async def test_replies_fit_the_channel_limit(self):
        async def long(pubkey, name, arg):
            return ["x" * 120, "y" * 120]
        cc = ChannelCommands(["solar"], _Store(), {"solar": CommandPlugin("solar", "!solar", long)},
                             Messages(), lambda: "FTL M1-BBS", 150, 4)
        out = await cc.handle("#bbs", "A: !solar", now=0)
        assert len(out) >= 2 and all(len(m.encode()) <= 150 - len(b"FTL M1-BBS") - 2 for m in out)
