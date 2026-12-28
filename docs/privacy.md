# BatchWatch: privacy and data permissions

BatchWatch handles photos of pharmacy bills. A bill can show who bought a medicine, who prescribed it, and so
what someone is being treated for. The design follows data minimisation, as in India's Digital Personal Data
Protection Act 2023 (DPDP): keep only what the check needs, keep it on the box, and delete it when asked. This
is a description of the design, not a legal opinion.

## What is stored, and what is not

| data | stored? | where | why |
|---|---|---|---|
| patient, customer or doctor name | **no**: there is no column for it (a test fails if one is added) | – | not needed to match a batch |
| product, brand, batch, mfg and expiry dates, MRP, quantity, pharmacy name and licence, invoice number, bill date, QR payload | yes | `purchases` (Postgres on 127.0.0.1) | needed to match and to show the reviewer |
| the original file, as uploaded | no | – | a bill can contain names, and any photo can carry its location |
| a strip or carton photo, in colour | yes, unless it names a person or looks like a bill (then as a bill); re-drawn without metadata, at most 4096 px | `uploads/purchases/<sha256>.jpg` (git-ignored) | the reviewer reads the batch on it |
| a bill photo | only its grey page, with name lines blacked out | `uploads/purchases/<sha256>.png` (git-ignored) | the reviewer compares it with the listed batch |
| PDF invoices | rows only, no file | – | a PDF's text layer would still hold the names |
| matches and decisions | yes, append-only | `matches`, `match_events` | the record of who decided what, and why |
| corrections and uploads | yes, append-only | `purchase_events` | who added or corrected what, with old and new values |
| account names, hashed passwords, hashed session tokens | yes | `users`, `sessions`, `login_failures` | sign-in |
| photo metadata (EXIF, GPS, camera) | **no**: the stored photo is re-drawn and stripped | – | a photo's GPS is often a home address |
| real photos for evaluation | yes, on this box only | `data/photos/`, `data/labels/` (git-ignored) | to measure on real photos |

- **Redaction:** on bills, lines above the items table that start with "Patient", "Customer", "Name of patient",
  "Dr.", "Doctor", "Prescribed by", "Ref. by" or "Consultant" are blacked out. That happens before the page is
  stored and before any model could see it. Stage 2 (the paid vision model) is off by default and is never asked about bills.
- **Strips and cartons** (since v1.4.0): every photo is searched for name lines, twice: with the pack's own clean-up steps and
  with a bill's. If a line names a patient or doctor, or the photo has a bill's items table, the colour photo is not kept,
  only the grey page with those lines blacked out. So a bill added as a "strip" gets a bill's redaction. Makers such as
  "Dr. Reddy's" are not taken for doctors. A name on a sideways or upside-down sticker is part of the known gap below.
- **The known gap:** redaction is a line-prefix rule on OCR text. A name printed without a label, a handwritten
  name, a stamp, or a label line that OCR misread is not caught. Lines inside the items table are not redacted,
  because "Dr." there is usually a maker ("Dr. Reddy's"). Look at the stored pages of your first real bills.
  The risk is in `docs/risk.md` (name leak).
- **Nothing leaves the box while Stage 2 is off**, which is the default (`purchases.stage2.enabled: false`, ₹0). When it is on,
  the colour photo of a strip or carton whose batch is missing or hard to read is sent to the model's provider (now Meta).
  Location and other metadata are removed first. A photo with a readable name line, or of a bill, is never sent. A name that
  OCR can't read (handwritten, or on a turned sticker) would be sent. The photo also shows which medicine it is.
  Meta says that API content is not used to train its models, but it does keep it unless the account has Zero Data Retention
  (dev.meta.ai/docs/pricing-rate-limits, dev.meta.ai/legal/commitments, read 2026-12-28). Deleting a purchase here doesn't
  delete Meta's copy. QR URLs are stored, never
  fetched. The API listens on 127.0.0.1 only. Photos, labels, uploads, lists and the MLflow store are git-ignored.
  The real-photo manifest of the photo-type eval (`reports/photo_type/manifest_real.csv`) is git-ignored too.

## Delete on request

Open the purchase on the phone screen, tap **Delete this purchase**, choose a reason, and confirm with the button of the
same name. All medicines read from that photo go together, because they share the photo. It can't be undone.

| what | after deleting |
|---|---|
| the purchase's fields, the shop, invoice, QR text and the photo's hash | removed; an empty row keeps the number and the time it was added |
| the stored photo | file removed. There are no separate crop files: `/matches/{id}/crop` serves this photo, and now answers 404 |
| linked matches | status `purchase_deleted`, out of the review queue. The reasons and the link to the listed medicine are removed, since that would tell which medicine was bought |
| the logs (`match_events`, `purchase_events`) | who did what and when stays. Snapshots, old and new values, and typed reasons are blanked |
| the tombstone (`purchase_deletions`) | number, who deleted it, when, and a reason from a fixed list, so no content can be typed into it |

- The tombstone table is append-only. The two logs still refuse every change except this blanking, and only for a purchase
  that has a tombstone; a database trigger enforces it (migration 009).
- If the photo can't be removed, nothing is deleted and an error is shown.
- The same photo can be added again later; it becomes a new purchase.

**What this does not reach:**

1. **Database leftovers.** Postgres keeps old row versions on disk until its routine vacuum, and its write-ahead log for a
   while. The deleted file's blocks stay on the disk until they are overwritten.
2. **Copies made outside BatchWatch:** disk snapshots, database dumps, and photos saved elsewhere (including the phone).
3. **Evaluation photos:** delete the file from `data/photos/` and its line from `data/labels/`.

## Regulator content

- CDSCO's copyright policy says its content "may not be reproduced partially or fully, without due
  permission". Maharashtra FDA allows reproduction after permission is asked by email (`docs/alerts.md`).
- So no downloaded list is committed. Lists are fetched to `data/alerts/raw/` on this box. Every test and the CI
  gate use a synthetic list (`tests/fixtures/batchwatch/alerts.jsonl`, 147 invented rows). The README quotes
  only counts, never rows.
- Before any wider use, ask CDSCO for permission (`dci@nic.in`).

## Licences

- PyMuPDF (PDF tables and invoices) is AGPL-3.0. That is fine for this private tool on your own box. If BatchWatch
  is ever offered to others as a network service, either release the source under the AGPL or replace PyMuPDF.
- torch and torchvision (BSD-style licences), CLIP ViT-B/32 (MIT) and MobileNetV3 ImageNet weights
  (torchvision, BSD-3-Clause) are used as downloaded.
