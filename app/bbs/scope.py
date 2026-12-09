"""Check the flood scope (region) of packets that reach the BBS.

MeshCore "scoped" floods carry a transport code right after the header
(route types TRANSPORT_FLOOD / TRANSPORT_DIRECT). The code is derived from
the region name, so a receiver can verify which region a packet was sent
for — matching the firmware (TransportKey::calcTransportCode) and openHop:

    key  = SHA-256("#" + region)[:16]            (a leading '#' is implied)
    code = HMAC-SHA256(key, [payload_type] + payload)[:2], little-endian,
           with 0x0000 → 0x0001 and 0xFFFF → 0xFFFE reserved

bbs.inbound_scope lists the regions the BBS expects; a DM or channel
command that arrives unscoped or with a code matching none of them is
LOGGED as a warning — never dropped. Direct-routed packets carry no scope
and are not checked.
"""

import hashlib
import hmac

ROUTE_TRANSPORT_FLOOD = 0
ROUTE_FLOOD = 1
ROUTE_DIRECT = 2
ROUTE_TRANSPORT_DIRECT = 3


def region_key(name: str) -> bytes:
    name = name.strip()
    canonical = name if name.startswith("#") else f"#{name}"
    return hashlib.sha256(canonical.encode("ascii")).digest()[:16]


def transport_code(key: bytes, payload_type: int, payload: bytes) -> int:
    digest = hmac.new(key, bytes([payload_type]) + payload, hashlib.sha256).digest()
    code = int.from_bytes(digest[:2], "little")
    if code == 0:
        return 1
    if code == 0xFFFF:
        return 0xFFFE
    return code


def payload_bytes(raw: object) -> bytes:
    """pkt_payload / transport_code as bytes (the library gives bytes or hex)."""
    return _payload_bytes(raw) or b""


def _payload_bytes(raw: object) -> bytes | None:
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if isinstance(raw, str):
        try:
            return bytes.fromhex(raw)
        except ValueError:
            return None
    return None


def check(rx: dict, expected: list[str]) -> str | None:
    """Return why the packet in `rx` (an RX_LOG_DATA payload) does not match
    one of the `expected` regions — or None if it matches, is direct-routed,
    or cannot be judged."""
    if not expected:
        return None
    route = rx.get("route_type")
    if route == ROUTE_DIRECT:
        return None
    if route == ROUTE_FLOOD:
        return "unscoped flood"
    if route not in (ROUTE_TRANSPORT_FLOOD, ROUTE_TRANSPORT_DIRECT):
        return None
    codes = _payload_bytes(rx.get("transport_code"))
    payload = _payload_bytes(rx.get("pkt_payload"))
    ptype = rx.get("payload_type")
    if not codes or len(codes) < 2 or payload is None or not isinstance(ptype, int):
        return None
    code = int.from_bytes(codes[:2], "little")
    for name in expected:
        if transport_code(region_key(name), ptype, payload) == code:
            return None
    return f"scope code {code:04x} matches none of {', '.join(expected)}"
