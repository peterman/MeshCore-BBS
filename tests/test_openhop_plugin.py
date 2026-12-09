"""Tests for the openHop plugin packaging and launcher — no radio, no network."""

import asyncio
import json
import tomllib
from pathlib import Path

import pytest

import openhop_bbs.__main__ as launcher
from bbs.config import load_config
from openhop_bbs import PLUGIN_ID

_ROOT = Path(__file__).resolve().parents[1]
_MANIFEST = json.loads((_ROOT / "openhop" / "openhop-plugin.json").read_text())
_DEFAULTS = json.loads((_ROOT / "openhop" / "config.default.json").read_text())
_PYPROJECT = tomllib.loads((_ROOT / "pyproject.toml").read_text())


class TestPackagingConsistency:
    def test_manifest_matches_pyproject(self):
        project = _PYPROJECT["project"]
        assert _MANIFEST["schema"] == 1
        assert _MANIFEST["id"] == PLUGIN_ID
        assert _MANIFEST["version"] == project["version"]
        entry = _MANIFEST["runtime"]["entrypoint"]
        assert project["scripts"][entry] == "openhop_bbs.__main__:run"

    def test_manifest_has_a_short_description(self):
        # openHop shows the description on its Plugins page and searches it.
        description = _MANIFEST["description"]
        assert isinstance(description, str)
        assert description.strip()
        assert len(description) <= 300
        assert "\n" not in description

    def test_data_files_target_the_plugin_id(self):
        data_files = _PYPROJECT["tool"]["setuptools"]["data-files"]
        assert f"share/openhop/plugins/{PLUGIN_ID}" in data_files

    def test_ui_entry_is_packaged(self):
        # openHop extracts the wheel members below a "ui" path segment into
        # the release dir and serves manifest ui.entry from there.
        entry = _MANIFEST["ui"]["entry"]
        assert entry == "ui/index.html"
        assert _MANIFEST["ui"]["type"] == "application"
        data_files = _PYPROJECT["tool"]["setuptools"]["data-files"]
        assert data_files[f"share/openhop/plugins/{PLUGIN_ID}/ui"] == ["openhop/ui/index.html"]
        assert (_ROOT / "openhop" / "ui" / "index.html").is_file()

    def test_default_config_web_section_matches_launcher_defaults(self):
        assert _DEFAULTS["openhop"] == launcher.PLUGIN_DEFAULTS["openhop"]

    def test_plugin_keeps_the_companion_name_by_default(self):
        # openHop manages the companion's name; the plugin must not rename it.
        assert _DEFAULTS["bbs"]["name"] == ""
        assert launcher.PLUGIN_DEFAULTS["bbs"]["name"] == ""

    def test_dependencies_match_requirements_txt(self):
        reqs = [
            line.strip()
            for line in (_ROOT / "requirements.txt").read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        assert _PYPROJECT["project"]["dependencies"] == reqs

    def test_default_config_loads(self, tmp_path):
        path = launcher.build_config(_DEFAULTS, tmp_path)
        effective = tmp_path / "x.yaml"
        effective.write_text(json.dumps(path))
        cfg = load_config(effective)
        assert cfg.connection.type == "tcp"
        assert cfg.connection.tcp.port == 5000
        assert cfg.bbs.storage.db_path == str(tmp_path / "bbs.db")


class TestBuildConfig:
    def test_empty_config_gets_plugin_defaults(self, tmp_path):
        cfg = launcher.build_config({}, tmp_path)
        assert cfg["connection"] == {"type": "tcp", "tcp": {"host": "127.0.0.1", "port": 5000, "keepalive": 60}}
        assert cfg["bbs"]["storage"]["db_path"] == str(tmp_path / "bbs.db")
        assert cfg["bbs"]["logging"]["file"] == ""

    def test_user_values_win_and_merge_deeply(self, tmp_path):
        cfg = launcher.build_config(
            {"connection": {"tcp": {"port": 5001}}, "bbs": {"name": "X", "rooms": {"names": ["a"]}}},
            tmp_path,
        )
        assert cfg["connection"]["type"] == "tcp"
        assert cfg["connection"]["tcp"] == {"host": "127.0.0.1", "port": 5001, "keepalive": 60}
        assert cfg["bbs"]["name"] == "X"
        assert cfg["bbs"]["rooms"] == {"names": ["a"]}

    def test_relative_paths_are_anchored_at_data_dir(self, tmp_path):
        cfg = launcher.build_config(
            {"bbs": {"storage": {"db_path": "db/bbs.db"}, "logging": {"file": "bbs.log"}}}, tmp_path
        )
        assert cfg["bbs"]["storage"]["db_path"] == str(tmp_path / "db" / "bbs.db")
        assert cfg["bbs"]["logging"]["file"] == str(tmp_path / "bbs.log")

    def test_absolute_paths_are_kept(self, tmp_path):
        cfg = launcher.build_config({"bbs": {"storage": {"db_path": "/srv/bbs.db"}}}, tmp_path)
        assert cfg["bbs"]["storage"]["db_path"] == "/srv/bbs.db"

    def test_defaults_are_not_mutated(self, tmp_path):
        launcher.build_config({"connection": {"tcp": {"port": 1}}}, tmp_path)
        assert launcher.PLUGIN_DEFAULTS["connection"]["tcp"]["port"] == 5000


class TestReadPluginConfig:
    def test_missing_file(self, tmp_path):
        assert launcher.read_plugin_config(tmp_path) == {}

    def test_invalid_json(self, tmp_path):
        (tmp_path / "config.json").write_text("{nope")
        assert launcher.read_plugin_config(tmp_path) == {}

    def test_non_object(self, tmp_path):
        (tmp_path / "config.json").write_text("[1, 2]")
        assert launcher.read_plugin_config(tmp_path) == {}

    def test_effective_config_round_trip(self, tmp_path):
        (tmp_path / "config.json").write_text(
            json.dumps({"bbs": {"name": "Plugin BBS"}, "connection": {"tcp": {"host": "10.0.0.5"}}})
        )
        path, plugin_opts = launcher.write_effective_config(tmp_path)
        assert path == tmp_path / "bbs-effective.yaml"
        cfg = load_config(path)
        assert cfg.bbs.name == "Plugin BBS"
        assert cfg.connection.tcp.host == "10.0.0.5"
        assert cfg.bbs.storage.db_path == str(tmp_path / "bbs.db")
        # The plugin-only section is split off and never reaches the BBS config.
        assert "openhop" not in path.read_text()
        assert plugin_opts["web"]["port"] == 8091
        assert plugin_opts["url"] == "http://127.0.0.1:8000"

    def test_plugin_options_can_be_overridden(self, tmp_path):
        (tmp_path / "config.json").write_text(json.dumps({"openhop": {"web": {"port": 9000, "enabled": False}}}))
        _, plugin_opts = launcher.write_effective_config(tmp_path)
        assert plugin_opts["web"] == {"enabled": False, "bind": "0.0.0.0", "port": 9000}


class _FakeBBS:
    """Stands in for MeshCoreBBS; behaviour is scripted per instance."""

    script: list[str] = []
    starts = 0

    name = "Fake BBS"

    def __init__(self, cfg) -> None:
        pass

    async def start(self) -> None:
        type(self).starts += 1
        action = type(self).script.pop(0) if type(self).script else "block"
        if action == "raise":
            raise RuntimeError("companion unreachable")
        if action == "return":
            return
        await asyncio.Event().wait()


@pytest.fixture
def fake_bbs(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "MeshCoreBBS", _FakeBBS)
    monkeypatch.setattr(launcher, "_RETRY_FIRST", 0.0)
    _FakeBBS.script, _FakeBBS.starts = [], 0
    path = tmp_path / "c.yaml"
    path.write_text(json.dumps(launcher.build_config({}, tmp_path)))
    return path


class TestServe:
    async def test_failures_and_disconnects_are_retried(self, fake_bbs):
        _FakeBBS.script = ["raise", "return", "block"]
        stopping = asyncio.Event()
        task = asyncio.create_task(launcher.serve(fake_bbs, stopping))
        for _ in range(50):
            await asyncio.sleep(0)
        assert _FakeBBS.starts == 3
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_stop_request_ends_the_loop(self, fake_bbs):
        _FakeBBS.script = ["return"]
        stopping = asyncio.Event()
        stopping.set()
        await asyncio.wait_for(launcher.serve(fake_bbs, stopping), 1)
        assert _FakeBBS.starts == 1

    async def test_reload_restarts_immediately(self, fake_bbs):
        _FakeBBS.script = ["block", "block"]
        stopping, reload = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(launcher.serve(fake_bbs, stopping, None, reload))
        for _ in range(20):
            await asyncio.sleep(0)
        assert _FakeBBS.starts == 1
        reload.set()
        for _ in range(20):
            await asyncio.sleep(0)
        assert _FakeBBS.starts == 2
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
