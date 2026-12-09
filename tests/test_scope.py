"""Tests for the inbound flood-scope check (bbs.scope)."""

import os
import time
from collections import deque
from types import SimpleNamespace

from bbs import scope
from bbs.bbs import MeshCoreBBS


def _rx(route: int, region: str | None = "de-sn-dd", ptype: int = 2, payload: bytes = b"\x01\x02hello"):
    rx = {"route_type": route, "payload_type": ptype, "pkt_payload": payload}
    if route in (scope.ROUTE_TRANSPORT_FLOOD, scope.ROUTE_TRANSPORT_DIRECT):
        code = scope.transport_code(scope.region_key(region), ptype, payload) if region else 0x1234
        rx["transport_code"] = (code.to_bytes(2, "little") + b"\x00\x00").hex()
    return rx


class TestCode:
    def test_key_ignores_leading_hash(self):
        assert scope.region_key("de-sn-dd") == scope.region_key("#de-sn-dd")

    def test_reserved_codes(self):
        # brute-force payloads until HMAC lands on a reserved value is too slow;
        # check the mapping function contract instead
        for _ in range(200):
            code = scope.transport_code(scope.region_key("x"), 2, os.urandom(16))
            assert 1 <= code <= 0xFFFE


class TestCheck:
    def test_off_without_expected_regions(self):
        assert scope.check(_rx(scope.ROUTE_FLOOD), []) is None

    def test_matching_scope(self):
        assert scope.check(_rx(scope.ROUTE_TRANSPORT_FLOOD), ["de-sn", "de-sn-dd"]) is None

    def test_matching_scope_with_hex_payload(self):
        rx = _rx(scope.ROUTE_TRANSPORT_FLOOD)
        rx["pkt_payload"] = rx["pkt_payload"].hex()
        assert scope.check(rx, ["de-sn-dd"]) is None

    def test_other_scope_warns(self):
        reason = scope.check(_rx(scope.ROUTE_TRANSPORT_FLOOD, region="de-by"), ["de-sn-dd"])
        assert reason and "matches none of de-sn-dd" in reason

    def test_unscoped_flood_warns(self):
        assert scope.check(_rx(scope.ROUTE_FLOOD), ["de-sn-dd"]) == "unscoped flood"

    def test_direct_is_not_checked(self):
        assert scope.check(_rx(scope.ROUTE_DIRECT), ["de-sn-dd"]) is None

    def test_incomplete_entries_are_not_judged(self):
        assert scope.check({"route_type": scope.ROUTE_TRANSPORT_FLOOD}, ["de-sn-dd"]) is None


class TestBbsWarnings:
    def _bbs(self, expected):
        bbs = MeshCoreBBS.__new__(MeshCoreBBS)
        bbs._cfg = SimpleNamespace(bbs=SimpleNamespace(inbound_scope=expected))
        bbs._scope_warnings = deque(maxlen=20)
        return bbs

    def test_mismatch_is_logged_and_kept(self, caplog):
        bbs = self._bbs(["de-sn-dd"])
        before = time.time()
        bbs._check_scope(_rx(scope.ROUTE_FLOOD), "DM from 'Alice'")
        assert "Scope warning: DM from 'Alice' — unscoped flood" in caplog.text
        [w] = bbs.scope_warnings
        assert w["what"] == "DM from 'Alice'" and w["time"] >= before

    def test_match_is_silent(self, caplog):
        bbs = self._bbs(["de-sn-dd"])
        bbs._check_scope(_rx(scope.ROUTE_TRANSPORT_FLOOD), "DM from 'Alice'")
        assert bbs.scope_warnings == [] and "Scope warning" not in caplog.text
