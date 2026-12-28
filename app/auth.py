"""Accounts, sessions and lockout. Standard library only (hashlib.scrypt, secrets).

Two ways in, never interchangeable:
- the phone screen (/app): a password gives a browser session, kept in an HttpOnly cookie;
- the JSON API (/purchases, /matches): `Authorization: Bearer <token>` from `python -m scripts.users token NAME`.
  WHY no cookie on the JSON API: a browser sends cookies by itself, so a cookie API would need CSRF tokens too.
GET /health needs neither (deploy.sh and the container health check call it).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import timedelta

import psycopg
from fastapi import Depends, Header, HTTPException
from psycopg.rows import dict_row

from app.db import get_conn

N, R, P = 2**15, 8, 1                       # about 32 MB and 0.1 s per password check
MIN_PASSWORD = 10
MAX_PASSWORD = 200
MAX_FAILURES, LOCK_MINUTES = 5, 15          # 5 wrong passwords for one name in 15 minutes lock that name
LIFETIME = {"browser": timedelta(days=14), "api": timedelta(days=90)}


@dataclass(frozen=True)
class User:
    id: int
    name: str


class Locked(Exception):
    """Too many wrong passwords for this name."""


def hash_password(password: str) -> str:
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise ValueError(f"the password needs {MIN_PASSWORD} to {MAX_PASSWORD} characters")
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, maxmem=2**27)
    return f"scrypt${N}${R}${P}${base64.b64encode(salt).decode()}${base64.b64encode(key).decode()}"


def verify_password(password: str, stored: str) -> bool:
    _, n, r, p, salt, key = stored.split("$")
    got = hashlib.scrypt(password[:MAX_PASSWORD + 1].encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                         maxmem=2**27)
    return hmac.compare_digest(got, base64.b64decode(key))


# WHY: an unknown name takes as long as a wrong password, so timing does not tell which names exist.
_DUMMY = f"scrypt${N}${R}${P}${base64.b64encode(b'0' * 16).decode()}${base64.b64encode(b'0' * 64).decode()}"


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _row(conn: psycopg.Connection, sql: str, args: tuple) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(sql, args).fetchone()


def authenticate(conn: psycopg.Connection, name: str, password: str) -> User | None:
    """The user, or None for a wrong name or password. Raises Locked. Commits the failure it records."""
    key = name.strip().lower()[:100]
    # One attempt per name at a time, so parallel guesses cannot slip past the count.
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"batchwatch-login-{key}",))
    fails = _row(conn, "SELECT count(*) AS n FROM login_failures WHERE name_key = %s "
                       "AND at > clock_timestamp() - make_interval(mins => %s)", (key, LOCK_MINUTES))["n"]
    if fails >= MAX_FAILURES:
        conn.commit()
        raise Locked
    u = _row(conn, "SELECT id, name, password_hash FROM users WHERE lower(name) = %s AND disabled_at IS NULL", (key,))
    if verify_password(password, u["password_hash"] if u else _DUMMY) and u:
        conn.execute("DELETE FROM login_failures WHERE name_key = %s", (key,))
        conn.commit()
        return User(u["id"], u["name"])
    conn.execute("DELETE FROM login_failures WHERE at < clock_timestamp() - interval '1 day'")
    conn.execute("INSERT INTO login_failures (name_key) VALUES (%s)", (key,))
    conn.commit()
    return None


def start_session(conn: psycopg.Connection, user_id: int, kind: str = "browser") -> str:
    """Returns the token; the database keeps only its hash. Commits."""
    token = secrets.token_urlsafe(32)
    conn.execute("DELETE FROM sessions WHERE expires_at < now()")
    conn.execute("INSERT INTO sessions (token_sha256, user_id, kind, expires_at) VALUES (%s, %s, %s, now() + %s)",
                 (_sha(token), user_id, kind, LIFETIME[kind]))
    conn.commit()
    return token


def session_user(conn: psycopg.Connection, token: str | None, kind: str) -> User | None:
    if not token:
        return None
    u = _row(conn, "SELECT u.id, u.name FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_sha256 = %s "
                   "AND s.kind = %s AND s.expires_at > now() AND u.disabled_at IS NULL", (_sha(token), kind))
    return User(u["id"], u["name"]) if u else None


def end_session(conn: psycopg.Connection, token: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_sha256 = %s", (_sha(token),))
    conn.commit()


def csrf_token(cookie: str) -> str:
    """The form token that belongs to a cookie. Another site can make a browser send the cookie, but it cannot
    read it, so it cannot work this out."""
    return hashlib.sha256(b"batchwatch-csrf:" + cookie.encode()).hexdigest()


def csrf_ok(cookie: str | None, sent: object) -> bool:
    return bool(cookie) and isinstance(sent, str) and hmac.compare_digest(csrf_token(cookie).encode(), sent.encode())


def api_user(authorization: str | None = Header(None), conn: psycopg.Connection = Depends(get_conn)) -> User:
    """Dependency of every JSON API route."""
    scheme, _, token = (authorization or "").partition(" ")
    user = session_user(conn, token.strip(), "api") if scheme.lower() == "bearer" else None
    if user is None:
        raise HTTPException(401, "send Authorization: Bearer <token>; make one with: python -m scripts.users token NAME")
    return user
