"""!time — current date and time (useful for nodes without GPS/RTC).

Option (config.yaml → bbs.features.plugins.time):
  timezone — IANA zone such as "Europe/Berlin" (default: the system's
             local time zone). UTC is always shown as well.

Language-neutral ISO format, so no translation of weekdays/months needed:
"2026-12-09 13:45 CET (12:45 UTC)".
"""

import logging
from datetime import UTC, datetime, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bbs.messages import Messages
from bbs.plugin import CommandPlugin

_LOGGER = logging.getLogger(__name__)


def format_now(now: datetime, tz: tzinfo | None) -> str:
    """Render `now` (aware) in `tz` plus UTC; tz None = system local time."""
    local = now.astimezone(tz)
    utc = now.astimezone(UTC)
    if local.utcoffset() == utc.utcoffset():
        return f"{utc:%Y-%m-%d %H:%M} UTC"
    return f"{local:%Y-%m-%d %H:%M} {local.tzname()} ({utc:%H:%M} UTC)"


def plugin(tz: tzinfo | None = None) -> CommandPlugin:
    async def handle(pubkey: str, name: str, arg: str) -> list[str]:
        return [format_now(datetime.now(UTC), tz)]

    return CommandPlugin("time", "!time — current date and time", handle)


TRANSLATIONS: dict[str, dict[str, str]] = {
    "de": {"!time — current date and time": "!time — aktuelles Datum und Uhrzeit"},
}


def create(options: dict, messages: Messages) -> CommandPlugin:
    name = str(options.get("timezone", "") or "").strip()
    tz: tzinfo | None = None
    if name:
        try:
            tz = ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            _LOGGER.warning(f"bbs.features.plugins.time.timezone: unknown zone {name!r} — using local time.")
    return plugin(tz)
