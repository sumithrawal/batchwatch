"""BatchWatch accounts. Run on the box; there is no sign-up page.

    python -m scripts.users add NAME        # asks for a password
    python -m scripts.users passwd NAME     # new password; signs the person out everywhere
    python -m scripts.users disable NAME    # no more sign-in; their history stays
    python -m scripts.users enable NAME
    python -m scripts.users token NAME      # a 90-day token for the JSON API, shown once
    python -m scripts.users list
"""
from __future__ import annotations

import argparse
import getpass
import sys

import psycopg

from app import auth
from app.db import database_url


def _id(conn: psycopg.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM users WHERE lower(name) = lower(%s)", (name.strip(),)).fetchone()
    if row is None:
        raise SystemExit(f"no account named {name!r}")
    return row[0]


def add(conn: psycopg.Connection, name: str, password: str) -> int:
    uid = conn.execute("INSERT INTO users (name, password_hash) VALUES (%s, %s) RETURNING id",
                       (name.strip(), auth.hash_password(password))).fetchone()[0]
    conn.commit()
    return uid


def set_password(conn: psycopg.Connection, name: str, password: str) -> None:
    uid = _id(conn, name)
    conn.execute("UPDATE users SET password_hash = %s WHERE id = %s", (auth.hash_password(password), uid))
    conn.execute("DELETE FROM sessions WHERE user_id = %s", (uid,))
    conn.execute("DELETE FROM login_failures WHERE name_key = lower(%s)", (name.strip(),))
    conn.commit()


def set_disabled(conn: psycopg.Connection, name: str, disabled: bool) -> None:
    uid = _id(conn, name)
    conn.execute("UPDATE users SET disabled_at = CASE WHEN %s THEN now() END WHERE id = %s", (disabled, uid))
    conn.execute("DELETE FROM sessions WHERE user_id = %s", (uid,))
    conn.commit()


def token(conn: psycopg.Connection, name: str) -> str:
    return auth.start_session(conn, _id(conn, name), "api")


def _ask_password() -> str:
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\n")
    first = getpass.getpass(f"Password (at least {auth.MIN_PASSWORD} characters): ")
    if getpass.getpass("Again: ") != first:
        raise SystemExit("the two passwords differ; nothing changed")
    return first


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["add", "passwd", "disable", "enable", "token", "list"])
    ap.add_argument("name", nargs="?")
    a = ap.parse_args(argv)
    if a.command != "list" and not (a.name or "").strip():
        ap.error(f"{a.command} needs a NAME")
    with psycopg.connect(database_url()) as conn:
        try:
            if a.command == "add":
                add(conn, a.name, _ask_password())
                print(f"Added {a.name.strip()}.")
            elif a.command == "passwd":
                set_password(conn, a.name, _ask_password())
                print("Password changed. Signed out everywhere.")
            elif a.command in ("disable", "enable"):
                set_disabled(conn, a.name, a.command == "disable")
                print(f"{a.name.strip()}: {a.command}d.")
            elif a.command == "token":
                print(token(conn, a.name))
            else:
                for name, off in conn.execute("SELECT name, disabled_at FROM users ORDER BY id"):
                    print(name + ("  (disabled)" if off else ""))
        except psycopg.errors.UniqueViolation:
            raise SystemExit(f"{a.name.strip()!r} already exists") from None
        except (ValueError, psycopg.errors.CheckViolation) as e:
            raise SystemExit(str(e).splitlines()[0]) from None


if __name__ == "__main__":
    main()
