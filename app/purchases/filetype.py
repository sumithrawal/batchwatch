"""What an upload really is, from its first bytes, and stored pages without metadata.

The file name and the Content-Type header come from the sender and are never trusted.
"""
from __future__ import annotations

import io
import struct
import warnings

from PIL import Image, ImageOps

MAX_SIDE = 4096                # a stored photo keeps the detail needed to read a batch, not more
MAX_PIXELS = 64_000_000        # a 50 MP phone photo fits; a "decompression bomb" does not
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
# The chunks a PNG needs to be drawn. Everything else (eXIf, tEXt, iTXt, zTXt, tIME, ...) can say where or when.
_KEEP = {b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"}


class WrongFile(ValueError):
    """The bytes are not a file type BatchWatch reads. The message is shown to the person."""


def sniff(data: bytes) -> str | None:
    """jpeg | png | webp | heic | pdf, or None."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(PNG_MAGIC):
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"hevc", b"mif1", b"msf1"):
        return "heic"
    return None


def check(data: bytes, input_type: str) -> str:
    """The real type, or WrongFile. Opens the image header only with the decoder its magic bytes name."""
    kind = sniff(data)
    if kind == "heic":
        raise WrongFile("This is a HEIC photo, which BatchWatch can't read. Send it as a JPEG: on an iPhone, set "
                        "Settings > Camera > Formats to Most Compatible, then take it again.")
    if kind is None:
        raise WrongFile("This file isn't a photo or a PDF. Choose a JPEG, PNG or WebP photo, or a PDF invoice.")
    if (kind == "pdf") != (input_type == "pdf_invoice"):
        raise WrongFile("This file is a PDF. Choose PDF invoice, or pick a photo." if kind == "pdf"
                        else "This file is a photo, not a PDF. Choose bill, strip or carton.")
    if kind != "pdf":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                w, h = Image.open(io.BytesIO(data), formats=[kind.upper()]).size
        except Exception as e:  # noqa: BLE001 - a broken header can raise almost anything
            raise WrongFile("This photo is damaged and can't be opened. Take it again.") from e
        if w * h > MAX_PIXELS:
            raise WrongFile("This photo is too large (over 64 megapixels). Take it at a lower resolution.")
    return kind


def plain_photo(data: bytes) -> bytes:
    """The photo as the person took it, in colour, as a new JPEG with no metadata: no EXIF, GPS, comment or profile."""
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    img.info = {}                                   # Pillow copies a JPEG comment from here into the new file
    out = io.BytesIO()
    img.save(out, "JPEG", quality=88, optimize=True)
    return out.getvalue()


def strip_png(data: bytes) -> bytes:
    """The same picture without any metadata chunk. Called on every page just before it is stored."""
    if not data.startswith(PNG_MAGIC):
        raise ValueError("stored pages must be PNG")
    out, pos = [PNG_MAGIC], len(PNG_MAGIC)
    while pos < len(data):
        size = struct.unpack(">I", data[pos:pos + 4])[0]
        if data[pos + 4:pos + 8] in _KEEP:
            out.append(data[pos:pos + 12 + size])
        pos += 12 + size
    return b"".join(out)
