"""Local, explainable checks for receipt-image editing indicators."""

import struct


_EDITORS = (
    b"adobe photoshop",
    b"photoshop",
    b"gimp",
    b"photopea",
    b"paint.net",
    b"affinity photo",
    b"pixlr",
    b"picsart",
    b"snapseed",
    b"canva",
)


def _contains_editor(metadata: list[bytes]) -> bool:
    return any(
        editor in segment.lower()
        for segment in metadata
        for editor in _EDITORS
    )


def _analyze_jpeg(data: bytes) -> tuple[list[bytes], bool] | None:
    if not data.startswith(b"\xff\xd8\xff"):
        return None

    metadata: list[bytes] = []
    offset = 2
    while offset < len(data):
        if data[offset] != 0xFF:
            return None
        while offset < len(data) and data[offset] == 0xFF:
            offset += 1
        if offset >= len(data):
            return None

        marker = data[offset]
        offset += 1
        if marker == 0xD9:
            return None
        if marker == 0xDA:
            end_marker = data.rfind(b"\xff\xd9")
            return (metadata, end_marker + 2 < len(data)) if end_marker >= 0 else None
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if offset + 2 > len(data):
            return None
        segment_length = struct.unpack_from(">H", data, offset)[0]
        if segment_length < 2 or offset + segment_length > len(data):
            return None
        segment = data[offset + 2 : offset + segment_length]
        if marker in {0xE1, 0xED, 0xFE}:
            metadata.append(segment)
        offset += segment_length
    return None


def _analyze_png(data: bytes) -> tuple[list[bytes], bool] | None:
    signature = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(signature):
        return None

    metadata: list[bytes] = []
    offset = len(signature)
    while offset + 12 <= len(data):
        chunk_length = struct.unpack_from(">I", data, offset)[0]
        chunk_type = data[offset + 4 : offset + 8]
        chunk_end = offset + 12 + chunk_length
        if chunk_end > len(data):
            return None
        if chunk_type in {b"tEXt", b"zTXt", b"iTXt", b"eXIf"}:
            metadata.append(data[offset + 8 : chunk_end - 4])
        offset = chunk_end
        if chunk_type == b"IEND":
            return metadata, offset < len(data)
    return None


def _analyze_webp(data: bytes) -> tuple[list[bytes], bool] | None:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None

    riff_end = struct.unpack_from("<I", data, 4)[0] + 8
    if riff_end < 12 or riff_end > len(data):
        return None
    metadata: list[bytes] = []
    offset = 12
    while offset + 8 <= riff_end:
        chunk_type = data[offset : offset + 4]
        chunk_length = struct.unpack_from("<I", data, offset + 4)[0]
        chunk_end = offset + 8 + chunk_length
        padded_end = chunk_end + (chunk_length & 1)
        if padded_end > riff_end:
            return None
        if chunk_type in {b"EXIF", b"XMP "}:
            metadata.append(data[offset + 8 : chunk_end])
        offset = padded_end
    if offset != riff_end:
        return None
    return metadata, riff_end < len(data)


def analyze_receipt_image(data: bytes) -> dict[str, object]:
    """Return possible edit indicators without treating them as proof of fraud."""
    parsed = _analyze_jpeg(data) or _analyze_png(data) or _analyze_webp(data)
    if parsed is None:
        return {
            "status": "analysis_unavailable",
            "signals": [],
            "note": "The image structure could not be inspected.",
        }

    metadata, has_trailing_data = parsed
    signals: list[str] = []
    if _contains_editor(metadata):
        signals.append("editing_software_metadata")
    if has_trailing_data:
        signals.append("data_after_image_end")
    return {
        "status": "review_recommended" if signals else "no_obvious_signals",
        "signals": signals,
        "note": (
            "These file-level indicators are not proof of manipulation. "
            "No indicators found does not prove the receipt is genuine."
        ),
    }
