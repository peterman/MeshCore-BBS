"""Console-script entry point `meshcore-bbs-openhop` (see __init__.py)."""

import asyncio
import json
import logging
import os
import signal
import time
from pathlib import Path
from typing import Any

import yaml

from bbs.adminserver import socket_path
from bbs.bbs import MeshCoreBBS
from bbs.config import load_config
from openhop_bbs import __version__, settings
from openhop_bbs.web import OpenHopAuth, RunState, build_app, start_web
from openhop_bbs.webauth import WebUsers

_LOGGER = logging.getLogger("openhop_bbs")
_LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"

from openhop_bbs.pluginconfig import (  # noqa: E402,F401  (re-exported for tests)
    CONFIG_FILE,
    EFFECTIVE_FILE,
    PLUGIN_DEFAULTS,
    WEBUSERS_FILE,
    _anchor,
    _merge,
    build_config,
)

# Restart back-off after the BBS stops on its own (companion unreachable,
# reconnect attempts exhausted). Handled HERE instead of by openHop's
# supervisor, whose crash-loop guard (5 exits in 60 s → FAILED) would
# otherwise give up while the repeater is still booting.
_RETRY_FIRST = 10.0
_RETRY_MAX = 300.0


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


async def serve(
    config_path: Path,
    stopping: asyncio.Event,
    state: RunState | None = None,
    reload: asyncio.Event | None = None,
) -> None:
    """Run the BBS, restarting it with back-off whenever it stops on its own.

    `reload` (set after the web page saved settings) restarts it at once
    with the freshly written config. MeshCoreBBS.start() swallows its own
    cancellation (orderly teardown, then return), so it runs as a task that
    is cancelled explicitly; a stop request is signalled via `stopping`."""
    state = state or RunState()
    reload = reload or asyncio.Event()
    delay = _RETRY_FIRST
    while True:
        reload.clear()
        cfg = load_config(config_path)
        started = time.monotonic()
        state.set("connecting")
        bbs = MeshCoreBBS(cfg)
        state.bbs = bbs
        heartbeat = Path(cfg.bbs.storage.db_path).parent / "heartbeat"
        watcher = asyncio.create_task(_watch_running(state, bbs, heartbeat, time.time()))
        run = asyncio.create_task(bbs.start())
        wake = asyncio.create_task(reload.wait())
        try:
            await asyncio.wait({run, wake}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            raise
        finally:
            watcher.cancel()
            wake.cancel()

        if not run.done():  # reload requested while the BBS was running
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            _LOGGER.info("Settings changed — BBS restarted with the new configuration.")
            delay = _RETRY_FIRST
            continue

        error = ""
        exc = run.exception() if not run.cancelled() else None
        if isinstance(exc, (OSError, RuntimeError)):
            # Companion not reachable / not answering: one line, no traceback.
            error = f"Companion connection failed: {exc}"
            _LOGGER.error(error)
        elif exc is not None:
            error = f"BBS failed: {exc}"
            _LOGGER.error("BBS failed.", exc_info=exc)
        else:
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
        try:
            await asyncio.wait_for(reload.wait(), timeout=delay)  # a settings change skips the wait
        except TimeoutError:
            pass
        delay = min(delay * 2, _RETRY_MAX)


async def admin_rpc(sock: Path, cmd: str, args: dict[str, Any] | None = None, timeout: float = 90) -> Any:
    """One request over the running BBS's admin socket (same protocol as admin.py)."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(sock)), 5)
    except (OSError, TimeoutError) as exc:
        raise RuntimeError("BBS not connected to its companion") from exc
    try:
        writer.write(json.dumps({"cmd": cmd, "args": args or {}}).encode() + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout)
    finally:
        writer.close()
    reply = json.loads(line or b"{}")
    if not reply.get("ok"):
        raise RuntimeError(str(reply.get("error") or "no answer"))
    return reply.get("data")


class PluginControl:
    """What the web page may do with the running BBS (web.Control)."""

    def __init__(self, data_dir: Path, db_path: str, reload: asyncio.Event) -> None:
        self._config = data_dir / CONFIG_FILE
        self._data_dir = data_dir
        self._sock = socket_path(db_path)
        self._reload = reload

    def get_settings(self) -> dict[str, Any]:
        return settings.get_settings(self._config)

    async def save_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        before = settings.get_settings(self._config)["config"]["openhop"]
        settings.save(self._config, settings.apply(self._config, data))
        write_effective_config(self._data_dir)
        self._reload.set()
        result = self.get_settings()
        # The web API itself (port, bind, openHop URL) only changes with the process.
        result["plugin_restart_needed"] = result["config"]["openhop"] != before
        return result

    async def send_advert(self, flood: bool) -> str:
        return str(await admin_rpc(self._sock, "advert", {"flood": flood}))

    async def send_channel_adverts(self) -> str:
        sent = await admin_rpc(self._sock, "advert-channels")
        return "Sent to " + (", ".join(sent) if sent else "no channel")


async def _main() -> None:
    data_dir = Path(os.environ.get("OPENHOP_PLUGIN_DATA") or Path.cwd()).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    _setup_logging("INFO", "")
    config_path, plugin_opts = write_effective_config(data_dir)
    cfg = load_config(config_path)
    _setup_logging(cfg.bbs.logging.level, cfg.bbs.logging.file)
    _LOGGER.info(
        f"MeshCore BBS {__version__} as openHop plugin {os.environ.get('OPENHOP_PLUGIN_ID', '?')}: "
        f"data {data_dir}, companion {cfg.connection.type} "
        f"{cfg.connection.tcp.host}:{cfg.connection.tcp.port}"
    )

    stopping = asyncio.Event()
    reload = asyncio.Event()
    task = asyncio.current_task()
    assert task is not None

    def _stop() -> None:
        stopping.set()
        task.cancel()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _stop)

    state = RunState()
    control = PluginControl(data_dir, cfg.bbs.storage.db_path, reload)
    runner = await _start_web(plugin_opts, cfg, state, WebUsers(data_dir / WEBUSERS_FILE), control)
    try:
        await serve(config_path, stopping, state, reload)
    except asyncio.CancelledError:
        pass
    finally:
        if runner is not None:
            await runner.cleanup()
    _LOGGER.info("Stopped.")


async def _start_web(
    plugin_opts: dict[str, Any], cfg: Any, state: RunState, users: WebUsers, control: PluginControl
) -> Any:
    """Start the API for the openHop web page; failures never stop the BBS."""
    web_opts = plugin_opts.get("web") or {}
    if not web_opts.get("enabled", True):
        return None
    info = {
        "name": cfg.bbs.name,
        "version": __version__,
        "companion": f"{cfg.connection.tcp.host}:{cfg.connection.tcp.port}"
        if cfg.connection.type == "tcp" else cfg.connection.type,
        "rooms_configured": list(cfg.bbs.rooms.names),
    }
    app = build_app(
        cfg.bbs.storage.db_path,
        OpenHopAuth(str(plugin_opts.get("url") or "http://127.0.0.1:8000")),
        state,
        info,
        users,
        control,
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
