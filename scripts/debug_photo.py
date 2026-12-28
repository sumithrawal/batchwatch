"""Why was a photo misread? Saves every Stage 0 step, the OCR boxes, and one-change-at-a-time experiments.

    python -m scripts.debug_photo data/photos/strip/<photo>.jpg --out reports/debug/00009 --batch <as printed>
        [--panel x0,y0,x1,y1]      # the printed batch panel in original pixels, picked by eye

Reads the photo only: no database, no network, and nothing here changes how BatchWatch reads purchases. The output shows a
real purchase, so reports/debug/ is git-ignored. One photo explains a miss; it is not evidence for a new threshold.
"""
from __future__ import annotations

import argparse
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np
import pytesseract

from app.cascade.preprocess import preprocess_photo
from app.purchases import qr
from app.purchases import read_text as rt
from app.purchases.pipeline import load_purchase_config

# Words printed around a batch on Indian strips: where they are, the batch is.
ANCHOR = re.compile(r"MFG|MFD|EXP|M\.?R\.?P|TABS|INCL|TAXES|B\.? ?No|"
                    r"\b(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\b", re.I)


def boxes(img: np.ndarray, lines: list[rt.Line]) -> np.ndarray:
    out = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    t = max(1, img.shape[1] // 600)
    for ln in lines:
        x0, y0, x1, y1 = ln.box
        cv2.rectangle(out, (x0, y0), (x1, y1), (0, 0, 255), t)
        cv2.putText(out, f"{ln.conf:.2f} {ln.text.encode('ascii', 'replace').decode()[:60]}", (x0, max(12, y0 - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45 * t, (0, 0, 255), t)
    return out


def scale(img: np.ndarray, s: float) -> np.ndarray:
    return cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC)


def dot_threshold(gray: np.ndarray) -> np.ndarray:
    """Blur joins the dots of dot-matrix print into strokes, then each pixel is compared with its neighbourhood."""
    soft = cv2.GaussianBlur(gray, (0, 0), 2)
    return cv2.adaptiveThreshold(soft, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 61, 15)


def even_light(bgr: np.ndarray) -> np.ndarray:
    """Black ink on coloured foil: take each pixel's brightest channel (foil gets light, ink stays dark), then divide by
    the local background so creases and shadows flatten out."""
    top = bgr.max(axis=2)
    return cv2.GaussianBlur(cv2.divide(top, cv2.medianBlur(top, 61), scale=235), (0, 0), 2.5)


def closest(batch: str, lines: list[rt.Line]) -> tuple[int, str]:
    """(characters of the batch that differ, the text) for the best same-length window of any line."""
    want = re.sub(r"[^A-Z0-9]", "", batch.upper())
    best = (len(want), "")
    for ln in lines:
        t = re.sub(r"[^A-Z0-9]", "", ln.text.upper())
        for i in range(len(t) - len(want) + 1):
            w = t[i:i + len(want)]
            best = min(best, (sum(a != b for a, b in zip(w, want)), w), key=lambda b: b[0])
    return best


def panel_from_anchors(lines: list[rt.Line], shape: tuple[int, ...]) -> tuple[int, int, int, int] | None:
    """The full-width band holding most of the anchor words, padded by two line heights."""
    hits = [w.box for ln in lines for w in ln.words if ANCHOR.search(w.text)]
    if len(hits) < 2:
        return None
    h = float(np.median([b[3] - b[1] for b in hits]))
    mid = float(np.median([(b[1] + b[3]) / 2 for b in hits]))
    near = [b for b in hits if abs((b[1] + b[3]) / 2 - mid) < 4 * h]
    return (0, max(0, int(min(b[1] for b in near) - 2 * h)), shape[1], min(shape[0], int(max(b[3] for b in near) + 2 * h)))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("photo", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--batch", required=True, help="the batch as printed, to score against")
    ap.add_argument("--type", default="strip", choices=["strip", "carton", "bill"])
    ap.add_argument("--panel", help="x0,y0,x1,y1 in original pixels")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    data, cfg = a.photo.read_bytes(), load_purchase_config()["preprocess"]
    bgr = cv2.imread(str(a.photo))                       # applies EXIF rotation
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)

    # 1. today's steps, switched on one more at a time
    done: dict = {}
    for i, step in enumerate(["clean", *[s for s in cfg if a.type in cfg[s]["types"]]], 1):
        if step in cfg:
            done[step] = cfg[step]
        prep = preprocess_photo(data, a.type, done)
        cv2.imwrite(str(a.out / f"{i:02d}_{step}.png"), prep.gray)
    now = prep.gray

    # 2. experiments: one change each, on the whole photo
    turn, says = 0, []
    for name, img in (("today's image", now), ("original", cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))):
        try:
            osd = pytesseract.image_to_osd(img, output_type=pytesseract.Output.DICT)
            turn = int(osd["rotate"])
            says.append(f"{name}: turn {turn}, confidence {float(osd['orientation_conf']):.1f}")
        except pytesseract.TesseractError:
            says.append(f"{name}: no answer")
    light = even_light(bgr)
    tries = {
        "today": (now, 4),
        f"orientation detection ({'; '.join(says)})": (np.rot90(now, -turn // 90).copy(), 4),
        "upscaling x2 (of the 1600 px copy)": (scale(now, 2), 4),
        "full resolution (no 1600 px cap)": (gray, 4),
        "dot-matrix threshold, 1600 px": (dot_threshold(now), 4),
        "dot-matrix threshold, full resolution": (dot_threshold(gray), 4),
        "even light, full resolution": (light, 4),
        "even light, full resolution, scattered text (psm 11)": (light, 11),
    }
    rows = []

    def one(job):
        i, (name, (img, psm)) = job
        t0 = time.time()
        lines = rt.ocr_lines(img, psm)
        cv2.imwrite(str(a.out / f"exp{i}_boxes.png"), boxes(img, lines))
        return name, lines, img, time.time() - t0

    with ThreadPoolExecutor(2) as ex:
        results = list(ex.map(one, enumerate(tries.items())))
    band = panel_from_anchors([ln for name, ls, img, _ in results if img is light for ln in ls], light.shape)
    hand = tuple(map(int, a.panel.split(","))) if a.panel else None
    crops = [("even light + panel found from the words around it", band, light, 1.0),
             ("panel picked by hand, plain grey", hand, gray, 1.0),
             ("panel picked by hand, even light", hand, light, 1.0),
             ("panel picked by hand, even light, shrunk to 1600 px scale", hand, light, now.shape[0] / gray.shape[0])]
    for name, b, img, s in crops:
        if b:
            x0, y0, x1, y1 = b
            results.append(one((len(results), (name, (scale(img[y0:y1, x0:x1], s) if s != 1 else img[y0:y1, x0:x1].copy(), 6)))))
    for i, (name, lines, _, secs) in enumerate(results):
        wrong, seen = closest(a.batch, lines)
        got = {k: v.raw for k, v in rt.read_label(lines).items()}
        rows.append(f"| {i} | {name} | {len(a.batch) - wrong}/{len(a.batch)} `{seen}` | {got.get('batch', '-')} | "
                    f"{got.get('mfg', '-')} | {got.get('exp', '-')} | {got.get('mrp', '-')} | {secs:.1f} |")

    # 3. the QR code, before and after any processing
    codes = {"original grey": gray, "original, brightest channel": bgr.max(axis=2), "after today's steps": now,
             "original, dot threshold": dot_threshold(gray)}
    qrs = [f"- {n}: {[r.kind for r in qr.decode(img)] or 'not decoded'}" for n, img in codes.items()]

    report = ["# Debug: " + a.out.name, "", f"One photo (n=1) [real]: `{a.photo}`, {bgr.shape[1]}x{bgr.shape[0]} px.", "",
              "| exp | one change | batch characters right (closest text) | batch rule | mfg | exp | mrp | s |",
              "|---|---|---|---|---|---|---|---|", *rows, "", "QR code:", *qrs, "",
              "`NN_*.png` are today's steps in order; `expN_boxes.png` shows what OCR found in each experiment."]
    (a.out / "report.md").write_text("\n".join(report) + "\n")
    print("\n".join(report))


if __name__ == "__main__":
    main()
