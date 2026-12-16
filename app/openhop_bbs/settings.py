"""Read and change every BBS setting in the plugin's config.json from the web page.

config.json belongs to the plugin (openHop's Settings dialog edits the same
file). The page gets the EFFECTIVE values — defaults included, produced by
the same loader the BBS uses — and sends back any subset of sections:

    connection.tcp   host, port, keepalive
    radio            frequency, bandwidth, spreading_factor, coding_rate, tx_power
    bbs              name, latitude, longitude, language, strings,
                     command_prefix(_optional), advert, channels, listen, rooms, messaging,
                     storage (TTLs; db_path stays fixed), logging, features
    mqtt             iata, brokers
    openhop          url, web (enabled, bind, port) — active after a plugin restart

Every value is checked with a readable error (ValueError); the merged result
is then loaded once exactly like the BBS would load it. Keys the page does
not know are kept untouched. MQTT passwords are never sent to the page: an
empty password field keeps the stored one.
"""

import copy
import json
import logging
import os
import pkgutil
import re
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

import bbs.plugins
from bbs.commands import BUILTIN_OPTIONAL_COMMANDS
from bbs.config import (
    _LOG_LEVELS,
    CHANNEL_COMMANDS,
    ChannelConfig,
    _valid_interval_hours,
    _valid_times,
    load_config,
    valid_prefix,
)
from bbs.messages import SUPPORTED_LANGUAGES
from openhop_bbs.pluginconfig import build_config

_SCOPE_RE = re.compile(r"^[a-z0-9-]{0,32}$")
_ROOM_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")


# -- reading --------------------------------------------------------------

def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return data if isinstance(data, dict) else {}


def _effective(raw: dict[str, Any], data_dir: Path) -> dict[str, Any]:
    """Load `raw` exactly like the launcher does; return the BBS config as a dict."""
    cfg = build_config(raw, data_dir)
    cfg.pop("openhop", None)
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True)
        tmp = f.name
    try:
        logging.disable(logging.WARNING)
        return asdict(load_config(tmp))
    finally:
        logging.disable(logging.NOTSET)
        os.unlink(tmp)


def plugin_commands() -> list[str]:
    return sorted(m.name for m in pkgutil.iter_modules(bbs.plugins.__path__))


def get_settings(path: Path) -> dict[str, Any]:
    raw = _read(path)
    eff = _effective(raw, path.parent)
    openhop = build_config(raw, path.parent).get("openhop", {})
    for broker in eff["mqtt"]["brokers"]:
        broker["password_set"] = bool(broker.pop("password", ""))
    eff["connection"] = {"tcp": eff["connection"]["tcp"]}  # serial/ble are not used by the plugin
    return {
        "config": {**eff, "openhop": openhop},
        "choices": {
            "languages": list(SUPPORTED_LANGUAGES),
            "log_levels": list(_LOG_LEVELS),
            "optional_commands": sorted(BUILTIN_OPTIONAL_COMMANDS) + plugin_commands(),
            "listen_commands": list(CHANNEL_COMMANDS),
        },
    }


# -- field checks ---------------------------------------------------------

def _bool(v: Any) -> bool:
    return v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")


def _int(v: Any, label: str, lo: int, hi: int | None = None) -> int:
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        raise ValueError(f"{label}: whole number expected") from None
    if n < lo or (hi is not None and n > hi):
        raise ValueError(f"{label}: {lo}" + (f"–{hi}" if hi is not None else " or more"))
    return n


def _float(v: Any, label: str, lo: float, hi: float) -> float:
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{label}: number expected") from None
    if not lo <= n <= hi:
        raise ValueError(f"{label}: {lo:g}–{hi:g}")
    return n


def _opt(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.replace(";", ",").replace("\n", ",").split(",")]
    return [str(x).strip() for x in (raw or []) if str(x).strip()]


def _times(raw: Any, label: str) -> list[str]:
    items = _list(raw)
    times = _valid_times(items, label)
    if len(times) != len(items):
        raise ValueError(f"{label}: use HH:MM (UTC), e.g. 09:00, 21:30")
    return sorted(set(times))


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _section(data: dict[str, Any], key: str) -> dict[str, Any] | None:
    v = data.get(key)
    if v is None:
        return None
    if not isinstance(v, dict):
        raise ValueError(f"{key} must be an object")
    return v


