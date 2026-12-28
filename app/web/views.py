"""The phone screen (/app): sign in, add a purchase, fix its fields, review matches, history.

Server-rendered pages. Every link is relative, because the screen is reached through code-server at
/proxy/8000/ and the app cannot see that prefix. HTMX only adds a "working" state and the stamp: every form also
works as a plain form post. Design notes and rules: docs/phone-screen.md.
"""
from __future__ import annotations

import io
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import psycopg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image
from psycopg.rows import dict_row
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import auth
from app.db import get_conn
from app.matching import api as matches
from app.matching import matcher
from app.purchases import api as purchases
from app.purchases import delete as deletion
from app.purchases import fix
from app.purchases import turn as turning

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
router = APIRouter(include_in_schema=False)
SESSION, LOGIN = "bw_session", "bw_login"       # LOGIN only carries the CSRF token of the sign-in form
IST = timezone(timedelta(hours=5, minutes=30))
MAX_BODY = purchases.MAX_BYTES + 64 * 1024       # one file and a few short fields
THUMB_BYTES = 14_000
PER_PAGE = 40
# A display hint only. The confidences are uncalibrated, so nothing is accepted or refused on this number.
UNSURE = 0.8

KINDS = {"strip": "Strip", "carton": "Carton", "bill": "Bill", "pdf_invoice": "PDF invoice"}
LABELS = {"product": "Medicine", "batch": "Batch number", "exp": "Expiry", "qty": "Quantity", "mrp": "MRP in rupees"}
# The pairs the matcher treats as cheap misreads (app/matching/confusion.py; a test keeps the two in step).
ALIKE = {"0": "O", "O": "0", "1": "I or L", "I": "1 or L", "L": "1 or I", "5": "S", "S": "5", "8": "B", "B": "8", "2": "Z",
         "Z": "2", "6": "G", "G": "6"}
# What a typed batch should be checked for. 2/Z and 6/G are left out: they are rarely mixed up by a person.
TYPED = {"0": "zero or the letter O", "1": "one or the letter I", "5": "five or the letter S", "8": "eight or the letter B"}
REASONS = {
    "confirm": ["I read the same batch on the pack", "Batch, medicine and maker all match"],
    "reject": ["The pack shows a different batch", "Same number, but a different medicine or maker",
               "The photo was misread and has been corrected"],
    "reopen": [],
}


# ---------- request helpers ----------
class NeedLogin(Exception):
    pass


@dataclass
class Posted:
    form: FormData
    user: auth.User

    def text(self, name: str) -> str:
        v = self.form.get(name)
        return v.strip() if isinstance(v, str) else ""


def _root(request: Request) -> str:
    """'' or '../' ...: the way from this page back to /app/."""
    return "../" * request.url.path.split("/app/", 1)[-1].count("/")


def page(request: Request, template: str, status: int = 200, /, **ctx: Any) -> Response:
    cookie = request.cookies.get(SESSION)
    base = {"root": _root(request), "csrf": auth.csrf_token(cookie) if cookie else "", "user": None, "pending": 0}
    return templates.TemplateResponse(request, template, {**base, **ctx}, status_code=status)


def go(request: Request, to: str) -> Response:
    url = _root(request) + to or "./"
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def signed_in(request: Request, conn: psycopg.Connection = Depends(get_conn)) -> auth.User:
    user = auth.session_user(conn, request.cookies.get(SESSION), "browser")
    if user is None:
        raise NeedLogin
    return user


async def _form(request: Request) -> FormData:
    length = request.headers.get("content-length", "")
    if not length.isdigit():
        raise HTTPException(411, "The upload didn't say how big it is. Try again.")
    if int(length) > MAX_BODY:
        raise HTTPException(413, "This file is over 15 MB. Take the photo at a lower resolution and try again.")
    return await request.form(max_files=1, max_fields=600)


