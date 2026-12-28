"""The phone screen (/app): sign-in, CSRF, upload and retake, fixing fields, review, history. Synthetic data only."""
import io
import re

import cv2
import numpy as np
import psycopg
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from psycopg.rows import dict_row
from starlette.applications import Starlette
from starlette.routing import Mount

from app import main
from app.db import get_conn
from app.matching import api, matcher
from app.purchases import api as papi
from app.purchases import pipeline, store
from app.web import views
from scripts import users
from tests.test_matching import _alert, _purchase

PW = "correct horse battery"
COLOUR = cv2.imencode(".jpg", np.full((800, 450, 3), (200, 90, 20), np.uint8))[1].tobytes()      # blue (BGR)
PNG = cv2.imencode(".png", np.random.default_rng(1).integers(0, 255, (600, 800), np.uint8))[1].tobytes()


def _token(html: str) -> str:
    return re.search(r'name="csrf" value="([0-9a-f]{64})"', html)[1]


def _read(batch="EXL24O17", **kw):
    row = {"line_no": 1, "input_type": "strip", "product_raw": "Examplol 500", "batch_raw": batch, "read_path": "ocr",
           "field_confidence": {"product": {"path": "ocr", "confidence": 0.95}, "batch": {"path": "ocr", "confidence": 0.4}},
           "preprocess_steps": []}
    return pipeline.PurchaseRead("e" * 64, "strip", [row], redacted_png=PNG, **kw)


class Phone:
    """A signed-in browser: fetches the page first, then posts its form with that page's token."""

    def __init__(self, url, prefix=""):
        self.url, self.prefix = url, prefix
        self.c = TestClient(Starlette(routes=[Mount(prefix, main.app)]) if prefix else main.app)

    def get(self, path, **kw):
        return self.c.get(self.prefix + path, **kw)

    def post(self, path, data=None, page=None, **kw):
        data = {"csrf": _token(self.get(page or path).text), **(data or {})}
        return self.c.post(self.prefix + path, data=data, **kw)

    def sign_in(self, name="Asha", password=PW):
        return self.post("/app/login", {"name": name, "password": password})

    def sql(self, q, *args):
        with psycopg.connect(self.url) as c:
            return c.execute(q, args).fetchall()


@pytest.fixture
def phone(fresh_db_url, tmp_path, monkeypatch):
    monkeypatch.setattr(store, "STORE_DIR", tmp_path)
    monkeypatch.setattr(api, "STORE_ROOT", tmp_path)

    def conn():
        with psycopg.connect(fresh_db_url, row_factory=dict_row) as c:
            yield c
    main.app.dependency_overrides[get_conn] = conn
    main.app.dependency_overrides[papi.get_reader] = lambda: lambda data, kind: _read()
    with psycopg.connect(fresh_db_url) as c:
        users.add(c, "Asha", PW)
        _alert(c, "EXL-24017", "Examplol 500 Tablets")
        c.commit()
    p = Phone(fresh_db_url)
    assert p.sign_in().status_code == 200
    yield p
    main.app.dependency_overrides.clear()


def _upload(p, **kw):
    return p.post("/app/add", {"input_type": "strip"}, files={"file": ("s.png", PNG)}, **kw)


def _fields(pid, **kw):
    row = {"product": "Examplol 500", "batch": "EXL24O17", "exp": "", "qty": "", "mrp": "", **kw}
    return {f"{k}_{pid}": v for k, v in row.items()}


# ---------- sign-in ----------
def test_every_page_needs_a_sign_in(phone):
    stranger = TestClient(main.app, follow_redirects=False)
    pages = [r.path for r in views.router.routes if "GET" in r.methods and r.path not in ("/", "/app", "/app/login")]
    assert len(pages) == 9
    for path in pages:
        r = stranger.get(re.sub(r"{\w+}", "1", path))
        assert r.status_code == 303 and r.headers["location"].endswith("login"), path
    assert stranger.get("/health").status_code == 200


