"""Password login, sessions, rate limiting and the local-network guard."""

from __future__ import annotations

import hashlib
import ipaddress
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from archivist import settings

COOKIE = "archivist_session"
SESSION_DAYS = 30
_ph = PasswordHasher()   # argon2id with the library's current recommended parameters


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(stored: str | None, password: str) -> bool:
    if not stored:
        return False
    try:
        return _ph.verify(stored, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def create_session(conn: sqlite3.Connection, user_agent: str = "") -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    conn.execute("INSERT INTO web_session (token_hash, created_at, expires_at, last_seen, user_agent) VALUES (?,?,?,?,?)",
                 (_digest(token), now.isoformat(timespec="seconds"),
                  (now + timedelta(days=SESSION_DAYS)).isoformat(timespec="seconds"),
                  now.isoformat(timespec="seconds"), user_agent[:200]))
    conn.execute("DELETE FROM web_session WHERE expires_at < ?", (now.isoformat(timespec="seconds"),))
    return token


def session_valid(conn: sqlite3.Connection, token: str | None) -> bool:
    if not token:
        return False
    row = conn.execute("SELECT expires_at FROM web_session WHERE token_hash=?", (_digest(token),)).fetchone()
    if not row:
        return False
    return datetime.fromisoformat(row[0]) > datetime.now(timezone.utc)


def end_session(conn: sqlite3.Connection, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM web_session WHERE token_hash=?", (_digest(token),))


def password_set(conn: sqlite3.Connection) -> bool:
    return bool(settings.get(conn, settings.PASSWORD_KEY))


class RateLimiter:
    """At most ``limit`` failed logins per address per ``window`` seconds."""

    def __init__(self, limit: int = 5, window: float = 300):
        self.limit = limit
        self.window = window
        self._fails: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def retry_after(self, key: str) -> int:
        with self._lock:
            q = self._fails[key]
            now = time.monotonic()
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return int(self.window - (now - q[0])) + 1
            return 0

    def failed(self, key: str) -> None:
        with self._lock:
            self._fails[key].append(time.monotonic())

    def reset(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


def ip_allowed(host: str, networks: list[str]) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    for net in networks:
        try:
            if ip in ipaddress.ip_network(net, strict=False):
                return True
        except ValueError:
            continue
    return False