# -- per-section validation (returns the config.json fragment) ------------

def _v_connection(c: dict[str, Any]) -> dict[str, Any]:
    tcp = c.get("tcp") or {}
    host = str(tcp.get("host", "")).strip()
    if not host:
        raise ValueError("companion host is required")
    return {"type": "tcp", "tcp": {
        "host": host,
        "port": _int(tcp.get("port"), "companion port", 1, 65535),
        "keepalive": _int(tcp.get("keepalive", 0), "keepalive", 0, 3600),
    }}


def _v_radio(r: dict[str, Any]) -> dict[str, Any]:
    four = ("frequency", "bandwidth", "spreading_factor", "coding_rate")
    given = [k for k in four if not _opt(r.get(k))]
    if given and len(given) != 4:
        raise ValueError("radio: set frequency, bandwidth, SF and CR together — or none")
    out: dict[str, Any] = {k: None for k in four}
    if given:
        out["frequency"] = _float(r["frequency"], "frequency (MHz)", 100, 1000)
        out["bandwidth"] = _float(r["bandwidth"], "bandwidth (kHz)", 7.8, 500)
        out["spreading_factor"] = _int(r["spreading_factor"], "spreading factor", 5, 12)
        out["coding_rate"] = _int(r["coding_rate"], "coding rate", 5, 8)
    out["tx_power"] = None if _opt(r.get("tx_power")) else _int(r["tx_power"], "TX power (dBm)", -9, 30)
    return out


def _v_advert(a: dict[str, Any]) -> dict[str, Any]:
    try:
        interval = float(a.get("interval_hours", 0) or 0)
    except (TypeError, ValueError):
        raise ValueError("interval: number of hours, 0 = off") from None
    if 0 < interval < 1:
        raise ValueError("interval: at least 1 hour (or 0 = off)")
    scope = str(a.get("flood_scope", "") or "").strip().lower()
    if not _SCOPE_RE.match(scope):
        raise ValueError("scope: lowercase letters, digits and '-', e.g. de-sn-dd (empty = none)")
    return {
        "enabled": _bool(a.get("enabled")),
        "flood": _bool(a.get("flood")),
        "times": _times(a.get("times", []), "advert times"),
        "interval_hours": _valid_interval_hours(interval),
        "flood_scope": scope,
    }


def _v_channels(chans: Any) -> list[dict[str, Any]]:
    if not isinstance(chans, list):
        raise ValueError("channel announcements must be a list")
    out = []
    for c in chans:
        if not isinstance(c, dict) or not str(c.get("name", "")).strip():
            raise ValueError("every announcement needs a channel name")
        name = str(c["name"]).strip()
        out.append({
            "name": name,
            "times": _times(c.get("times", []), f"times for {name}"),
            "text": str(c.get("text", "")).strip() or ChannelConfig.text,
        })
    return out


def _prefix(raw: Any, label: str) -> str:
    prefix = valid_prefix(raw)
    if prefix is None:
        raise ValueError(f"{label}: 1–3 characters out of ! . / # $ % * + = ? ~ ^ : ; , | _ -")
    return prefix


def _v_listen(raw: dict[str, Any]) -> dict[str, Any]:
    commands = [c.lstrip("!").lower() for c in _list(raw.get("commands"))]
    bad = [c for c in commands if c not in CHANNEL_COMMANDS]
    if bad:
        raise ValueError(f"channel commands not allowed: {', '.join(bad)}")
    return {
        "channels": _list(raw.get("channels")),
        "commands": list(dict.fromkeys(commands)),
        "rate_limit": _int(raw.get("rate_limit", 4), "channel replies per minute", 0, 60),
        "prefix": _prefix(raw.get("prefix", "!"), "channel command prefix"),
    }


