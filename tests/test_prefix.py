"""Configurable command prefix (bbs.command_prefix, bbs.listen.prefix)."""

import json
import re

import pytest

from bbs.channelcmd import ChannelCommands
from bbs.commands import CommandRouter
from bbs.config import load_config, valid_prefix
from bbs.messages import DE, Messages
from bbs.plugins import weather
from bbs.store import BBSStore
from openhop_bbs import settings


@pytest.fixture
def store(tmp_path):
    s = BBSStore(tmp_path / "bbs.db")
    s.connect()
    s.create_room("lobby", "config")
    yield s
    s.close()


def _router(store, prefix="!", optional=False, lang="en", cmds=("ping",)):
    return CommandRouter(store, messages=Messages(lang, prefix=prefix), additional_commands=list(cmds),
                         prefix=prefix, prefix_optional=optional)


async def _say(router, text):
    return (await router.handle("ab" * 32, "Alice", text)).messages


class TestValidPrefix:
    @pytest.mark.parametrize("ok", ["!", ".", "/", "!!", "#", " . "])
    def test_ok(self, ok):
        assert valid_prefix(ok) == ok.strip()

    @pytest.mark.parametrize("bad", ["", None, "a", "b!", "{", "@", "<", "&", "! !", "!!!!", 5])
    def test_bad(self, bad):
        assert valid_prefix(bad) is None


class TestMessages:
    def test_rewrites_template_only(self):
        m = Messages(prefix=".")
        assert m.t("Joined '{room}'. !read for new posts, !post <text> to write.", room="!x") \
            == "Joined '!x'. .read for new posts, .post <text> to write."
        assert m.t("Unknown command '!{cmd}'. Send !help.", cmd="!foo") == "Unknown command '.!foo'. Send .help."
        assert m.t("Done! Hi!there") == "Done! Hi!there"

    def test_override_and_backslash_safe(self):
        m = Messages(overrides={"Usage: !post <text>": "So: !post Text"}, prefix="/")
        assert m.t("Usage: !post <text>") == "So: /post Text"

    def test_no_german_text_keeps_a_stray_mark(self):
        m = Messages("de", prefix=".")
        for text in DE:
            kwargs = dict.fromkeys(re.findall(r"{(\w+)}", text), "1")
            assert not re.search(r"![a-z]", m.t(text, **kwargs)), text

    def test_using_prefix_is_temporary(self):
        m = Messages(prefix=".")
        with m.using_prefix("/"):
            assert m.t("Usage: !post <text>") == "Usage: /post <text>"
        assert m.t("Usage: !post <text>") == "Usage: .post <text>"


class TestDm:
    async def test_custom_prefix(self, store):
        r = _router(store, ".")
        assert "Joined 'lobby'. .read" in (await _say(r, ".join lobby"))[0]
        summary = (await _say(r, ".help"))[0]
        assert ".rooms" in summary and "!" not in summary
        assert (await _say(r, ".help .post"))[0].startswith(".post <text>")
        assert await _say(r, "!help") == ["Send .help for a list of commands."]
        assert await _say(r, ".nope") == ["Unknown command '.nope'. Send .help."]

    async def test_multi_char_prefix(self, store):
        assert "!!rooms" in (await _say(_router(store, "!!"), "!!help"))[0]

    async def test_prefix_required_by_default(self, store):
        assert await _say(_router(store), "rooms") == ["Send !help for a list of commands."]

    async def test_optional_prefix(self, store):
        r = _router(store, optional=True)
        assert await _say(r, "Rooms") == await _say(r, "!rooms")
        assert "Joined" in (await _say(r, "join lobby"))[0]

    async def test_optional_prefix_plain_text_gets_the_hint(self, store):
        r = _router(store, optional=True)
        hint = ["Send !help for a list of commands."]
        for text in ("hello there", "", "stats"):   # stats: not enabled
            assert await _say(r, text) == hint
        assert await _say(r, "!stats") == ["Unknown command '!stats'. Send !help."]


class TestChannel:
    def _cc(self, store, plugins=None):
        return ChannelCommands(["help", "ping", "weather"], store, plugins or {}, Messages(prefix="/"),
                               lambda: "BBS", 150, 0, prefix=".")

    async def test_own_prefix_and_dm_prefix_in_help(self, store):
        cc = self._cc(store)
        assert await cc.handle("#bbs", "Al: .help") == [
            "@[Al] Channel commands: .help .ping. More via DM to BBS: /help"]
        for text in ("Al: !ping", "Al: ping", "Al: /ping", "Al: ."):
            assert await cc.handle("#bbs", text) == []

    async def test_plugin_reply_shows_channel_prefix(self, store):
        m = Messages(prefix="/")
        cc = ChannelCommands(["weather"], store, {"weather": weather.plugin(None, "", m)}, m,
                             lambda: "BBS", 150, 0, prefix=".")
        assert await cc.handle("#bbs", "Al: .weather") == ["@[Al] Usage: .weather <location>"]


class TestConfig:
    def test_defaults_and_values(self, tmp_path):
        p = tmp_path / "c.yaml"
        p.write_text("bbs: {}\n")
        b = load_config(p).bbs
        assert (b.command_prefix, b.command_prefix_optional, b.listen.prefix) == ("!", False, "!")
        p.write_text("bbs:\n  command_prefix: '/'\n  command_prefix_optional: true\n  listen: {prefix: '.'}\n")
        b = load_config(p).bbs
        assert (b.command_prefix, b.command_prefix_optional, b.listen.prefix) == ("/", True, ".")

    def test_invalid_falls_back(self, tmp_path, caplog):
        p = tmp_path / "c.yaml"
        p.write_text("bbs:\n  command_prefix: 'x'\n  listen: {prefix: ''}\n")
        b = load_config(p).bbs
        assert (b.command_prefix, b.listen.prefix) == ("!", "!")
        assert "invalid command prefix" in caplog.text

    def test_web_settings(self, tmp_path):
        p = tmp_path / "config.json"
        p.write_text(json.dumps({"bbs": {}}))
        settings.save(p, settings.apply(p, {"bbs": {
            "command_prefix": "/", "command_prefix_optional": True, "listen": {"channels": "#b", "prefix": "."}}}))
        b = settings.get_settings(p)["config"]["bbs"]
        assert (b["command_prefix"], b["command_prefix_optional"], b["listen"]["prefix"]) == ("/", True, ".")
        for bad in ({"command_prefix": "x"}, {"command_prefix": ""}, {"listen": {"prefix": "@"}}):
            with pytest.raises(ValueError, match="prefix"):
                settings.apply(p, {"bbs": bad})
