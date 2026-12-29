"""Unit tests for binary wire protocol, CRC checking, and path sanitization."""

from __future__ import annotations

import pytest

from light_beam.protocol import (
    FrameBlock,
    ProtocolError,
    normalize_encoded_path,
    pack_prepared_file_frames,
    pack_tile,
    prepare_file_frames,
    reassemble_file,
    reconstruct_payload_from_tiles,
    sanitize_output_relpath,
    unpack_frame_block,
    unpack_tile,
)


def _make_packets(
    *,
    raw_bytes: bytes,
    file_name: str,
    file_path: str,
    data_tiles: int,
    parity_tiles: int,
    max_tile_bytes: int,
    compress: bool = True,
    batch_id: int | None = None,
    batch_start_index: int = 0,
    batch_total_frames: int | None = None,
):
    prepared = prepare_file_frames(
        raw_bytes=raw_bytes,
        file_name=file_name,
        file_path=file_path,
        data_tiles=data_tiles,
        max_tile_bytes=max_tile_bytes,
        compress=compress,
    )
    frames = pack_prepared_file_frames(
        prepared=prepared,
        data_tiles=data_tiles,
        parity_tiles=parity_tiles,
        batch_id=batch_id,
        batch_start_index=batch_start_index,
        batch_total_frames=batch_total_frames,
    )
    return frames, prepared.transfer_id, prepared.file_sha256, prepared.compression


def test_tile_pack_unpack_and_crc_detection() -> None:
    frames, _tid, _sha, _comp = _make_packets(
        raw_bytes=b"print('hello world')\n",
        file_name="hello.py",
        file_path="scripts/hello.py",
        data_tiles=7,
        parity_tiles=1,
        max_tile_bytes=206,
    )
    assert len(frames) == 1
    pkt = frames[0][0]
    raw = pack_tile(pkt)
    assert unpack_tile(raw) == pkt

    # Flip one bit in payload -> CRC must fail
    corrupted = bytearray(raw)
    corrupted[-1] ^= 0x01
    with pytest.raises(ProtocolError, match="CRC mismatch"):
        unpack_tile(bytes(corrupted))


def test_multi_frame_protocol_roundtrip_with_erasure() -> None:
    source = "".join(
        f"def compute_{i:04d}(x):\n    return x * {i} + {(i * 7919) % 10007}\n"
        for i in range(120)
    ).encode("utf-8")
    frames_tiles, _tid, sha, _comp = _make_packets(
        raw_bytes=source,
        file_name="compute.py",
        file_path="src/math/compute.py",
        data_tiles=6,
        parity_tiles=2,
        max_tile_bytes=82,
    )
    assert len(frames_tiles) > 1

    decoded_frames = {}
    for f_idx, tile_list in enumerate(frames_tiles):
        # Drop 2 tiles per frame to verify RS(6+2) recovery inside protocol
        subset = {t.tile_index: t for t in tile_list if t.tile_index not in (0, 3)}
        fb = reconstruct_payload_from_tiles(subset)
        assert isinstance(fb, FrameBlock)
        assert fb.metadata.file_name == "compute.py"
        assert fb.metadata.file_path == "src/math/compute.py"
        assert fb.metadata.frame_index == f_idx
        assert fb.metadata.total_frames == len(frames_tiles)
        decoded_frames[f_idx] = fb

    restored, meta = reassemble_file(decoded_frames)
    assert restored == source
    assert meta.file_sha256 == sha


def test_path_normalization_and_traversal_sanitization() -> None:
    assert normalize_encoded_path(r"C:\Users\dev\app\main.py") == "Users/dev/app/main.py"
    assert normalize_encoded_path("/etc/shadow") == "etc/shadow"
    assert normalize_encoded_path("../../evil/../secret.py") == "secret.py"
    assert normalize_encoded_path("../../app/sub/secret.py") == "app/sub/secret.py"

    safe = sanitize_output_relpath("../../etc/passwd", "passwd")
    assert ".." not in safe.parts
    assert not safe.is_absolute()
    assert str(safe) == "etc/passwd"

    fallback = sanitize_output_relpath("../../../", "script.py")
    assert str(fallback) == "script.py"


def test_lbf2_batch_metadata_and_rejects_invalid_magic() -> None:
    frames_tiles, tid, _sha, _comp = _make_packets(
        raw_bytes=b"hello set metadata\n" * 60,
        file_name="part.py",
        file_path="pkg/part.py",
        data_tiles=6,
        parity_tiles=2,
        max_tile_bytes=82,
        compress=False,
        batch_id=0xCAFEBABE,
        batch_start_index=5,
        batch_total_frames=20,
    )
    assert len(frames_tiles) >= 2
    for f_idx, tile_list in enumerate(frames_tiles):
        fb = reconstruct_payload_from_tiles({t.tile_index: t for t in tile_list})
        assert isinstance(fb, FrameBlock)
        assert fb.metadata.transfer_id == tid
        assert fb.metadata.frame_index == f_idx
        assert fb.metadata.total_frames == len(frames_tiles)
        assert fb.metadata.batch_id == 0xCAFEBABE
        assert fb.metadata.batch_frame_index == 5 + f_idx
        assert fb.metadata.batch_total_frames == 20

    with pytest.raises(ProtocolError, match="Invalid frame magic"):
        unpack_frame_block(b"LBF1" + b"\x00" * 80, transfer_id=1, frame_index=0, total_frames=1)