async def posted(request: Request, user: auth.User = Depends(signed_in)) -> Posted:
    """Every POST except sign-in goes through here: signed in, not too big, and with this session's CSRF token."""
    form = await _form(request)
    if not auth.csrf_ok(request.cookies.get(SESSION), form.get("csrf")):
        raise HTTPException(403, "This page is out of date. Go back, reload it and try again.")
    return Posted(form, user)


def _all(conn: psycopg.Connection, sql: str, *args: Any) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(sql, args).fetchall()


def _pending(conn: psycopg.Connection) -> int:
    return _all(conn, "SELECT count(*) AS n FROM matches WHERE status = 'pending' AND tier = ANY(%s)",
                list(matches.DEFAULT_TIERS))[0]["n"]


# ---------- display helpers ----------
def month(d: date | None) -> str:
    return f"{d:%m/%Y}" if d else ""


def when(t: datetime) -> str:
    return f"{t.astimezone(IST):%d %b %Y, %H:%M}"


def number(v: Any) -> str:
    return "" if v is None else f"{v:f}".rstrip("0").rstrip(".") if "." in f"{v:f}" else f"{v:f}"


def compare(mine: str | None, listed: str | None) -> tuple[list[tuple[str, bool]], list[tuple[str, bool]]]:
    """Both batches as (character, differs) pairs. Spaces and punctuation are never marked: the lists print them freely."""
    def letters(s: str) -> tuple[list[int], str]:
        at = [i for i, c in enumerate(s) if c.isalnum()]
        return at, "".join(s[i].upper() for i in at)
    mine, listed = mine or "", listed or ""
    (ai, a), (bi, b) = letters(mine), letters(listed)
    da: set[int] = set()
    db: set[int] = set()
    if len(a) == len(b):
        same = [x == y for x, y in zip(a, b)]
        da, db = {ai[i] for i, s in enumerate(same) if not s}, {bi[i] for i, s in enumerate(same) if not s}
    else:
        for op, a0, a1, b0, b1 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if op != "equal":
                da |= {ai[i] for i in range(a0, a1)}
                db |= {bi[i] for i in range(b0, b1)}
    return [(c, i in da) for i, c in enumerate(mine)], [(c, i in db) for i, c in enumerate(listed)]


def look_alikes(batch: str | None) -> list[tuple[str, str]]:
    """[("0", "O"), ...]: the characters of a batch that OCR confuses, each once, with what they could be."""
    seen = dict.fromkeys(c for c in (batch or "").upper() if c in ALIKE)
    return [(c, ALIKE[c]) for c in seen]


def typed_hint(batch: str | None) -> str:
    """"Check: zero or the letter O?" for each pair in the typed batch, in the order typed; "" if there is none."""
    digits = (batch or "").upper().translate(str.maketrans("OISB", "0158"))
    seen = dict.fromkeys(TYPED[d] for d in digits if d in TYPED)
    return "Check: " + " ".join(f"{q if i == 0 else q[0].upper() + q[1:]}?" for i, q in enumerate(seen)) if seen else ""


def photo_size(path: str | None) -> tuple[int, int] | None:
    """(width, height), so the page keeps the right space for the preview; None if there is no photo to show."""
    try:
        return Image.open(matches.stored_page(path)).size
    except (HTTPException, OSError):
        return None


templates.env.filters.update(month=month, when=when, number=number)


def thumbnail(path: Path) -> bytes:
    """A small JPEG preview (at most 14 KB). The full photo is loaded only when tapped."""
    img = Image.open(path)
    img = img.convert("L" if img.mode == "L" else "RGB")
    img.thumbnail((560, 560))
    for quality in (60, 45, 30, 20, 10):
        out = io.BytesIO()
        img.save(out, "JPEG", quality=quality, optimize=True)
        if out.tell() <= THUMB_BYTES:
            break
    return out.getvalue()


# ---------- sign in ----------
@router.get("/")
def root() -> Response:
    return RedirectResponse("app/", status_code=303)


@router.get("/app")
def app_no_slash() -> Response:
    return RedirectResponse("app/", status_code=303)


