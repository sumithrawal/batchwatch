"""Uploads are identified by their bytes, and stored pages carry no metadata. Generated images only."""
import io
import struct

import cv2
import numpy as np
import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from app.purchases import filetype, pipeline, store


def _photo(fmt="JPEG", gps=True, size=(700, 500)) -> bytes:
    """A readable (sharp) label, with GPS, camera and time EXIF."""
    img = np.full((size[1], size[0]), 235, np.uint8)
    for i, t in enumerate(["EXAMPLOL 500 TABLETS", "B.No. EXL24017", "EXP 03/2027", "MRP Rs. 45.50"]):
        cv2.putText(img, t, (30, 90 + i * 100), cv2.FONT_HERSHEY_SIMPLEX, 1.4, 20, 3)
    exif = Image.Exif()
    exif[0x010F], exif[0x0132] = "SecretPhone", "2026:12:01 10:00:00"
    if gps:
        exif.get_ifd(0x8825).update({1: "N", 2: (12.0, 58.0, 17.0), 3: "E", 4: (77.0, 35.0, 40.0)})
    out = io.BytesIO()
    Image.fromarray(img).convert("RGB").save(out, fmt, exif=exif)
    return out.getvalue()


def _chunks(png: bytes) -> list[bytes]:
    pos, out = 8, []
    while pos < len(png):
        size = struct.unpack(">I", png[pos:pos + 4])[0]
        out.append(png[pos + 4:pos + 8])
        pos += 12 + size
    return out


@pytest.mark.parametrize("kind", ["strip", "bill"])
@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_stored_page_has_no_exif_or_gps(conn, tmp_path, fmt, kind):
    data = _photo(fmt, size=(700, 500) if kind == "strip" else (720, 500))      # different bytes, so a new purchase
    before = Image.open(io.BytesIO(data)).getexif()
    assert before.get_ifd(0x8825) and before[0x010F] == "SecretPhone"      # the upload really carries it
    read = pipeline.read_upload(data, kind, pipeline.load_purchase_config())
    assert read.needs_retake is None
    store.save(conn, read, tmp_path)
    stored = next(tmp_path.iterdir()).read_bytes()
    after = Image.open(io.BytesIO(stored))
    assert not after.getexif() and b"SecretPhone" not in stored and b"Exif" not in stored
    if kind == "bill":
        assert not after.info and set(_chunks(stored)) <= {b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"}
    else:
        assert after.format == "JPEG" and set(after.info) <= {"jfif", "jfif_version", "jfif_unit", "jfif_density"}


def test_plain_photo_keeps_colour_and_direction_and_drops_every_note():
    img = Image.new("RGB", (400, 200), (20, 90, 200))
    exif = Image.Exif()
    exif[0x0112] = 6                                    # the phone was held upright: turn when showing
    exif[0x010F] = "SecretPhone"
    out = io.BytesIO()
    img.save(out, "JPEG", exif=exif, comment=b"SecretNote", icc_profile=b"SecretProfile")
    plain = filetype.plain_photo(out.getvalue())
    after = Image.open(io.BytesIO(plain))
    assert after.size == (200, 400) and after.mode == "RGB" and b"Secret" not in plain
    r, g, b = after.getpixel((100, 200))
    assert b > 180 and r < 40                           # still blue
    big = io.BytesIO()
    Image.new("RGB", (6000, 3000)).save(big, "JPEG")
    assert Image.open(io.BytesIO(filetype.plain_photo(big.getvalue()))).size == (4096, 2048)


def test_strip_png_drops_metadata_and_keeps_the_picture():
    info = PngInfo()
    info.add_text("Location", "12.97,77.59")
    exif = Image.Exif()
    exif[0x010F] = "SecretPhone"
    exif.get_ifd(0x8825).update({1: "N", 2: (12.0, 58.0, 17.0)})
    img = Image.effect_noise((40, 30), 60)
    out = io.BytesIO()
    img.save(out, "PNG", pnginfo=info, exif=exif, dpi=(300, 300))
    assert {b"tEXt", b"eXIf"} <= set(_chunks(out.getvalue()))
    clean = filetype.strip_png(out.getvalue())
    got = Image.open(io.BytesIO(clean))
    assert got.tobytes() == img.tobytes() and not got.info and not got.getexif()
    with pytest.raises(ValueError):
        filetype.strip_png(b"\xff\xd8\xff jpeg")


def test_type_comes_from_the_bytes():
    assert [filetype.check(_photo(f), "strip") for f in ("JPEG", "PNG", "WEBP")] == ["jpeg", "png", "webp"]
    assert filetype.check(b"%PDF-1.7 ...", "pdf_invoice") == "pdf"


@pytest.mark.parametrize("data, input_type, says", [
    (b"<svg onload=alert(1)>", "strip", "isn't a photo"),
    (b"MZ\x90\x00", "bill", "isn't a photo"),
    (b"GIF89a....", "bill", "isn't a photo"),
    (b"\x00\x00\x00\x18ftypheic....", "strip", "HEIC"),
    (b"%PDF-1.7 ...", "bill", "is a PDF"),
    (b"\xff\xd8\xff", "pdf_invoice", "not a PDF"),
    (b"\xff\xd8\xff then nothing", "strip", "damaged"),
])
def test_wrong_files_are_refused_with_a_reason(data, input_type, says):
    with pytest.raises(filetype.WrongFile, match=says):
        filetype.check(data, input_type)


def test_huge_pictures_are_refused_before_they_are_decoded():
    ihdr = struct.pack(">IIBBBBB", 60000, 60000, 8, 0, 0, 0, 0)
    import zlib
    bomb = filetype.PNG_MAGIC + struct.pack(">I", 13) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr)) \
        + struct.pack(">I", 0) + b"IDAT" + struct.pack(">I", zlib.crc32(b"IDAT"))
    with pytest.raises(filetype.WrongFile, match="too large|damaged"):
        filetype.check(bomb, "strip")
