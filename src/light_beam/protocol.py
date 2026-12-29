"""Binary wire protocol for light-beam frames and QR tiles.

Hierarchy:
  1. Original file bytes -> optionally zlib-compressed into a payload stream.
  2. Stream is sliced into N frames (series 0 .. N-1). Every frame independently
     carries full file metadata (filename, relative path, size, SHA-256,
     series index / total frames, compression flag, byte offset).
  3. Each frame block is split into K equal-length data shards and augmented
     with P Reed-Solomon parity shards (total K + P tiles per 1080p image).
  4. Each tile is wrapped in a 20-byte header with CRC-32 and encoded with
     Base45 into a QR Alphanumeric symbol.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import struct
import zlib
from dataclasses import dataclass
from pathlib import PurePosixPath

from .erasure import decode_shards, encode_shards

TILE_MAGIC = b"LB"
FRAME_MAGIC_V1 = b"LBF1"
FRAME_MAGIC_V2 = b"LBF2"
FRAME_MAGIC = FRAME_MAGIC_V2
PROTOCOL_VERSION = 1

COMPRESSION_NONE = 0
COMPRESSION_ZLIB = 1

# Tile header:
#   magic (2s), version (B), transfer_id (I), frame_index (H), total_frames (H),
#   tile_index (B), data_tiles (B), parity_tiles (B), shard_len (H), crc32 (I)
TILE_HEADER_STRUCT = struct.Struct(">2sBIHHBBBH I")
TILE_HEADER_SIZE = TILE_HEADER_STRUCT.size  # 20 bytes

# Frame header v1 fixed prefix (legacy, supported for decoding):
#   magic (4s), file_size (Q), file_sha256 (32s), compression (B),
#   stream_size (I), chunk_offset (I), chunk_len (H),
#   name_len (H), path_len (H)
FRAME_HEADER_V1_STRUCT = struct.Struct(">4sQ32sBIIHHH")
FRAME_HEADER_V1_FIXED_SIZE = FRAME_HEADER_V1_STRUCT.size  # 59 bytes

# Frame header v2 fixed prefix (adds whole-set batch_id, batch_frame_index, batch_total_frames):
#   magic (4s), file_size (Q), file_sha256 (32s), compression (B),
#   stream_size (I), chunk_offset (I), chunk_len (H),
#   name_len (H), path_len (H),
#   batch_id (I), batch_frame_index (I), batch_total_frames (I)
FRAME_HEADER_STRUCT = struct.Struct(">4sQ32sBIIHHHIII")
FRAME_HEADER_FIXED_SIZE = FRAME_HEADER_STRUCT.size  # 71 bytes


class ProtocolError(ValueError):
    """Raised when a tile or frame packet fails validation."""


@dataclass(frozen=True)
class TilePacket:
    """Decoded contents of a single QR code tile."""

    version: int
    transfer_id: int
    frame_index: int
    total_frames: int
    tile_index: int
    data_tiles: int
    parity_tiles: int
    shard_len: int
    shard: bytes

    @property
    def total_tiles(self) -> int:
        return self.data_tiles + self.parity_tiles


@dataclass(frozen=True)
class FrameMetadata:
    """File, per-file series, and whole-set sequence metadata encoded in every frame."""

    transfer_id: int
    frame_index: int
    total_frames: int
    file_name: str
    file_path: str
    file_size: int
    file_sha256: bytes
    compression: int
    stream_size: int
    chunk_offset: int
    chunk_len: int
    batch_id: int = 0
    batch_frame_index: int = 0
    batch_total_frames: int = 1


@dataclass(frozen=True)
class PreparedFileFrames:
    """Pre-chunked file stream ready to be packed with whole-set sequence numbers."""

    file_name: str
    file_path: str
    file_size: int
    file_sha256: bytes
    compression: int
    stream_size: int
    transfer_id: int
    chunks: tuple[tuple[int, bytes], ...]

    @property
    def total_frames(self) -> int:
        return len(self.chunks)


@dataclass(frozen=True)
class FrameBlock:
    """Complete decoded frame containing metadata and its slice of the file stream."""

    metadata: FrameMetadata
    chunk_data: bytes


def normalize_encoded_path(raw_path: str) -> str:
    """Normalize a file path to clean POSIX forward-slash notation for encoding."""
    cleaned = raw_path.replace("\\", "/").strip()
    # Strip Windows drive letters like C:/
    if len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha():
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    normalized = posixpath.normpath(cleaned)
    if normalized in ("", "."):
        return ""
    parts = [p for p in normalized.split("/") if p not in ("", ".", "..")]
    return "/".join(parts)


def sanitize_output_relpath(file_path: str, file_name: str) -> PurePosixPath:
    """Sanitize decoded path/name to guarantee safe writes strictly inside output_dir."""
    norm_path = normalize_encoded_path(file_path)
    safe_name = os.path.basename(file_name.replace("\\", "/")).strip()
    if safe_name in ("", ".", ".."):
        safe_name = "recovered_file"

    if norm_path:
        candidate = PurePosixPath(norm_path)
        if candidate.name in ("", ".", ".."):
            return PurePosixPath(safe_name)
        return candidate
    return PurePosixPath(safe_name)


def pack_tile(packet: TilePacket) -> bytes:
    """Serialize a TilePacket with CRC-32 checksum."""
    if len(packet.shard) != packet.shard_len:
        raise ProtocolError(
            f"Shard length {len(packet.shard)} != declared {packet.shard_len}"
        )
    prefix = struct.pack(
        ">2sBIHHBBBH",
        TILE_MAGIC,
        packet.version,
        packet.transfer_id,
        packet.frame_index,
        packet.total_frames,
        packet.tile_index,
        packet.data_tiles,
        packet.parity_tiles,
        packet.shard_len,
    )
    crc = zlib.crc32(prefix)
    crc = zlib.crc32(packet.shard, crc) & 0xFFFFFFFF
    return prefix + struct.pack(">I", crc) + packet.shard


def unpack_tile(raw: bytes) -> TilePacket:
    """Deserialize and CRC-verify a TilePacket."""
    if len(raw) < TILE_HEADER_SIZE:
        raise ProtocolError(f"Tile too short ({len(raw)} bytes)")

    (
        magic,
        version,
        transfer_id,
        frame_index,
        total_frames,
        tile_index,
        data_tiles,
        parity_tiles,
        shard_len,
        expected_crc,
    ) = TILE_HEADER_STRUCT.unpack_from(raw, 0)

    if magic != TILE_MAGIC:
        raise ProtocolError(f"Invalid tile magic: {magic!r}")
    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"Unsupported protocol version: {version}")
    if total_frames < 1 or frame_index >= total_frames:
        raise ProtocolError(f"Invalid frame index {frame_index}/{total_frames}")
    if data_tiles < 1 or tile_index >= data_tiles + parity_tiles:
        raise ProtocolError(
            f"Invalid tile index {tile_index} for K={data_tiles}, P={parity_tiles}"
        )

    shard = raw[TILE_HEADER_SIZE:]
    if len(shard) != shard_len:
        raise ProtocolError(
            f"Shard length mismatch: got {len(shard)}, header says {shard_len}"
        )

    computed_crc = zlib.crc32(raw[: TILE_HEADER_SIZE - 4])
    computed_crc = zlib.crc32(shard, computed_crc) & 0xFFFFFFFF
    if computed_crc != expected_crc:
        raise ProtocolError(
            f"Tile CRC mismatch: expected {expected_crc:#010x}, got {computed_crc:#010x}"
        )

    return TilePacket(
        version=version,
        transfer_id=transfer_id,
        frame_index=frame_index,
        total_frames=total_frames,
        tile_index=tile_index,
        data_tiles=data_tiles,
        parity_tiles=parity_tiles,
        shard_len=shard_len,
        shard=shard,
    )


def pack_frame_block(
    file_name: str,
    file_path: str,
    file_size: int,
    file_sha256: bytes,
    compression: int,
    stream_size: int,
    chunk_offset: int,
    chunk_data: bytes,
    *,
    batch_id: int = 0,
    batch_frame_index: int = 0,
    batch_total_frames: int = 1,
) -> bytes:
    """Serialize a frame's metadata header (LBF2) and payload chunk."""
    name_bytes = file_name.encode("utf-8")
    path_bytes = file_path.encode("utf-8")
    if len(file_sha256) != 32:
        raise ProtocolError("file_sha256 must be 32 bytes")
    if len(name_bytes) > 65535 or len(path_bytes) > 65535:
        raise ProtocolError("Filename or path exceeds maximum length")
    if batch_total_frames < 1 or not (0 <= batch_frame_index < batch_total_frames):
        raise ProtocolError(
            f"Invalid batch frame index {batch_frame_index}/{batch_total_frames}"
        )
    if not (0 <= batch_id <= 0xFFFFFFFF):
        raise ProtocolError(f"Invalid batch_id {batch_id}")
    if batch_total_frames > 0xFFFFFFFF:
        raise ProtocolError(f"batch_total_frames {batch_total_frames} exceeds uint32 maximum")
    header = FRAME_HEADER_STRUCT.pack(
        FRAME_MAGIC_V2,
        file_size,
        file_sha256,
        compression,
        stream_size,
        chunk_offset,
        len(chunk_data),
        len(name_bytes),
        len(path_bytes),
        batch_id,
        batch_frame_index,
        batch_total_frames,
    )
    return header + name_bytes + path_bytes + chunk_data


