"""The debug script runs on a drawn strip and changes nothing; its helpers find the batch and the printed panel."""
import random
import sys
from datetime import date

import cv2

from app.purchases.read_text import Line, Word
from scripts import debug_photo
from scripts.e2e_render import strip_image


def _line(text, y, conf=0.9):
    return Line([Word(w, conf, (100 * i, y, 100 * i + 80, y + 20)) for i, w in enumerate(text.split())])


def test_closest_counts_wrong_characters():
    assert debug_photo.closest("EXL-24017", [_line("B.No EXL24O17 x", 0), _line("nothing", 50)]) == (1, "EXL24O17")
    assert debug_photo.closest("EXL24017", []) == (8, "")


def test_panel_is_the_band_around_the_printed_words():
    lines = [_line("Examplol", 10), _line("MFG. MAR.2025", 500), _line("EXP FEB.2027", 530)]
    assert debug_photo.panel_from_anchors(lines, (1000, 600)) == (0, 460, 600, 590)
    assert debug_photo.panel_from_anchors(lines[:1], (1000, 600)) is None


def test_it_writes_every_step_and_a_report(tmp_path, monkeypatch, capsys):
    img = strip_image({"product": "Examplol 500", "batch": "EXL24017", "exp": date(2027, 3, 1)}, random.Random(1))
    photo = tmp_path / "strip.jpg"
    cv2.imwrite(str(photo), img)
    monkeypatch.setattr(sys, "argv", ["debug_photo", str(photo), "--out", str(tmp_path / "out"), "--batch", "EXL24017"])
    debug_photo.main()
    names = {f.name for f in (tmp_path / "out").iterdir()}
    assert {"01_clean.png", "02_highlight_mask.png", "03_clahe.png", "exp0_boxes.png", "report.md"} <= names
    assert "8/8" in (tmp_path / "out" / "report.md").read_text()
