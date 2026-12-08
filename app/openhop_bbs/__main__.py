"""Console-script entry point `meshcore-bbs-openhop` (see __init__.py)."""

import asyncio
import copy
import json
import logging
import os
import signal
import time
from pathlib import Path
from typing import Any

import yaml

from bbs.bbs import MeshCoreBBS
from bbs.config import load_config

_LOGGER = logging.getLogger("openhop_bbs")
_LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"

CONFIG_FILE = "config.json"          # owned by openHop's plugin settings dialog
EFFECTIVE_FILE = "bbs-effective.yaml"  # generated on every start, never edited

# Defaults that differ from a standalone BBS: talk to the local openHop
# Companion frame server and keep everything inside the plugin data dir.
PLUGIN_DEFAULTS: dict[str, Any] = {
    "connection": {"type": "tcp", "tcp": {"host": "127.0.0.1", "port": 5000}},
    "bbs": {
        "storage": {"db_path": "bbs.db"},
        "logging": {"file": ""},
    },
}

# Restart back-off after the BBS stops on its own (companion unreachable,
# reconnect attempts exhausted). Handled HERE instead of by openHop's
# supervisor, whose crash-loop guard (5 exits in 60 s → FAILED) would
# otherwise give up while the repeater is still booting.
_RETRY_FIRST = 10.0
_RETRY_MAX = 300.0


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


def read_plugin_config(data_dir: Path) -> dict[str, Any]:
    """Read config.json; a missing or broken file falls back to defaults."""
    path = data_dir / CONFIG_FILE
    if not path.exists():
        _LOGGER.warning(f"{path} not found — using plugin defaults.")
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _LOGGER.error(f"{path} is unreadable ({exc}) — using plugin defaults.")
        return {}
    if not isinstance(raw, dict):
        _LOGGER.error(f"{path} must contain a JSON object — using plugin defaults.")
        return {}
    return raw


def write_effective_config(data_dir: Path) -> Path:
    """Write the generated BBS config next to the data and return its path."""
    effective = build_config(read_plugin_config(data_dir), data_dir)
    path = data_dir / EFFECTIVE_FILE
    with path.open("w", encoding="utf-8") as f:
        f.write("# Generated from config.json on every start — edit config.json instead.\n")
        yaml.safe_dump(effective, f, sort_keys=False, allow_unicode=True)
    return path


def _setup_logging(level: str, log_file: str) -> None:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level, logging.INFO))
    formatter = logging.Formatter(_LOG_FORMAT)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    root.addHandler(stream)
    if log_file:
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)


async def serve(config_path: Path, stopping: asyncio.Event) -> None:
    """Run the BBS, restarting it with back-off whenever it stops on its own.

    MeshCoreBBS.start() swallows its own cancellation (it runs an orderly
    teardown and returns), so a stop request is signalled via `stopping`
    rather than inferred from CancelledError."""
    delay = _RETRY_FIRST
    while True:
        cfg = load_config(config_path)
        started = time.monotonic()
        try:
            await MeshCoreBBS(cfg).start()
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError) as exc:
            # Companion not reachable / not answering: one line, no traceback.
            _LOGGER.error(f"Companion connection failed: {exc}")
        except Exception:
            _LOGGER.exception("BBS failed.")
        else:
            if stopping.is_set():
                return
            _LOGGER.warning("BBS stopped (companion connection lost).")
        if stopping.is_set():
            return
        if time.monotonic() - started > _RETRY_MAX:
            delay = _RETRY_FIRST  # it ran stably for a while — start over
        _LOGGER.info(f"Restarting in {delay:.0f} s.")
        await asyncio.sleep(delay)
        delay = min(delay * 2, _RETRY_MAX)


async def _main() -> None:
    data_dir = Path(os.environ.get("OPENHOP_PLUGIN_DATA") or Path.cwd()).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    _setup_logging("INFO", "")
    config_path = write_effective_config(data_dir)
    cfg = load_config(config_path)
    _setup_logging(cfg.bbs.logging.level, cfg.bbs.logging.file)
    _LOGGER.info(
        f"MeshCore BBS as openHop plugin {os.environ.get('OPENHOP_PLUGIN_ID', '?')}: "
        f"data {data_dir}, companion {cfg.connection.type} "
        f"{cfg.connection.tcp.host}:{cfg.connection.tcp.port}"
    )

    stopping = asyncio.Event()
    task = asyncio.current_task()
    assert task is not None

    def _stop() -> None:
        stopping.set()
        task.cancel()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _stop)
    try:
        await serve(config_path, stopping)
    except asyncio.CancelledError:
        pass
    _LOGGER.info("Stopped.")


def run() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    run()
