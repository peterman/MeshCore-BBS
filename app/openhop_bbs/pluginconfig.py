"""Plugin config helpers shared by the launcher and the settings page.

config.json (openHop's plugin settings) holds the same keys as the BBS
config.yaml plus a plugin-only `openhop` section. `build_config()` merges it
over PLUGIN_DEFAULTS and anchors relative paths at the plugin data dir.
"""

import copy
from pathlib import Path
from typing import Any

CONFIG_FILE = "config.json"          # owned by openHop's plugin settings dialog
EFFECTIVE_FILE = "bbs-effective.yaml"  # generated on every start, never edited
WEBUSERS_FILE = "webusers.json"      # own logins for the web page (webauth.py)

# Defaults that differ from a standalone BBS: talk to the local openHop
# Companion frame server and keep everything inside the plugin data dir.
PLUGIN_DEFAULTS: dict[str, Any] = {
    # openHop drops idle companion clients after 120 s — keep the link busy.
    "connection": {"type": "tcp", "tcp": {"host": "127.0.0.1", "port": 5000, "keepalive": 60}},
    "bbs": {
        # '' = keep the companion's own name, which openHop manages.
        "name": "",
        "storage": {"db_path": "bbs.db"},
        "logging": {"file": ""},
    },
    # Plugin-only settings (never reach the BBS config): where openHop's web
    # server is (login checks for the web page) and the page's API port.
    "openhop": {
        "url": "http://127.0.0.1:8000",
        "web": {"enabled": True, "bind": "0.0.0.0", "port": 8091},
    },
}

def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursive dict merge; values from `override` win, lists are replaced."""
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _anchor(path: Any, data_dir: Path) -> Any:
    """Make a relative path absolute under data_dir; '' (= disabled) stays."""
    if not isinstance(path, str) or not path:
        return path
    p = Path(path)
    return str(p if p.is_absolute() else data_dir / p)


def build_config(raw: dict[str, Any], data_dir: Path) -> dict[str, Any]:
    """openHop plugin JSON → effective BBS config dict (pure, testable)."""
    cfg = _merge(PLUGIN_DEFAULTS, raw)
    bbs = cfg.setdefault("bbs", {})
    storage = bbs.setdefault("storage", {})
    storage["db_path"] = _anchor(storage.get("db_path"), data_dir)
    log_cfg = bbs.setdefault("logging", {})
    log_cfg["file"] = _anchor(log_cfg.get("file"), data_dir)
    return cfg