def unpack_frame_block(
    raw: bytes,
    transfer_id: int,
    frame_index: int,
    total_frames: int,
) -> FrameBlock:
    """Parse a reconstructed LBF2 (or legacy LBF1) frame block."""
    if len(raw) < 4:
        raise ProtocolError("Frame block shorter than header")

    magic = raw[:4]
    if magic == FRAME_MAGIC_V2:
        if len(raw) < FRAME_HEADER_FIXED_SIZE:
            raise ProtocolError("Frame block shorter than LBF2 header")
        (
            _magic,
            file_size,
            file_sha256,
            compression,
            stream_size,
            chunk_offset,
            chunk_len,
            name_len,
            path_len,
            batch_id,
            batch_frame_index,
            batch_total_frames,
        ) = FRAME_HEADER_STRUCT.unpack_from(raw, 0)
        if batch_total_frames < 1 or batch_frame_index >= batch_total_frames:
            raise ProtocolError(
                f"Invalid batch frame index {batch_frame_index}/{batch_total_frames}"
            )
        pos = FRAME_HEADER_FIXED_SIZE
    elif magic == FRAME_MAGIC_V1:
        if len(raw) < FRAME_HEADER_V1_FIXED_SIZE:
            raise ProtocolError("Frame block shorter than LBF1 header")
        (
            _magic,
            file_size,
            file_sha256,
            compression,
            stream_size,
            chunk_offset,
            chunk_len,
            name_len,
            path_len,
        ) = FRAME_HEADER_V1_STRUCT.unpack_from(raw, 0)
        batch_id = transfer_id
        batch_frame_index = frame_index
        batch_total_frames = total_frames
        pos = FRAME_HEADER_V1_FIXED_SIZE
    else:
        raise ProtocolError(f"Invalid frame magic: {magic!r}")

    if compression not in (COMPRESSION_NONE, COMPRESSION_ZLIB):
        raise ProtocolError(f"Unsupported compression mode: {compression}")

    needed = pos + name_len + path_len + chunk_len
    if len(raw) < needed:
        raise ProtocolError(f"Frame block truncated: have {len(raw)}, need {needed}")

    file_name = raw[pos : pos + name_len].decode("utf-8")
    pos += name_len
    file_path = raw[pos : pos + path_len].decode("utf-8")
    pos += path_len
    chunk_data = raw[pos : pos + chunk_len]

    meta = FrameMetadata(
        transfer_id=transfer_id,
        frame_index=frame_index,
        total_frames=total_frames,
        file_name=file_name,
        file_path=file_path,
        file_size=file_size,
        file_sha256=file_sha256,
        compression=compression,
        stream_size=stream_size,
        chunk_offset=chunk_offset,
        chunk_len=chunk_len,
        batch_id=batch_id,
        batch_frame_index=batch_frame_index,
        batch_total_frames=batch_total_frames,
    )
    return FrameBlock(metadata=meta, chunk_data=chunk_data)


