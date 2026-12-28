"""Stage 2 on named strip or carton photos: what the model read next to your labels, and what it cost.

    python -m scripts.run_stage2 PHOTO [PHOTO ...] --plan                 # no call: the cost per photo, expected and highest
    python -m scripts.run_stage2 PHOTO [PHOTO ...] --max-inr 1            # PAID, and sends the photos to the provider

Uses purchases.stage2 in cascade.yaml, even while it is switched off there. Labels: data/labels/purchases.jsonl, by path under
data/photos/. Writes reports/purchases/stage2-*.md (git-ignored) and MLflow `batchwatch-purchases`; never the database. Answers
are cached in data/cache/purchases/ (git-ignored), so running it again is free; delete that folder to forget them.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from app.cascade.tracking import Tracker
from app.cascade.vision_stage import ResponseCache
from app.purchases import evaluate, filetype, pipeline, stage2

PHOTOS, LABELS = Path("data/photos"), Path("data/labels/purchases.jsonl")
CACHE, REPORTS = Path("data/cache/purchases"), Path("reports/purchases")
FIELDS = {"product": "product_raw", "batch": "batch_raw", "mfg": "mfg_raw", "exp": "exp_raw", "mrp": "mrp"}
# FUNSD average for Ember at its default (highest) reasoning; packs ask for "low", so this errs high.
EXPECTED_OUT = 5000


def expected_inr(stage, jpeg: bytes) -> float:
    from io import BytesIO

    from PIL import Image

    from app.cascade.providers import cost_inr
    w, h = Image.open(BytesIO(jpeg)).size
    return cost_inr({"prompt_tokens": 600 + w * h / 850, "completion_tokens": EXPECTED_OUT}, stage.spec, stage.cfg.usd_inr)


def main(argv: list[str] | None = None, stage=None) -> list[dict]:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("photos", nargs="+", type=Path)
    ap.add_argument("--type", default="strip", choices=["strip", "carton"])
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--max-inr", type=float, help="budget for the whole run")
    ap.add_argument("--no-mlflow", action="store_true")
    a = ap.parse_args(argv)
    cfg = pipeline.load_purchase_config()
    stage = stage or stage2.build(cfg, force=True, cache=ResponseCache(CACHE))
    print(f"{stage.model}, key {'set' if stage.spec.has_key() else 'NOT set'}, cap ₹{stage.max_inr:.2f} per photo")
    highest = 0.0
    for p in a.photos:
        jpeg = filetype.plain_photo(p.read_bytes())
        highest += stage.max_inr
        print(f"  {p.name}: expected about ₹{expected_inr(stage, jpeg):.2f}, one request at most ₹{stage.worst_inr(jpeg):.2f}")
    print(f"whole run: at most ₹{highest:.2f} for {len(a.photos)} photo(s)")
    if a.plan:
        return []
    if a.max_inr is None or highest > a.max_inr:
        raise SystemExit(f"needs --max-inr of at least {highest:.2f}; nothing was sent")
    labels = {r["photo"]: r for r in map(json.loads, LABELS.read_text().splitlines())} if LABELS.exists() else {}
    out, md = [], []
    for p in a.photos:
        key = str(p.resolve().relative_to(PHOTOS.resolve())) if PHOTOS.resolve() in p.resolve().parents else p.name
        label = labels.get(key) or {"input_type": a.type, "items": []}
        read = pipeline.read_upload(p.read_bytes(), a.type, cfg, vision=stage)
        if read.needs_retake:
            print(f"{key}: too blurry to read; nothing was sent")
            continue
        row, item = read.rows[0], (label["items"] or [{}])[0]
        scores = evaluate.score_one(read.rows, label)
        step = next((s for s in read.steps if s.startswith("stage2:")), "stage2: not needed")
        md += [f"## {key}", "", step, "",
               "| field | read | by | model's own confidence | label | right |", "|---|---|---|---|---|---|"]
        for f, col in FIELDS.items():
            meta = row["field_confidence"].get(f) or {}
            right = {True: "yes", False: "NO"}.get((scores.get(f) or [None])[0], "not labelled")
            conf = meta.get("confidence") if meta.get("path") == "vision" else "-"
            md.append(f"| {f} | {row[col] or '-'} | {meta.get('path', '-')} | {conf} | {item.get(f) or '-'} | {right} |")
        md.append("")
        out.append({"photo": key, "scores": scores, "cost_inr": read.cost_inr, "latency_ms": read.latency_ms, "step": step})
    REPORTS.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    text = "\n".join([f"# Stage 2 on {len(out)} photo(s) [real, n={len(out)}], {stage.model}, {stamp}", "", *md])
    path = REPORTS / f"stage2-{stamp}.md"
    path.write_text(text + "\n")
    print(text + f"\n{path}")
    tracker = Tracker("run_stage2", enabled=not a.no_mlflow, experiment="batchwatch-purchases")
    with tracker.parent(f"stage2-real-{stamp}", {"dataset": "real", "uploads": len(out), "vision_model": stage.model,
                                                 "prompt": stage.prompt.version, **stage.extra}):
        tracker.metrics({"cost_inr": sum(r["cost_inr"] for r in out),
                         **{f"{f}_right": sum(sum(r["scores"].get(f, [])) for r in out) for f in FIELDS},
                         **{f"{f}_n": sum(len(r["scores"].get(f, [])) for r in out) for f in FIELDS}})
    return out


if __name__ == "__main__":
    main()