@router.get("/app/")
def home(request: Request, user: auth.User = Depends(signed_in), conn: psycopg.Connection = Depends(get_conn)) -> Response:
    return go(request, "review" if _pending(conn) else "add")


def _https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").startswith("https")


def _set_cookie(request: Request, response: Response, name: str, value: str, **kw: Any) -> None:
    # WHY path=None: the browser then uses this page's folder (/proxy/8000/app), so the cookie is not sent to code-server
    # or to other apps behind the same address.
    response.set_cookie(name, value, path=None, httponly=True, samesite="strict", secure=_https(request), **kw)


def _login_page(request: Request, status: int = 200, /, **ctx: Any) -> Response:
    pre = secrets.token_urlsafe(24)
    response = page(request, "login.html", status, **{**ctx, "csrf": auth.csrf_token(pre)})
    _set_cookie(request, response, LOGIN, pre, max_age=3600)
    return response


@router.get("/app/login")
def login_page(request: Request, conn: psycopg.Connection = Depends(get_conn)) -> Response:
    if auth.session_user(conn, request.cookies.get(SESSION), "browser"):
        return go(request, "")
    return _login_page(request)


async def _login_form(request: Request) -> FormData:
    return await _form(request)


@router.post("/app/login")
def login(request: Request, form: FormData = Depends(_login_form), conn: psycopg.Connection = Depends(get_conn)) -> Response:
    name, password = (v if isinstance(v := form.get(k), str) else "" for k in ("name", "password"))
    if not auth.csrf_ok(request.cookies.get(LOGIN), form.get("csrf")):
        return _login_page(request, 403, name=name, error="This page was open too long. Sign in again.")
    try:
        user = auth.authenticate(conn, name, password)
    except auth.Locked:
        return _login_page(request, 429, name=name, error=f"Too many wrong passwords for this name. Wait {auth.LOCK_MINUTES} "
                                                          "minutes, then try again.")
    if user is None:
        return _login_page(request, 401, name=name, error="That name and password don't match. Check both and try again.")
    token = auth.start_session(conn, user.id)       # always a new token: nothing from before the sign-in is kept
    response = go(request, "")
    _set_cookie(request, response, SESSION, token, max_age=int(auth.LIFETIME["browser"].total_seconds()))
    return response


@router.post("/app/logout")
def logout(request: Request, p: Posted = Depends(posted), conn: psycopg.Connection = Depends(get_conn)) -> Response:
    auth.end_session(conn, request.cookies[SESSION])
    response = go(request, "login")
    _set_cookie(request, response, SESSION, "", max_age=0)
    return response


# ---------- add a purchase ----------
@router.get("/app/add")
def add_page(request: Request, user: auth.User = Depends(signed_in), conn: psycopg.Connection = Depends(get_conn)) -> Response:
    return page(request, "add.html", user=user, pending=_pending(conn), kinds=KINDS)


@router.post("/app/add")
def add(request: Request, p: Posted = Depends(posted), conn: psycopg.Connection = Depends(get_conn),
        reader: purchases.Reader = Depends(purchases.get_reader),
        route: purchases.PhotoRouter = Depends(purchases.get_photo_router)) -> Response:
    kind, upload = p.text("input_type"), p.form.get("file")

    def again(status: int, **ctx: Any) -> Response:
        return page(request, "add.html", status, user=p.user, pending=_pending(conn), kinds=KINDS, kind=kind, **ctx)
    data = b"" if upload is None or isinstance(upload, str) else upload.file.read(purchases.MAX_BYTES + 1)
    if not data:
        return again(422, error="Choose a photo or a PDF first.")
    if kind not in KINDS:
        return again(422, error="Say what the photo shows: a strip, a carton, a bill or a PDF invoice.")
    try:
        res = purchases.ingest(conn, data, kind, p.user.name, reader, route)
    except HTTPException as e:
        return again(e.status_code, error=str(e.detail))
    if res["status"] == "needs_retake":
        return again(200, retake=res["reason"])
    if res["status"] == "needs_user_label":
        return again(200, error="BatchWatch can't tell what this photo shows. Check the choice below, then add it again.")
    return go(request, f"memos/{res['ids'][0]}?new=1")


