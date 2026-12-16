"""MeshCore BBS — main class that wires together connection, store, and command router."""

import asyncio
import datetime
import functools
import hashlib
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path

from meshcore import EventType, MeshCore

from bbs import scope
from bbs.adminserver import AdminServer, Handler, socket_path
from bbs.channelcmd import ChannelCommands, split_sender
from bbs.commands import CommandRouter
from bbs.config import AppConfig, ChannelConfig
from bbs.connection import create_connection
from bbs.device import apply_device_loc, apply_device_name, apply_flood_scope, apply_radio_config, query_device_info
from bbs.messages import Messages
from bbs.mqtt import MqttPublisher
from bbs.plugins import load_plugins
from bbs.store import BBSStore

_LOGGER = logging.getLogger(__name__)

_HEARTBEAT_INTERVAL = 30.0  # seconds between heartbeat-file touches

_RX_LOG_MAX_AGE = 5.0       # seconds an RX-log entry stays attributable to a DM
# Recent packets to keep for matching. On a repeater (e.g. an openHop
# companion) EVERY packet heard is pushed, so this must cover a busy 5 s.
_RX_LOG_BUFFER = 64
_PAYLOAD_TYPE_TXT_MSG = 2   # MeshCore PAYLOAD_TYPE_TXT_MSG (adverts are 4)
_PAYLOAD_TYPE_GRP_TXT = 5   # channel (group) text message
_SCOPE_WARNINGS_KEPT = 20
_SCOPE_NOTIFY_COOLDOWN = 3600.0   # at most one scope hint per sender and hour


def _hash_byte(pubkey_hex: str) -> bytes:
    """First byte of a hex public key — the 1-byte node hash in packets."""
    try:
        return bytes.fromhex(pubkey_hex[:2]) if len(pubkey_hex) >= 2 else b""
    except ValueError:
        return b""


def _parse_rx_log_data(rx: dict) -> dict:
    """Parse a raw RX_LOG_DATA event payload into SNR, RSSI, and hop-path info."""
    path_hash_size = int(rx.get("path_hash_size", 2))
    path_len = rx.get("path_len", 0)
    path = rx.get("path", "")
    snr = rx.get("snr", 0)
    rssi = rx.get("rssi", 0)
    recv_time = rx.get("recv_time") or int(time.time())

    char_length = path_hash_size * 2
    nodes = [path[i:i + char_length] for i in range(0, len(path), char_length)] if path else []

    if path and len(path) % char_length != 0:
        _LOGGER.warning(
            f"RX_LOG_DATA path length {len(path)} not a multiple of {char_length} "
            f"(path_hash_size={path_hash_size}) — last hop may be truncated: {path!r}"
        )
    if path_len is not None and len(nodes) != path_len:
        _LOGGER.warning(
            f"RX_LOG_DATA path_len={path_len} does not match parsed hop count "
            f"{len(nodes)} — path: {path!r}"
        )

    return {
        "snr": snr,
        "rssi": rssi,
        "hops": len(nodes),
        "path": nodes,
        "timestamp": recv_time,
    }


def _render_channel_text(template: str, name: str) -> str:
    """Insert the BBS name into the channel advert template.

    Supports the "{name}" placeholder and, for existing configs, the
    legacy "%s". Deliberately NOT %-formatting: a literal "%" in the
    text (e.g. "100% free") must not raise."""
    return template.replace("{name}", name).replace("%s", name)


