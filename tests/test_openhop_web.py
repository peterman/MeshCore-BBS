"""Tests for the plugin's web API — a fake openHop answers /auth/verify."""

import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bbs.store import BBSStore
from openhop_bbs.web import OpenHopAuth, RunState, build_app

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


@pytest.fixture
async def env(db_path):
    fake = _FakeOpenHop()
    openhop = TestServer(fake.app())
    await openhop.start_server()
    state = RunState()
    app = build_app(
        db_path,
        OpenHopAuth(str(openhop.make_url(""))),
        state,
        {"name": "Test BBS", "companion": "127.0.0.1:5000", "rooms_configured": ["lobby"]},
    )
    client = TestClient(TestServer(app))
    await client.start_server()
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