# ---------- one memo: every medicine read from one photo ----------
def _memo(conn: psycopg.Connection, purchase_id: int) -> list[dict[str, Any]]:
    rows = _all(conn, "SELECT p.* FROM purchases p JOIN purchases q USING (photo_sha256) WHERE q.id = %s ORDER BY p.line_no",
                purchase_id)
    if not rows:
        if _all(conn, "SELECT 1 FROM purchase_deletions WHERE purchase_id = %s", purchase_id):
            raise HTTPException(410, "This purchase was deleted. Only its number, who deleted it, when and why are kept.")
        raise HTTPException(404, "There is no purchase with this number.")
    return rows


def _memo_page(request: Request, conn: psycopg.Connection, user: auth.User, rows: list[dict[str, Any]], status: int = 200,
               typed: FormData | None = None, errors: dict[int, dict[str, str]] | None = None, **ctx: Any) -> Response:
    found = _all(conn, "SELECT m.id, m.purchase_id, m.tier, m.status, a.batch_raw AS listed FROM matches m JOIN quality_alerts a "
                       "ON a.id = m.alert_id WHERE m.purchase_id = ANY(%s) ORDER BY m.score DESC, m.id",
                 [r["id"] for r in rows])
    seen = {r["purchase_id"] for r in _all(conn, "SELECT purchase_id FROM purchase_events WHERE purchase_id = ANY(%s) "
                                                 "AND action IN ('checked', 'corrected')", [r["id"] for r in rows])}
    # WHY the watermark: if the list check failed after an upload, the screen must say so, never "not on the lists".
    done_up_to = matcher.last_watermark(conn, "purchases")
    lists = _all(conn, "SELECT count(*) AS n, max(alert_month) AS month FROM quality_alerts")[0]
    items = []
    for r in rows:
        fields = []
        for name, label in LABELS.items():
            stored = r[fix.FIELDS[name]]
            conf = (r["field_confidence"] or {}).get(name) or {}
            value = number(stored) if name in ("qty", "mrp") else stored or ""
            c = conf.get("confidence")
            by_model = conf.get("path") == "vision" and r["id"] not in seen
            fields.append({
                "name": f"{name}_{r['id']}", "key": name, "label": label,
                "value": typed.get(f"{name}_{r['id']}", "") if typed is not None else value,
                "error": (errors or {}).get(r["id"], {}).get(name),
                "hint": typed_hint(typed.get(f"{name}_{r['id']}", "") if typed is not None else value) if name == "batch" else "",
                "note": "Not read from the photo" if value == "" and name in ("product", "batch", "exp") else
                        "Read by the AI model, compare it with the pack" if by_model else
                        "Hard to read, compare it with the pack" if c is not None and c < UNSURE else "",
            })
        mine = [m for m in found if m["purchase_id"] == r["id"]]
        items.append({"row": r, "fields": fields, "ai_batch": r["read_path"] == "vision" and r["id"] not in seen,
                      "unchecked": bool(r["batch_norm"]) and r["id"] > done_up_to and not mine,
                      "open": [m for m in mine if m["status"] == "pending" and m["tier"] != "weak"],
                      "weak": [m for m in mine if m["status"] == "pending" and m["tier"] == "weak"],
                      "confirmed": [m for m in mine if m["status"] == "confirmed"]})
    return page(request, "memo.html", status, user=user, pending=_pending(conn), items=items, first=rows[0], lists=lists,
                size=photo_size(rows[0]["stored_image"]), turns=turning.count(conn, rows[0]["photo_sha256"]), **ctx,
                kinds=KINDS, new="new" in request.query_params, saved="saved" in request.query_params, errors=errors)