def test_sign_in_cookie_is_locked_down_and_errors_do_not_say_which_part_was_wrong(phone):
    p = Phone(phone.url)
    wrong, unknown = p.sign_in(password="not the password"), p.sign_in(name="Nobody")
    assert wrong.status_code == unknown.status_code == 401
    said = [re.search(r'role="alert"[^>]*>([^<]+)', r.text)[1] for r in (wrong, unknown)]
    assert said[0] == said[1]
    r = p.post("/app/login", {"name": "asha", "password": PW}, follow_redirects=False, headers={"X-Forwarded-Proto": "https"})
    cookie = next(v for k, v in r.headers.multi_items() if k == "set-cookie" and v.startswith("bw_session"))
    assert "HttpOnly" in cookie and "samesite=strict" in cookie.lower() and "Secure" in cookie and "Path" not in cookie


def test_lockout_is_shown(phone):
    p = Phone(phone.url)
    for _ in range(5):
        p.sign_in(password="not the password")
    r = p.sign_in()
    assert r.status_code == 429 and "Wait 15 minutes" in r.text


def test_sign_out_ends_the_session(phone):
    old = phone.c.cookies.get("bw_session")
    phone.post("/app/logout", page="/app/add")
    assert phone.get("/app/review").url.path == "/app/login"
    assert TestClient(main.app).get("/app/review", headers={"Cookie": f"bw_session={old}"}).url.path == "/app/login"


# ---------- CSRF and headers ----------
def test_every_post_is_refused_without_its_csrf_token(phone):
    _upload(phone)
    posts = [r.path for r in views.router.routes if "POST" in r.methods]
    assert len(posts) == 9
    other = Phone(phone.url)
    other.sign_in()
    foreign = _token(other.get("/app/add").text)                            # a real token, but of another session
    before = phone.sql("SELECT count(*) FROM match_events")
    for path in posts:
        for token in ({}, {"csrf": ""}, {"csrf": "0" * 64}, {"csrf": "é"}, {"csrf": foreign}):
            r = phone.c.post(re.sub(r"{\w+}", "1", path), data={"name": "Asha", "password": PW, "action": "confirm",
                                                                "note": "forged", **token})
            assert r.status_code == 403, (path, token)
    assert phone.sql("SELECT count(*) FROM match_events") == before
    assert phone.get("/app/review").url.path == "/app/review"               # and nobody was signed out


def test_every_form_on_every_page_carries_a_token(phone):
    _upload(phone)
    pages = ["/app/add", "/app/review", "/app/review/1", "/app/memos/1", "/app/memos/1/delete", "/app/history",
             "/app/nothing-here"]
    for html in [phone.get(p).text for p in pages] + [TestClient(main.app).get("/app/login").text]:
        forms = re.findall(r'<form method="post".*?</form>', html, re.S)
        assert len(forms) == html.count("<form") and all('name="csrf" value="' in f for f in forms)
    assert len(re.findall(r"<form", phone.get("/app/review/1").text)) == 3   # sign out, confirm, reject


def test_pages_are_private_and_run_no_foreign_code(phone):
    r = phone.get("/app/add")
    assert r.headers["cache-control"] == "no-store" and "script-src 'self'" in r.headers["content-security-policy"]
    assert not re.search(r'(?:src|href|action)="(?:https?:)?//', r.text) and " style=" not in r.text


def test_everything_works_behind_a_path_prefix(phone):
    """code-server serves the app at /proxy/8000/ and does not tell it so: no link may start with '/'."""
    p = Phone(phone.url, "/proxy/8000")
    assert p.get("/").url.path == "/proxy/8000/app/login"
    assert p.sign_in().url.path == "/proxy/8000/app/add"
    assert _upload(p).url.path == "/proxy/8000/app/memos/1"
    assert p.post("/app/review/1", {"action": "reject", "note": "not it", "batch_seen": "EXL24O17"}).url.path \
        == "/proxy/8000/app/review/1"
    for page in ("/app/add", "/app/review", "/app/review/1", "/app/memos/1", "/app/memos/1/delete", "/app/memos/1/zoom",
                 "/app/history"):
        html = p.get(page).text
        assert not re.findall(r'(?:src|href|action|hx-post)="/', html), page
        for link in set(re.findall(r'(?:src|href)="([^"#]+)"', html)) - {"data:,"}:
            assert p.c.get(str(p.get(page).url.join(link.replace("&amp;", "&")))).status_code == 200, (page, link)