def prepare_file_stream(raw_bytes: bytes, compress: bool = True) -> tuple[bytes, int, bytes]:
    """Compress raw file bytes when beneficial and compute SHA-256.

    Returns (stream_bytes, compression_flag, sha256_digest).
    """
    digest = hashlib.sha256(raw_bytes).digest()
    if compress and len(raw_bytes) > 0:
        compressed = zlib.compress(raw_bytes, level=9)
        if len(compressed) < len(raw_bytes):
            return compressed, COMPRESSION_ZLIB, digest
    return raw_bytes, COMPRESSION_NONE, digest


def prepare_file_frames(
    raw_bytes: bytes,
    file_name: str,
    file_path: str,
    data_tiles: int,
    max_tile_bytes: int,
    transfer_id: int | None = None,
    compress: bool = True,
) -> PreparedFileFrames:
    """Compress and slice a file into frames without yet assigning set sequence numbers."""
    stream_bytes, comp_flag, sha256 = prepare_file_stream(raw_bytes, compress=compress)
    clean_path = normalize_encoded_path(file_path)
    if not clean_path:
        clean_path = file_name

    name_bytes = file_name.encode("utf-8")
    path_bytes = clean_path.encode("utf-8")

    max_shard_len = max_tile_bytes - TILE_HEADER_SIZE
    if max_shard_len <= 0:
        raise ProtocolError("max_tile_bytes is too small for tile header")

    max_frame_block_bytes = max_shard_len * data_tiles
    frame_overhead = FRAME_HEADER_FIXED_SIZE + len(name_bytes) + len(path_bytes)
    max_chunk_per_frame = max_frame_block_bytes - frame_overhead
    if max_chunk_per_frame < 16:
        raise ProtocolError(
            f"Filename/path metadata ({frame_overhead} B) leaves too little room in "
            f"frame capacity ({max_frame_block_bytes} B); use a larger profile or shorter path"
        )

    if transfer_id is None:
        # Derive a deterministic-yet-unique-looking ID from content + path + entropy
        h = hashlib.sha256(sha256 + clean_path.encode("utf-8") + os.urandom(8)).digest()
        transfer_id = struct.unpack(">I", h[:4])[0]

    stream_size = len(stream_bytes)
    chunks: list[tuple[int, bytes]] = []
    if stream_size == 0:
        chunks.append((0, b""))
    else:
        offset = 0
        while offset < stream_size:
            chunk = stream_bytes[offset : offset + max_chunk_per_frame]
            chunks.append((offset, chunk))
            offset += len(chunk)

    total_frames = len(chunks)
    if total_frames > 65535:
        raise ProtocolError(f"File requires {total_frames} frames (maximum is 65535)")

    return PreparedFileFrames(
        file_name=file_name,
        file_path=clean_path,
        file_size=len(raw_bytes),
        file_sha256=sha256,
        compression=comp_flag,
        stream_size=stream_size,
        transfer_id=transfer_id,
        chunks=tuple(chunks),
    )


