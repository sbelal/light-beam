"""Reed-Solomon erasure coding across tile shards in a single frame.

Allows a frame with K data tiles and P parity tiles to recover seamlessly even
when up to P entire QR tiles are obscured by screen glare, reflections, motion
blur, or cropping in a camera photo.
"""

from __future__ import annotations

from reedsolo import RSCodec, ReedSolomonError


class ErasureDecodeError(ValueError):
    """Raised when shards cannot be reconstructed via Reed-Solomon erasure coding."""


def encode_shards(data_shards: list[bytes], parity_count: int) -> list[bytes]:
    """Generate K data shards + P Reed-Solomon parity shards.

    All input shards must have identical byte length.
    Returns a list of length K + P where indices [0..K-1] are the original
    data shards and [K..K+P-1] are parity shards.
    """
    if not data_shards:
        raise ValueError("data_shards must not be empty")
    if parity_count < 0:
        raise ValueError("parity_count must be >= 0")

    shard_len = len(data_shards[0])
    if any(len(s) != shard_len for s in data_shards):
        raise ValueError("All data shards must have equal length")

    if parity_count == 0:
        return list(data_shards)

    k = len(data_shards)
    if k + parity_count > 255:
        raise ValueError("Total shards (K + P) cannot exceed 255 for GF(256)")

    rsc = RSCodec(parity_count)
    parity_bufs = [bytearray(shard_len) for _ in range(parity_count)]

    col = bytearray(k)
    for pos in range(shard_len):
        for idx in range(k):
            col[idx] = data_shards[idx][pos]
        encoded = rsc.encode(col)
        for p_idx in range(parity_count):
            parity_bufs[p_idx][pos] = encoded[k + p_idx]

    return list(data_shards) + [bytes(b) for b in parity_bufs]


def decode_shards(
    present_shards: dict[int, bytes],
    data_count: int,
    parity_count: int,
    shard_len: int,
) -> list[bytes]:
    """Recover all K data shards from any >= K valid shards out of K + P.

    `present_shards` maps tile index (0 .. K+P-1) -> exact shard bytes.
    """
    total = data_count + parity_count
    if len(present_shards) < data_count:
        raise ErasureDecodeError(
            f"Need at least {data_count} shards, only have {len(present_shards)}"
        )

    # Fast path: all K data shards are already present.
    if all(i in present_shards for i in range(data_count)):
        out = [present_shards[i] for i in range(data_count)]
        if any(len(s) != shard_len for s in out):
            raise ErasureDecodeError("Shard length mismatch")
        return out

    if parity_count == 0:
        raise ErasureDecodeError("Missing data shards and no parity shards available")

    for idx, shard in present_shards.items():
        if not (0 <= idx < total):
            raise ErasureDecodeError(f"Shard index {idx} out of range [0, {total})")
        if len(shard) != shard_len:
            raise ErasureDecodeError(
                f"Shard {idx} has length {len(shard)}, expected {shard_len}"
            )

    erase_pos = [idx for idx in range(total) if idx not in present_shards]
    if len(erase_pos) > parity_count:
        raise ErasureDecodeError(
            f"Too many erasures ({len(erase_pos)}) for {parity_count} parity shards"
        )

    rsc = RSCodec(parity_count)
    recovered = [bytearray(shard_len) for _ in range(data_count)]
    col = bytearray(total)

    try:
        for pos in range(shard_len):
            for idx in range(total):
                col[idx] = present_shards[idx][pos] if idx in present_shards else 0
            decoded_msg, _, _ = rsc.decode(col, erase_pos=erase_pos)
            for idx in range(data_count):
                recovered[idx][pos] = decoded_msg[idx]
    except ReedSolomonError as exc:
        raise ErasureDecodeError(f"Reed-Solomon erasure decoding failed: {exc}") from exc

    return [bytes(b) for b in recovered]
