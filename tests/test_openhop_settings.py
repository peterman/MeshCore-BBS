"""Tests for editing all settings from the web page (openhop_bbs.settings)."""

import json

import pytest

from openhop_bbs import settings


@pytest.fixture
def cfg(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "connection": {"type": "tcp", "tcp": {"host": "127.0.0.1", "port": 5050}},
        "bbs": {"name": "", "language": "de", "rooms": {"names": ["lobby", "test"]},
                "storage": {"db_path": "bbs.db"}, "custom_key": 1},
        "mqtt": {"iata": "DRS", "brokers": [{"host": "broker.lan", "password": "s3cret"}]},
        "unknown_top": {"keep": True},
    }))
    return path


def _apply(cfg, data):
    raw = settings.apply(cfg, data)
    settings.save(cfg, raw)
    return settings.get_settings(cfg)["config"]


class TestGet:
    def test_effective_values_include_defaults(self, cfg):
        got = settings.get_settings(cfg)
        c = got["config"]
        assert c["connection"] == {"tcp": {"host": "127.0.0.1", "port": 5050, "keepalive": 60}}
        assert c["bbs"]["messaging"]["max_len"] == 150        # default
        assert c["bbs"]["rooms"]["names"] == ["lobby", "test"]
        assert c["openhop"]["web"]["port"] == 8091
        assert c["radio"]["frequency"] is None
        assert "weather" in got["choices"]["optional_commands"]
        assert "de" in got["choices"]["languages"]

    def test_mqtt_password_never_leaves(self, cfg):
        broker = settings.get_settings(cfg)["config"]["mqtt"]["brokers"][0]
        assert "password" not in broker and broker["password_set"] is True


