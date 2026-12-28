# The phone screen (`/app`), Phase 13

Sign in, add a purchase, fix what was misread, review matches, read the history. Server-rendered pages in the
same FastAPI app (`app/web/`), HTMX 2.0.11 served from the box, no other JavaScript.

## Open it

1. Make an account on the box, once per person: `python -m scripts.users add NAME` (it asks for the password).
   With the deployed container: `docker exec -it formlens-api-1 python -m scripts.users add NAME`.
2. On the phone, sign in to code-server, then open `https://<box>/proxy/8000/app/`.

Port 8000 stays on 127.0.0.1. code-server's proxy carries the traffic, so Caddy is unchanged. Whoever can sign in to
code-server also has a shell on the box, so **for now only the owner uses this screen**; other people need a separate
hostname first (`docs/risk.md`, row 11).

Other account commands: `passwd`, `disable`, `enable`, `list`, and `token` (a bearer token for the JSON API).

## Pages

| page | what it does |
|---|---|
| `app/login` | name and password; 5 wrong passwords lock the name for 15 minutes |
| `app/add` | photo or PDF, then strip / carton / bill / PDF invoice. A blurry photo answers "Take it again" and stores nothing |
| `app/memos/{id}/turn` | "Turn photo": turns the stored photo a quarter clockwise and logs it (migration 010). Reads nothing again |
| `app/memos/{id}/zoom` | the photo; tap to enlarge it three times, tap again to see all of it. No script, works with a keyboard |
| `app/memos/{id}` | one upload as a memo: the photo above, every medicine's fields below. Saving logs the change and checks the lists again |
| `app/memos/{id}/delete` | lists what will be removed, asks why, then **Delete this purchase** (`docs/privacy.md`) |
| `app/review` | pending matches, strong and possible; weak on request |
| `app/review/{id}` | your batch beside the listed one, differing characters marked; confirm, reject or reopen with a reason |
| `app/history` | uploads, corrections and decisions, newest first, with who and when |

## Rules the screen keeps

- **Never a false "all clear".** "Not found" is said only when the list check really ran for that purchase (the
  matcher's watermark has passed it), and it always adds that this doesn't prove the pack is genuine. If the check
  failed: "has not been compared with the alert lists yet", with a button to run it.
- **An exact match still asks for a look at the pack.** The page names the characters of that batch that OCR
  confuses (0/O, 1/I/L, 5/S, 8/B, 2/Z, 6/G, the matcher's own pairs).
- **A corrected batch.** Saving looks for matches for the new batch. A match found from the old reading stays in the
  queue, marked "Batch corrected since", until a person rejects it. A rejected match reopens (logged) if the corrected
  batch points to it again. A confirmed match is never changed.
- **A decision is about what was on the page.** If the batch changed after the page was opened, the decision is refused
  and the page shown again.
- **Hard to read** means the field is missing or its confidence is under 0.8. Confidences are uncalibrated, so this is
  a display hint and decides nothing.

## Security

- Passwords: scrypt with a salt. Sessions: random token, only its SHA-256 in the database, 14 days, ended by signing
  out. The cookie is HttpOnly, SameSite=Strict, Secure over HTTPS, and limited to the `/app` folder.
- Every POST form carries a CSRF token tied to the session (the sign-in form to its own short-lived cookie). The tests
  try every POST route with no token, a wrong one and another session's.
- The JSON API takes bearer tokens only and never the cookie, so it needs no CSRF token. `GET /health` is public.
- Files are recognised by their first bytes, never by name. Stored photos are re-drawn with no EXIF or GPS: strips
  and cartons in colour, bills as the grey page with names blacked out.
- Pages send a strict Content-Security-Policy, `no-store`, and no link that starts with `/` (the app cannot see the
  `/proxy/8000` prefix).

## The look: a chemist's cash memo

- **Vibe spec:** the pink duplicate page of an Indian chemist's bill book. One blue ink, ruled lines, a red serial
  number, a rubber stamp for a decision. Plain and quick to read at a counter, for a worried person.
- **Colour:** paper `#f9e3e4`, ink `#1c3687`, red `#a8141f` (serial, stamp, problems), marker yellow `#ffe566`
  (what to look at), counter green-grey `#b9cbbf` behind the memo on wide screens.
- **Type:** Rozha One for headings, like a printed shop name; Hind for text; B612 Mono Bold for batch numbers, with 0
  mapped to its slashed zero so it can't be taken for O.
- **Freshness check:** no cards, shadows, gradients or icons. The stamp is the only motion, and it is off when the phone
  asks for reduced motion.

## Measured (2026-12-28, Chromium, synthetic data, uncompressed bytes)

- CSS 9.3 KB (budget 15). Heaviest page 87 KB, the match page: 52 KB of it is HTMX, 9 KB the photo preview (capped at 14 KB),
  so at most 93 KB (budget 100). The memo page is 86 KB, now that it loads HTMX for the hint. The full photo (1.4 MB for the
  first real one) loads only when tapped.
- Typing a batch with 0/O, 1/I, 5/S or 8/B shows "Check: zero or the letter O?" (and so on), also read out by screen readers.
  It never changes what was typed. The batch is sent by POST, so it stays out of the access log.
- axe-core 4.10 (WCAG 2.0 to 2.2 A and AA, plus best practice): 0 violations on 26 page views at 390 and 1280 px.
- By script: every control reachable by Tab with a visible focus ring and not hidden by the bottom bar; no sideways
  scrolling at 320 px (400% zoom); works in forced colours and without JavaScript.
- Not tested: a real phone, and a screen reader.