@router.get("/app/memos/{purchase_id}")
def memo(request: Request, purchase_id: int, user: auth.User = Depends(signed_in),
         conn: psycopg.Connection = Depends(get_conn)) -> Response:
    return _memo_page(request, conn, user, _memo(conn, purchase_id))


@router.post("/app/memos/{purchase_id}")
def save_memo(request: Request, purchase_id: int, p: Posted = Depends(posted),
              conn: psycopg.Connection = Depends(get_conn)) -> Response:
    rows = _memo(conn, purchase_id)
    parsed, errors = {}, {}
    for r in rows:
        if any(f"{n}_{r['id']}" not in p.form for n in fix.FIELDS):
            raise HTTPException(422, "Some fields were missing. Reload the page and try again.")
        parsed[r["id"]], bad = fix.parse({n: p.text(f"{n}_{r['id']}") for n in fix.FIELDS})
        if bad:
            errors[r["id"]] = bad
    if errors:
        return _memo_page(request, conn, p.user, rows, 422, typed=p.form, errors=errors)
    try:
        for rid, values in parsed.items():
            fix.save(conn, rid, values, p.user.name)
    except fix.Deleted:
        raise HTTPException(410, "This purchase was deleted while the page was open. Nothing was saved.") from None
    conn.commit()                                   # the corrections, their log and their new matches, all at once
    return go(request, f"memos/{purchase_id}?saved=1")


@router.post("/app/memos/{purchase_id}/check")
def check_memo(request: Request, purchase_id: int, p: Posted = Depends(posted),
               conn: psycopg.Connection = Depends(get_conn)) -> Response:
    _memo(conn, purchase_id)
    matcher.run(conn, "purchases")
    return go(request, f"memos/{purchase_id}")


def _delete_page(request: Request, conn: psycopg.Connection, user: auth.User, rows: list[dict[str, Any]], status: int = 200,
                 **ctx: Any) -> Response:
    confirmed = _all(conn, "SELECT 1 FROM matches WHERE status = 'confirmed' AND purchase_id = ANY(%s)", [r["id"] for r in rows])
    return page(request, "delete.html", status, user=user, pending=_pending(conn), rows=rows, first=rows[0],
                confirmed=bool(confirmed), reasons=deletion.REASONS, safety=matches.SAFETY, **ctx)


@router.get("/app/memos/{purchase_id}/delete")
def delete_page(request: Request, purchase_id: int, user: auth.User = Depends(signed_in),
                conn: psycopg.Connection = Depends(get_conn)) -> Response:
    return _delete_page(request, conn, user, _memo(conn, purchase_id))


@router.post("/app/memos/{purchase_id}/delete")
def delete_memo(request: Request, purchase_id: int, p: Posted = Depends(posted),
                conn: psycopg.Connection = Depends(get_conn)) -> Response:
    rows = _memo(conn, purchase_id)
    if p.text("reason") not in deletion.REASONS:
        return _delete_page(request, conn, p.user, rows, 422, error="Choose a reason. Nothing has been deleted.")
    deletion.delete(conn, purchase_id, p.user.name, p.text("reason"))
    return go(request, "history?deleted=1")


@router.get("/app/memos/{purchase_id}/photo")
def photo(purchase_id: int, small: bool = False, user: auth.User = Depends(signed_in),
          conn: psycopg.Connection = Depends(get_conn)) -> Response:
    path = matches.stored_page(_memo(conn, purchase_id)[0]["stored_image"])
    return Response(thumbnail(path), media_type="image/jpeg") if small else matches.send_page(path)


@router.post("/app/memos/{purchase_id}/turn")
def turn_photo(request: Request, purchase_id: int, p: Posted = Depends(posted),
               conn: psycopg.Connection = Depends(get_conn)) -> Response:
    rows = _memo(conn, purchase_id)
    matches.stored_page(rows[0]["stored_image"])
    if not turning.turn(conn, purchase_id, p.user.name):
        raise HTTPException(410, "This purchase was deleted while the page was open. Nothing was turned.")
    if request.headers.get("HX-Request"):           # only the photo is swapped, so anything typed below stays
        return _memo_page(request, conn, p.user, _memo(conn, purchase_id), turned=True)
    return go(request, f"memos/{purchase_id}")


