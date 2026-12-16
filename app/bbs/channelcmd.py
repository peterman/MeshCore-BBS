"""Answer selected !commands posted in public channels (bbs.listen).

Channel messages carry only the sender's display name ("Name: text"), no
public key — so only commands that need no user identity are offered
(CHANNEL_COMMANDS in config.py). Replies go back into the same channel,
i.e. they are public and cost shared airtime; a per-channel sliding-window
rate limit therefore drops (silently) everything over `rate_limit` replies
per minute, and unknown or disabled commands are ignored instead of
answered.

Pure logic — no meshcore import; bbs.py wires it to CHANNEL_MSG_RECV and
sends the returned messages with send_chan_msg().
"""

import time
from collections import deque
from collections.abc import Callable

from bbs import extras
from bbs.messages import Messages
from bbs.plugin import CommandPlugin
from bbs.store import BBSStore

_RATE_WINDOW = 60.0
_PLUGIN_BACKED = ("weather", "solar", "time")


def split_sender(text: str) -> tuple[str, str]:
    """'Alice: !ping' → ('Alice', '!ping'); no separator → ('', text)."""
    sender, sep, body = text.partition(": ")
    if not sep:
        return "", text.strip()
    return sender.strip(), body.strip()


def chunk_bytes(lines: list[str], limit: int) -> list[str]:
    """Pack lines into messages of at most `limit` UTF-8 bytes (never splits a character)."""
    out: list[str] = []
    cur = ""
    for line in lines:
        cand = f"{cur} | {line}" if cur else line
        if len(cand.encode()) <= limit:
            cur = cand
            continue
        if cur:
            out.append(cur)
        while len(line.encode()) > limit:
            cut = line.encode()[:limit].decode("utf-8", "ignore")
            out.append(cut)
            line = line[len(cut):]
        cur = line
    if cur:
        out.append(cur)
    return out


class ChannelCommands:
    def __init__(
        self,
        commands: list[str],
        store: BBSStore,
        plugins: dict[str, CommandPlugin],
        messages: Messages,
        bbs_name: Callable[[], str],
        max_len: int = 150,
        rate_limit: int = 4,
        rooms: list[str] | None = None,
        prefix: str = "!",
    ) -> None:
        # Mandatory here, unlike in DMs: without it ordinary chat ("test …")
        # would trigger replies and two bots could answer each other.
        self._prefix = prefix
        self._messages = messages
        # Plugin-backed commands only if that plugin is actually loaded.
        self._commands = [c for c in commands if c not in _PLUGIN_BACKED or c in plugins]
        self._rooms = list(rooms or [])
        self._started = time.monotonic()
        self._store = store
        self._plugins = plugins
        self._t = messages.t
        self._bbs_name = bbs_name
        self._max_len = max_len
        self._rate_limit = rate_limit
        self._sent: dict[str, deque[float]] = {}
        self._dropped: dict[str, int] = {}

    @property
    def prefix(self) -> str:
        return self._prefix

    @property
    def commands(self) -> list[str]:
        return list(self._commands)

    def _allowed(self, channel: str, now: float) -> bool:
        if self._rate_limit <= 0:
            return True
        q = self._sent.setdefault(channel, deque())
        while q and now - q[0] > _RATE_WINDOW:
            q.popleft()
        if len(q) >= self._rate_limit:
            self._dropped[channel] = self._dropped.get(channel, 0) + 1
            return False
        q.append(now)
        self._dropped.pop(channel, None)
        return True

    def throttled(self, now: float | None = None) -> list[dict]:
        """Channels whose reply limit is reached right now."""
        if self._rate_limit <= 0:
            return []
        now = time.monotonic() if now is None else now
        out = []
        for channel, q in self._sent.items():
            live = [t for t in q if now - t <= _RATE_WINDOW]
            if len(live) >= self._rate_limit:
                out.append({
                    "channel": channel,
                    "seconds_left": round(_RATE_WINDOW - (now - live[0])),
                    "dropped": self._dropped.get(channel, 0),
                })
        return out

    async def handle(
        self, channel: str, text: str, signal: dict | None = None, now: float | None = None
    ) -> list[str]:
        """Return the reply messages for one channel message (empty = no reply)."""
        sender, body = split_sender(text)
        if not body.startswith(self._prefix):
            return []
        own = self._bbs_name()
        if sender and own and sender == own:
            return []
        word, _, arg = body[len(self._prefix):].partition(" ")
        cmd = word.lower()
        if cmd not in self._commands:
            return []
        if not self._allowed(channel, time.monotonic() if now is None else now):
            return []
        lines = await self._run(cmd, sender, arg.strip(), signal or {})
        if not lines:
            return []
        if sender:
            lines[0] = f"@[{sender}] {lines[0]}"
        # The channel shows "<bbs name>: " in front of every message.
        limit = max(40, self._max_len - len(own.encode()) - 2)
        return chunk_bytes(lines, limit)

    async def _run(self, cmd: str, sender: str, arg: str, signal: dict) -> list[str]:
        if cmd == "help":
            return [self._t(
                "Channel commands: {cmds}. More via DM to {name}: !help",
                cmds=" ".join(f"{self._prefix}{c}" for c in self._commands),
                name=self._bbs_name() or "the BBS",
            )]
        if cmd == "ping":
            snr = signal.get("snr")
            hops = signal.get("hops")
            return [self._t(
                "pong — SNR {snr} dB, {hops} hops",
                snr="?" if snr is None else snr,
                hops="?" if hops is None or hops == 255 else hops,
            )]
        if cmd == "test":
            return [extras.test_line(self._t, arg, signal)]
        if cmd == "info":
            return extras.info_lines(
                self._t, self._bbs_name(), self._store.get_stats(), self._rooms,
                time.monotonic() - self._started, extras.bbs_version(),
            )
        if cmd == "stats":
            s = self._store.get_stats()
            return [self._t("{users} users, {posts} posts, {rooms} rooms", **s)]
        plugin = self._plugins.get(cmd)
        if plugin is None:
            return []
        with self._messages.using_prefix(self._prefix):
            return await plugin.handler("", sender, arg)