# ---------- upload ----------
def test_upload_opens_the_memo_and_marks_hard_to_read_fields(phone):
    r = _upload(phone)
    assert r.url.path == "/app/memos/1" and "Hard to read, compare it with the pack" in r.text
    assert "Compare with listed batch" in r.text
    assert phone.sql("SELECT actor, action FROM purchase_events") == [("Asha", "uploaded")]
    _upload(phone)                                                          # the same photo again
    assert phone.sql("SELECT count(*) FROM purchase_events")[0][0] == 1
    small, full = phone.get("/app/memos/1/photo?small=1"), phone.get("/app/memos/1/photo")
    assert small.headers["content-type"] == "image/jpeg" and len(small.content) < len(full.content)


def test_blurry_photo_asks_for_a_retake_and_stores_nothing(phone):
    reason = {"reason": "blur", "advice": pipeline.RETAKE_ADVICE}
    main.app.dependency_overrides[papi.get_reader] = lambda: lambda d, k: _read(needs_retake=reason)
    r = _upload(phone)
    assert "<h1 tabindex=\"-1\" autofocus>Take it again</h1>" in r.text and "Hold the phone steady" in r.text
    assert "has not been checked" in r.text and phone.sql("SELECT count(*) FROM purchases")[0][0] == 0


def test_wrong_and_oversized_files_are_explained(phone):
    r = phone.post("/app/add", {"input_type": "strip"}, files={"file": ("photo.jpg", b"MZ not a photo")})
    assert r.status_code == 400 and "isn&#39;t a photo or a PDF" in r.text
    r = phone.post("/app/add", {"input_type": "strip"}, files={"file": ("photo.jpg", b"")})
    assert r.status_code == 422 and "Choose a photo" in r.text
    r = phone.post("/app/add", {"input_type": "strip"}, files={"file": ("big.png", PNG + b"0" * views.MAX_BODY)})
    assert r.status_code == 413 and "15 MB" in r.text


