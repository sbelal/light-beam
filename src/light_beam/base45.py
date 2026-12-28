"""RFC 9285 Base45 encoding/decoding for QR Alphanumeric mode.

Every Base45 character belongs to the QR Code Alphanumeric character set
(0-9, A-Z, space, $%*+-./:), achieving ~97% of raw binary QR capacity while
avoiding ECI, UTF-8, and null-byte issues across camera decoders.
"""

from __future__ import annotations

BASE45_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"
_DECODE_MAP = {ch: idx for idx, ch in enumerate(BASE45_ALPHABET)}


class Base45Error(ValueError):
    """Raised when input is not valid Base45."""


def b45encode(data: bytes) -> str:
    """Encode arbitrary bytes into an RFC 9285 Base45 string."""
    out: list[str] = []
    n = len(data)
    i = 0
    while i + 1 < n:
        val = (data[i] << 8) | data[i + 1]
        c = val % 45
        val //= 45
        d = val % 45
        e = val // 45
        out.append(BASE45_ALPHABET[c])
        out.append(BASE45_ALPHABET[d])
        out.append(BASE45_ALPHABET[e])
        i += 2
    if i < n:
        val = data[i]
        c = val % 45
        d = val // 45
        out.append(BASE45_ALPHABET[c])
        out.append(BASE45_ALPHABET[d])
    return "".join(out)


def b45decode(text: str) -> bytes:
    """Decode an RFC 9285 Base45 string back into raw bytes."""
    n = len(text)
    if n % 3 == 1:
        raise Base45Error(f"Invalid Base45 length: {n}")

    try:
        vals = [_DECODE_MAP[ch] for ch in text]
    except KeyError as exc:
        raise Base45Error(f"Invalid Base45 character: {exc.args[0]!r}") from exc

    out = bytearray()
    i = 0
    while i + 2 < n:
        v = vals[i] + vals[i + 1] * 45 + vals[i + 2] * 2025
        if v > 0xFFFF:
            raise Base45Error(f"Base45 triplet overflows uint16: {v}")
        out.append(v >> 8)
        out.append(v & 0xFF)
        i += 3
    if i < n:
        v = vals[i] + vals[i + 1] * 45
        if v > 0xFF:
            raise Base45Error(f"Base45 pair overflows uint8: {v}")
        out.append(v)
    return bytes(out)


def max_bytes_for_chars(char_capacity: int) -> int:
    """Maximum raw bytes that fit in `char_capacity` Base45 characters."""
    full_pairs = (char_capacity // 3) * 2
    rem = char_capacity % 3
    return full_pairs + (1 if rem == 2 else 0)
