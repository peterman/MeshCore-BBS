"""Reply texts for !info and !test — shared by DMs (commands.py) and
channel commands (channelcmd.py), so both answer identically.

Pure functions: everything they need is passed in, `t` is Messages.t.
"""

from collections.abc import Callable
from importlib.metadata import PackageNotFoundError, version

_ECHO_MAX = 60  # characters of the !test text echoed back


def bbs_version() -> str:
    """Version of the installed package (openHop plugin wheel), '' when run from source."""
    try:
        return version("meshcore-bbs-openhop")
    except PackageNotFoundError:
        return ""


def fmt_duration(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60}m"
    return f"{s // 86400}d {s % 86400 // 3600}h"


def info_lines(
    t: Callable[..., str], name: str, stats: dict, rooms: list[str], uptime: float, ver: str = ""
) -> list[str]:
    head = f"{name} v{ver}" if ver else name
    return [
        t("{bbs} · up {uptime}", bbs=head or "BBS", uptime=fmt_duration(uptime)),
        t("{users} users, {posts} posts · rooms: {rooms}",
          users=stats.get("users", 0), posts=stats.get("posts", 0), rooms=", ".join(rooms) or "—"),
    ]


def test_line(t: Callable[..., str], text: str, signal: dict | None) -> str:
    echo = text.strip()
    if len(echo) > _ECHO_MAX:
        echo = echo[:_ECHO_MAX] + "…"
    parts = [t("Test OK")]
    if echo:
        parts[0] += f": '{echo}'"
    sig = signal or {}
    if sig.get("snr") is not None:
        parts.append(f"SNR {sig['snr']} dB")
    if sig.get("rssi") is not None:
        parts.append(f"RSSI {sig['rssi']} dBm")
    hops = sig.get("hops")
    if hops is not None and hops != 255:
        parts.append(t("{n} hops", n=hops))
    return " · ".join(parts)
