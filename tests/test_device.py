"""Tests for device.apply_device_name — no radio involved."""

from types import SimpleNamespace

from meshcore import EventType

from bbs.device import apply_device_name


class _FakeCommands:
    def __init__(self, fail: bool = False) -> None:
        self.names: list[str] = []
        self.fail = fail

    async def set_name(self, name: str):
        self.names.append(name)
        kind = EventType.ERROR if self.fail else EventType.OK
        return SimpleNamespace(type=kind, payload="nope" if self.fail else {})


def _mc(device_name: str = "Companion X", fail: bool = False):
    return SimpleNamespace(commands=_FakeCommands(fail), self_info={"name": device_name})


class TestApplyDeviceName:
    async def test_configured_name_is_set(self):
        mc = _mc()
        assert await apply_device_name(mc, "My BBS") == "My BBS"
        assert mc.commands.names == ["My BBS"]

    async def test_empty_name_keeps_device_name(self):
        mc = _mc("FTL M1-BBS")
        assert await apply_device_name(mc, "") == "FTL M1-BBS"
        assert mc.commands.names == []

    async def test_empty_name_without_self_info(self):
        mc = SimpleNamespace(commands=_FakeCommands(), self_info=None)
        assert await apply_device_name(mc, "") == ""
        assert mc.commands.names == []

    async def test_failed_set_still_returns_configured_name(self):
        mc = _mc(fail=True)
        assert await apply_device_name(mc, "My BBS") == "My BBS"
