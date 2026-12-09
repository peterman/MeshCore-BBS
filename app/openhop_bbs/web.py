"""Small JSON API behind the plugin's web page in the openHop UI.

openHop serves the plugin's STATIC page (ui/index.html) at
/plugins/meshcore-bbs/ on its own origin, but runs no plugin code there (it
has no proxy for plugins). The page therefore talks to this API, which the
plugin process serves on its own port (default 8091) — reached either through
a reverse proxy that routes /plugins/meshcore-bbs/api/* here (same origin,
one port), or directly on the port as a fallback.

Two ways in:
- the openHop login (`Authorization: Bearer <jwt>` or `X-API-Key`), accepted
  if openHop's `GET /auth/verify` accepts it — always role "admin";
- an own web login (`X-BBS-Session: <token>` from POST /api/login), see
  webauth.py — role viewer / moderator / admin.
Positive openHop checks are cached briefly (hashed, never the raw token).

Private messages are deliberately NOT exposed — only rooms, posts, users and
counters. Write actions: soft-delete a post and send adverts (moderator),
settings and web accounts (admin).
"""

import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import aiohttp
from aiohttp import web

from bbs.store import BBSStore
from openhop_bbs import PLUGIN_ID
from openhop_bbs.webauth import Session, WebAuthError, WebUsers, role_at_least

PROXY_PREFIX = f"/plugins/{PLUGIN_ID}"
SESSION_HEADER = "X-BBS-Session"

_LOGGER = logging.getLogger("openhop_bbs.web")

_AUTH_TTL = 60.0          # seconds a verified openHop credential is trusted
_AUTH_CACHE_MAX = 64
_VERIFY_TIMEOUT = aiohttp.ClientTimeout(total=5)
_POST_LIMIT_MAX = 200

_CORS = {
    # Header auth only, no cookies — a wildcard origin cannot be abused to
    # ride an ambient session.
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": f"Authorization, X-API-Key, {SESSION_HEADER}, Content-Type",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Max-Age": "600",
}

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

# Typed request key where aiohttp has it (>= 3.13), plain string before.
_SESSION: Any = web.RequestKey("session", object) if hasattr(web, "RequestKey") else "session"


@dataclass
class RunState:
    """What the launcher is doing right now; shown on the status page."""

    phase: str = "starting"          # starting | connecting | running | waiting | stopped
    since: float = field(default_factory=time.time)
    last_error: str = ""
    retry_at: float | None = None
    started_at: float = field(default_factory=time.time)
    name: str = ""                   # effective BBS name once connected
    bbs: Any = None                  # the running MeshCoreBBS (scope warnings)

    def set(self, phase: str, error: str = "", retry_at: float | None = None) -> None:
        self.phase, self.since, self.retry_at = phase, time.time(), retry_at
        if error:
            self.last_error = error


class Control(Protocol):
    """Actions on the running BBS, provided by the launcher."""

    def get_settings(self) -> dict[str, Any]: ...

    async def save_settings(self, data: dict[str, Any]) -> dict[str, Any]: ...

    async def send_advert(self, flood: bool) -> str: ...

    async def send_channel_adverts(self) -> str: ...


class OpenHopAuth:
    """Validates a request's credential against openHop's /auth/verify."""

    def __init__(self, openhop_url: str) -> None:
        self._verify_url = openhop_url.rstrip("/") + "/auth/verify"
        self._ok: dict[str, float] = {}

    @staticmethod
    def credential(request: web.Request) -> tuple[str, str] | None:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and len(auth) > 7:
            return "Authorization", auth
        key = request.headers.get("X-API-Key", "")
        if key:
            return "X-API-Key", key
        return None

    async def check(self, request: web.Request) -> bool:
        cred = self.credential(request)
        if cred is None:
            return False
        digest = hashlib.sha256(f"{cred[0]}:{cred[1]}".encode()).hexdigest()
        now = time.monotonic()
        if self._ok.get(digest, 0.0) > now:
            return True
        ok = await self._verify(cred)
        if ok:
            if len(self._ok) >= _AUTH_CACHE_MAX:
                self._ok = {k: v for k, v in self._ok.items() if v > now}
            self._ok[digest] = now + _AUTH_TTL
        return ok

    async def _verify(self, cred: tuple[str, str]) -> bool:
        try:
            async with (
                aiohttp.ClientSession(timeout=_VERIFY_TIMEOUT) as session,
                session.get(self._verify_url, headers={cred[0]: cred[1]}) as resp,
            ):
                if resp.status != 200:
                    return False
                body = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            _LOGGER.warning(f"openHop auth check failed: {exc}")
            raise web.HTTPServiceUnavailable(reason="openHop not reachable for login check") from exc
        return isinstance(body, dict) and body.get("success") is True


