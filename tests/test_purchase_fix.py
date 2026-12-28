"""Correcting a purchase: what is logged, and what happens to its matches. Synthetic rows only."""
from decimal import Decimal

import psycopg
import pytest

from app.matching import api, matcher
from app.purchases import fix
from tests.test_matching import _alert, _purchase


@pytest.fixture
def db(fresh_db_url):
    with psycopg.connect(fresh_db_url) as c:
        yield c


def _values(**kw):
    values, errors = fix.parse({"product": "Examplol 500", "batch": "", "exp": "", "qty": "", "mrp": "", **kw})
    assert errors == {}
    return values


def _match(conn, pid, aid):
    return conn.execute("SELECT id, tier, status, reasons->'batch'->>'purchase' FROM matches WHERE purchase_id = %s "
                        "AND alert_id = %s", (pid, aid)).fetchone()


def test_parse_reports_each_bad_field_and_cleans_good_ones():
    values, errors = fix.parse({"product": "  Examplol   500 ", "batch": "--", "exp": "13/2027", "qty": "0", "mrp": "abc"})
    assert set(errors) == {"batch", "exp", "qty", "mrp"} and values["product_raw"] == "Examplol 500"
    values, errors = fix.parse({"batch": "EXL-24017", "exp": "03/2027", "qty": "10", "mrp": "₹1,045.5"})
    assert errors == {} and values["mrp"] == Decimal("1045.50") and values["product_raw"] is None
    for bad in ("nan", "inf", "-1", "1e12"):
        assert "mrp" in fix.parse({"mrp": bad})[1], bad


def test_a_corrected_batch_is_logged_and_checked_again(db):
    a = _alert(db, "EXL-24017", "Examplol 500 Tablets")
    p = _purchase(db, "EXL99999", "Examplol 500")
    db.commit()
    assert matcher.run(db, "purchases")["proposed"] == 0
    wm = matcher.last_watermark(db, "purchases")
    assert fix.save(db, p, _values(batch="EXL 24017"), "Asha") == {"changed": ["batch"], "rematched": True}
    db.commit()
    assert _match(db, p, a)[1:] == ("strong", "pending", "EXL24017")
    row = db.execute("SELECT batch_raw, batch_norm, read_path, field_confidence->'batch'->>'path' FROM purchases").fetchone()
    assert row == ("EXL 24017", "EXL24017", "manual", "manual")
    assert db.execute("SELECT actor, action, changes FROM purchase_events").fetchone() == (
        "Asha", "corrected", {"batch": {"old": "EXL99999", "new": "EXL 24017"}})
    assert matcher.last_watermark(db, "purchases") == wm                  # later purchases are still picked up


def test_unchanged_fields_are_logged_as_checked_and_not_matched_again(db):
    p = _purchase(db, "EXL24017", "Examplol 500")
    assert fix.save(db, p, _values(batch="EXL24017"), "Asha") == {"changed": [], "rematched": False}
    assert fix.save(db, p, _values(batch="EXL24017", mrp="45"), "Asha") == {"changed": ["mrp"], "rematched": False}
    assert db.execute("SELECT array_agg(action ORDER BY id) FROM purchase_events").fetchone()[0] == ["checked", "corrected"]


def test_a_match_from_the_misread_batch_waits_for_a_person(db):
    a = _alert(db, "EXL24017", "Examplol 500 Tablets")
    p = _purchase(db, "EXL24017", "Examplol 500")
    db.commit()
    matcher.run(db, "purchases")
    fix.save(db, p, _values(batch="QQ7712"), "Asha")
    assert _match(db, p, a)[2:] == ("pending", "EXL24017")                 # not closed, and it still says what it was based on


def test_a_fix_reopens_a_rejected_match_only_when_the_batch_or_product_changed(db):
    a = _alert(db, "EXL24017", "Examplol 500 Tablets")
    p = _purchase(db, "EXL24O17", "Examplol 500")                          # 0 read as O: "possible"
    db.commit()
    matcher.run(db, "purchases")
    mid = _match(db, p, a)[0]
    api.record_decision(db, mid, "reject", "the photo says O, not 0", "Asha")
    fix.save(db, p, _values(batch="EXL24O17", exp="03/2027"), "Asha")
    assert _match(db, p, a)[2] == "rejected"                               # an expiry alone does not undo a decision
    fix.save(db, p, _values(batch="EXL24017", exp="03/2027"), "Asha")
    assert _match(db, p, a)[1:] == ("strong", "pending", "EXL24017")
    actor, action, reason = db.execute("SELECT actor, action, reason FROM match_events ORDER BY id DESC LIMIT 1").fetchone()
    assert actor.startswith("matcher:run") and action == "reopened" and "EXL24O17" in reason and "EXL24017" in reason


def test_a_confirmed_match_is_never_changed_by_a_fix(db):
    a = _alert(db, "EXL24017", "Examplol 500 Tablets")
    p = _purchase(db, "EXL24O17", "Examplol 500")
    db.commit()
    matcher.run(db, "purchases")
    api.record_decision(db, _match(db, p, a)[0], "confirm", "seen on the pack", "Asha")
    fix.save(db, p, _values(batch="EXL24017"), "Asha")
    assert _match(db, p, a)[1:] == ("possible", "confirmed", "EXL24O17")


def test_a_failed_list_check_undoes_the_fix(db, monkeypatch):
    p = _purchase(db, "EXL99999", "Examplol 500")
    db.commit()

    def boom(*a, **k):
        raise RuntimeError("no lists")
    monkeypatch.setattr(matcher, "rematch", boom)
    with pytest.raises(RuntimeError):
        fix.save(db, p, _values(batch="EXL24017"), "Asha")
    db.rollback()
    assert db.execute("SELECT batch_raw FROM purchases").fetchone()[0] == "EXL99999"
