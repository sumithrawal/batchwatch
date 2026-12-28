"""Delete on request: nothing that says what was bought may survive, and the tombstone can't be changed. Synthetic only."""
import json
import threading

import psycopg
import pytest
from psycopg.rows import dict_row

from app import main
from app.auth import User, api_user
from app.db import get_conn
from app.matching import api, matcher
from app.purchases import delete, fix, store
from tests.test_matching import _alert, _purchase
from tests.test_web import _fields, _upload, phone  # noqa: F401  (phone is a fixture)

SECRETS = ("24017", "24O17", "Examplol", "examplol", "e" * 64, "Pharma Lane", "INV-77", "my own words")


@pytest.fixture
def db(fresh_db_url, tmp_path, monkeypatch):
    monkeypatch.setattr(store, "STORE_DIR", tmp_path)
    with psycopg.connect(fresh_db_url) as c:
        yield c


def _everything(conn):
    """Every row of every table but the public alert lists, as text."""
    names = [r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                                        "AND tablename <> 'quality_alerts'").fetchall()]
    assert {"purchases", "matches", "match_events", "purchase_events", "purchase_deletions", "matcher_runs"} <= set(names)
    return {n: json.dumps(conn.execute(f'SELECT to_jsonb(t) FROM "{n}" t').fetchall(), default=str) for n in names}


def _matched(db, tmp_path):
    a = _alert(db, "EXL-24017", "Examplol 500 Tablets")
    (tmp_path / "p.png").write_bytes(b"x")
    p = _purchase(db, "EXL24017", "Examplol 500", stored=str(tmp_path / "p.png"))
    db.commit()
    matcher.run(db, "purchases")
    return a, p


def test_deleting_leaves_no_content_anywhere(phone, tmp_path):  # noqa: F811
    _upload(phone)
    with psycopg.connect(phone.url) as c:
        c.execute("UPDATE purchases SET pharmacy_name = 'Pharma Lane', invoice_no = 'INV-77'")
    phone.post("/app/memos/1", _fields(1, batch="EXL24017"))
    phone.post("/app/review/1", {"action": "reject", "note": "my own words", "batch_seen": "EXL24017"})
    phone.post("/app/memos/1", _fields(1, batch="EXL24O17"))                # reopens it: that event quotes the batch
    assert len(phone.sql("SELECT 1 FROM match_events")) == 3 and len(list(tmp_path.glob("*.png"))) == 1
    with psycopg.connect(phone.url) as c:
        before = _everything(c)
    assert all(any(s in text for text in before.values()) for s in SECRETS)     # the check below can fail
    r = phone.post("/app/memos/1/delete", {"reason": "asked_to_delete"})
    assert r.url.path == "/app/history" and "The purchase was deleted" in r.text
    with psycopg.connect(phone.url) as c:
        after = _everything(c)
    assert [(s, n) for s in SECRETS for n, text in after.items() if s in text] == []
    assert list(tmp_path.glob("*.png")) == []
    assert phone.sql("SELECT purchase_id, deleted_by, reason FROM purchase_deletions") == [(1, "Asha", "asked_to_delete")]
    assert phone.sql("SELECT status, alert_id, reasons FROM matches") == [("purchase_deleted", None, {})]
    # who did what, and when, is still there
    assert phone.sql("SELECT actor, action FROM purchase_events ORDER BY id") == [
        ("Asha", "uploaded"), ("Asha", "corrected"), ("Asha", "corrected")]


def test_deleted_row_keeps_only_its_number_and_time(db, tmp_path):
    """Lists what stays, so a column added later must be blanked too (or be added here on purpose)."""
    _, p = _matched(db, tmp_path)
    delete.delete(db, p, "Asha", "duplicate")
    row = db.execute("SELECT jsonb_strip_nulls(to_jsonb(p)) FROM purchases p").fetchone()[0]
    row.pop("created_at")
    assert row == {"id": p, "line_no": 1, "deleted": True, "field_confidence": {}, "preprocess_steps": [], "cost_inr": 0}


