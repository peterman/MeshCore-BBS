"""Small JSON API behind the plugin's web page in the openHop UI.

openHop serves the plugin's STATIC page (ui/index.html) at
/plugins/meshcore-bbs/ on its own origin, but runs no plugin code there (it
has no proxy for plugins). The page therefore talks to this API, which the
plugin process serves on its own port (default 8091) — reached either through
a reverse proxy that routes /plugins/meshcore-bbs/api/* here (same origin,
one port), or directly on the port as a fallback.

Authentication is delegated to openHop: the page forwards the user's openHop
login (`Authorization: Bearer <jwt>`, or `X-API-Key`) and every request is
accepted only if openHop's `GET /auth/verify` accepts that same credential.
Positive results are cached briefly (hashed, never the raw token) so the page
does not hit openHop on every poll. No separate BBS password exists.

Private messages are deliberately NOT exposed — only rooms, posts, users and
counters. The one write action is the soft-delete of a post (same as
`admin.py delete-post`).
"""

import hashlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from aiohttp import web

from bbs.store import BBSStore
from openhop_bbs import PLUGIN_ID

PROXY_PREFIX = f"/plugins/{PLUGIN_ID}"

_LOGGER = logging.getLogger("openhop_bbs.web")

_AUTH_TTL = 60.0          # seconds a verified credential is trusted
_AUTH_CACHE_MAX = 64
_VERIFY_TIMEOUT = aiohttp.ClientTimeout(total=5)
_POST_LIMIT_MAX = 200

_CORS = {
    # Bearer/API-key auth only, no cookies — a wildcard origin cannot be
    # abused to ride an ambient session.
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Authorization, X-API-Key, Content-Type",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Max-Age": "600",
}


@dataclass
class RunState:
    """What the launcher is doing right now; shown on the status page."""

    phase: str = "starting"          # starting | connecting | running | waiting | stopped
    since: float = field(default_factory=time.time)
    last_error: str = ""
    retry_at: float | None = None
    started_at: float = field(default_factory=time.time)
    name: str = ""                   # effective BBS name once connected

    def set(self, phase: str, error: str = "", retry_at: float | None = None) -> None:
        self.phase, self.since, self.retry_at = phase, time.time(), retry_at
        if error:
            self.last_error = error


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
) -> web.Application:
    """aiohttp app with the API routes; `info` carries static facts (name, companion)."""
    store = BBSStore(db_path)
    opened = False

    def db() -> BBSStore:
        # Opened lazily, on first use — by then the BBS normally has created
        # the schema (connect() is idempotent either way).
        nonlocal opened
        if not opened:
            store.connect()
            opened = True
        return store

    @web.middleware
    async def guard(request: web.Request, handler: Any) -> web.StreamResponse:
        if request.method == "OPTIONS":
            return web.Response(status=204, headers=_CORS)
        try:
            if not await auth.check(request):
                resp: web.StreamResponse = web.json_response(
                    {"error": "openHop login required"}, status=401
                )
            else:
                resp = await handler(request)
        except web.HTTPException as exc:
            # 404/405 from routing, 503 from the auth check — as JSON, with CORS.
            resp = web.json_response({"error": exc.reason}, status=exc.status)
        resp.headers.update(_CORS)
        return resp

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
        rows = _rows(db().list_posts(request.match_info["room"], limit))
        return web.json_response(rows)

    async def users(request: web.Request) -> web.Response:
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
            _LOGGER.info(f"Post {post_id} deleted via web UI.")
        return web.json_response({"deleted": deleted}, status=200 if deleted else 404)

    app = web.Application(middlewares=[guard])
    # Every route answers at /api/… (direct port access) AND at
    # /plugins/<id>/api/… — so a reverse proxy in front of openHop can send
    # that one path prefix to this port and the page needs no second port.
    for prefix in ("", PROXY_PREFIX):
        app.router.add_get(f"{prefix}/api/status", status)
        app.router.add_get(f"{prefix}/api/rooms", rooms)
        app.router.add_get(f"{prefix}/api/rooms/{{room}}/posts", posts)
        app.router.add_get(f"{prefix}/api/users", users)
        app.router.add_post(f"{prefix}/api/posts/{{post_id}}/delete", delete_post)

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
