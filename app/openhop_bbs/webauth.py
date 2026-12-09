"""Own logins for the plugin's web page (in addition to the openHop login).

openHop API tokens are administrator-equivalent for the whole repeater, so
handing one out just to read or moderate the BBS is too much. These accounts
grant access to the BBS page only, with three roles:

    viewer     read status, rooms, posts, users
    moderator  + delete posts, send adverts
    admin      + settings and account management

A valid openHop login always counts as admin.

Storage: `webusers.json` in the plugin data dir, written atomically with
mode 0600. Passwords are hashed with scrypt (stdlib, per-user salt).
Sessions live in memory only (a plugin restart logs everyone out) and expire
after SESSION_TTL. Repeated failed logins lock that user name briefly.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROLES = ("viewer", "moderator", "admin")
SESSION_TTL = 12 * 3600.0
_LOCK_AFTER = 5             # failed logins in a row …
_LOCK_SECS = 60.0           # … lock the user name for this long
_MIN_PASSWORD = 8
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


def role_at_least(role: str, needed: str) -> bool:
    return ROLES.index(role) >= ROLES.index(needed)


class WebAuthError(ValueError):
    """Invalid input for an account operation (shown to the admin)."""


def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT).hex()


@dataclass
class Session:
    user: str
    role: str
    expires: float


class WebUsers:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._sessions: dict[str, Session] = {}
        self._failures: dict[str, tuple[int, float]] = {}

    # -- storage ---------------------------------------------------------
    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        users = data.get("users") if isinstance(data, dict) else None
        return users if isinstance(users, dict) else {}

    def _save(self, users: dict[str, dict[str, Any]]) -> None:
        tmp = self._path.with_name(self._path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"users": users}, f, indent=1, sort_keys=True)
        os.replace(tmp, self._path)

    # -- accounts --------------------------------------------------------
    def list(self) -> list[dict[str, Any]]:
        return [
            {"username": name, "role": u.get("role", "viewer"), "created": u.get("created")}
            for name, u in sorted(self._load().items())
        ]

    def create(self, username: str, password: str, role: str) -> None:
        if not _NAME_RE.match(username or ""):
            raise WebAuthError("user name: 1-32 characters, letters, digits, . _ -")
        if role not in ROLES:
            raise WebAuthError(f"role must be one of {', '.join(ROLES)}")
        users = self._load()
        if username in users:
            raise WebAuthError("user already exists")
        users[username] = {"role": role, "created": int(time.time()), **self._new_secret(password)}
        self._save(users)

    def set_password(self, username: str, password: str) -> None:
        users = self._load()
        if username not in users:
            raise WebAuthError("unknown user")
        users[username].update(self._new_secret(password))
        self._save(users)
        self._drop_sessions(username)

    def set_role(self, username: str, role: str) -> None:
        if role not in ROLES:
            raise WebAuthError(f"role must be one of {', '.join(ROLES)}")
        users = self._load()
        if username not in users:
            raise WebAuthError("unknown user")
        users[username]["role"] = role
        self._save(users)
        self._drop_sessions(username)

    def delete(self, username: str) -> None:
        users = self._load()
        if users.pop(username, None) is None:
            raise WebAuthError("unknown user")
        self._save(users)
        self._drop_sessions(username)

    @staticmethod
    def _new_secret(password: str) -> dict[str, str]:
        if len(password or "") < _MIN_PASSWORD:
            raise WebAuthError(f"password: at least {_MIN_PASSWORD} characters")
        salt = secrets.token_bytes(16)
        return {"salt": salt.hex(), "hash": _hash(password, salt)}

    # -- sessions --------------------------------------------------------
    def login(self, username: str, password: str, now: float | None = None) -> tuple[str, Session] | None:
        """Return (token, session) for valid credentials, else None."""
        now = time.time() if now is None else now
        count, until = self._failures.get(username, (0, 0.0))
        if until > now:
            return None
        user = self._load().get(username)
        ok = False
        if user:
            try:
                ok = hmac.compare_digest(_hash(password, bytes.fromhex(user["salt"])), user["hash"])
            except (KeyError, ValueError):
                ok = False
        else:
            _hash(password, b"timing-equalizer")  # same cost for unknown names
        if not ok or user is None:
            count += 1
            self._failures[username] = (count, now + _LOCK_SECS if count >= _LOCK_AFTER else 0.0)
            return None
        self._failures.pop(username, None)
        token = secrets.token_urlsafe(32)
        session = Session(username, user["role"] if user["role"] in ROLES else "viewer", now + SESSION_TTL)
        self._sessions[token] = session
        return token, session

    def session(self, token: str, now: float | None = None) -> Session | None:
        now = time.time() if now is None else now
        s = self._sessions.get(token)
        if s is None or s.expires < now:
            self._sessions.pop(token, None)
            return None
        return s

    def logout(self, token: str) -> None:
        self._sessions.pop(token, None)

    def _drop_sessions(self, username: str) -> None:
        for token in [t for t, s in self._sessions.items() if s.user == username]:
            del self._sessions[token]
