"""Reading request bodies safely. Standard library only.

Used by both request handlers (httpbase for apps on your own computer, secure for sites on the
internet). The rules:

- Content-Length must be a whole number from 0 up to the limit (a negative or garbled one is a 400,
  a too-large one a 413). Chunked bodies are refused (411): browsers and Cloudflare send a length.
- A gzip body is inflated a piece at a time and stops at the limit, so a small request can't make
  the server build gigabytes in memory. Other encodings are refused (415).
"""
from __future__ import annotations

import zlib

from .errors import ValidationError

CHUNK = 1 << 16


class BodyError(ValidationError):
    """A body we won't read; `status` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def content_length(headers) -> int:
    """The declared body size: 0 when there is none. Raises BodyError for a bad value."""
    raw = (headers.get("Content-Length") or "").strip()
    if not raw:
        if (headers.get("Transfer-Encoding") or "").lower().strip() not in ("", "identity"):
            raise BodyError("send the request with a Content-Length", 411)
        return 0
    if not raw.isdigit():
        raise BodyError("bad Content-Length")
    return int(raw)


def declared_length(headers) -> int:
    """Like content_length, but 0 instead of an error (for clean-up code)."""
    try:
        return content_length(headers)
    except BodyError:
        return 0


def inflate(raw: bytes, limit: int) -> bytes:
    """Gzip (or zlib) data inflated to at most `limit` bytes; BodyError if it would be more or is broken."""
    d = zlib.decompressobj(wbits=47)  # 32 + 15: gzip or zlib header, detected automatically
    try:
        out = d.decompress(raw, limit + 1)
    except zlib.error:
        raise BodyError("the request body is not valid gzip") from None
    if len(out) > limit or d.unconsumed_tail:
        raise BodyError("request too large", 413)
    if not d.eof:
        raise BodyError("the request body is cut short")
    return out


def read_body(rfile, headers, limit: int, allow_gzip: bool = True, inflated_limit: int | None = None) -> bytes:
    """Read the request body: at most `limit` bytes as sent, and at most `inflated_limit` (default `limit`)
    after inflating a gzip body."""
    n = content_length(headers)
    if n > limit:
        raise BodyError("request too large", 413)
    enc = (headers.get("Content-Encoding") or "").lower().strip()
    if enc not in ("", "identity", "gzip") or (enc == "gzip" and not allow_gzip):
        raise BodyError(f"unsupported Content-Encoding {enc!r}", 415)
    parts, got = [], 0
    while got < n:
        chunk = rfile.read(min(CHUNK, n - got))
        if not chunk:
            raise BodyError("the request body is cut short")
        parts.append(chunk)
        got += len(chunk)
    raw = b"".join(parts)
    if enc == "gzip" and raw:
        raw = inflate(raw, inflated_limit or limit)
    return raw