def test_a_failed_list_check_never_reads_as_not_found(phone, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(matcher, "run", lambda *a, **k: 1 / 0)
        r = _upload(phone)
    assert "has not been compared with the alert lists yet" in r.text and "Not found on the lists" not in r.text
    assert "1 purchase has not been compared" in phone.get("/app/review").text
    r = phone.post("/app/memos/1/check", page="/app/memos/1")
    assert "Compare with listed batch" in r.text and "not been compared" not in r.text


def test_no_batch_and_no_lists_are_said_plainly(phone):
    main.app.dependency_overrides[papi.get_reader] = lambda: lambda d, k: _read(batch=None)
    r = _upload(phone)
    assert "Without a batch number this can't be checked" in r.text
    r = phone.post("/app/memos/1", _fields(1, batch="ZZ1234"))
    assert "Not found on the lists loaded so far" in r.text and "doesn't prove the pack is genuine" in r.text


def test_preview_is_the_colour_photo_and_taps_through_to_a_zoom_page(phone, tmp_path):
    main.app.dependency_overrides[papi.get_reader] = lambda: lambda d, k: _read(photo_jpeg=COLOUR)
    r = _upload(phone)
    assert 'href="1/zoom"' in r.text and 'width="450" height="800"' in r.text
    for path in ("/app/memos/1/photo?small=1", "/app/memos/1/photo"):
        got = phone.get(path)
        assert got.headers["content-type"] == "image/jpeg"
        red, _, blue = Image.open(io.BytesIO(got.content)).convert("RGB").getpixel((50, 50))
        assert blue > 180 and red < 40, path
    assert 'type="checkbox"' in phone.get("/app/memos/1/zoom").text
    phone.post("/app/memos/1/delete", {"reason": "duplicate"})
    assert list(tmp_path.iterdir()) == [] and phone.get("/app/memos/1/zoom").status_code == 410


def test_turning_the_photo_turns_the_stored_file_and_is_logged(phone, tmp_path):
    img = np.full((800, 448, 3), 255, np.uint8)
    img[:100, :100] = (0, 0, 255)                                            # red, top left
    red = cv2.imencode(".jpg", img)[1].tobytes()
    main.app.dependency_overrides[papi.get_reader] = lambda: lambda d, k: _read(photo_jpeg=red)
    _upload(phone)
    fields = phone.sql("SELECT batch_raw, product_raw, field_confidence FROM purchases")
    assert "Turn photo" in phone.get("/app/memos/1").text
    r = phone.post("/app/memos/1/turn", page="/app/memos/1", headers={"HX-Request": "true"})
    assert r.status_code == 200 and 'width="800" height="448"' in r.text
    assert "turn=1" in r.text and "Photo turned to 90 degrees" in r.text
    photo = Image.open(io.BytesIO(phone.get("/app/memos/1/photo").content)).convert("RGB")
    assert photo.size == (800, 448) and photo.getpixel((790, 5))[1] < 60 and photo.getpixel((5, 5))[1] > 200     # clockwise
    assert phone.sql("SELECT actor, action FROM purchase_events ORDER BY id") == [("Asha", "uploaded"), ("Asha", "turned")]
    assert phone.sql("SELECT batch_raw, product_raw, field_confidence FROM purchases") == fields
    assert "turned the photo of" in phone.get("/app/history").text
    _upload(phone)                                                           # the same photo again stays turned
    assert Image.open(io.BytesIO(phone.get("/app/memos/1/photo").content)).size == (800, 448)
    for _ in range(3):                                                       # and as a plain form, without script
        assert phone.post("/app/memos/1/turn", page="/app/memos/1").url.path == "/app/memos/1"
    back = phone.get("/app/memos/1/photo").content
    diff = np.abs(np.asarray(Image.open(io.BytesIO(back)), int) - np.asarray(Image.open(io.BytesIO(red)), int))
    assert diff.mean() < 1 and len(list(tmp_path.iterdir())) == 1
    phone.post("/app/memos/1/delete", {"reason": "duplicate"})
    assert list(tmp_path.iterdir()) == [] and phone.c.post("/app/memos/1/turn", data={
        "csrf": _token(phone.get("/app/add").text)}).status_code == 410


def test_turning_a_grey_page_and_a_purchase_without_a_photo(phone):
    _upload(phone)
    phone.post("/app/memos/1/turn", page="/app/memos/1")
    page = Image.open(io.BytesIO(phone.get("/app/memos/1/photo").content))
    want = cv2.rotate(cv2.imdecode(np.frombuffer(PNG, np.uint8), 0), cv2.ROTATE_90_CLOCKWISE)
    assert page.format == "PNG" and (np.asarray(page) == want).all()
    with psycopg.connect(phone.url) as c:
        c.execute("UPDATE purchases SET stored_image = NULL")
    assert "Turn photo" not in phone.get("/app/memos/1").text
    assert phone.post("/app/memos/1/turn", page="/app/memos/1").status_code == 404


def test_a_batch_read_by_the_model_asks_for_a_check_until_a_person_saves(phone):
    read = _read(batch="ZZZ111")
    read.rows[0] |= {"read_path": "vision", "field_confidence": {"batch": {"path": "vision", "confidence": 0.99}}}
    main.app.dependency_overrides[papi.get_reader] = lambda: lambda d, k: read
    page = _upload(phone).text
    assert "The AI model read this batch number and may be wrong" in page and "Read by the AI model" in page
    assert "Not found on the lists" not in page
    page = phone.post("/app/memos/1", _fields(1, batch="ZZZ111")).text
    assert "Not found on the lists" in page and "AI model" not in page


# ---------- fixing fields ----------
@pytest.mark.parametrize("batch, hint", [
    ("D0", "Check: zero or the letter O?"), ("do", "Check: zero or the letter O?"),
    ("8X1", "Check: eight or the letter B? One or the letter I?"), ("SXI5", "Check: five or the letter S? One or the letter I?"),
    ("AC347", ""), ("", ""), (None, "")])
def test_typed_hint(batch, hint):
    assert views.typed_hint(batch) == hint


def test_typing_a_batch_shows_the_hint_and_stores_nothing(phone):
    _upload(phone)
    page = phone.get("/app/memos/1").text
    assert "Check: " in page and 'hx-post="1/hint"' in page                 # there before any typing, so also without script
    before = phone.sql("SELECT * FROM purchase_events")
    r = phone.post("/app/memos/1/hint", {"batch_1": "D0<b>"}, page="/app/memos/1")
    assert r.text.strip() == '<span class="hint">Check: zero or the letter O? Eight or the letter B?</span>'
    assert phone.sql("SELECT * FROM purchase_events") == before
    assert phone.sql("SELECT batch_raw FROM purchases") == [("EXL24O17",)]


def test_fixing_the_batch_checks_the_lists_again(phone):
    _upload(phone)
    assert phone.sql("SELECT tier FROM matches") == [("possible",)]
    r = phone.post("/app/memos/1", _fields(1, batch="EXL24017", exp="03/2027", mrp="45.5"))
    assert "The lists were checked again" in r.text and 'value="45.5"' in r.text
    assert phone.sql("SELECT tier, status FROM matches") == [("strong", "pending")]
    assert set(phone.sql("SELECT changes FROM purchase_events WHERE action = 'corrected'")[0][0]) == {"batch", "exp", "mrp"}


def test_a_bad_field_saves_nothing_and_keeps_what_was_typed(phone):
    _upload(phone)
    r = phone.post("/app/memos/1", _fields(1, batch="EXL24017", exp="next year <b>"))
    assert r.status_code == 422 and "Type the month and year" in r.text and 'value="next year &lt;b&gt;"' in r.text
    assert 'aria-invalid="true"' in r.text and phone.sql("SELECT batch_raw FROM purchases") == [("EXL24O17",)]


# ---------- review ----------
def test_confirm_needs_a_reason_and_is_signed_with_the_login(phone):
    _upload(phone)
    page = phone.get("/app/review/1").text
    assert page.count("<mark>") == 2 and "<mark>O</mark>" in page and "<mark>0</mark>" in page and api.SAFETY in \
        page.replace("&#39;", "'")
    assert "Look closely" in phone.get("/app/review").text
    seen = {"action": "confirm", "batch_seen": "EXL24O17", "actor": "Someone Else"}
    r = phone.post("/app/review/1", seen)
    assert r.status_code == 422 and "Choose a reason" in r.text and phone.sql("SELECT status FROM matches") == [("pending",)]
    r = phone.post("/app/review/1", {**seen, "reason": views.REASONS["confirm"][0], "note": "under a lamp"})
    assert "Confirmed match" in r.text and api.SAFETY in r.text.replace("&#39;", "'")
    assert phone.sql("SELECT actor, reason FROM match_events WHERE action = 'confirmed'") == [
        ("Asha", "I read the same batch on the pack. under a lamp")]
    r = phone.post("/app/review/1", {**seen, "action": "reject", "note": "changed my mind"})
    assert r.status_code == 409 and "already decided" in r.text
    r = phone.post("/app/review/1", {**seen, "action": "reopen", "note": "wrong strip"})
    assert "Is this the same batch?" in r.text and phone.sql("SELECT status FROM matches") == [("pending",)]


def test_htmx_decision_returns_the_stamped_page(phone):
    _upload(phone)
    r = phone.post("/app/review/1", {"action": "reject", "note": "not it", "batch_seen": "EXL24O17"},
                   headers={"HX-Request": "true"}, follow_redirects=False)
    assert r.status_code == 200 and 'class="stamp rejected fresh"' in r.text


def test_a_decision_on_an_outdated_batch_is_refused_and_the_match_says_so(phone):
    _upload(phone)
    phone.post("/app/memos/1", _fields(1, batch="QQ7712"))
    r = phone.post("/app/review/1", {"action": "confirm", "note": "same batch", "batch_seen": "EXL24O17"})
    assert r.status_code == 409 and "corrected while this page was open" in r.text
    page = phone.get("/app/review/1").text
    assert "Batch corrected since" in page and "EXL24O17" in page and "QQ7712" in page
    assert phone.sql("SELECT status FROM matches") == [("pending",)]


def test_weak_matches_are_listed_on_request(phone):
    with psycopg.connect(phone.url) as c:
        _purchase(c, "EXL24017", "Zorbacin 250 Capsules")
        c.commit()
        matcher.run(c, "purchases")
    page = phone.get("/app/review").text
    assert "Nothing is waiting" in page and "Show 1 weak match" in page
    assert "Zorbacin" in phone.get("/app/review?weak=1").text


# ---------- history ----------
def test_history_shows_uploads_fixes_and_decisions_newest_first(phone):
    _upload(phone)
    phone.post("/app/memos/1", _fields(1, batch="EXL24017"))
    phone.post("/app/review/1", {"action": "confirm", "note": "seen on the pack", "batch_seen": "EXL24017"})
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", phone.get("/app/history").text))
    said = ("Asha confirmed a match", "Asha corrected", "BatchWatch found a possible match", "Asha added")
    order = [text.index(x) for x in said]
    assert order == sorted(order) and "Batch number: EXL24O17 to EXL24017" in text and "seen on the pack" in text


def test_text_from_a_photo_cannot_become_html(phone):
    main.app.dependency_overrides[papi.get_reader] = lambda: lambda d, k: _read(batch='<img src=x>"24017')
    _upload(phone)
    for page in ("/app/memos/1", "/app/history", "/app/review"):
        assert "<img src=x" not in phone.get(page).text


@pytest.mark.parametrize("mine, listed, a, b", [
    ("EXL24O17", "EXL-24017", [5], [6]),
    ("AB 1234", "ab1234", [], []),
    ("AB123", "AB1234", [], [5]),
    (None, "AB1", [], [0, 1, 2]),
])
def test_compare_marks_only_real_differences(mine, listed, a, b):
    x, y = views.compare(mine, listed)
    assert [i for i, (_, d) in enumerate(x) if d] == a and [i for i, (_, d) in enumerate(y) if d] == b


def test_exact_matches_name_the_characters_to_check_on_the_pack(phone):
    main.app.dependency_overrides[papi.get_reader] = lambda: lambda d, k: _read(batch="EXL24017")
    _upload(phone)
    text = re.sub(r"<[^>]+>", "", phone.get("/app/review/1").text)
    assert "a photo can be misread" in text and "0 could be O" in text and "1 could be I or L" in text
    assert "Reads the same" in phone.get("/app/review").text


def test_look_alikes_are_the_matchers_cheap_pairs():
    from app.matching import confusion
    for c, others in views.ALIKE.items():
        for other in others.split(" or "):
            assert confusion.distance(c, other) == confusion.CHEAP


def test_css_and_scripts_stay_in_budget():
    size = {p.name: p.stat().st_size for p in (views.HERE / "static").iterdir()}
    assert size["memo.css"] < 15_000 and [n for n in size if n.endswith(".js")] == ["htmx.min.js"]
    assert sum(v for k, v in size.items() if k != "LICENSES.txt") + views.THUMB_BYTES + 12_000 < 100_000
