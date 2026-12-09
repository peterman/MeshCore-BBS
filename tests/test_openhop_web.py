"""Tests for the plugin's web API — a fake openHop answers /auth/verify."""

import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bbs.store import BBSStore
from openhop_bbs.web import OpenHopAuth, RunState, build_app
from openhop_bbs.webauth import WebUsers

_GOOD = {"Authorization": "Bearer good-jwt"}


class _FakeOpenHop:
    """Accepts 'Bearer good-jwt' and X-API-Key 'good-key' like openHop's /auth/verify."""

    def __init__(self) -> None:
        self.calls = 0

    def app(self) -> web.Application:
        async def verify(request: web.Request) -> web.Response:
            self.calls += 1
            if request.headers.get("Authorization") == "Bearer good-jwt" or (
                request.headers.get("X-API-Key") == "good-key"
            ):
                return web.json_response({"success": True, "authenticated": True})
            return web.json_response({"success": False, "error": "Unauthorized"}, status=401)

        app = web.Application()
        app.router.add_get("/auth/verify", verify)
        return app


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "bbs.db"
    store = BBSStore(path)
    store.connect()
    store.create_room("lobby", created_by="config")
    store.upsert_user("aa" * 32, "Alice")
    store.join_room("aa" * 32, "lobby")
    store.add_post("lobby", "aa" * 32, "Alice", "hello mesh")
    store.add_post("lobby", "aa" * 32, "Alice", "second")
    store.add_private_message("aa" * 32, "Alice", "bb" * 32, "secret")
    store.close()
    return str(path)


class _FakeControl:
    def __init__(self) -> None:
        self.saved: list = []
        self.adverts: list = []

    def get_settings(self):
        return {"advert": {"enabled": False}, "channels": [], "listen": {}}

    async def save_settings(self, data):
        if data.get("bad"):
            raise ValueError("bad input")
        self.saved.append(data)
        return self.get_settings()

    async def send_advert(self, flood):
        self.adverts.append("flood" if flood else "zero-hop")
        return "Advert sent."

    async def send_channel_adverts(self):
        self.adverts.append("channels")
        return "Sent to #test"