def _rows(rows: Any) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]


def build_app(
    db_path: str,
    auth: OpenHopAuth,
    state: RunState,
    info: dict[str, Any],
    users: WebUsers,
    control: Control | None = None,
) -> web.Application:
    """aiohttp app with the API routes; `info` carries static facts (name, companion, version)."""
    store = BBSStore(db_path)
    opened = False
    needs: dict[Handler, str] = {}   # handler → minimum role; absent = public

    def db() -> BBSStore:
        # Opened lazily, on first use — by then the BBS normally has created
        # the schema (connect() is idempotent either way).
        nonlocal opened
        if not opened:
            store.connect()
            opened = True
        return store

    async def who(request: web.Request) -> Session | None:
        token = request.headers.get(SESSION_HEADER, "")
        if token:
            return users.session(token)
        if await auth.check(request):
            return Session("openHop", "admin", time.time() + _AUTH_TTL)
        return None

    @web.middleware
    async def guard(request: web.Request, handler: Handler) -> web.StreamResponse:
        if request.method == "OPTIONS":
            return web.Response(status=204, headers=_CORS)
        try:
            needed = needs.get(handler)
            if needed is None:
                resp = await handler(request)
            else:
                session = await who(request)
                if session is None:
                    resp = web.json_response({"error": "login required"}, status=401)
                elif not role_at_least(session.role, needed):
                    resp = web.json_response({"error": f"needs role {needed}"}, status=403)
                else:
                    request[_SESSION] = session
                    resp = await handler(request)
        except web.HTTPException as exc:
            # 404/405 from routing, 400 from bad bodies, 503 from the auth
            # check — always as JSON, with CORS.
            resp = web.json_response({"error": exc.reason}, status=exc.status)
        resp.headers.update(_CORS)
        return resp

    async def body(request: web.Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(reason="JSON body expected") from None
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(reason="JSON object expected")
        return data

    def need_control() -> Control:
        if control is None:
            raise web.HTTPServiceUnavailable(reason="not available")
        return control

    def by(request: web.Request) -> str:
        return request[_SESSION].user

    # -- login -----------------------------------------------------------
    async def login(request: web.Request) -> web.Response:
        data = await body(request)
        result = users.login(str(data.get("username", "")), str(data.get("password", "")))
        if result is None:
            return web.json_response({"error": "login failed"}, status=401)
        token, session = result
        _LOGGER.info(f"Web login: {session.user} ({session.role}).")
        return web.json_response(
            {"token": token, "user": session.user, "role": session.role, "expires": session.expires}
        )

    async def logout(request: web.Request) -> web.Response:
        users.logout(request.headers.get(SESSION_HEADER, ""))
        return web.json_response({"ok": True})

    async def me(request: web.Request) -> web.Response:
        s: Session = request[_SESSION]
        via = "openhop" if s.user == "openHop" else "web"
        return web.json_response({"user": s.user, "role": s.role, "via": via})

    async def own_password(request: web.Request) -> web.Response:
        s: Session = request[_SESSION]
        if s.user == "openHop":
            return web.json_response({"error": "change the openHop password in openHop"}, status=400)
        data = await body(request)
        if users.login(s.user, str(data.get("old", ""))) is None:
            return web.json_response({"error": "current password is wrong"}, status=400)
        try:
            users.set_password(s.user, str(data.get("new", "")))
        except WebAuthError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, "relogin": True})

    # -- BBS data --------------------------------------------------------
    async def status(request: web.Request) -> web.Response:
        try:
            counts = db().get_stats()
        except Exception as exc:  # DB not there yet / locked
            counts = {"error": str(exc)}
        return web.json_response(
            {
                **info,
                # With an empty bbs.name the BBS takes the companion's name,
                # which is only known after connecting.
                "name": state.name or info.get("name") or "",
                "phase": state.phase,
                "since": state.since,
                "last_error": state.last_error,
                "retry_at": state.retry_at,
                "started_at": state.started_at,
                "counts": counts,
                "scope_warnings": list(getattr(state.bbs, "scope_warnings", []))[-10:],
                "inbound_scope": list(getattr(state.bbs, "inbound_scope", [])),
                "throttle": getattr(state.bbs, "throttle_status", None) or {"dm": [], "channels": []},
                "role": request[_SESSION].role,
            }
        )

    async def rooms(request: web.Request) -> web.Response:
        rows = _rows(db().list_rooms_with_stats())
        for row in rows:
            row["members"] = _rows(db().room_members(row["name"]))
        return web.json_response(rows)

    async def posts(request: web.Request) -> web.Response:
        try:
            limit = int(request.query.get("limit", "50"))
        except ValueError:
            limit = 50
        limit = max(1, min(limit, _POST_LIMIT_MAX))
        return web.json_response(_rows(db().list_posts(request.match_info["room"], limit)))

    async def mesh_users(request: web.Request) -> web.Response:
        rows = [
            {k: r[k] for k in ("pubkey", "name", "current_room", "first_seen", "last_seen")}
            for r in db().list_all_users()
        ]
        return web.json_response(rows)

    async def delete_post(request: web.Request) -> web.Response:
        try:
            post_id = int(request.match_info["post_id"])
        except ValueError:
            return web.json_response({"error": "invalid post id"}, status=400)
        deleted = db().delete_post(post_id)
        if deleted:
            _LOGGER.info(f"Post {post_id} deleted via web UI by {by(request)}.")
        return web.json_response({"deleted": deleted}, status=200 if deleted else 404)

    # -- adverts and settings --------------------------------------------
    async def advert(request: web.Request) -> web.Response:
        data = await body(request)
        kind = str(data.get("kind", "zero-hop"))
        try:
            if kind == "channels":
                msg = await need_control().send_channel_adverts()
            else:
                msg = await need_control().send_advert(kind == "flood")
        except (OSError, RuntimeError, TimeoutError) as exc:
            return web.json_response({"error": f"advert failed: {exc}"}, status=503)
        _LOGGER.info(f"Advert ({kind}) via web UI by {by(request)}: {msg}")
        return web.json_response({"ok": True, "message": msg})

    async def settings_get(request: web.Request) -> web.Response:
        return web.json_response(need_control().get_settings())

    async def settings_save(request: web.Request) -> web.Response:
        data = await body(request)
        try:
            saved = await need_control().save_settings(data)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        _LOGGER.info(f"Settings changed via web UI by {by(request)}.")
        return web.json_response({**saved, "restarted": True})

    # -- web accounts ----------------------------------------------------
    def account_op(fn: Callable[[], None]) -> web.Response:
        try:
            fn()
        except WebAuthError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, "users": users.list()})

    async def webusers_list(request: web.Request) -> web.Response:
        return web.json_response({"users": users.list()})

    async def webusers_create(request: web.Request) -> web.Response:
        data = await body(request)
        _LOGGER.info(f"Web account {data.get('username')!r} created by {by(request)}.")
        return account_op(lambda: users.create(
            str(data.get("username", "")), str(data.get("password", "")), str(data.get("role", "viewer"))
        ))

    async def webusers_password(request: web.Request) -> web.Response:
        data = await body(request)
        return account_op(lambda: users.set_password(request.match_info["name"], str(data.get("password", ""))))

    async def webusers_role(request: web.Request) -> web.Response:
        data = await body(request)
        return account_op(lambda: users.set_role(request.match_info["name"], str(data.get("role", ""))))

    async def webusers_delete(request: web.Request) -> web.Response:
        _LOGGER.info(f"Web account {request.match_info['name']!r} deleted by {by(request)}.")
        return account_op(lambda: users.delete(request.match_info["name"]))

    routes: list[tuple[str, str, Handler, str | None]] = [
        ("POST", "/login", login, None),
        ("POST", "/logout", logout, "viewer"),
        ("GET", "/me", me, "viewer"),
        ("POST", "/me/password", own_password, "viewer"),
        ("GET", "/status", status, "viewer"),
        ("GET", "/rooms", rooms, "viewer"),
        ("GET", "/rooms/{room}/posts", posts, "viewer"),
        ("GET", "/users", mesh_users, "viewer"),
        ("POST", "/posts/{post_id}/delete", delete_post, "moderator"),
        ("POST", "/advert", advert, "moderator"),
        ("GET", "/settings", settings_get, "admin"),
        ("POST", "/settings", settings_save, "admin"),
        ("GET", "/webusers", webusers_list, "admin"),
        ("POST", "/webusers", webusers_create, "admin"),
        ("POST", "/webusers/{name}/password", webusers_password, "admin"),
        ("POST", "/webusers/{name}/role", webusers_role, "admin"),
        ("POST", "/webusers/{name}/delete", webusers_delete, "admin"),
    ]

    app = web.Application(middlewares=[guard])
    # Every route answers at /api/… (direct port access) AND at
    # /plugins/<id>/api/… — so a reverse proxy in front of openHop can send
    # that one path prefix to this port and the page needs no second port.
    for method, path, handler, role in routes:
        if role:
            needs[handler] = role
        for prefix in ("", PROXY_PREFIX):
            app.router.add_route(method, f"{prefix}/api{path}", handler)

    async def _close(_: web.Application) -> None:
        store.close()

    app.on_cleanup.append(_close)
    return app


async def start_web(app: web.Application, bind: str, port: int) -> web.AppRunner:
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, bind, port).start()
    _LOGGER.info(f"Web API listening on {bind}:{port}")
    return runner
