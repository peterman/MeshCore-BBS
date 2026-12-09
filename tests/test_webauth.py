"""Tests for the plugin's own web logins (openhop_bbs.webauth)."""

import json
import os

import pytest

from openhop_bbs.webauth import SESSION_TTL, WebAuthError, WebUsers, role_at_least


@pytest.fixture
def users(tmp_path):
    u = WebUsers(tmp_path / "webusers.json")
    u.create("anna", "geheim123", "admin")
    return u


class TestAccounts:
    def test_password_is_hashed_and_file_private(self, users, tmp_path):
        path = tmp_path / "webusers.json"
        raw = path.read_text()
        assert "geheim123" not in raw
        assert set(json.loads(raw)["users"]["anna"]) == {"role", "created", "salt", "hash"}
        assert oct(os.stat(path).st_mode & 0o777) == "0o600"

    @pytest.mark.parametrize("name", ["", "a b", "x" * 33, "ü"])
    def test_invalid_names(self, users, name):
        with pytest.raises(WebAuthError):
            users.create(name, "geheim123", "viewer")

    def test_short_password_and_bad_role(self, users):
        with pytest.raises(WebAuthError, match="password"):
            users.create("bob", "kurz", "viewer")
        with pytest.raises(WebAuthError, match="role"):
            users.create("bob", "geheim123", "root")

    def test_duplicate(self, users):
        with pytest.raises(WebAuthError, match="exists"):
            users.create("anna", "geheim123", "viewer")

    def test_list_has_no_secrets(self, users):
        assert users.list() == [{"username": "anna", "role": "admin", "created": users.list()[0]["created"]}]


class TestSessions:
    def test_login_and_session(self, users):
        token, s = users.login("anna", "geheim123", now=1000)
        assert s.role == "admin"
        assert users.session(token, now=1001).user == "anna"
        assert users.session(token, now=1000 + SESSION_TTL + 1) is None

    def test_wrong_and_unknown(self, users):
        assert users.login("anna", "falsch!!") is None
        assert users.login("niemand", "geheim123") is None

    def test_lockout_after_failures(self, users):
        for _ in range(5):
            assert users.login("anna", "falsch!!", now=100) is None
        assert users.login("anna", "geheim123", now=110) is None   # locked
        assert users.login("anna", "geheim123", now=200) is not None

    def test_password_change_and_delete_end_sessions(self, users):
        token, _ = users.login("anna", "geheim123")
        users.set_password("anna", "anders123")
        assert users.session(token) is None
        token, _ = users.login("anna", "anders123")
        users.delete("anna")
        assert users.session(token) is None
        assert users.login("anna", "anders123") is None

    def test_role_change_ends_sessions(self, users):
        token, _ = users.login("anna", "geheim123")
        users.set_role("anna", "viewer")
        assert users.session(token) is None
        assert users.login("anna", "geheim123")[1].role == "viewer"


def test_role_order():
    assert role_at_least("admin", "moderator")
    assert role_at_least("moderator", "moderator")
    assert not role_at_least("viewer", "moderator")