@router.get("/app/memos/{purchase_id}/zoom")
def zoom(request: Request, purchase_id: int, user: auth.User = Depends(signed_in),
         conn: psycopg.Connection = Depends(get_conn)) -> Response:
    first = _memo(conn, purchase_id)[0]
    matches.stored_page(first["stored_image"])
    return page(request, "zoom.html", user=user, pending=_pending(conn), first=first)


@router.post("/app/memos/{purchase_id}/hint")
def hint(request: Request, purchase_id: int, p: Posted = Depends(posted)) -> Response:
    """The hint for the batch being typed. A POST, so that the batch never lands in the server's access log."""
    batch = next((v for k, v in p.form.items() if k.startswith("batch_") and isinstance(v, str)), "")
    return page(request, "hint.html", text=typed_hint(batch[:200]))


# ---------- review ----------
@router.get("/app/review")
def queue(request: Request, weak: bool = False, user: auth.User = Depends(signed_in),
          conn: psycopg.Connection = Depends(get_conn)) -> Response:
    tiers = ["weak"] if weak else list(matches.DEFAULT_TIERS)
    rows = _all(conn, """SELECT m.id, m.tier, p.product_raw, p.batch_raw, a.batch_raw AS listed_batch
                         FROM matches m JOIN purchases p ON p.id = m.purchase_id JOIN quality_alerts a ON a.id = m.alert_id
                         WHERE m.status = 'pending' AND m.tier = ANY(%s)
                         ORDER BY CASE m.tier WHEN 'strong' THEN 0 WHEN 'possible' THEN 1 ELSE 2 END, m.score DESC, m.id
                         LIMIT 200""", tiers)
    others = _all(conn, "SELECT count(*) AS n FROM matches WHERE status = 'pending' AND tier = 'weak'")[0]["n"]
    late = _all(conn, "SELECT count(*) AS n FROM purchases WHERE batch_norm IS NOT NULL AND id > %s",
                matcher.last_watermark(conn, "purchases"))[0]["n"]
    for r in rows:
        r["mine"], r["listed"] = compare(r["batch_raw"], r["listed_batch"])
        r["differs"] = any(d for _, d in r["mine"] + r["listed"])
    return page(request, "queue.html", user=user, pending=_pending(conn), rows=rows, weak=weak, others=others, late=late)


def _match_page(request: Request, conn: psycopg.Connection, user: auth.User, match_id: int, status: int = 200,
                **ctx: Any) -> Response:
    m = matches._load(conn, match_id)
    events = _all(conn, "SELECT actor, action, reason, at FROM match_events WHERE match_id = %s ORDER BY at, id", match_id)
    p, a = m["purchase"], m["alert"]
    if m["status"] == "purchase_deleted":
        return page(request, "match_deleted.html", status, user=user, pending=_pending(conn), p=p, events=events,
                    message=matches.message(m["status"], a))
    mine, listed = compare(p["batch_raw"], a["batch_raw"])
    was = m["reasons"]["batch"]["purchase"]
    return page(request, "match.html", status, user=user, pending=_pending(conn), m=m, p=p, a=a, events=events, mine=mine,
                listed=listed, differs=any(d for _, d in mine + listed),
                alike=look_alikes(p["batch_raw"]), was=was, corrected=was != p["batch_norm"],
                size=photo_size(p["stored_image"]), message=matches.message(m["status"], a), safety=matches.SAFETY,
                reasons=REASONS, **ctx)


@router.get("/app/review/{match_id}")
def match(request: Request, match_id: int, user: auth.User = Depends(signed_in),
          conn: psycopg.Connection = Depends(get_conn)) -> Response:
    return _match_page(request, conn, user, match_id)


