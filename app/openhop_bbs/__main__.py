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
from openhop_bbs.web import OpenHopAuth, RunState, build_app, start_web

_LOGGER = logging.getLogger("openhop_bbs")
_LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"

CONFIG_FILE = "config.json"          # owned by openHop's plugin settings dialog
EFFECTIVE_FILE = "bbs-effective.yaml"  # generated on every start, never edited

# Defaults that differ from a standalone BBS: talk to the local openHop
# Companion frame server and keep everything inside the plugin data dir.
PLUGIN_DEFAULTS: dict[str, Any] = {
    "connection": {"type": "tcp", "tcp": {"host": "127.0.0.1", "port": 5000}},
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


def write_effective_config(data_dir: Path) -> tuple[Path, dict[str, Any]]:
    """Write the generated BBS config next to the data.

    Returns its path and the plugin-only `openhop` section, which is kept
    out of the BBS config."""
    effective = build_config(read_plugin_config(data_dir), data_dir)
    plugin_opts = effective.pop("openhop", {})
    path = data_dir / EFFECTIVE_FILE
    with path.open("w", encoding="utf-8") as f:
        f.write("# Generated from config.json on every start — edit config.json instead.\n")
        yaml.safe_dump(effective, f, sort_keys=False, allow_unicode=True)
    return path, plugin_opts if isinstance(plugin_opts, dict) else {}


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


async def _watch_running(state: RunState, bbs: Any, heartbeat: Path, since: float) -> None:
    """Flip the state to `running` once the BBS is connected.

    MeshCoreBBS has no "connected" hook; it touches its heartbeat file
    (next to the DB, also used by the Docker HEALTHCHECK) right after setup,
    so a fresh mtime means start() got through the connect phase."""
    while True:
        await asyncio.sleep(1)
        try:
            if heartbeat.stat().st_mtime >= since - 1:
                state.name = bbs.name
                state.set("running")
                return
        except OSError:
            pass


async def serve(config_path: Path, stopping: asyncio.Event, state: RunState | None = None) -> None:
    """Run the BBS, restarting it with back-off whenever it stops on its own.

    MeshCoreBBS.start() swallows its own cancellation (it runs an orderly
    teardown and returns), so a stop request is signalled via `stopping`
    rather than inferred from CancelledError."""
    state = state or RunState()
    delay = _RETRY_FIRST
    while True:
        cfg = load_config(config_path)
        started = time.monotonic()
        state.set("connecting")
        bbs = MeshCoreBBS(cfg)
        error = ""
        heartbeat = Path(cfg.bbs.storage.db_path).parent / "heartbeat"
        watcher = asyncio.create_task(_watch_running(state, bbs, heartbeat, time.time()))
        try:
            await bbs.start()
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError) as exc:
            # Companion not reachable / not answering: one line, no traceback.
            error = f"Companion connection failed: {exc}"
            _LOGGER.error(error)
        except Exception as exc:
            error = f"BBS failed: {exc}"
            _LOGGER.exception("BBS failed.")
        finally:
            watcher.cancel()
        if not error:
            if stopping.is_set():
                state.set("stopped")
                return
            error = "Companion connection lost."
            _LOGGER.warning("BBS stopped (companion connection lost).")
        if stopping.is_set():
            state.set("stopped")
            return
        if time.monotonic() - started > _RETRY_MAX:
            delay = _RETRY_FIRST  # it ran stably for a while — start over
        _LOGGER.info(f"Restarting in {delay:.0f} s.")
        state.set("waiting", error, retry_at=time.time() + delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, _RETRY_MAX)


async def _main() -> None:
    data_dir = Path(os.environ.get("OPENHOP_PLUGIN_DATA") or Path.cwd()).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    _setup_logging("INFO", "")
    config_path, plugin_opts = write_effective_config(data_dir)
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

    state = RunState()
    runner = await _start_web(plugin_opts, cfg, state)
    try:
        await serve(config_path, stopping, state)
    except asyncio.CancelledError:
        pass
    finally:
        if runner is not None:
            await runner.cleanup()
    _LOGGER.info("Stopped.")


async def _start_web(plugin_opts: dict[str, Any], cfg: Any, state: RunState) -> Any:
    """Start the API for the openHop web page; failures never stop the BBS."""
    web_opts = plugin_opts.get("web") or {}
    if not web_opts.get("enabled", True):
        return None
    info = {
        "name": cfg.bbs.name,
        "companion": f"{cfg.connection.tcp.host}:{cfg.connection.tcp.port}"
        if cfg.connection.type == "tcp" else cfg.connection.type,
        "rooms_configured": list(cfg.bbs.rooms.names),
    }
    app = build_app(
        cfg.bbs.storage.db_path,
        OpenHopAuth(str(plugin_opts.get("url") or "http://127.0.0.1:8000")),
        state,
        info,
    )
    try:
        return await start_web(app, str(web_opts.get("bind", "0.0.0.0")), int(web_opts.get("port", 8091)))
    except (OSError, ValueError) as exc:
        _LOGGER.error(f"Web API could not start: {exc} — the BBS keeps running without it.")
        return None


def run() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    run()
