"""Turn the stored photo a quarter clockwise. For looking at only: nothing is read again and no field changes.

Every turn is an event, and the number of turns is the photo's direction: adding the same photo again writes its file
again, and save() turns it by the same amount.
"""
from __future__ import annotations

import io
import os
from pathlib import Path

import psycopg
from PIL import Image, JpegImagePlugin

from . import store


def turned(data: bytes, times: int) -> bytes:
    """The same picture turned clockwise `times` quarters, without metadata."""
    if times % 4 == 0:
        return data
    src = Image.open(io.BytesIO(data))
    img = src.transpose({1: Image.Transpose.ROTATE_270, 2: Image.Transpose.ROTATE_180, 3: Image.Transpose.ROTATE_90}[times % 4])
    img.info = {}
    out = io.BytesIO()
    if src.format == "JPEG":     # the photo's own compression settings, so turning it several times hardly changes it
        img.save(out, "JPEG", qtables=src.quantization, subsampling=JpegImagePlugin.get_sampling(src), optimize=True)
    else:
        img.save(out, "PNG")
    return out.getvalue()


def count(conn: psycopg.Connection, sha: str) -> int:
    row = conn.execute("SELECT count(*) AS n FROM purchase_events e JOIN purchases p ON p.id = e.purchase_id "
                       "WHERE p.photo_sha256 = %s AND e.action = 'turned'", (sha,)).fetchone()
    return row["n"] if isinstance(row, dict) else row[0]


def turn(conn: psycopg.Connection, purchase_id: int, actor: str) -> bool:
    """Turn the photo, log it and commit. False if there is no photo (any more)."""
    def look():
        row = conn.execute("SELECT photo_sha256 AS sha, stored_image AS file FROM purchases WHERE id = %s",
                           (purchase_id,)).fetchone()
        return (row["sha"], row["file"]) if isinstance(row, dict) else row or (None, None)
    sha, _ = look()
    if sha is None:
        return False
    store.lock_photo(conn, sha)                     # two taps, an upload or a deletion of this photo wait for each other
    file = look()[1]
    if file is None:
        return False
    path = Path(file)
    if store.STORE_DIR.resolve() not in path.resolve().parents:
        raise RuntimeError("stored photo is outside the photo folder; nothing was turned")
    tmp = path.with_suffix(".tmp")
    conn.execute("INSERT INTO purchase_events (purchase_id, actor, action) VALUES (%s, %s, 'turned')", (purchase_id, actor))
    try:
        tmp.write_bytes(turned(path.read_bytes(), 1))
        os.replace(tmp, path)                       # never a half-written photo
    finally:
        tmp.unlink(missing_ok=True)                 # a failed turn must not leave a copy that a deletion wouldn't find
    conn.commit()
    return True
