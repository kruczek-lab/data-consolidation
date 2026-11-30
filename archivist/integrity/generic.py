"""Which checker a file gets, and the cheap checks every file gets.

Documents and other files can't be "decoded" in general, but some damage is easy to
spot from the start and end of the file, which the hashing read already has: empty
files, files that are all zeros (what's often left after a failed copy), PDFs without
their end marker, and ZIP-based files (Word, Excel, PowerPoint, OpenDocument, EPUB)
without the directory that's stored at their very end.
"""

from __future__ import annotations

from archivist.integrity.grades import BASIC, CORRUPT, HEALTHY, STRUCTURE, SUSPECT, UNCHECKED, Result

ZIP_EXTS = {"zip", "docx", "docm", "xlsx", "xlsm", "pptx", "pptm", "odt", "ods", "odp", "odg", "epub", "jar", "cbz",
            "apk", "xpi", "kmz", "3mf", "vsdx", "ipa"}
BITMAP_EXTS = {"png", "gif", "bmp", "webp", "tif", "tiff", "heic", "heif", "hif", "psd", "ico", "tga", "pcx", "jp2"}

# Families whose checks need the whole file's bytes (decoders).
DECODED_FAMILIES = {"jpeg", "image", "raw", "video", "audio"}


def family_for(kind: str, ext: str) -> str:
    if ext in ("jpg", "jpeg", "jpe", "jfif"):
        return "jpeg"
    if kind == "raw":
        return "raw"
    if ext in BITMAP_EXTS:
        return "image"
    if kind == "video":
        return "video"
    if kind == "audio" and ext not in ("mid", "midi"):
        return "audio"
    if ext == "pdf":
        return "pdf"
    if ext in ZIP_EXTS:
        return "zip"
    return "generic"


def check_basic(family: str, size: int, head: bytes, tail: bytes, all_zero: bool | None) -> Result:
    """``head`` and ``tail`` are as in :func:`archivist.util.partial_hash`: the tail is what
    follows the head, so for a small file it's short or empty. ``all_zero`` is None when
    only the start and end were read (not the whole file)."""
    r = Result(family, level=BASIC)
    if len(head) + len(tail) >= size:
        tail = (head + tail)[-(65536 + 22):]      # the whole file: its end is in the head
    if size == 0:
        return r.add("EMPTY", "Empty file (0 bytes).", UNCHECKED)
    zeros = all_zero if all_zero is not None else (not head.strip(b"\x00") and not tail.strip(b"\x00"))
    if zeros:
        where = "Contains only zero bytes" if all_zero else "The start and end are all zero bytes"
        grade = CORRUPT if family in DECODED_FAMILIES else SUSPECT
        return r.add("ZEROS", f"{where}: usually what's left after a failed copy.", grade)
    if family == "pdf":
        r.level = STRUCTURE
        if not head.startswith(b"%PDF"):
            r.add("NOT_PDF", "Doesn't start like a PDF: it may be damaged or misnamed.", SUSPECT)
        if b"%%EOF" not in tail[-4096:]:
            r.add("PDF_CUT", "Seems to be cut off: the end-of-file marker is missing. Earlier pages may still open.", SUSPECT)
    elif family == "zip":
        r.level = STRUCTURE
        if not head.startswith(b"PK"):
            r.add("NOT_ZIP", "Doesn't start like this kind of file: it may be damaged or misnamed.", CORRUPT)
        elif b"PK\x05\x06" not in tail[-(65536 + 22):]:
            r.add("ZIP_CUT", "Cut off: the directory stored at the end of the file is missing, so it won't open.", CORRUPT)
    if r.grade == HEALTHY and not r.reasons:
        r.note("OK", "Basic checks passed." if r.level == BASIC else "The file's structure looks complete.")
    return r