def test_every_medicine_on_the_photo_goes_and_other_purchases_stay(db, tmp_path):
    _, p = _matched(db, tmp_path)
    db.execute("INSERT INTO purchases (photo_sha256, line_no, input_type, product_raw, read_path) "
               "SELECT photo_sha256, 2, 'strip', 'Second', 'ocr' FROM purchases WHERE id = %s", (p,))
    other = _purchase(db, "ZZ9", "Otherol")
    db.commit()
    assert delete.delete(db, p + 1, "Asha", "duplicate") == [p, p + 1]
    assert db.execute("SELECT id FROM purchases WHERE NOT deleted").fetchall() == [(other,)]
    assert delete.delete(db, p, "Ravi", "duplicate") == []                      # twice: nothing new, first tombstone stays
    assert db.execute("SELECT DISTINCT deleted_by FROM purchase_deletions").fetchall() == [("Asha",)]


def test_tombstone_is_append_only_and_has_no_free_text(db, tmp_path):
    _, p = _matched(db, tmp_path)
    with pytest.raises(ValueError):
        delete.delete(db, p, "Asha", "it was Examplol")
    delete.delete(db, p, "Asha", "duplicate")
    for sql in ("UPDATE purchase_deletions SET deleted_by = 'x'", "DELETE FROM purchase_deletions",
                "TRUNCATE purchase_deletions"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute(sql)
        db.rollback()
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE purchases SET batch_raw = 'EXL24017'")
    db.rollback()


def test_logs_can_only_be_blanked_and_only_after_a_deletion(db, tmp_path):
    _, p = _matched(db, tmp_path)
    fix.save(db, p, fix.parse({"product": "Examplol 500", "batch": "EXL24O17"})[0], "Asha")
    db.commit()
    blank = ("UPDATE match_events SET evidence_snapshot = '{}'", "UPDATE purchase_events SET changes = '{\"removed\": true}'")
    for sql in blank:                                                           # no tombstone yet
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute(sql)
        db.rollback()
    delete.delete(db, p, "Asha", "duplicate")
    for sql in ("UPDATE match_events SET actor = 'x'", "UPDATE purchase_events SET actor = 'x'", "DELETE FROM match_events",
                "UPDATE match_events SET evidence_snapshot = '{\"a\": 1}'", "DELETE FROM purchase_events",
                "UPDATE purchase_events SET changes = '{\"batch\": {}}'"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute(sql)
        db.rollback()


def test_a_photo_that_cannot_be_removed_stops_the_deletion(db, tmp_path, monkeypatch):
    _, p = _matched(db, tmp_path)

    def fail(*a, **k):
        raise PermissionError
    monkeypatch.setattr("pathlib.Path.unlink", fail)
    with pytest.raises(PermissionError):
        delete.delete(db, p, "Asha", "duplicate")
    db.rollback()
    assert db.execute("SELECT batch_raw FROM purchases").fetchone() == ("EXL24017",)
    assert db.execute("SELECT count(*) FROM purchase_deletions").fetchone() == (0,)


def test_a_path_outside_the_photo_folder_is_never_removed(db, tmp_path_factory):
    outside = tmp_path_factory.mktemp("elsewhere") / "keep.png"
    outside.write_bytes(b"x")
    p = _purchase(db, "EXL24017", "Examplol 500", stored=str(outside))
    db.commit()
    with pytest.raises(RuntimeError):
        delete.delete(db, p, "Asha", "duplicate")
    assert outside.exists()


def test_a_running_matcher_cannot_bring_a_deleted_purchase_back(db, fresh_db_url, tmp_path):
    """The matcher read the purchase, then it is deleted, then the matcher proposes: nothing may be written."""
    a, p = _matched(db, tmp_path)
    with psycopg.connect(fresh_db_url) as deleter:
        b = _alert(db, "EXL24017", "Examplol 500 Capsules", lab="M")
        db.commit()
        real_commit, done = deleter.commit, []
        t = threading.Thread(target=lambda: done.append(matcher.run(db, "alerts", full=True)))

        def commit_late():                      # the matcher starts while the deletion is not yet committed
            deleter.commit = real_commit
            t.start()
            t.join(1.0)
            assert t.is_alive(), "the matcher should wait for the deletion"
            real_commit()
        deleter.commit = commit_late
        delete.delete(deleter, p, "Asha", "duplicate")
        t.join(20)
    assert done and done[0]["proposed"] == 0 and a != b
    assert db.execute("SELECT status, alert_id FROM matches").fetchall() == [("purchase_deleted", None)]


def test_the_same_photo_can_be_added_again(phone, tmp_path):  # noqa: F811
    _upload(phone)
    phone.post("/app/memos/1/delete", {"reason": "added_by_mistake"})
    r = _upload(phone)
    assert r.url.path == "/app/memos/2" and "Compare with listed batch" in r.text and len(list(tmp_path.glob("*.png"))) == 1


# ---------- the screen and the API ----------
def test_delete_page_names_the_action_and_needs_a_reason(phone):  # noqa: F811
    _upload(phone)
    assert re_button(phone.get("/app/memos/1").text, 'href="1/delete"')
    page = phone.get("/app/memos/1/delete").text
    assert '<button class="main danger">Delete this purchase</button>' in page and "can't be undone" in page
    assert "confirmed match" not in page
    r = phone.post("/app/memos/1/delete", {"reason": "because Examplol"})
    assert r.status_code == 422 and "Nothing has been deleted" in r.text
    assert phone.sql("SELECT count(*) FROM purchases WHERE deleted") == [(0,)]
    phone.post("/app/review/1", {"action": "confirm", "note": "same batch", "batch_seen": "EXL24O17"})
    page = phone.get("/app/memos/1/delete").text
    assert "This purchase has a confirmed match" in page and api.SAFETY in page.replace("&#39;", "'")


def re_button(html, href):
    return f'<a class="main reject" {href}>Delete this purchase</a>' in html


def test_deleted_purchase_leaves_the_queue_and_its_pages_say_so(phone):  # noqa: F811
    _upload(phone)
    open_memo, open_match = phone.get("/app/memos/1").text, phone.get("/app/review/1").text
    phone.post("/app/memos/1/delete", {"reason": "duplicate"})
    assert "Nothing is waiting" in phone.get("/app/review").text
    match = phone.get("/app/review/1").text
    assert "<h1>Purchase deleted</h1>" in match and "BatchWatch found this match" in match and "<form" in match
    for path in ("/app/memos/1", "/app/memos/1/photo", "/app/memos/1/delete"):
        r = phone.get(path)
        assert r.status_code == 410 and "This purchase was deleted" in r.text, path
    history = phone.get("/app/history").text
    assert "Added twice" in history and 'href="memos/1"' not in history
    # pages that were still open in another tab
    csrf = {"csrf": open_memo.split('name="csrf" value="')[1][:64]}
    assert phone.c.post("/app/memos/1", data={**csrf, **_fields(1)}).status_code == 410
    csrf = {"csrf": open_match.split('name="csrf" value="')[1][:64]}
    for seen in ("EXL24O17", ""):
        r = phone.c.post("/app/review/1", data={**csrf, "action": "confirm", "note": "same batch", "batch_seen": seen})
        assert r.status_code == 409 and "<h1>Purchase deleted</h1>" in r.text
    assert phone.sql("SELECT status FROM matches") == [("purchase_deleted",)]


def test_api_shows_a_deleted_purchase_as_gone(phone):  # noqa: F811
    _upload(phone)
    phone.post("/app/memos/1/delete", {"reason": "duplicate"})
    main.app.dependency_overrides[api_user] = lambda: User(1, "Asha")
    assert get_conn in main.app.dependency_overrides
    assert phone.c.get("/purchases/1").status_code == 410 and phone.c.get("/matches/1/crop").status_code == 404
    m = phone.c.get("/matches/1").json()
    assert m["status"] == "purchase_deleted" and m["alert"] is None and m["message"].startswith("Purchase deleted")
    assert phone.c.get("/matches").json()["count"] == 0
    assert phone.c.get("/matches?status=purchase_deleted").status_code == 200
    r = phone.c.post("/matches/1/decision", json={"action": "reopen", "reason": "bring it back"})
    assert r.status_code == 409


def test_a_fix_started_before_the_deletion_is_refused(db, tmp_path):
    _, p = _matched(db, tmp_path)
    delete.delete(db, p, "Asha", "duplicate")
    with pytest.raises(fix.Deleted):
        fix.save(db, p, fix.parse({"batch": "EXL24017"})[0], "Asha")
    assert db.cursor(row_factory=dict_row).execute("SELECT count(*) AS n FROM purchase_events").fetchone()["n"] == 0