def _v_bbs(b: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "name" in b:
        name = str(b["name"] or "").strip()
        if len(name.encode()) > 32:
            raise ValueError("name: at most 32 bytes")
        out["name"] = name
    if "latitude" in b or "longitude" in b:
        out["latitude"] = _float(b.get("latitude", 0) or 0, "latitude", -90, 90)
        out["longitude"] = _float(b.get("longitude", 0) or 0, "longitude", -180, 180)
    if "language" in b:
        if b["language"] not in SUPPORTED_LANGUAGES:
            raise ValueError(f"language: one of {', '.join(SUPPORTED_LANGUAGES)}")
        out["language"] = b["language"]
    if "strings" in b:
        s = b["strings"] or {}
        if not isinstance(s, dict):
            raise ValueError("text overrides must be an object")
        out["strings"] = {str(k): str(v) for k, v in s.items() if str(k).strip() and str(v).strip()}
    if "command_prefix" in b:
        out["command_prefix"] = _prefix(b["command_prefix"], "command prefix")
    if "command_prefix_optional" in b:
        out["command_prefix_optional"] = _bool(b["command_prefix_optional"])
    if "advert" in b:
        out["advert"] = {**_dict(current.get("advert")), **_v_advert(b["advert"] or {})}
    if "channels" in b:
        out["channels"] = _v_channels(b["channels"])
    if "listen" in b:
        out["listen"] = _v_listen(b["listen"] or {})
    if "inbound_scope" in b:
        scopes = [x.lstrip("#").lower() for x in _list(b["inbound_scope"])]
        bad = [x for x in scopes if not _SCOPE_RE.match(x) or not x]
        if bad:
            raise ValueError(f"incoming scope: region names like de-sn-dd ({', '.join(bad)})")
        out["inbound_scope"] = list(dict.fromkeys(scopes))
    if "inbound_scope_notify" in b:
        out["inbound_scope_notify"] = _bool(b["inbound_scope_notify"])
    if "rooms" in b:
        r = b["rooms"] or {}
        names = _list(r.get("names"))
        if not names:
            raise ValueError("rooms: at least one room")
        bad = [n for n in names if not _ROOM_RE.match(n)]
        if bad:
            raise ValueError(f"room names: letters, digits, _ and - only ({', '.join(bad)})")
        out["rooms"] = {
            "names": list(dict.fromkeys(names)),
            "timeout": _int(r.get("timeout", 60), "room timeout (min)", 0),
            "undo_window": _int(r.get("undo_window", 600), "undo window (s)", 0),
        }
    if "messaging" in b:
        m = b["messaging"] or {}
        out["messaging"] = {
            "max_len": _int(m.get("max_len", 150), "max. DM length (bytes)", 40, 200),
            "inter_delay": _float(m.get("inter_delay", 2.0), "pause between DMs (s)", 0, 30),
            "inbox_notify_interval": _int(m.get("inbox_notify_interval", 120), "inbox reminder (min)", 0),
            "user_list_limit": _int(m.get("user_list_limit", 5), "!users entries", 1, 50),
            "read_limit": _int(m.get("read_limit", 5), "!read posts", 0, 100),
            "rate_limit": _int(m.get("rate_limit", 10), "commands per user and minute", 0, 120),
        }
    if "storage" in b:
        st = b["storage"] or {}
        # db_path is deliberately not editable: changing it would "lose" all data.
        out["storage"] = {
            **_dict(current.get("storage")),
            "post_ttl_days": _int(st.get("post_ttl_days", 14), "post retention (days)", 0),
            "signal_ttl_days": _int(st.get("signal_ttl_days", 30), "signal history (days)", 0),
        }
    if "logging" in b:
        lg = b["logging"] or {}
        level = str(lg.get("level", "INFO")).upper()
        if level not in _LOG_LEVELS:
            raise ValueError(f"log level: one of {', '.join(_LOG_LEVELS)}")
        file = str(lg.get("file", "") or "").strip()
        if file and (file.startswith("/") or ".." in Path(file).parts):
            raise ValueError("log file: a name inside the plugin data folder, e.g. bbs.log (empty = plugin log only)")
        out["logging"] = {"file": file, "level": level,
                          "backup_count": _int(lg.get("backup_count", 7), "log files kept", 0, 365)}
    if "features" in b:
        f = b["features"] or {}
        known = set(BUILTIN_OPTIONAL_COMMANDS) | set(plugin_commands())
        commands = [c.lstrip("!").lower() for c in _list(f.get("commands"))]
        bad = [c for c in commands if c not in known]
        if bad:
            raise ValueError(f"unknown optional commands: {', '.join(bad)}")
        plugins = copy.deepcopy(_dict(_dict(current.get("features")).get("plugins")))
        given = _dict(f.get("plugins"))
        weather = _dict(given.get("weather"))
        if "location" in weather:
            plugins.setdefault("weather", {})["location"] = str(weather["location"] or "").strip()
        clock = _dict(given.get("time"))
        if "timezone" in clock:
            zone = str(clock["timezone"] or "").strip()
            if zone:
                try:
                    ZoneInfo(zone)
                except (ZoneInfoNotFoundError, ValueError):
                    raise ValueError(f"time zone: unknown zone {zone!r}, e.g. Europe/Berlin") from None
            plugins.setdefault("time", {})["timezone"] = zone
        out["features"] = {"commands": list(dict.fromkeys(commands)), "plugins": plugins}
    return out


def _v_mqtt(m: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    iata = str(m.get("iata", "LOC") or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2,8}", iata):
        raise ValueError("MQTT station code: 2–8 letters/digits, e.g. DRS")
    raw_old = current.get("brokers")
    old: list[Any] = raw_old if isinstance(raw_old, list) else []
    brokers = []
    for i, b in enumerate(m.get("brokers") or []):
        if not isinstance(b, dict):
            raise ValueError("MQTT broker entries must be objects")
        host = str(b.get("host", "")).strip()
        if not host:
            raise ValueError("every MQTT broker needs a host")
        password = str(b.get("password", "") or "")
        if not password and i < len(old) and isinstance(old[i], dict) and old[i].get("host") == host:
            password = str(old[i].get("password", ""))  # empty field = keep the stored password
        brokers.append({
            "enabled": _bool(b.get("enabled", True)),
            "host": host,
            "port": _int(b.get("port", 1883), f"MQTT port ({host})", 1, 65535),
            "username": str(b.get("username", "") or ""),
            "password": password,
            "tls": _bool(b.get("tls")),
            "tls_verify": _bool(b.get("tls_verify", True)),
            "qos": _int(b.get("qos", 0), f"MQTT QoS ({host})", 0, 2),
            "retain": _bool(b.get("retain")),
            "keepalive": _int(b.get("keepalive", 60), f"MQTT keepalive ({host})", 5, 3600),
        })
    return {"iata": iata, "brokers": brokers}


def _v_openhop(o: dict[str, Any]) -> dict[str, Any]:
    url = str(o.get("url", "")).strip().rstrip("/")
    if not re.match(r"^https?://", url):
        raise ValueError("openHop URL: http(s)://host:port")
    web = o.get("web") or {}
    return {"url": url, "web": {
        "enabled": _bool(web.get("enabled", True)),
        "bind": str(web.get("bind", "0.0.0.0") or "0.0.0.0").strip(),
        "port": _int(web.get("port", 8091), "web API port", 1024, 65535),
    }}


# -- apply ----------------------------------------------------------------

def apply(path: Path, data: Any) -> dict[str, Any]:
    """Validate `data` (any subset of sections) and return the new config.json content."""
    if not isinstance(data, dict):
        raise ValueError("settings must be an object")
    raw = copy.deepcopy(_read(path))
    if (c := _section(data, "connection")) is not None:
        raw["connection"] = _v_connection(c)
    if (r := _section(data, "radio")) is not None:
        raw["radio"] = _v_radio(r)
    if (b := _section(data, "bbs")) is not None:
        cur_bbs = _dict(raw.get("bbs"))
        raw["bbs"] = {**cur_bbs, **_v_bbs(b, cur_bbs)}
    if (m := _section(data, "mqtt")) is not None:
        cur_mqtt = _dict(raw.get("mqtt"))
        raw["mqtt"] = {**cur_mqtt, **_v_mqtt(m, cur_mqtt)}
    if (o := _section(data, "openhop")) is not None:
        raw["openhop"] = _v_openhop(o)
    try:
        _effective(raw, path.parent)  # must load exactly like the BBS will
    except Exception as exc:  # pragma: no cover — validators above should catch everything
        raise ValueError(f"settings do not load: {exc}") from exc
    return raw


def save(path: Path, raw: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