class TestApply:
    def test_all_sections_round_trip_and_keep_unknown_keys(self, cfg):
        c = _apply(cfg, {
            "connection": {"tcp": {"host": "10.0.0.2", "port": 5051, "keepalive": 30}},
            "radio": {"frequency": 869.618, "bandwidth": 62.5, "spreading_factor": 8, "coding_rate": 8, "tx_power": ""},
            "bbs": {
                "name": "My BBS", "latitude": 51.0, "longitude": 13.6, "language": "en",
                "strings": {"No new messages.": "Nix Neues!"},
                "advert": {"enabled": True, "flood": False, "times": "21:00", "interval_hours": 6, "flood_scope": "de-sn"},
                "channels": [{"name": "#dresden", "times": "10:00", "text": "hi @[{name}]"}],
                "listen": {"channels": "#bbs", "commands": ["ping"], "rate_limit": 3},
                "rooms": {"names": "lobby, tech", "timeout": 30, "undo_window": 300},
                "messaging": {"max_len": 140, "inter_delay": 1.5, "inbox_notify_interval": 60,
                              "user_list_limit": 7, "read_limit": 4, "rate_limit": 8},
                "storage": {"post_ttl_days": 7, "signal_ttl_days": 10},
                "logging": {"level": "debug", "file": "bbs.log", "backup_count": 3},
                "features": {"commands": ["ping", "weather"], "plugins": {"weather": {"location": "Freital"}}},
            },
            "mqtt": {"iata": "drs", "brokers": [{"host": "broker.lan", "password": "", "port": 8883, "tls": True}]},
            "openhop": {"url": "http://127.0.0.1:8000/", "web": {"enabled": True, "bind": "0.0.0.0", "port": 8092}},
        })
        b = c["bbs"]
        assert c["connection"]["tcp"] == {"host": "10.0.0.2", "port": 5051, "keepalive": 30}
        assert c["radio"]["spreading_factor"] == 8 and c["radio"]["tx_power"] is None
        assert (b["name"], b["latitude"], b["language"]) == ("My BBS", 51.0, "en")
        assert b["strings"] == {"No new messages.": "Nix Neues!"}
        assert b["advert"]["interval_hours"] == 6.0 and b["advert"]["flood_scope"] == "de-sn"
        assert b["channels"][0]["name"] == "#dresden"
        assert b["listen"]["channels"] == ["#bbs"]
        assert b["rooms"] == {"names": ["lobby", "tech"], "timeout": 30, "undo_window": 300}
        assert b["messaging"]["max_len"] == 140 and b["messaging"]["inter_delay"] == 1.5
        assert b["storage"]["post_ttl_days"] == 7
        assert b["storage"]["db_path"].endswith("bbs.db")
        assert b["logging"]["level"] == "DEBUG" and b["logging"]["file"].endswith("bbs.log")
        assert b["features"]["commands"] == ["ping", "weather"]
        assert b["features"]["plugins"]["weather"]["location"] == "Freital"
        assert c["mqtt"]["iata"] == "DRS" and c["mqtt"]["brokers"][0]["tls"] is True
        assert c["openhop"] == {"url": "http://127.0.0.1:8000", "web": {"enabled": True, "bind": "0.0.0.0", "port": 8092}}
        raw = json.loads(cfg.read_text())
        assert raw["mqtt"]["brokers"][0]["password"] == "s3cret"   # empty field kept the password
        assert raw["unknown_top"] == {"keep": True} and raw["bbs"]["custom_key"] == 1

    def test_subset_leaves_other_sections_alone(self, cfg):
        before = json.loads(cfg.read_text())
        _apply(cfg, {"bbs": {"listen": {"channels": ["#bbs"], "commands": ["help"]}}})
        after = json.loads(cfg.read_text())
        assert after["connection"] == before["connection"] and after["mqtt"] == before["mqtt"]
        assert after["bbs"]["rooms"] == before["bbs"]["rooms"]

    def test_new_broker_password_replaces(self, cfg):
        _apply(cfg, {"mqtt": {"iata": "DRS", "brokers": [{"host": "other.lan", "password": "neu"}]}})
        assert json.loads(cfg.read_text())["mqtt"]["brokers"][0]["password"] == "neu"

    @pytest.mark.parametrize("data, msg", [
        ({"connection": {"tcp": {"host": "", "port": 1}}}, "host"),
        ({"connection": {"tcp": {"host": "x", "port": 70000}}}, "port"),
        ({"radio": {"frequency": 869.6}}, "together"),
        ({"radio": {"frequency": 869.6, "bandwidth": 62.5, "spreading_factor": 13, "coding_rate": 8}}, "spreading"),
        ({"bbs": {"latitude": 95}}, "latitude"),
        ({"bbs": {"language": "fr"}}, "language"),
        ({"bbs": {"name": "x" * 40}}, "32 bytes"),
        ({"bbs": {"advert": {"interval_hours": 0.5}}}, "at least 1 hour"),
        ({"bbs": {"advert": {"times": "25:00"}}}, "HH:MM"),
        ({"bbs": {"advert": {"flood_scope": "de sn"}}}, "scope"),
        ({"bbs": {"channels": [{"name": " "}]}}, "channel name"),
        ({"bbs": {"listen": {"commands": ["inbox"]}}}, "not allowed"),
        ({"bbs": {"rooms": {"names": ""}}}, "at least one room"),
        ({"bbs": {"rooms": {"names": "a b"}}}, "room names"),
        ({"bbs": {"messaging": {"max_len": 500}}}, "DM length"),
        ({"bbs": {"logging": {"level": "LOUD"}}}, "log level"),
        ({"bbs": {"logging": {"file": "/etc/passwd"}}}, "log file"),
        ({"bbs": {"features": {"commands": ["rm"]}}}, "unknown optional"),
        ({"mqtt": {"iata": "!", "brokers": []}}, "station code"),
        ({"mqtt": {"iata": "DRS", "brokers": [{"host": ""}]}}, "host"),
        ({"openhop": {"url": "ftp://x"}}, "openHop URL"),
        ({"bbs": "nope"}, "object"),
    ])
    def test_errors(self, cfg, data, msg):
        with pytest.raises(ValueError, match=msg):
            settings.apply(cfg, data)

    def test_inbound_scope(self, cfg):
        c = _apply(cfg, {"bbs": {"inbound_scope": "#DE-SN-DD, de-sn"}})
        assert c["bbs"]["inbound_scope"] == ["de-sn-dd", "de-sn"]
        assert c["bbs"]["inbound_scope_notify"] is False
        assert _apply(cfg, {"bbs": {"inbound_scope_notify": True}})["bbs"]["inbound_scope_notify"] is True
        with pytest.raises(ValueError, match="incoming scope"):
            settings.apply(cfg, {"bbs": {"inbound_scope": "de sn"}})

    def test_time_zone_option(self, cfg):
        c = _apply(cfg, {"bbs": {"features": {"commands": ["time"], "plugins": {"time": {"timezone": "Europe/Berlin"}}}}})
        assert c["bbs"]["features"]["plugins"]["time"]["timezone"] == "Europe/Berlin"
        with pytest.raises(ValueError, match="time zone"):
            settings.apply(cfg, {"bbs": {"features": {"commands": [], "plugins": {"time": {"timezone": "Mars/Base"}}}}})

    def test_db_path_is_not_editable(self, cfg):
        _apply(cfg, {"bbs": {"storage": {"db_path": "/tmp/evil.db", "post_ttl_days": 3}}})
        assert json.loads(cfg.read_text())["bbs"]["storage"]["db_path"] == "bbs.db"