@pytest.fixture
async def env(db_path, tmp_path):
    fake = _FakeOpenHop()
    openhop = TestServer(fake.app())
    await openhop.start_server()
    state = RunState()
    users = WebUsers(tmp_path / "webusers.json")
    users.create("mod", "modpass123", "moderator")
    users.create("view", "viewpass123", "viewer")
    control = _FakeControl()
    app = build_app(
        db_path,
        OpenHopAuth(str(openhop.make_url(""))),
        state,
        {"name": "Test BBS", "version": "9.9.9", "companion": "127.0.0.1:5000", "rooms_configured": ["lobby"]},
        users,
        control,
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    client.control = control
    yield client, fake, state, openhop
    await client.close()
    await openhop.close()


class TestAuth:
    async def test_missing_credential_is_rejected(self, env):
        client, fake, *_ = env
        resp = await client.get("/api/status")
        assert resp.status == 401
        assert fake.calls == 0

    async def test_wrong_token_is_rejected(self, env):
        client, *_ = env
        resp = await client.get("/api/status", headers={"Authorization": "Bearer nope"})
        assert resp.status == 401

    async def test_api_key_is_accepted(self, env):
        client, *_ = env
        resp = await client.get("/api/status", headers={"X-API-Key": "good-key"})
        assert resp.status == 200

    async def test_valid_token_is_cached(self, env):
        client, fake, *_ = env
        for _ in range(3):
            assert (await client.get("/api/status", headers=_GOOD)).status == 200
        assert fake.calls == 1

    async def test_openhop_down_gives_503(self, env):
        client, _, _, openhop = env
        await openhop.close()
        resp = await client.get("/api/status", headers=_GOOD)
        assert resp.status == 503
        assert "openHop" in (await resp.json())["error"]

    async def test_cors_allows_the_session_header(self, env):
        client, *_ = env
        resp = await client.options("/api/status")
        assert "X-BBS-Session" in resp.headers["Access-Control-Allow-Headers"]

    async def test_preflight_needs_no_auth_and_has_cors(self, env):
        client, *_ = env
        resp = await client.options("/api/status")
        assert resp.status == 204
        assert resp.headers["Access-Control-Allow-Origin"] == "*"
        assert "Authorization" in resp.headers["Access-Control-Allow-Headers"]

    async def test_cors_headers_on_errors_too(self, env):
        client, *_ = env
        resp = await client.get("/api/status")
        assert resp.headers["Access-Control-Allow-Origin"] == "*"


class TestData:
    async def test_status(self, env):
        client, _, state, _ = env
        state.set("waiting", "Companion connection failed: refused", retry_at=time.time() + 10)
        body = await (await client.get("/api/status", headers=_GOOD)).json()
        assert body["name"] == "Test BBS"
        assert body["phase"] == "waiting"
        assert body["last_error"].startswith("Companion connection failed")
        assert body["counts"] == {"users": 1, "posts": 2, "rooms": 1}
        assert body["version"] == "9.9.9"
        assert body["role"] == "admin"

    async def test_rooms_with_members(self, env):
        client, *_ = env
        rooms = await (await client.get("/api/rooms", headers=_GOOD)).json()
        assert [r["name"] for r in rooms] == ["lobby"]
        assert rooms[0]["member_count"] == 1
        assert rooms[0]["members"][0]["name"] == "Alice"

    async def test_posts_newest_first_and_limited(self, env):
        client, *_ = env
        posts = await (await client.get("/api/rooms/lobby/posts?limit=1", headers=_GOOD)).json()
        assert [p["text"] for p in posts] == ["second"]

    async def test_users_expose_no_extra_columns(self, env):
        client, *_ = env
        users = await (await client.get("/api/users", headers=_GOOD)).json()
        assert users[0]["name"] == "Alice"
        assert set(users[0]) == {"pubkey", "name", "current_room", "first_seen", "last_seen"}

    async def test_no_private_message_route(self, env):
        client, *_ = env
        resp = await client.get("/api/inbox", headers=_GOOD)
        assert resp.status == 404

    async def test_delete_post(self, env):
        client, *_ = env
        posts = await (await client.get("/api/rooms/lobby/posts", headers=_GOOD)).json()
        post_id = posts[0]["id"]
        resp = await client.post(f"/api/posts/{post_id}/delete", headers=_GOOD)
        assert (await resp.json()) == {"deleted": True}
        again = await client.post(f"/api/posts/{post_id}/delete", headers=_GOOD)
        assert again.status == 404
        left = await (await client.get("/api/rooms/lobby/posts", headers=_GOOD)).json()
        assert [p["id"] for p in left] == [posts[1]["id"]]

    async def test_delete_needs_auth(self, env):
        client, *_ = env
        resp = await client.post("/api/posts/1/delete")
        assert resp.status == 401

    async def test_invalid_post_id(self, env):
        client, *_ = env
        resp = await client.post("/api/posts/abc/delete", headers=_GOOD)
        assert resp.status == 400


class TestProxyPrefix:
    """A reverse proxy may forward /plugins/meshcore-bbs/api/* unchanged."""

    async def test_prefixed_routes_answer(self, env):
        client, *_ = env
        body = await (await client.get("/plugins/meshcore-bbs/api/status", headers=_GOOD)).json()
        assert body["name"] == "Test BBS"
        rooms = await (await client.get("/plugins/meshcore-bbs/api/rooms", headers=_GOOD)).json()
        assert rooms[0]["name"] == "lobby"

    async def test_prefixed_routes_need_auth(self, env):
        client, *_ = env
        resp = await client.get("/plugins/meshcore-bbs/api/users")
        assert resp.status == 401
        assert resp.content_type == "application/json"

    async def test_prefixed_delete(self, env):
        client, *_ = env
        posts = await (await client.get("/plugins/meshcore-bbs/api/rooms/lobby/posts", headers=_GOOD)).json()
        resp = await client.post(f"/plugins/meshcore-bbs/api/posts/{posts[0]['id']}/delete", headers=_GOOD)
        assert (await resp.json()) == {"deleted": True}


class TestEffectiveName:
    async def test_status_reports_the_connected_name(self, env):
        client, _, state, _ = env
        state.name = "FTL M1-BBS"
        body = await (await client.get("/api/status", headers=_GOOD)).json()
        assert body["name"] == "FTL M1-BBS"


async def _login(client, user, password):
    resp = await client.post("/api/login", json={"username": user, "password": password})
    return resp.status, (await resp.json())


class TestWebLogins:
    async def test_login_and_me(self, env):
        client, *_ = env
        st, body = await _login(client, "mod", "modpass123")
        assert st == 200 and body["role"] == "moderator"
        me = await (await client.get("/api/me", headers={"X-BBS-Session": body["token"]})).json()
        assert me == {"user": "mod", "role": "moderator", "via": "web"}

    async def test_wrong_password(self, env):
        client, *_ = env
        st, body = await _login(client, "mod", "nope-nope")
        assert st == 401

    async def test_login_works_without_openhop(self, env):
        client, _, _, openhop = env
        await openhop.close()
        st, body = await _login(client, "view", "viewpass123")
        assert st == 200
        resp = await client.get("/api/status", headers={"X-BBS-Session": body["token"]})
        assert resp.status == 200

    async def test_bad_session_is_rejected(self, env):
        client, *_ = env
        resp = await client.get("/api/status", headers={"X-BBS-Session": "forged"})
        assert resp.status == 401

    async def test_logout_ends_the_session(self, env):
        client, *_ = env
        _, body = await _login(client, "view", "viewpass123")
        h = {"X-BBS-Session": body["token"]}
        assert (await client.post("/api/logout", headers=h)).status == 200
        assert (await client.get("/api/status", headers=h)).status == 401


class TestRoles:
    async def _h(self, client, user, pw):
        _, body = await _login(client, user, pw)
        return {"X-BBS-Session": body["token"]}

    async def test_viewer_reads_but_cannot_delete_or_advert(self, env):
        client, *_ = env
        h = await self._h(client, "view", "viewpass123")
        assert (await client.get("/api/rooms", headers=h)).status == 200
        assert (await client.post("/api/posts/1/delete", headers=h)).status == 403
        assert (await client.post("/api/advert", json={}, headers=h)).status == 403
        assert (await client.get("/api/settings", headers=h)).status == 403

    async def test_moderator_deletes_and_adverts_but_no_settings(self, env):
        client, *_ = env
        h = await self._h(client, "mod", "modpass123")
        assert (await client.post("/api/posts/1/delete", headers=h)).status == 200
        resp = await client.post("/api/advert", json={"kind": "flood"}, headers=h)
        assert (await resp.json())["ok"] is True
        assert client.control.adverts == ["flood"]
        assert (await client.get("/api/settings", headers=h)).status == 403
        assert (await client.get("/api/webusers", headers=h)).status == 403

    async def test_openhop_login_is_admin(self, env):
        client, *_ = env
        assert (await client.get("/api/settings", headers=_GOOD)).status == 200
        me = await (await client.get("/api/me", headers=_GOOD)).json()
        assert me["role"] == "admin" and me["via"] == "openhop"


class TestSettingsAndAdverts:
    async def test_save_settings(self, env):
        client, *_ = env
        resp = await client.post("/api/settings", json={"advert": {"enabled": True}}, headers=_GOOD)
        assert resp.status == 200 and (await resp.json())["restarted"] is True
        assert client.control.saved == [{"advert": {"enabled": True}}]

    async def test_invalid_settings_give_400(self, env):
        client, *_ = env
        resp = await client.post("/api/settings", json={"bad": True}, headers=_GOOD)
        assert resp.status == 400 and (await resp.json())["error"] == "bad input"

    async def test_non_json_body_gives_400(self, env):
        client, *_ = env
        resp = await client.post("/api/settings", data="nope", headers=_GOOD)
        assert resp.status == 400

    async def test_channel_adverts(self, env):
        client, *_ = env
        body = await (await client.post("/api/advert", json={"kind": "channels"}, headers=_GOOD)).json()
        assert body["message"] == "Sent to #test"


class TestWebAccounts:
    async def test_admin_manages_accounts(self, env):
        client, *_ = env
        r = await client.post("/api/webusers", json={"username": "neu", "password": "neupass123", "role": "viewer"}, headers=_GOOD)
        assert r.status == 200
        names = [u["username"] for u in (await r.json())["users"]]
        assert "neu" in names
        r = await client.post("/api/webusers/neu/role", json={"role": "admin"}, headers=_GOOD)
        assert {u["username"]: u["role"] for u in (await r.json())["users"]}["neu"] == "admin"
        r = await client.post("/api/webusers/neu/delete", headers=_GOOD)
        assert "neu" not in [u["username"] for u in (await r.json())["users"]]

    async def test_account_errors_are_400(self, env):
        client, *_ = env
        r = await client.post("/api/webusers", json={"username": "x", "password": "short", "role": "viewer"}, headers=_GOOD)
        assert r.status == 400 and "password" in (await r.json())["error"]

    async def test_users_never_contain_hashes(self, env):
        client, *_ = env
        body = await (await client.get("/api/webusers", headers=_GOOD)).json()
        assert all(set(u) == {"username", "role", "created"} for u in body["users"])

    async def test_own_password_change(self, env):
        client, *_ = env
        _, body = await _login(client, "view", "viewpass123")
        h = {"X-BBS-Session": body["token"]}
        r = await client.post("/api/me/password", json={"old": "wrong", "new": "newpass123"}, headers=h)
        assert r.status == 400
        r = await client.post("/api/me/password", json={"old": "viewpass123", "new": "newpass123"}, headers=h)
        assert r.status == 200
        assert (await _login(client, "view", "newpass123"))[0] == 200


class TestScopeWarningsInStatus:
    async def test_status_lists_scope_warnings(self, env):
        from types import SimpleNamespace
        client, _, state, _ = env
        state.bbs = SimpleNamespace(
            scope_warnings=[{"time": 1.0, "what": "DM from 'Alice'", "reason": "unscoped flood"}],
            inbound_scope=["de-sn-dd"],
            throttle_status={"dm": [{"who": "Alice", "key": "ab", "seconds_left": 30, "dropped": 2}], "channels": []},
        )
        body = await (await client.get("/api/status", headers=_GOOD)).json()
        assert body["inbound_scope"] == ["de-sn-dd"]
        assert body["scope_warnings"][0]["reason"] == "unscoped flood"
        assert body["throttle"]["dm"][0]["dropped"] == 2

    async def test_status_without_running_bbs(self, env):
        client, *_ = env
        body = await (await client.get("/api/status", headers=_GOOD)).json()
        assert body["scope_warnings"] == [] and body["inbound_scope"] == []
        assert body["throttle"] == {"dm": [], "channels": []}
