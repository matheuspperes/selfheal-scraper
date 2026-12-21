"""Snapshot transport: HTML <-> gzip + base64, with hard size limits.

A snapshot is the page HTML sent by the client itself (``render_mode="snapshot"``). The wire format is
``base64(gzip(utf-8 html))``. Decoding is defensive because the input is untrusted:

* strict base64 (no whitespace, no foreign characters, correct padding);
* exactly ONE gzip member, and the stream must be complete (no truncation, no trailing bytes);
* the decompressed size is bounded WHILE inflating, so a decompression bomb is never fully materialized;
* the result must be valid UTF-8.

Errors never carry any part of the HTML (or of the payload): only the reason and the limits.
"""

import base64
import binascii
import gzip
import zlib
from typing import Final

MAX_COMPRESSED_BYTES: Final = 128 * 1024
MAX_DECOMPRESSED_BYTES: Final = 3 * 1024 * 1024
# Longest base64 text (with padding) that can encode MAX_COMPRESSED_BYTES.
MAX_ENCODED_CHARS: Final = (MAX_COMPRESSED_BYTES + 2) // 3 * 4
_GZIP_WBITS: Final = 16 + zlib.MAX_WBITS  # gzip container only (rejects raw zlib/deflate streams)


class SnapshotError(ValueError):
    """Base of all snapshot decoding errors."""


class SnapshotTooLargeError(SnapshotError):
    """The compressed or the decompressed snapshot exceeds its limit."""


class SnapshotFormatError(SnapshotError):
    """The snapshot is not base64(gzip(UTF-8 text))."""


def compress_html(html: str) -> bytes:
    """gzip of the UTF-8 HTML (deterministic: no timestamp, no file name)."""
    return gzip.compress(html.encode("utf-8"), mtime=0)


def encode_snapshot(html: str) -> str:
    """Wire format of a snapshot: base64(gzip(html)). Raises :class:`SnapshotTooLargeError` over the limits."""
    raw = html.encode("utf-8")
    if len(raw) > MAX_DECOMPRESSED_BYTES:
        raise SnapshotTooLargeError(f"snapshot exceeds {MAX_DECOMPRESSED_BYTES} bytes once decompressed")
    compressed = compress_html(html)
    if len(compressed) > MAX_COMPRESSED_BYTES:
        raise SnapshotTooLargeError(f"snapshot exceeds {MAX_COMPRESSED_BYTES} bytes once compressed")
    return base64.b64encode(compressed).decode("ascii")


def decode_base64(encoded: str) -> bytes:
    """Strict base64 -> the compressed bytes (<= MAX_COMPRESSED_BYTES)."""
    if len(encoded) > MAX_ENCODED_CHARS:
        raise SnapshotTooLargeError(f"snapshot exceeds {MAX_COMPRESSED_BYTES} bytes once compressed")
    try:
        compressed = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise SnapshotFormatError("snapshot is not valid base64") from None
    if not compressed:
        raise SnapshotFormatError("snapshot is empty")
    if len(compressed) > MAX_COMPRESSED_BYTES:
        raise SnapshotTooLargeError(f"snapshot exceeds {MAX_COMPRESSED_BYTES} bytes once compressed")
    return compressed


def decompress_html(compressed: bytes) -> str:
    """gzip bytes -> HTML. Never inflates past MAX_DECOMPRESSED_BYTES; one gzip member only."""
    if len(compressed) > MAX_COMPRESSED_BYTES:
        raise SnapshotTooLargeError(f"snapshot exceeds {MAX_COMPRESSED_BYTES} bytes once compressed")
    inflater = zlib.decompressobj(_GZIP_WBITS)
    try:
        raw = inflater.decompress(compressed, MAX_DECOMPRESSED_BYTES + 1)
    except zlib.error:
        raise SnapshotFormatError("snapshot is not a valid gzip stream") from None
    if len(raw) > MAX_DECOMPRESSED_BYTES:
        raise SnapshotTooLargeError(f"snapshot exceeds {MAX_DECOMPRESSED_BYTES} bytes once decompressed")
    if not inflater.eof:
        raise SnapshotFormatError("snapshot gzip stream is truncated")
    if inflater.unused_data:
        raise SnapshotFormatError("snapshot must be a single gzip member without trailing data")
    try:
        html = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise SnapshotFormatError("snapshot is not valid UTF-8") from None
    if not html.strip():
        raise SnapshotFormatError("snapshot is empty")
    return html


def decode_snapshot(encoded: str) -> str:
    """base64(gzip(html)) -> HTML."""
    return decompress_html(decode_base64(encoded))
