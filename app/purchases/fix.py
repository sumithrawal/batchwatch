"""A person checks or corrects what was read from a photo, and the lists are checked again.

The correction, its log entry and the new matches are committed together: a corrected batch can never be saved
without being compared with the lists.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.alerts.normalise import batch_norm, parse_month
from app.matching import matcher

from .store import renormalise

# form name -> column. Only these can be corrected; the rest is context from the bill.
FIELDS = {"product": "product_raw", "batch": "batch_raw", "exp": "exp_raw", "qty": "qty", "mrp": "mrp"}
MATCH_KEYS = ("batch_norm", "product_norm", "exp_date")     # what the matcher compares
LIMIT = Decimal("99999999.99")                              # numeric(10, 2)

class Deleted(Exception):
    """The purchase was deleted while its page was open."""


def parse(form: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    """(column values, errors by form name). Blank means "not known" and is stored as NULL."""
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for name, col in FIELDS.items():
        text = " ".join(form.get(name, "").split())
        values[col] = text or None
        if not text:
            continue
        if len(text) > 200:
            errors[name] = "Use 200 characters or fewer."
        elif name == "batch" and not batch_norm(text):
            errors[name] = "Type the batch number as printed, with its letters and digits."
        elif name == "exp" and parse_month(text).value is None:
            errors[name] = "Type the month and year, like 03/2027."
        elif name in ("qty", "mrp"):
            try:
                n = Decimal(text.replace(",", "").removeprefix("₹").strip())
                if not n.is_finite() or n > LIMIT or n < 0 or (name == "qty" and n == 0):
                    raise InvalidOperation
                values[col] = round(n, 2)
            except InvalidOperation:
                errors[name] = "Type a number, like 10." if name == "qty" else "Type the price in rupees, like 45.50."
    return values, errors


def _text(v: Any) -> str | None:
    return None if v is None else f"{v:f}" if isinstance(v, Decimal) else v.isoformat() if isinstance(v, date) else str(v)


def save(conn: psycopg.Connection, purchase_id: int, values: dict[str, Any], actor: str) -> dict[str, Any]:
    """Apply one row's values. Does not commit: the caller commits every row of the photo at once."""
    with conn.cursor(row_factory=dict_row) as cur:
        old = cur.execute("SELECT * FROM purchases WHERE id = %s FOR UPDATE", (purchase_id,)).fetchone()
        if old["deleted"]:
            raise Deleted
        changed = {name: col for name, col in FIELDS.items() if values[col] != old[col]}
        if not changed:
            cur.execute("INSERT INTO purchase_events (purchase_id, actor, action) VALUES (%s, %s, 'checked')",
                        (purchase_id, actor))
            return {"changed": [], "rematched": False}
        new = renormalise({**old, **{col: values[col] for col in changed.values()}})
        conf = {**old["field_confidence"], **{n: {"path": "manual", "confidence": None, "calibrated": False} for n in changed}}
        path = "manual" if "batch" in changed else old["read_path"]
        cur.execute("""UPDATE purchases SET product_raw = %s, product_norm = %s, batch_raw = %s, batch_norm = %s, exp_raw = %s,
                              exp_date = %s, qty = %s, mrp = %s, read_path = %s, field_confidence = %s WHERE id = %s""",
                    (new["product_raw"], new["product_norm"], new["batch_raw"], new["batch_norm"], new["exp_raw"],
                     new["exp_date"], new["qty"], new["mrp"], path, Jsonb(conf), purchase_id))
        cur.execute("INSERT INTO purchase_events (purchase_id, actor, action, changes) VALUES (%s, %s, 'corrected', %s)",
                    (purchase_id, actor, Jsonb({n: {"old": _text(old[c]), "new": _text(new[c])} for n, c in changed.items()})))
    rematch = any(old[k] != new[k] for k in MATCH_KEYS)
    if rematch:
        identity = any(old[k] != new[k] for k in ("batch_norm", "product_norm"))
        matcher.rematch(conn, purchase_id, identity_changed=identity)
    return {"changed": sorted(changed), "rematched": rematch}