def pack_prepared_file_frames(
    prepared: PreparedFileFrames,
    data_tiles: int,
    parity_tiles: int,
    *,
    batch_id: int | None = None,
    batch_start_index: int = 0,
    batch_total_frames: int | None = None,
) -> list[list[TilePacket]]:
    """Pack a PreparedFileFrames into RS-protected QR tile packets with set sequence numbers."""
    effective_batch_id = prepared.transfer_id if batch_id is None else batch_id
    total_file_frames = prepared.total_frames
    effective_batch_total = (
        batch_start_index + total_file_frames
        if batch_total_frames is None
        else batch_total_frames
    )
    if effective_batch_total < batch_start_index + total_file_frames:
        raise ProtocolError(
            f"batch_total_frames ({effective_batch_total}) is smaller than "
            f"batch_start_index + total_file_frames ({batch_start_index + total_file_frames})"
        )

    all_frames: list[list[TilePacket]] = []
    for frame_idx, (offset, chunk) in enumerate(prepared.chunks):
        block = pack_frame_block(
            file_name=prepared.file_name,
            file_path=prepared.file_path,
            file_size=prepared.file_size,
            file_sha256=prepared.file_sha256,
            compression=prepared.compression,
            stream_size=prepared.stream_size,
            chunk_offset=offset,
            chunk_data=chunk,
            batch_id=effective_batch_id,
            batch_frame_index=batch_start_index + frame_idx,
            batch_total_frames=effective_batch_total,
        )
        # Pad block evenly across K data shards
        shard_len = max(1, (len(block) + data_tiles - 1) // data_tiles)
        padded = block.ljust(shard_len * data_tiles, b"\x00")
        data_shards = [
            padded[i * shard_len : (i + 1) * shard_len] for i in range(data_tiles)
        ]
        all_shards = encode_shards(data_shards, parity_tiles)
        tile_packets = [
            TilePacket(
                version=PROTOCOL_VERSION,
                transfer_id=prepared.transfer_id,
                frame_index=frame_idx,
                total_frames=total_file_frames,
                tile_index=tile_idx,
                data_tiles=data_tiles,
                parity_tiles=parity_tiles,
                shard_len=shard_len,
                shard=shard,
            )
            for tile_idx, shard in enumerate(all_shards)
        ]
        all_frames.append(tile_packets)

    return all_frames


def build_frame_packets(
    raw_bytes: bytes,
    file_name: str,
    file_path: str,
    data_tiles: int,
    parity_tiles: int,
    max_tile_bytes: int,
    transfer_id: int | None = None,
    compress: bool = True,
    *,
    batch_id: int | None = None,
    batch_start_index: int = 0,
    batch_total_frames: int | None = None,
) -> tuple[list[list[TilePacket]], int, bytes, int]:
    """Slice a file into frames and RS-protected QR tile packets.

    Returns (frames_tiles, transfer_id, file_sha256, compression_flag) where
    `frames_tiles[frame_idx]` is the list of K + P TilePackets for that frame.
    """
    prepared = prepare_file_frames(
        raw_bytes=raw_bytes,
        file_name=file_name,
        file_path=file_path,
        data_tiles=data_tiles,
        max_tile_bytes=max_tile_bytes,
        transfer_id=transfer_id,
        compress=compress,
    )
    all_frames = pack_prepared_file_frames(
        prepared=prepared,
        data_tiles=data_tiles,
        parity_tiles=parity_tiles,
        batch_id=batch_id,
        batch_start_index=batch_start_index,
        batch_total_frames=batch_total_frames,
    )
    return all_frames, prepared.transfer_id, prepared.file_sha256, prepared.compression


def reconstruct_frame_from_tiles(tiles: dict[int, TilePacket]) -> FrameBlock:
    """Reconstruct a FrameBlock from any >= K valid TilePackets of the same frame."""
    if not tiles:
        raise ProtocolError("No tiles supplied for frame reconstruction")

    sample = next(iter(tiles.values()))
    present_shards = {idx: pkt.shard for idx, pkt in tiles.items()}
    data_shards = decode_shards(
        present_shards=present_shards,
        data_count=sample.data_tiles,
        parity_count=sample.parity_tiles,
        shard_len=sample.shard_len,
    )
    raw_block = b"".join(data_shards)
    return unpack_frame_block(
        raw=raw_block,
        transfer_id=sample.transfer_id,
        frame_index=sample.frame_index,
        total_frames=sample.total_frames,
    )


def reassemble_file(frames: dict[int, FrameBlock]) -> tuple[bytes, FrameMetadata]:
    """Reassemble and SHA-256 verify the original file from all decoded FrameBlocks."""
    if not frames:
        raise ProtocolError("No frames to reassemble")

    first_meta = next(iter(frames.values())).metadata
    total = first_meta.total_frames
    missing = [i for i in range(total) if i not in frames]
    if missing:
        raise ProtocolError(
            f"Missing {len(missing)} of {total} frames: {[m + 1 for m in missing]}"
        )

    stream = bytearray(first_meta.stream_size)
    covered = 0
    for idx in range(total):
        fb = frames[idx]
        m = fb.metadata
        if m.file_sha256 != first_meta.file_sha256 or m.stream_size != first_meta.stream_size:
            raise ProtocolError(f"Frame {idx + 1} metadata disagrees with transfer manifest")
        end = m.chunk_offset + len(fb.chunk_data)
        if end > first_meta.stream_size:
            raise ProtocolError(f"Frame {idx + 1} chunk exceeds declared stream size")
        stream[m.chunk_offset : end] = fb.chunk_data
        covered += len(fb.chunk_data)

    if covered != first_meta.stream_size:
        raise ProtocolError(
            f"Assembled stream size {covered} != declared {first_meta.stream_size}"
        )

    if first_meta.compression == COMPRESSION_ZLIB:
        try:
            raw_bytes = zlib.decompress(bytes(stream))
        except zlib.error as exc:
            raise ProtocolError(f"zlib decompression failed: {exc}") from exc
    else:
        raw_bytes = bytes(stream)

    if len(raw_bytes) != first_meta.file_size:
        raise ProtocolError(
            f"Decompressed size {len(raw_bytes)} != declared {first_meta.file_size}"
        )

    actual_sha = hashlib.sha256(raw_bytes).digest()
    if actual_sha != first_meta.file_sha256:
        raise ProtocolError(
            f"SHA-256 verification failed: expected {first_meta.file_sha256.hex()}, "
            f"got {actual_sha.hex()}"
        )

    return raw_bytes, first_meta
