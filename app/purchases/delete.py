"""Delete a purchase on request: its fields, its stored photo, and every copy of them in the matches and logs.

A purchase here is one upload: all the medicines read from the photo go together, because they share the photo.
What stays: a tombstone per row (purchase_deletions: id, who, when, a reason from a fixed list) and the bare log
entries (who, what, when). Migration 009 enforces both. docs/privacy.md lists what this cannot reach.
"""
from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from . import store

REASONS = {"asked_to_delete": "Someone asked for it to be deleted", "added_by_mistake": "Added by mistake",
           "duplicate": "Added twice", "no_longer_needed": "No longer needed"}


def delete(conn: psycopg.Connection, purchase_id: int, actor: str, reason: str) -> list[int]:
    """Delete the whole upload that purchase_id belongs to and commit. Returns the deleted ids ([] if already gone)."""
    if reason not in REASONS:
        raise ValueError("unknown reason")
    with conn.cursor(row_factory=dict_row) as cur:
        first = cur.execute("SELECT photo_sha256 FROM purchases WHERE id = %s", (purchase_id,)).fetchone()
        if first is None or first["photo_sha256"] is None:
            return []
        store.lock_photo(conn, first["photo_sha256"])
        rows = cur.execute("SELECT id, stored_image FROM purchases WHERE photo_sha256 = %s ORDER BY id FOR UPDATE",
                           (first["photo_sha256"],)).fetchall()
        ids = [r["id"] for r in rows]
        if not ids:
            return []
        files = {Path(r["stored_image"]) for r in rows if r["stored_image"]}
        if any(store.STORE_DIR.resolve() not in f.resolve().parents for f in files):
            raise RuntimeError("stored photo is outside the photo folder; nothing was deleted")
        # Matches before events: a decision being saved right now finishes first, and its event is then blanked too.
        cur.execute("INSERT INTO purchase_deletions (purchase_id, deleted_by, reason) "
                    "SELECT p, %s, %s FROM unnest(%s::bigint[]) p",
                    (actor, reason, ids))
        cur.execute("UPDATE matches SET status = 'purchase_deleted', alert_id = NULL, reasons = '{}', score = 0 "
                    "WHERE purchase_id = ANY(%s)", (ids,))
        cur.execute("UPDATE match_events SET evidence_snapshot = '{}', reason = CASE WHEN reason IS NOT NULL THEN "
                    "'removed with the purchase' END "
                    "WHERE match_id IN (SELECT id FROM matches WHERE purchase_id = ANY(%s))", (ids,))
        cur.execute("UPDATE purchase_events SET changes = '{\"removed\": true}' WHERE action = 'corrected' "
                    "AND purchase_id = ANY(%s)", (ids,))
        blank = {c: "NULL" for c in store.COLUMNS if c != "line_no"}
        blank |= {"field_confidence": "'{}'", "preprocess_steps": "'[]'", "cost_inr": "0", "deleted": "true"}
        cur.execute(f"UPDATE purchases SET {', '.join(f'{c} = {v}' for c, v in blank.items())} "  # noqa: S608
                    "WHERE id = ANY(%s)", (ids,))
    # WHY before the commit: if the file can't be removed, nothing is marked deleted and the person sees an error. If the
    # commit then fails, the purchase is still listed and can be deleted again.
    for f in files:
        f.unlink(missing_ok=True)
    conn.commit()
    return ids
