"""Magic-byte checks for uploads: the file content must match the declared kind.

Extension and Content-Type come from the client and are trivially spoofed; the stored file
is later handed to ffmpeg / PDF / image parsers, so only real media of the expected family
is accepted.
"""

from __future__ import annotations

SNIFF_BYTES = 4096

_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1", b"avif"}


def _ftyp_brand(head: bytes) -> bytes | None:
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return head[8:12]
    return None


def is_pdf(head: bytes) -> bool:
    return b"%PDF" in head[:1024]


def is_image(head: bytes) -> bool:
    if head.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM", b"II*\x00", b"MM\x00*")):
        return True
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    return _ftyp_brand(head) in _HEIF_BRANDS


def is_audio_video(head: bytes) -> bool:
    brand = _ftyp_brand(head)
    if brand is not None:
        return brand not in _HEIF_BRANDS
    if len(head) >= 8 and head[4:8] in {b"moov", b"mdat", b"wide", b"free", b"skip"}:
        return True
    if head.startswith(
        (
            b"\x1a\x45\xdf\xa3",  # Matroska / WebM
            b"OggS",
            b"ID3",
            b"fLaC",
            b"#!AMR",
            b"caff",
            b"\x30\x26\xb2\x75\x8e\x66\xcf\x11",  # ASF / WMA / WMV
            b"\x00\x00\x01\xba",  # MPEG-PS
            b"\x00\x00\x01\xb3",  # MPEG video
            b"FLV",
        )
    ):
        return True
    if head[:4] == b"RIFF" and head[8:12] in {b"WAVE", b"AVI "}:
        return True
    if head[:4] == b"FORM" and head[8:12] in {b"AIFF", b"AIFC"}:
        return True
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return True  # MPEG audio frame / AAC ADTS
    return len(head) >= 189 and head[0] == 0x47 and head[188] == 0x47  # MPEG-TS


def looks_like_text(head: bytes) -> bool:
    if not head or b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as exc:
        # a multi-byte character cut at the sniff boundary is fine
        return exc.start >= len(head) - 3
    return True


def content_matches_kind(kind: str, head: bytes) -> bool:
    """True when `head` (first bytes of the upload) is plausible for `kind`."""
    if kind == "pdf":
        return is_pdf(head)
    if kind == "image":
        return is_image(head)
    if kind in {"voice", "video"}:
        return is_audio_video(head)
    # explicit kinds such as instagram / tiktok / note: any supported family
    return is_pdf(head) or is_image(head) or is_audio_video(head) or looks_like_text(head)