@router.post("/app/review/{match_id}")
def decide(request: Request, match_id: int, p: Posted = Depends(posted),
           conn: psycopg.Connection = Depends(get_conn)) -> Response:
    action = p.text("action")
    if action not in REASONS:
        raise HTTPException(422, "Choose to confirm, reject or reopen this match.")
    # Lock the purchase first, as a correction does, so what this person saw is what the decision is about.
    now = _all(conn, "SELECT p.batch_norm FROM purchases p JOIN matches m ON m.purchase_id = p.id WHERE m.id = %s "
                     "FOR UPDATE OF p", match_id)
    if now and (now[0]["batch_norm"] or "") != p.text("batch_seen"):
        return _match_page(request, conn, p.user, match_id, 409,
                           error="The batch was corrected while this page was open. Compare it again, then decide.")
    picked = p.text("reason") if p.text("reason") in REASONS[action] else ""
    reason = ". ".join(x for x in (picked, p.text("note")[:1000]) if x)
    if len(reason) < 3:
        return _match_page(request, conn, p.user, match_id, 422, error="Choose a reason or type one. It is kept with your name.",
                           wanted=action)
    try:
        matches.record_decision(conn, match_id, action, reason, p.user.name)
    except HTTPException as e:
        if e.status_code != 409:
            raise
        conn.rollback()
        return _match_page(request, conn, p.user, match_id, 409,
                           error="Someone has already decided this match. Its record is below.")
    if request.headers.get("HX-Request"):
        return _match_page(request, conn, p.user, match_id, fresh=True)
    return go(request, f"review/{match_id}")


# ---------- history ----------
@router.get("/app/history")
def history(request: Request, older: int = 0, user: auth.User = Depends(signed_in),
            conn: psycopg.Connection = Depends(get_conn)) -> Response:
    older = max(0, min(older, 10_000))
    rows = _all(conn, """
        SELECT * FROM (
            SELECT e.at, e.id, e.actor, e.action, NULL AS reason, e.changes, e.purchase_id, NULL::bigint AS match_id,
                   p.product_raw, p.deleted
            FROM purchase_events e JOIN purchases p ON p.id = e.purchase_id
            UNION ALL
            SELECT e.at, e.id, e.actor, e.action, e.reason, '{}'::jsonb, m.purchase_id, m.id, p.product_raw, p.deleted
            FROM match_events e JOIN matches m ON m.id = e.match_id JOIN purchases p ON p.id = m.purchase_id
            UNION ALL
            SELECT d.deleted_at, d.purchase_id, d.deleted_by, 'deleted', d.reason, '{}'::jsonb, d.purchase_id, NULL, NULL, true
            FROM purchase_deletions d) h
        ORDER BY at DESC, id DESC LIMIT %s OFFSET %s""", PER_PAGE + 1, older * PER_PAGE)
    return page(request, "history.html", user=user, pending=_pending(conn), rows=rows[:PER_PAGE], older=older,
                more=len(rows) > PER_PAGE, labels=LABELS, why=deletion.REASONS, deleted="deleted" in request.query_params)


# ---------- wiring ----------
CSP = ("default-src 'none'; img-src 'self' data:; style-src 'self'; script-src 'self'; font-src 'self'; connect-src 'self'; "
       "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")


def _is_screen(request: Request) -> bool:
    return "/app/" in request.url.path


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.mount("/app/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def _headers(request: Request, call_next):
        response = await call_next(request)
        if _is_screen(request):
            response.headers["Content-Security-Policy"] = CSP
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "same-origin"
            static = "/app/static/" in request.url.path
            response.headers["Cache-Control"] = "public, max-age=86400" if static else "no-store"
        return response

    @app.exception_handler(NeedLogin)
    async def _need_login(request: Request, _: NeedLogin) -> Response:
        return go(request, "login")

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, e: StarletteHTTPException) -> Response:
        if not _is_screen(request) or "/app/static/" in request.url.path:
            return await http_exception_handler(request, e)
        text = "There is no page at this address." if e.detail == "Not Found" else str(e.detail)
        return page(request, "error.html", e.status_code, error=text)
