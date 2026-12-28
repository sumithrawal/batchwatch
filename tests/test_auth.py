"""Accounts, lockout, sessions, API tokens, and what stays public. Real Postgres, synthetic names."""
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app import auth, main
from app.db import get_conn
from scripts import users

PW = "correct horse battery"


@pytest.fixture
def db(fresh_db_url):
    with psycopg.connect(fresh_db_url) as c:
        users.add(c, "Asha", PW)
        yield c


@pytest.fixture
def client(db, fresh_db_url):
    def conn():
        with psycopg.connect(fresh_db_url, row_factory=dict_row) as c:
            yield c
    main.app.dependency_overrides[get_conn] = conn
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()


def test_password_hash_is_salted_and_checked():
    a, b = auth.hash_password(PW), auth.hash_password(PW)
    assert a != b and PW not in a and auth.verify_password(PW, a) and not auth.verify_password(PW + "x", a)
    with pytest.raises(ValueError, match="10"):
        auth.hash_password("short")


def test_sign_in_ignores_case_and_a_disabled_account_cannot(db):
    assert auth.authenticate(db, " asha ", PW).name == "Asha"
    assert auth.authenticate(db, "Asha", "wrong password") is None and auth.authenticate(db, "nobody", PW) is None
    token = auth.start_session(db, 1)
    users.set_disabled(db, "Asha", True)
    assert auth.authenticate(db, "Asha", PW) is None and auth.session_user(db, token, "browser") is None


def test_five_wrong_passwords_lock_the_name_for_a_while(db):
    for _ in range(auth.MAX_FAILURES):
        assert auth.authenticate(db, "ASHA", "wrong password") is None
    with pytest.raises(auth.Locked):
        auth.authenticate(db, "Asha", PW)                                 # even the right password waits
    db.execute("UPDATE login_failures SET at = at - interval '16 minutes'")
    assert auth.authenticate(db, "Asha", PW).name == "Asha"
    assert db.execute("SELECT count(*) FROM login_failures").fetchone()[0] == 0


def test_sessions_are_stored_hashed_expire_and_do_not_cross_kinds(db):
    token = auth.start_session(db, 1)
    assert auth.session_user(db, token, "browser").name == "Asha" and auth.session_user(db, token, "api") is None
    assert token not in str(db.execute("SELECT * FROM sessions").fetchall())
    db.execute("UPDATE sessions SET expires_at = now() - interval '1 second'")
    assert auth.session_user(db, token, "browser") is None
    other = auth.start_session(db, 1)
    users.set_password(db, "asha", "another long one")
    assert auth.session_user(db, other, "browser") is None                # a new password signs out everywhere


def test_json_api_needs_a_token_and_health_does_not(client, db):
    assert client.get("/health").status_code == 200
    calls = [("GET", "/matches"), ("GET", "/matches/1"), ("GET", "/matches/1/crop"), ("POST", "/matches/1/decision"),
             ("POST", "/purchases"), ("GET", "/purchases/1")]
    declared = {(m.upper(), p) for p, ops in main.app.openapi()["paths"].items() for m in ops} - {("GET", "/health")}
    assert len(declared) == len(calls)                                    # a new route must be added here
    browser = auth.start_session(db, 1)
    for method, path in calls:
        assert client.request(method, path).status_code == 401, path
        assert client.request(method, path, headers={"Authorization": f"Bearer {browser}"}).status_code == 401, path
    api = {"Authorization": f"Bearer {users.token(db, 'Asha')}"}
    assert client.get("/matches", headers=api).json()["count"] == 0
    assert client.get("/purchases/1", headers=api).status_code == 404


def test_users_command(fresh_db_url, monkeypatch, capsys):
    monkeypatch.setattr(users, "database_url", lambda: fresh_db_url)
    monkeypatch.setattr(users, "_ask_password", lambda: PW)
    users.main(["add", "Ravi"])
    users.main(["disable", "ravi"])
    users.main(["list"])
    assert "Ravi  (disabled)" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="already exists"):
        users.main(["add", "RAVI"])
    with pytest.raises(SystemExit, match="no account"):
        users.main(["token", "nobody"])


def test_purchase_log_cannot_be_changed(db):
    pid = db.execute("INSERT INTO purchases (photo_sha256, input_type, read_path) VALUES (%s, 'strip', 'ocr') RETURNING id",
                     ("a" * 64,)).fetchone()[0]
    db.execute("INSERT INTO purchase_events (purchase_id, actor, action) VALUES (%s, 'Asha', 'uploaded')", (pid,))
    db.commit()
    for stmt in ("UPDATE purchase_events SET actor = 'x'", "DELETE FROM purchase_events", "TRUNCATE purchase_events"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            db.execute(stmt)
        db.rollback()
    with pytest.raises(psycopg.errors.CheckViolation):                    # "corrected" must say what changed
        db.execute("INSERT INTO purchase_events (purchase_id, actor, action) VALUES (%s, 'Asha', 'corrected')", (pid,))