class MeshCoreBBS:
    def __init__(self, cfg: AppConfig) -> None:
        self._cfg = cfg
        self._mc: MeshCore | None = None
        self._store = BBSStore(cfg.bbs.storage.db_path)
        self._router: CommandRouter | None = None
        self._messages = Messages(cfg.bbs.language, cfg.bbs.strings, cfg.bbs.command_prefix)
        # bbs.listen: channel slot → channel name, and the command handler.
        self._channel_cmds: ChannelCommands | None = None
        self._listen_idx: dict[int, str] = {}
        self._listen_hash: dict[int, bytes] = {}   # channel slot → channel hash byte
        self._scope_warnings: deque[dict] = deque(maxlen=_SCOPE_WARNINGS_KEPT)
        self._scope_notified: dict[str, float] = {}   # sender → last hint (monotonic)
        # Reference to the task running start()'s main loop, so
        # _on_disconnected() can trigger an orderly shutdown (-> the finally
        # block) instead of killing the process from inside a callback task.
        self._main_task: asyncio.Task | None = None
        self._bg_tasks: list[asyncio.Task] = []
        # Tracks when each user (by pubkey) last received an inbox notification,
        # so the periodic task respects the configured interval.
        self._inbox_notify_last: dict[str, float] = {}
        # Recent RX_LOG_DATA payloads with their arrival time. !ping claims
        # the oldest fresh TXT_MSG entry from here — a single "last packet"
        # slot would let any advert or repeater packet arriving between the
        # RX log and the (fetch-delayed) CONTACT_MSG_RECV event overwrite
        # the DM's signal data.
        self._rx_log_recent: deque[tuple[float, dict]] = deque(maxlen=_RX_LOG_BUFFER)
        self._mqtt: MqttPublisher | None = None
        self._admin_server: AdminServer | None = None

    # --- Generic task runners (all scheduled work goes through these) ----

    async def _run_every(
        self,
        interval: float,
        action: Callable[[], Awaitable[object]],
        label: str,
        *,
        immediate: bool = False,
    ) -> None:
        """Periodic task body: run `action` every `interval` seconds, forever.

        A failing action is logged and costs one cycle, never the task
        (anything that still escapes is caught loudly by _spawn()'s
        done-callback). `immediate=True` runs the action once before the
        first sleep — the heartbeat file must exist before the Docker
        HEALTHCHECK first looks for it."""
        async def tick() -> None:
            try:
                await action()
            except Exception:
                _LOGGER.exception(f"{label} failed — retrying next cycle.")

        if immediate:
            await tick()
        while True:
            await asyncio.sleep(interval)
            await tick()

    async def _run_daily(
        self, times: list[str], action: Callable[[], Awaitable[object]], label: str
    ) -> None:
        """Run `action` at the given UTC times (HH:MM) each day, forever."""
        while True:
            await asyncio.sleep(self._next_daily_time(times) - time.time())
            try:
                await action()
            except Exception:
                _LOGGER.exception(f"{label} failed — will retry at the next scheduled time.")

    async def _touch_heartbeat(self) -> None:
        """Touch a heartbeat file next to the database.

        The Docker HEALTHCHECK watches this file's mtime: a crashed
        process is restarted by `restart: unless-stopped`, but a HUNG
        event loop keeps the process alive — only a stale heartbeat
        makes that visible."""
        (Path(self._cfg.bbs.storage.db_path).parent / "heartbeat").touch()

    def _require_mc(self) -> MeshCore:
        """The active device connection. Raises instead of AttributeError
        when a code path runs before start() — mypy-provable non-None."""
        if self._mc is None:
            raise RuntimeError("MeshCore connection not initialized — call start() first.")
        return self._mc

    def _require_router(self) -> CommandRouter:
        if self._router is None:
            raise RuntimeError("Command router not initialized — call start() first.")
        return self._router

    @property
    def name(self) -> str:
        """The name the BBS goes by — the device's own name once start() has
        connected with an empty bbs.name."""
        return self._cfg.bbs.name

    async def start(self) -> None:
        self._mc = await create_connection(self._cfg)

        # Empty bbs.name = keep the device's name; everything below (adverts,
        # MQTT origin, {name} placeholders) then uses the device's name.
        self._cfg.bbs.name = await apply_device_name(self._mc, self._cfg.bbs.name)
        await apply_device_loc(self._mc, self._cfg.bbs.latitude, self._cfg.bbs.longitude)
        await apply_radio_config(self._mc, self._cfg.radio)
        await apply_flood_scope(self._mc, self._cfg.bbs.advert.flood_scope)

        active_brokers = [b for b in self._cfg.mqtt.brokers if b.enabled and b.host]
        if active_brokers:
            public_key = self._mc.self_info.get("public_key", "")
            device_info = await query_device_info(self._mc)
            self._mqtt = MqttPublisher(self._cfg.mqtt, self._cfg.bbs.name, public_key, device_info)
            await self._mqtt.start()

        # Open persistence and make the config-defined rooms available.
        # Rooms are provisioned from config only — users can join them but
        # never create them (create_room is INSERT OR IGNORE, so this is a
        # safe additive sync on every startup; rooms dropped from the config
        # are left intact in the DB along with their existing posts).
        self._store.connect()
        for room in self._cfg.bbs.rooms.names:
            self._store.create_room(room, created_by="config")
        plugins = load_plugins(
            self._cfg.bbs.features.commands, self._cfg.bbs.features, self._messages
        )
        self._router = CommandRouter(
            self._store,
            max_message_length=self._cfg.bbs.messaging.max_len,
            user_list_limit=self._cfg.bbs.messaging.user_list_limit,
            read_limit=self._cfg.bbs.messaging.read_limit,
            undo_window=self._cfg.bbs.rooms.undo_window,
            rate_limit=self._cfg.bbs.messaging.rate_limit,
            messages=self._messages,
            additional_commands=self._cfg.bbs.features.commands,
            plugins=plugins,
            bbs_name=lambda: self._cfg.bbs.name,
            rooms=self._cfg.bbs.rooms.names,
            prefix=self._cfg.bbs.command_prefix,
            prefix_optional=self._cfg.bbs.command_prefix_optional,
        )
        self._setup_channel_commands(plugins)

        self._start_scheduled_tasks()

        # Device actions for the admin CLI (contacts, adverts, device info)
        # are served over a Unix socket next to the database. A socket
        # failure degrades admin.py to DB-only — it must not kill the BBS.
        self._admin_server = AdminServer(
            socket_path(self._cfg.bbs.storage.db_path), self._admin_handlers()
        )
        try:
            await self._admin_server.start()
        except OSError:
            _LOGGER.exception(
                "Admin socket could not be started — "
                "device commands in admin.py are unavailable."
            )
            self._admin_server = None

        _on_connected = self._mc.subscribe(EventType.CONNECTED, self._on_connected)
        _on_disconnected = self._mc.subscribe(EventType.DISCONNECTED, self._on_disconnected)
        _on_contact_msg_recv = self._mc.subscribe(EventType.CONTACT_MSG_RECV, self._on_contact_msg_recv)
        await self._resolve_listen_channels()
        _on_channel_msg_recv = self._mc.subscribe(EventType.CHANNEL_MSG_RECV, self._on_channel_msg_recv)
        _on_rx_log_data = self._mc.subscribe(EventType.RX_LOG_DATA, self._on_rx_log_data)

        if self._cfg.bbs.advert.enabled:
            await self._require_mc().commands.send_advert(flood=self._cfg.bbs.advert.flood)

        await self._mc.start_auto_message_fetching()

        # Captured so _on_disconnected() can cancel this exact task and let
        # the finally block below run the orderly shutdown.
        self._main_task = asyncio.current_task()

        try:
            while True:
                await asyncio.sleep(3600)

        except (KeyboardInterrupt, asyncio.CancelledError):
            _LOGGER.info(
                "Stopping..."
            )

        finally:
            if self._admin_server:
                await self._admin_server.stop()
                self._admin_server = None

            if self._mqtt:
                await self._mqtt.stop()
                self._mqtt = None

            for task in self._bg_tasks:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self._bg_tasks.clear()

            self._mc.unsubscribe(_on_connected)
            self._mc.unsubscribe(_on_disconnected)
            self._mc.unsubscribe(_on_contact_msg_recv)
            self._mc.unsubscribe(_on_channel_msg_recv)
            self._mc.unsubscribe(_on_rx_log_data)

            await self._mc.stop_auto_message_fetching()
            await self._mc.disconnect()
            self._store.close()

            _LOGGER.info(
                "Disconnected."
            )

    def _start_scheduled_tasks(self) -> None:
        """Spawn every config-enabled background task via the generic runners."""
        cfg = self._cfg.bbs

        self._spawn(
            self._run_every(_HEARTBEAT_INTERVAL, self._touch_heartbeat, "Heartbeat",
                            immediate=True),
            "heartbeat",
        )
        keepalive = self._cfg.connection.tcp.keepalive
        if self._cfg.connection.type == "tcp" and keepalive > 0:
            self._spawn(self._run_every(keepalive, self._keepalive, "Companion keepalive"), "keepalive")
        if cfg.rooms.timeout > 0:
            interval = max(60, cfg.rooms.timeout * 60 // 4)
            _LOGGER.info(
                f"Room timeout active: {cfg.rooms.timeout}m "
                f"(checking every {interval // 60}m)."
            )
            self._spawn(
                self._run_every(interval, self._evict_inactive_members, "Room timeout check"),
                "room_timeout",
            )
        if cfg.advert.times:
            _LOGGER.info(f"Advert times active: {', '.join(cfg.advert.times)} UTC.")
            self._spawn(
                self._run_daily(cfg.advert.times, self._send_scheduled_advert, "Scheduled advert"),
                "advert_times",
            )
        if cfg.advert.interval_hours > 0:
            _LOGGER.info(f"Advert interval active: every {cfg.advert.interval_hours:g} h.")
            self._spawn(
                self._run_every(
                    cfg.advert.interval_hours * 3600, self._send_scheduled_advert, "Interval advert"
                ),
                "advert_interval",
            )
        for channel in cfg.channels:
            if not channel.times:
                continue
            _LOGGER.info(
                f"Channel '{channel.name}' advert times active: "
                f"{', '.join(channel.times)} UTC."
            )
            self._spawn(
                self._run_daily(
                    channel.times,
                    functools.partial(self._send_channel_advert, channel),
                    f"Channel advert ({channel.name})",
                ),
                f"channel_advert_{channel.name}",
            )
        if cfg.messaging.inbox_notify_interval > 0:
            _LOGGER.info(
                f"Inbox notify interval active: every {cfg.messaging.inbox_notify_interval}m."
            )
            self._spawn(
                self._run_every(cfg.messaging.inbox_notify_interval * 60,
                                self._send_inbox_reminders, "Inbox reminder"),
                "inbox_notify",
            )
        if cfg.storage.post_ttl_days > 0:
            # Check every ttl/4 days, minimum once per hour.
            interval = max(3600, cfg.storage.post_ttl_days * 86400 // 4)
            _LOGGER.info(
                f"Post TTL active: {cfg.storage.post_ttl_days}d "
                f"(checking every {interval // 3600}h)."
            )
            self._spawn(
                self._run_every(interval, self._expire_old_posts, "Post cleanup"),
                "post_cleanup",
            )

    def _spawn(self, coro, name: str) -> None:
        """Create a supervised background task: crashes are logged loudly
        instead of disappearing into a never-awaited Task object."""
        task = asyncio.create_task(coro, name=name)
        task.add_done_callback(self._on_bg_task_done)
        self._bg_tasks.append(task)

    def _on_bg_task_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return  # normal shutdown path
        exc = task.exception()
        if exc is not None:
            _LOGGER.error(
                f"Background task '{task.get_name()}' crashed — "
                f"its schedule is now DEAD until restart:",
                exc_info=exc,
            )

    async def _on_connected(self, event):
        if event.payload.get('reconnected'):
            _LOGGER.info(
                "Reconnected."
            )

    async def _on_disconnected(self, event):
        if event.payload.get('max_attempts_exceeded'):
            _LOGGER.error(
                "Disconnected: max attempts exceeded — shutting down. "
                "An external process supervisor should restart the BBS."
            )
            # Cancel the main loop so start()'s finally block runs the
            # orderly teardown (unsubscribe, stop fetching, disconnect,
            # close the store). Calling sys.exit() here would only raise in
            # this callback task and skip that cleanup.
            if self._main_task is not None:
                self._main_task.cancel()

    async def _on_rx_log_data(self, event) -> None:
        payload = event.payload or {}
        self._rx_log_recent.append((time.monotonic(), payload))
        if self._mqtt:
            await self._mqtt.publish_packet(payload)

    def _claim_rx_log_for_dm(self, sender_pubkey: str = "") -> dict | None:
        """RX-log entry of the DM being handled: a TXT_MSG whose payload
        starts with OUR hash and the SENDER's hash (first byte of each public
        key). Without those keys (tests, no self_info) only the type is used."""
        mc = getattr(self, "_mc", None)
        own = _hash_byte((mc.self_info or {}).get("public_key", "") if mc else "")
        src = _hash_byte(sender_pubkey)
        prefix = own + src if own and src else None
        return self._claim_rx_log(_PAYLOAD_TYPE_TXT_MSG, prefix)

    def _claim_rx_log(self, payload_type: int, prefix: bytes | None = None) -> dict | None:
        """Return and remove the RX-log entry belonging to the message being
        handled right now.

        Candidates must be fresh (≤ _RX_LOG_MAX_AGE), of `payload_type` and —
        when `prefix` is given — carry a payload starting with it (DM:
        destination + source hash; channel: channel hash). That matters on a
        repeater companion (openHop), which pushes EVERY packet it hears:
        type alone would pick up other people's messages. Among the
        candidates the OLDEST wins (FIFO) — later ones are flood copies of
        the same message via other paths. Returns None instead of guessing."""
        now = time.monotonic()
        for i, (ts, payload) in enumerate(self._rx_log_recent):
            if now - ts > _RX_LOG_MAX_AGE:
                continue
            if payload.get("payload_type") != payload_type:
                continue
            if prefix is not None and not scope.payload_bytes(payload.get("pkt_payload")).startswith(prefix):
                continue
            del self._rx_log_recent[i]
            return payload
        return None

    async def _evict_inactive_members(self) -> None:
        """Remove users who have been inactive in a room too long.

        Only memberships that have a last_activity timestamp (set on
        !join/!post/!read) are considered — pre-feature rows with
        last_activity=0 are skipped."""
        timeout_secs = self._cfg.bbs.rooms.timeout * 60
        for row in self._store.inactive_members(timeout_secs):
            pubkey, room = row["pubkey"], row["room"]
            user = self._store.get_user(pubkey)
            name = user["name"] if user else pubkey[:12]
            self._store.leave_room(pubkey, room)
            if user and user["current_room"] == room:
                self._store.set_current_room(pubkey, None)
            _LOGGER.info(
                f"Auto-left '{room}': {name} "
                f"(inactive >{self._cfg.bbs.rooms.timeout}m)."
            )
            contact = self._contact_by_pubkey(pubkey)
            if contact:
                await self._send_dm(
                    contact,
                    self._messages.t(
                        "You were removed from '{room}' after {minutes}m inactivity. "
                        "Send !join {room} to rejoin.",
                        room=room, minutes=self._cfg.bbs.rooms.timeout,
                    ),
                )

    @staticmethod
    def _next_daily_time(times: list[str]) -> float:
        """Return the UNIX timestamp of the next scheduled fire time (UTC)."""
        now = datetime.datetime.now(datetime.UTC)
        candidates = []
        for t in times:
            h, m = map(int, t.split(":"))
            candidate = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if candidate <= now:
                candidate += datetime.timedelta(days=1)
            candidates.append(candidate)
        return min(candidates).timestamp()

    async def _keepalive(self) -> None:
        """Cheap query so an idle-timeout on the companion side never fires."""
        await self._require_mc().commands.get_time()

    async def _send_scheduled_advert(self) -> None:
        await self._require_mc().commands.send_advert(flood=self._cfg.bbs.advert.flood)
        _LOGGER.info("Scheduled advert sent.")

    async def _resolve_channel(self, name: str) -> int:
        """Return the index of `name` in the device's channel list, creating it if absent.

        Queries the device for max_channels, then probes each slot. Creates the
        channel in the first empty slot if not found. Raises RuntimeError on failure.
        """
        device_info = await self._require_mc().commands.send_device_query()
        if device_info.type == EventType.ERROR:
            raise RuntimeError(f"Failed to query device capabilities: {device_info.payload}")

        max_channels: int = device_info.payload.get("max_channels", 8)
        first_empty: int | None = None

        for idx in range(max_channels):
            result = await self._require_mc().commands.get_channel(idx)
            if result.type == EventType.ERROR:
                _LOGGER.debug(f"Channel slot {idx}: error ({result.payload})")
                continue
            slot_name: str = result.payload.get("channel_name", "").strip("\x00").strip()
            if slot_name == name:
                _LOGGER.info(f"Channel '{name}' found at index {idx}.")
                return idx
            if not slot_name and first_empty is None:
                first_empty = idx

        if first_empty is None:
            raise RuntimeError(
                f"Channel '{name}' not found and no empty slot available "
                f"(checked {max_channels} slots)."
            )

        _LOGGER.info(f"Channel '{name}' not found — creating at index {first_empty}.")
        result = await self._require_mc().commands.set_channel(first_empty, name)
        if result.type == EventType.ERROR:
            raise RuntimeError(f"Failed to create channel '{name}': {result.payload}")
        return first_empty

    async def _send_channel_advert(self, channel: ChannelConfig) -> str | None:
        """Send one channel's advert text into that channel.

        Returns the channel name if the advert went out, or None if the
        channel could not be resolved (logged and skipped)."""
        try:
            idx = await self._resolve_channel(channel.name)
        except RuntimeError as e:
            _LOGGER.warning(f"Channel advert skipped for '{channel.name}': {e}")
            return None
        msg = _render_channel_text(channel.text, self._cfg.bbs.name)
        await self._require_mc().commands.send_chan_msg(idx, msg)
        _LOGGER.info(f"Channel advert sent to '{channel.name}'.")
        return channel.name

    async def _send_channel_adverts(self) -> list[str]:
        """Send every configured channel's advert now (admin command).

        Returns the names of the channels the advert actually went to,
        so the admin socket can report precisely what happened."""
        sent: list[str] = []
        for channel in self._cfg.bbs.channels:
            name = await self._send_channel_advert(channel)
            if name is not None:
                sent.append(name)
        return sent

    async def _send_inbox_reminders(self) -> None:
        """Remind users who have unread private messages."""
        interval_secs = self._cfg.bbs.messaging.inbox_notify_interval * 60
        now = asyncio.get_running_loop().time()
        for pubkey in self._store.recipients_with_undelivered_private():
            last = self._inbox_notify_last.get(pubkey, 0.0)
            if now - last >= interval_secs:
                await self._notify_inbox(pubkey)

    async def _expire_old_posts(self) -> None:
        """Soft-delete room posts older than post_ttl_days."""
        ttl_days = self._cfg.bbs.storage.post_ttl_days
        count = self._store.expire_posts(ttl_days * 86400)
        if count:
            _LOGGER.info(f"Expired {count} post(s) older than {ttl_days}d.")

    async def _notify_inbox(self, pubkey: str) -> None:
        """Send a 'you have new messages' DM to the given user and record the time."""
        contact = self._contact_by_pubkey(pubkey)
        if contact is None:
            return
        count = len(self._store.undelivered_private(pubkey))
        if count == 0:
            return
        template = (
            "You have {n} new messages in your inbox. Send !inbox."
            if count != 1
            else "You have {n} new message in your inbox. Send !inbox."
        )
        if await self._send_dm(contact, self._messages.t(template, n=count)):
            self._inbox_notify_last[pubkey] = asyncio.get_running_loop().time()

    def _contact_by_pubkey(self, pubkey: str) -> dict | None:
        """Find a contact by exact full public key in the device's contact cache."""
        if not self._mc or not self._require_mc().contacts:
            return None
        return next(
            (c for c in self._require_mc().contacts.values() if c.get("public_key") == pubkey),
            None,
        )

    def _setup_channel_commands(self, plugins: list) -> None:
        listen = self._cfg.bbs.listen
        if not listen.channels or not listen.commands:
            return
        self._channel_cmds = ChannelCommands(
            listen.commands,
            self._store,
            {p.name: p for p in plugins},
            self._messages,
            lambda: self._cfg.bbs.name,
            max_len=self._cfg.bbs.messaging.max_len,
            rate_limit=listen.rate_limit,
            rooms=self._cfg.bbs.rooms.names,
            prefix=listen.prefix,
        )

    async def _resolve_listen_channels(self) -> None:
        """Map device channel slots to the bbs.listen channels (creating them if absent)."""
        if self._channel_cmds is None:
            return
        for name in self._cfg.bbs.listen.channels:
            try:
                idx = await self._resolve_channel(name)
            except (RuntimeError, OSError) as exc:
                _LOGGER.warning(f"Channel '{name}' for channel commands unavailable: {exc}")
                continue
            self._listen_idx[idx] = name
            chash = await self._channel_hash(idx, name)
            if chash:
                self._listen_hash[idx] = chash
        if self._listen_idx:
            _LOGGER.info(
                f"Channel commands active in {', '.join(self._listen_idx.values())}: "
                f"{', '.join(self._channel_cmds.prefix + c for c in self._channel_cmds.commands)}."
            )

    async def _channel_hash(self, idx: int, name: str) -> bytes:
        """First byte of SHA-256 over the channel secret (identifies the
        channel in raw packets). Secret from the device; for #channels it
        can also be derived from the name (meshcore's auto key)."""
        secret: bytes | None = None
        try:
            result = await self._require_mc().commands.get_channel(idx)
            raw = (result.payload or {}).get("channel_secret") if result.type != EventType.ERROR else None
            secret = scope.payload_bytes(raw) or None
        except (RuntimeError, OSError, AttributeError):
            secret = None
        if secret is None and name.startswith("#"):
            secret = hashlib.sha256(name.encode()).digest()[:16]
        return hashlib.sha256(secret).digest()[:1] if secret else b""

    async def _on_channel_msg_recv(self, event) -> None:
        payload = event.payload or {}
        idx = payload.get("channel_idx")
        if not isinstance(idx, int):
            return
        channel = self._listen_idx.get(idx)
        if channel is None or self._channel_cmds is None:
            return
        signal = {"snr": payload.get("SNR"), "hops": payload.get("path_len")}
        chash = self._listen_hash.get(idx)
        rx = self._claim_rx_log(_PAYLOAD_TYPE_GRP_TXT, chash) if chash else None
        replies = await self._channel_cmds.handle(channel, str(payload.get("text", "")), signal)
        hint = None
        if replies and rx:
            sender = split_sender(str(payload.get("text", "")))[0]
            hint = self._check_scope(rx, f"channel command in {channel} ({payload.get('text', '')!r})", sender)
            if hint and sender:
                replies = [*replies, f"@[{sender}] {hint}"]
        for i, msg in enumerate(replies):
            if i:
                await asyncio.sleep(self._cfg.bbs.messaging.inter_delay)
            await self._require_mc().commands.send_chan_msg(idx, msg)
        if replies:
            _LOGGER.info(f"Channel {channel}: answered {payload.get('text', '')!r}.")

    @property
    def throttle_status(self) -> dict:
        """Who is rate-limited right now (DM senders, channels)."""
        router = getattr(self, "_router", None)
        cc = getattr(self, "_channel_cmds", None)
        return {
            "dm": router.throttled() if router else [],
            "channels": cc.throttled() if cc else [],
        }

    @property
    def inbound_scope(self) -> list[str]:
        return list(self._cfg.bbs.inbound_scope)

    @property
    def scope_warnings(self) -> list[dict]:
        """Recent bbs.inbound_scope mismatches, newest last."""
        return list(self._scope_warnings)

    def _check_scope(self, rx: dict, what: str, sender: str = "") -> str | None:
        """Log (and keep) a scope mismatch. Returns the hint for the sender
        when bbs.inbound_scope_notify is on and this sender was not told in
        the last _SCOPE_NOTIFY_COOLDOWN seconds — else None."""
        reason = scope.check(rx, self._cfg.bbs.inbound_scope)
        if reason is None:
            return None
        _LOGGER.warning(f"Scope warning: {what} — {reason} (handled anyway).")
        self._scope_warnings.append({"time": time.time(), "what": what, "reason": reason})
        if not self._cfg.bbs.inbound_scope_notify or not sender:
            return None
        now = time.monotonic()
        last = self._scope_notified.get(sender)
        if last is not None and now - last < _SCOPE_NOTIFY_COOLDOWN:
            return None
        self._scope_notified[sender] = now
        expected = ", ".join(self._cfg.bbs.inbound_scope)
        if reason == "unscoped flood":
            return self._messages.t(
                "Note: your message had no scope. Please set the region {scope} on your device.", scope=expected
            )
        return self._messages.t(
            "Note: your message used another scope than {scope}. Please check the region on your device.",
            scope=expected,
        )

    async def _on_contact_msg_recv(self, event):
        """Handle an incoming direct message.

        The CONTACT_MSG_RECV payload only carries the sender's pubkey_prefix
        (first 12 hex chars of their public key), not the full key needed to
        reply. Resolve it against the device's contact list to get the full
        contact object. Thanks to auto-add being enabled (the firmware
        default), a sender is normally already in the list by the time their
        message arrives — but we handle the not-found / ambiguous cases
        explicitly rather than assuming.
        """
        payload = event.payload or {}
        prefix = payload.get("pubkey_prefix", "")
        text = payload.get("text", "")

        contact = await self._resolve_contact(prefix)
        if contact is None:
            # Either the sender isn't in the contact list yet (auto-add
            # disabled, or their advert hasn't been heard) or the prefix was
            # ambiguous. Without a full public key we can't reliably reply.
            _LOGGER.warning(
                f"DM from unresolved sender (prefix={prefix!r}): {text!r} — cannot reply."
            )
            return

        sender_name = contact.get("adv_name", prefix)
        _LOGGER.info(
            f"DM from '{sender_name}' ({prefix}): {text!r}"
        )

        # Dispatch into the BBS command parser. The router replies only to
        # this sender (the BBS is pull-based). We send every reply message
        # and, only if all of them went out, run the result's on_delivered
        # commit — so a failed radio send doesn't advance the seen/delivered
        # state and silently drop messages the user never received.
        rx = self._claim_rx_log_for_dm(contact.get("public_key", ""))
        signal_info = _parse_rx_log_data(rx) if rx else None
        scope_hint = self._check_scope(rx, f"DM from '{sender_name}'", contact.get("public_key", "")) if rx else None
        if signal_info is not None:
            # Feed the per-user signal history (powers the !ping trend line).
            # A malformed firmware value must not break DM handling.
            try:
                self._store.add_signal_record(
                    contact["public_key"],
                    float(signal_info["snr"]),
                    int(signal_info["rssi"]),
                    int(signal_info["hops"]),
                    ttl_secs=self._cfg.bbs.storage.signal_ttl_days * 86400,
                )
            except (TypeError, ValueError):
                _LOGGER.warning(f"Skipping signal history record, non-numeric values: {signal_info!r}")

        result = await self._require_router().handle(contact["public_key"], str(sender_name), text, signal_info=signal_info)

        all_sent = True
        for i, msg in enumerate(result.messages):
            if i > 0:
                await asyncio.sleep(self._cfg.bbs.messaging.inter_delay)
            if not await self._send_dm(contact, msg):
                all_sent = False
                break

        if all_sent and result.on_delivered is not None:
            result.on_delivered()

        if scope_hint:
            await asyncio.sleep(self._cfg.bbs.messaging.inter_delay)
            await self._send_dm(contact, scope_hint)

        if result.inbox_notify_pubkey and self._cfg.bbs.messaging.inbox_notify_interval > 0:
            await self._notify_inbox(result.inbox_notify_pubkey)

    async def _resolve_contact(self, prefix: str) -> dict | None:
        """Resolve a pubkey_prefix to a full contact dict, refreshing the
        contact list from the device once if it's not found in the cache.

        Returns None if no contact matches, or if more than one does (an
        ambiguous prefix — rare, but possible, and unsafe to guess at).
        """
        if not prefix:
            return None

        contact = self._match_prefix(self._require_mc().contacts, prefix)
        if contact is not None:
            return contact

        # Cache miss — the sender may have been auto-added after the cache
        # was last populated. Refresh once and retry.
        result = await self._require_mc().commands.get_contacts()
        if result.type == EventType.ERROR:
            _LOGGER.warning(
                f"Could not refresh contacts: {result.payload}"
            )
            return None

        return self._match_prefix(result.payload, prefix)

    @staticmethod
    def _match_prefix(contacts: dict | None, prefix: str) -> dict | None:
        """Find the single contact whose public_key starts with `prefix`.

        `contacts` is the dict returned by get_contacts()/MeshCore.contacts,
        keyed by pubkey prefix. Returns None on no match OR multiple matches,
        since an ambiguous prefix can't be resolved to one sender safely.
        """
        if not contacts:
            return None

        matches = [
            c for c in contacts.values()
            if c.get("public_key", "").startswith(prefix)
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            _LOGGER.warning(
                f"Ambiguous sender prefix {prefix!r} matched {len(matches)} contacts."
            )
        return None

    # --- Admin socket handlers (device actions for app/admin.py) ---

    def _admin_handlers(self) -> dict[str, Handler]:
        return {
            "contacts": self._admin_contacts,
            "device-info": self._admin_device_info,
            "advert": self._admin_advert,
            "advert-channel": self._admin_advert_channel,
            "advert-channels": self._admin_advert_channels,
        }

    # Contact fields forwarded over the socket — an explicit selection so a
    # future non-JSON-serializable field in the library can't break replies.
    _CONTACT_FIELDS = (
        "public_key", "adv_name", "type", "flags",
        "last_advert", "adv_lat", "adv_lon",
        "out_path_len", "out_path", "lastmod",
    )

    async def _admin_contacts(self, args: dict) -> list[dict]:
        """All contacts the device knows (heard via advert or added manually)."""
        result = await self._require_mc().commands.get_contacts()
        if result.type == EventType.ERROR:
            raise RuntimeError(f"Could not fetch contacts: {result.payload}")
        return [
            {k: c.get(k) for k in self._CONTACT_FIELDS}
            for c in (result.payload or {}).values()
        ]

    async def _admin_device_info(self, args: dict) -> dict:
        mc = self._require_mc()
        si = mc.self_info or {}
        ident = {k: si[k] for k in ("name", "public_key") if si.get(k)}
        return ident | await query_device_info(mc)

    async def _admin_advert(self, args: dict) -> str:
        flood = bool(args.get("flood", self._cfg.bbs.advert.flood))
        result = await self._require_mc().commands.send_advert(flood=flood)
        if result.type == EventType.ERROR:
            raise RuntimeError(f"Advert failed: {result.payload}")
        return "Flood advert sent." if flood else "Advert sent."

    async def _admin_advert_channels(self, args: dict) -> list[str]:
        if not self._cfg.bbs.channels:
            raise RuntimeError("No channels configured (bbs.channels is empty).")
        return await self._send_channel_adverts()

    async def _admin_advert_channel(self, args: dict) -> str:
        """Post an ad-hoc advert into one channel (not tied to config).

        Reuses _send_channel_advert, so {name} is substituted and a missing
        channel is created in the first free slot."""
        channel = str(args.get("channel", "")).strip()
        text = str(args.get("text", ""))
        if not channel:
            raise RuntimeError("A channel name is required (--channel).")
        if not text:
            raise RuntimeError("A message is required (--text).")
        sent = await self._send_channel_advert(ChannelConfig(name=channel, text=text))
        if sent is None:
            raise RuntimeError(f"Could not send to channel '{channel}' — see the BBS log.")
        return sent

    async def _send_dm(self, contact: dict, text: str) -> bool:
        """Send a direct message to a resolved contact.

        Returns True only if the device accepted the send, so the caller can
        decide whether to commit deferred state (see _on_contact_msg_recv).
        """
        result = await self._require_mc().commands.send_msg_with_retry(
            dst=contact,
            msg=text,
            max_attempts=5,
            max_flood_attempts=2,
            flood_after=3
        )
        if result is None:
            _LOGGER.error(
                "Error sending DM: no response from device."
            )
            return False
        elif result.type == EventType.ERROR:
            _LOGGER.error(
                f"Error sending DM: {result.payload}"
            )
            return False
        else:
            _LOGGER.info(
                f"DM sent to '{contact.get('adv_name', '?')}'."
            )
            return True
