"""POST /purchases (a photo or a PDF + its input_type), GET /purchases/{id}. Needs an API token (app/auth.py).
The response never contains the original upload, only rows. The phone screen (app/web) uses ingest() too."""
from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from functools import lru_cache
from typing import Any, Callable

import psycopg
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from app.auth import User, api_user
from app.db import get_conn
from app.preprocess import BadImage
from app.routing import photo_type

from . import filetype, pipeline, store

router = APIRouter(prefix="/purchases", tags=["purchases"], dependencies=[Depends(api_user)])
MAX_BYTES = 15 * 1024 * 1024
Reader = Callable[[bytes, str], pipeline.PurchaseRead]
PhotoRouter = Callable[[bytes, str], photo_type.Decision]


@lru_cache(maxsize=1)
def _default_reader() -> Reader:
    cfg = pipeline.load_purchase_config()
    vision = None
    if cfg.get("vision_model"):   # off by default: every upload would be a paid call
        from app.cascade.providers import load_vision_config
        from app.cascade.vision_stage import VisionStage
        vcfg = load_vision_config()
        vision = VisionStage(vcfg.model(cfg["vision_model"]), vcfg, calibrator=None)
    return lambda data, kind: pipeline.read_upload(data, kind, cfg, vision=vision)


def get_reader() -> Reader:
    return _default_reader()


def get_photo_router() -> PhotoRouter:
    """Photo type in front of the readers (app/routing/photo_type.py): shadow mode until a champion exists."""
    return photo_type.classify


def _json(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, uuid.UUID):
        return str(v)
    return v


def _out(row: dict[str, Any]) -> dict[str, Any]:
    return {k: _json(v) for k, v in row.items()}


def ingest(conn: psycopg.Connection, data: bytes, input_type: str, actor: str, reader: Reader,
           route: PhotoRouter) -> dict[str, Any]:
    """One upload: check the file, read it, store the rows, log who sent it, match. Used by the API and the screen."""
    if input_type not in pipeline.INPUT_TYPES:
        raise HTTPException(422, f"input_type must be one of {list(pipeline.INPUT_TYPES)}")
    if not data:
        raise HTTPException(400, "empty file")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "file over 15 MB")
    try:
        filetype.check(data, input_type)            # by its bytes, never by its name or Content-Type
    except filetype.WrongFile as e:
        raise HTTPException(400, str(e)) from e
    decision = None
    if input_type != "pdf_invoice":
        decision = route(data, input_type)
        if decision.status == "needs_user_label":
            # A champion classifier is unsure, sees "other", or disagrees with the declared type: ask, store nothing.
            return {"status": "needs_user_label", "photo_type": decision.as_dict(),
                    "advice": "Tell us what this photo shows (bill, strip or carton) and upload it again."}
        input_type = decision.input_type
    try:
        read = reader(data, input_type)
    except (BadImage, ValueError) as e:
        raise HTTPException(400, str(e)) from e
    if decision is not None:
        read.steps.insert(0, decision.step())       # stored in preprocess_steps: the shadow log
    if read.needs_retake:
        # Stage 0 could not read it: say so and why, store nothing (no row, no image), match nothing.
        return {"status": "needs_retake", "reason": read.needs_retake, "photo_sha256": read.photo_sha256,
                "input_type": read.input_type, "steps": read.steps, "latency_ms": read.latency_ms,
                "photo_type": decision.as_dict() if decision else None}
    ids = store.save(conn, read)
    # Logged once per row: a re-upload of the same file returns the same ids and adds nothing.
    conn.execute("""INSERT INTO purchase_events (purchase_id, actor, action) SELECT p, %s, 'uploaded' FROM unnest(%s::bigint[]) p
                    WHERE NOT EXISTS (SELECT 1 FROM purchase_events e WHERE e.purchase_id = p AND e.action = 'uploaded')""",
                 (actor, ids))
    conn.commit()
    # New purchases are matched against every alert at once; a failure here keeps the purchase
    # (already committed) and the next run picks it up (watermark).
    try:
        from app.matching import matcher
        matching = matcher.run(conn, "purchases")
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        matching = {"error": f"{type(e).__name__}: {e}"}
    return {"status": "read", "photo_sha256": read.photo_sha256, "input_type": read.input_type, "ids": ids,
            "steps": read.steps, "qr": read.qr, "redacted_lines": read.redacted_lines,
            "cost_inr": read.cost_inr, "latency_ms": read.latency_ms,
            "purchases": [_out(store.get(conn, i)) for i in ids], "matching": matching,
            "photo_type": decision.as_dict() if decision else None}


@router.post("")
def create_purchase(file: UploadFile = File(...), input_type: str = Form(...), user: User = Depends(api_user),
                    conn: psycopg.Connection = Depends(get_conn), reader: Reader = Depends(get_reader),
                    route: PhotoRouter = Depends(get_photo_router)):
    # WHY def, not async def: OCR takes a second or two, and in a worker thread it doesn't stop other requests.
    return ingest(conn, file.file.read(MAX_BYTES + 1), input_type, user.name, reader, route)


@router.get("/{purchase_id}")
def get_purchase(purchase_id: int, conn: psycopg.Connection = Depends(get_conn)):
    row = store.get(conn, purchase_id)
    if row is None:
        raise HTTPException(404, "no such purchase")
    if row["deleted"]:
        raise HTTPException(410, "this purchase was deleted")
    return _out(row)
