"""Tells from the first bytes of a file or response whether it is media, and of which kind."""

import re
from pathlib import Path

# How much of a finished file is read to tell a media file from a text response.
MEDIA_SNIFF_BYTES = 4096
# Control bytes allowed in text: tab, newline, vertical tab, form feed, carriage return.
_TEXT_CONTROL_BYTES = frozenset(b"\t\n\x0b\x0c\r")


# How an HTML or XML page in a legacy (non-UTF-8) encoding still starts.
_MARKUP_STARTS = (b"<!doctype", b"<html", b"<head", b"<?xml")


def text_payload(head: bytes) -> str | None:
    """`head`, the start of a file or response, as text, or None if it is binary (media).

    Every audio and video container starts with binary headers within its first bytes, while
    the error pages and messages servers send instead of a stream ("File not found", HTML,
    JSON) are plain text. Empty data counts as text and returns "".
    """
    head = head[:MEDIA_SNIFF_BYTES]
    if any(b < 0x20 and b not in _TEXT_CONTROL_BYTES for b in head):
        return None
    try:
        return head.decode("utf-8")
    except UnicodeDecodeError as err:
        # A multi-byte character cut off by the read limit still counts as text.
        if err.start >= len(head) - 3:
            return head[:err.start].decode("utf-8")
    if head.lstrip().lower().startswith(_MARKUP_STARTS):
        return head.decode("latin-1")
    return None


def read_text_payload(path: str | Path) -> str | None:
    """The start of a file that holds text rather than media, or None (see text_payload)."""
    with Path(path).open("rb") as f:
        return text_payload(f.read(MEDIA_SNIFF_BYTES))


# ISO media files name their brand right after "ftyp". Still images (HEIC, AVIF) use the same container.
_ISO_BRAND_EXTS = {b"qt  ": "mov", b"M4A ": "m4a", b"M4B ": "m4a"}
_ISO_IMAGE_BRANDS = frozenset({b"avif", b"avis", b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"})
_CONTAINER_STARTS = (
    (re.compile(rb"\x47[\s\S]{187}\x47[\s\S]{187}\x47"), "ts"),
    # Blu-ray style: each packet follows a 4-byte timestamp.
    (re.compile(rb"[\s\S]{4}\x47[\s\S]{191}\x47[\s\S]{191}\x47"), "m2ts"),
    (re.compile(rb"\x1a\x45\xdf\xa3[\s\S]{0,64}?\x42\x82[\s\S]{1,8}?webm"), "webm"),
    (re.compile(rb"\x1a\x45\xdf\xa3[\s\S]{0,64}?\x42\x82[\s\S]{1,8}?matroska"), "mkv"),
    (re.compile(rb"RIFF[\s\S]{4}AVI "), "avi"),
    (re.compile(rb"FLV\x01"), "flv"),
    (re.compile(rb"\x30\x26\xb2\x75\x8e\x66\xcf\x11"), "wmv"),
    (re.compile(rb"\x00\x00\x01\xba"), "mpg"),
)


def media_container_ext(head: bytes) -> str | None:
    """The usual extension for the media container `head`, the start of a file, belongs to, or None."""
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        return None if brand in _ISO_IMAGE_BRANDS else _ISO_BRAND_EXTS.get(brand, "mp4")
    return next((ext for start, ext in _CONTAINER_STARTS if start.match(head)), None)


def read_media_container_ext(path: str | Path) -> str | None:
    """The extension that fits a file's content (see media_container_ext)."""
    with Path(path).open("rb") as f:
        return media_container_ext(f.read(MEDIA_SNIFF_BYTES))


# How files that servers send in place of a video start. JPEG's fourth byte is listed, because
# the first three alone are too likely in encrypted data.
_FOREIGN_STARTS = (
    (re.compile(rb"GIF8[79]a"), "GIF image"),
    (re.compile(rb"\x89PNG\r\n\x1a\n"), "PNG image"),
    (re.compile(rb"\xff\xd8\xff[\xdb\xe0-\xef\xfe]"), "JPEG image"),
    (re.compile(rb"RIFF[\s\S]{4}WEBP"), "WebP image"),
    (re.compile(rb"\x1f\x8b\x08[\x00-\x1f]"), "compressed file"),
)
_FOREIGN_START_BYTES = 12
# Three MPEG-TS packets in a row, or the box that starts an MP4 fragment or file.
_HIDDEN_MEDIA = re.compile(rb"\x47[\s\S]{187}\x47[\s\S]{187}\x47|ftyp|styp|moof")
_HIDDEN_MEDIA_BYTES = 2 * 188 + 1
_SCAN_CHUNK_BYTES = 256 * 1024


def _foreign_kind(head: bytes) -> str | None:
    return next((name for start, name in _FOREIGN_STARTS if start.match(head)), None)


def foreign_payload(data: bytes) -> str | None:
    """What `data` is ("GIF image") if it is a known kind of file other than media, else None.

    Some hosts put a small image in front of real video segments; those count as media.
    """
    kind = _foreign_kind(data)
    return None if kind is None or _HIDDEN_MEDIA.search(data) else kind


def read_foreign_payload(path: str | Path) -> str | None:
    """What a file is if it is not media (see foreign_payload). Holds only a part of it in memory."""
    with Path(path).open("rb") as f:
        window = f.read(_FOREIGN_START_BYTES)
        kind = _foreign_kind(window)
        if kind is None:
            return None
        while chunk := f.read(_SCAN_CHUNK_BYTES):
            # Keep enough of the last chunk to find a match that spans both.
            window = window[-(_HIDDEN_MEDIA_BYTES - 1):] + chunk
            if _HIDDEN_MEDIA.search(window):
                return None
    return kind
